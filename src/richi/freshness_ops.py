"""Git-drift scanning, policy writes, 1-click actions and Knowledge Auditor handoff."""

from contextlib import closing
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path
import shlex
import sqlite3
import time

from . import errors as _errors
from . import freshness as _f
from . import private_files
from .errors import ArtifactError, MemoryError
from .freshness import (
    ACTION_LOG_PREFIX,
    FORMAT,
    GIT_DIFF_LARGE_LINES,
    GIT_SCAN_SECONDS,
    GIT_SCAN_SOURCES,
    OVERRIDE_PREFIX,
    cache_is_stale,
    cache_path,
    cached_git_for,
    effective_workspace_settings,
    evaluate_record,
    freshness_project_ids,
    load_cache,
    load_store,
    policy_reset,
    policy_set,
    policy_show,
    rule_add,
    rule_remove,
    save_cache,
    sources_fingerprint,
)

_actor_label = _f._actor_label
_allowed_actions = _f._allowed_actions
_append_log = _f._append_log
_clean_reason = _f._clean_reason
_collect_scoped_records = _f._collect_scoped_records
_decode_row = _f._decode_row
_decode_sources = _f._decode_sources
_delete_metadata = _f._delete_metadata
_error = _f._error
_fit_status = _f._fit_status
_next_freshness_time = _f._next_freshness_time


def _diff_line_stat(diff_text):
    added = removed = 0
    for line in (diff_text or "").splitlines():
        if line.startswith("+++") or line.startswith("---"):
            continue
        if line.startswith("+"):
            added += 1
        elif line.startswith("-"):
            removed += 1
    return {"added": added, "removed": removed, "lines": added + removed}


def _item_bucket(status):
    if status in ("git_drift", "git_unverified"):
        return "git_drift"
    if status == "stale":
        return "ttl_expired"
    if status == "quarantine_expired":
        return "hypothesis_quarantine"
    if status in ("unverified", "future_date", "invalid_date"):
        return "unverified"
    return None
_now_iso = _f._now_iso
_put_metadata = _f._put_metadata
_short = _f._short
_table_exists = _f._table_exists
_today_utc = _f._today_utc
_update_cached_record = _f._update_cached_record
_validate_git_trigger = _f._validate_git_trigger
_validate_mode = _f._validate_mode
_validate_stored_override = _f._validate_stored_override
_validate_ttl = _f._validate_ttl

MAX_HANDOFF_REFS = 200
HANDOFF_BUNDLE_LIMIT = 25
CONFIRM_GIT_DEADLINE_SECONDS = 15.0
NON_SCANNED_CLASSES = frozenset({"superseded", "tracker_todo", "tracker_task", "historical", "artifact"})


# ---------------------------------------------------------------------------
# Git checkout helpers
# ---------------------------------------------------------------------------

def _repo_common_dir(conn, repo_id, api):
    from . import git_evidence

    proj = api.require_project(conn, repo_id)
    rpath = proj.get("repo_path")
    if not rpath:
        return None
    try:
        return git_evidence.identify(rpath)["common_dir"]
    except (ValueError, OSError, MemoryError):
        return None


def _resolve_repo_checkout(conn, repo_id, api, *, repo_override=None, repo_override_common=None,
                           checked_project=None, checked_root=None):
    """Resolve repository root + HEAD, detecting whether a linked worktree diverges from registered HEAD."""
    from . import git_evidence

    git_sources, _ = api.git_helpers()
    effective_override = repo_override
    if effective_override is not None and repo_override_common is not None:
        if _repo_common_dir(conn, repo_id, api) != repo_override_common:
            effective_override = None
    if effective_override is None and checked_root is not None and repo_id == checked_project:
        effective_override = checked_root
    root = git_sources.resolve_repository(conn, repo_id, effective_override, api)
    head = git_evidence.resolve_commit(root, "HEAD")
    diverged_worktree = False
    if effective_override is not None:
        try:
            reg_root = git_sources.resolve_repository(conn, repo_id, None, api)
            reg_head = git_evidence.resolve_commit(reg_root, "HEAD")
            diverged_worktree = head != reg_head
        except (ValueError, OSError, MemoryError):
            diverged_worktree = True
    return root, head, diverged_worktree


def _check_single_record_git(conn, record, ref, api, database, *, repo_override=None,
                             repo_override_common=None, checked_project=None, checked_root=None, deadline=None):
    """Inspect all Git-bearing sources of a single record against local HEAD."""
    from . import git_evidence

    git_sources, git_legacy = api.git_helpers()
    artifact_dir = git_evidence.snapshot_directory(database) if database is not None else None
    sources = _decode_sources(record, ref.partition(":")[0])
    results = []
    diverged = False

    dl = deadline if deadline is not None else (time.monotonic() + CONFIRM_GIT_DEADLINE_SECONDS)
    with git_evidence.operation_deadline(dl):
        for idx, source in enumerate(sources, 1):
            if "git" not in source and not source.get("reference", "").startswith("git:"):
                continue
            item = {
                "source_index": idx,
                "status": "unavailable",
                "source_kind": "structured" if "git" in source else "legacy_file",
            }
            try:
                checked_source = source
                if "git" in source:
                    anchor = git_evidence.validate_anchor(source)["git"]
                    repo_id, path, captured = anchor["repo_id"], anchor["path"], anchor["commit"]
                else:
                    commit, path = git_legacy.parse(source)
                    if path is None:
                        continue
                    resolved = git_legacy.resolve(conn, record, ref, source, api, deadline=dl)
                    repo_id, captured = resolved["repo_id"], resolved["commit"]
                repo_root, head, wt_div = _resolve_repo_checkout(
                    conn, repo_id, api, repo_override=repo_override,
                    repo_override_common=repo_override_common,
                    checked_project=checked_project, checked_root=checked_root,
                )
                diverged = diverged or wt_div
                item.update(repo_id=repo_id, path=path, captured_commit=captured, target_commit=head)
                if "git" not in source:
                    checked_source = git_evidence.capture(repo_root, repo_id, path, revision=captured)
                    if source.get("sha256") and source["sha256"] != checked_source["sha256"]:
                        raise ValueError("legacy_hash_mismatch")
                obs = git_evidence.check(checked_source, repo_root, target=head, worktree=False, artifact_dir=artifact_dir)
                item["status"] = obs["status"]
                item["ancestry"] = obs.get("ancestry")
                if obs.get("reason"):
                    item["reason"] = _short(obs["reason"], 300)
                if obs["status"] == "changed":
                    diff_obj = git_evidence.diff(checked_source, repo_root, target=head, worktree=False, artifact_dir=artifact_dir)
                    item["diff_stat"] = (
                        {"binary": True, "added": 0, "removed": 0, "lines": 0}
                        if diff_obj.get("binary")
                        else _diff_line_stat(diff_obj.get("patch") or "")
                    )
            except (ValueError, OSError, MemoryError, TimeoutError) as exc:
                item["reason"] = _short(exc, 300)
            results.append(item)
    return results, diverged


# ---------------------------------------------------------------------------
# Bounded local Git-drift scan (atomic per-record, oldest-first, zero poisoning)
# ---------------------------------------------------------------------------

def scan_git_drift(conn, api, database, *, project=None, progress=None,
                   deadline_seconds=GIT_SCAN_SECONDS, source_limit=GIT_SCAN_SOURCES,
                   save=True, best_effort_save=False, checked_project=None, checked_root=None):
    """Compare Git-anchored records against local HEAD without checkout or SQLite writes."""
    from . import git_evidence

    _, git_legacy = api.git_helpers()
    store = load_store(conn)
    records = _collect_scoped_records(conn, api, project=project, include_edges=True)
    prior_cache = load_cache(database, conn=conn) if database is not None else None
    prior_records = (prior_cache.get("records") or {}) if prior_cache else {}
    artifact_dir = git_evidence.snapshot_directory(database) if database is not None else None

    scheduled = []
    active_git_refs = set()
    total_sources = 0
    for record in records:
        ref = record["ref"]
        base_eval = evaluate_record(record, ref, store, project_ids=record.get("project_ids"))
        if base_eval["class"] in NON_SCANNED_CLASSES or base_eval["mode"] == "calendar":
            continue
        sources = _decode_sources(record, record["family"])
        fp = sources_fingerprint(record.get("sources") or ())
        prev_entry = prior_records.get(ref) if isinstance(prior_records.get(ref), dict) else None
        prev_same_fp = bool(prev_entry and prev_entry.get("sources_fingerprint") == fp)
        prev_legacy = (prev_entry.get("legacy_repos") or {}) if (prev_same_fp and isinstance(prev_entry.get("legacy_repos"), dict)) else {}
        candidates = []
        all_git_count = 0
        for idx, source in enumerate(sources, 1):
            if "git" in source:
                all_git_count += 1
                repo_id = source["git"].get("repo_id") if isinstance(source["git"], dict) else None
                if project and repo_id and repo_id != project:
                    continue
                candidates.append((idx, source))
            elif source.get("reference", "").startswith("git:"):
                try:
                    _, path = git_legacy.parse(source)
                    if path is not None:
                        all_git_count += 1
                        known_repo = prev_legacy.get(str(idx))
                        if project and known_repo and known_repo != project:
                            continue
                        candidates.append((idx, source))
                except ValueError:
                    continue
        if all_git_count:
            active_git_refs.add(ref)
        if not candidates:
            continue
        prev_valid = False
        prev_stamp = ""
        if prev_same_fp:
            cand_idxs = {idx for idx, _ in candidates}
            by_prev = {
                r.get("source_index"): r for r in (prev_entry.get("results") or ())
                if isinstance(r, dict) and r.get("source_index") in cand_idxs
            }
            comp_ts = prev_entry.get("complete_checked_at") if isinstance(prev_entry.get("complete_checked_at"), str) else None
            if len(by_prev) == len(cand_idxs) and all(isinstance(r.get("checked_at") or comp_ts, str) for r in by_prev.values()):
                prev_valid = True
                prev_stamp = min((r.get("checked_at") or comp_ts) for r in by_prev.values())
            elif comp_ts is not None:
                prev_valid = True
                prev_stamp = comp_ts
        scheduled.append(((1 if prev_valid else 0, prev_stamp, ref), record, fp, candidates, all_git_count, prev_legacy))
        total_sources += len(candidates)

    scheduled.sort(key=lambda item: item[0])
    if progress:
        progress("git_checks", done=0, total=min(total_sources, source_limit))

    deadline = time.monotonic() + deadline_seconds
    scan_stamp = _now_iso()
    repos = {}
    resolutions = {}
    observations = {}
    diff_cache = {}
    results_by_ref = {}
    checked = 0
    skipped = 0
    time_limit_reached = False
    diverged_worktree = False
    errors = []

    def get_repo(repo_id):
        nonlocal diverged_worktree
        if repo_id not in repos:
            try:
                root, head, wt_div = _resolve_repo_checkout(
                    conn, repo_id, api, checked_project=checked_project, checked_root=checked_root,
                )
                diverged_worktree = diverged_worktree or wt_div
                repos[repo_id] = {"root": root, "commit": head}
            except (ValueError, OSError, MemoryError) as exc:
                repos[repo_id] = {"error": _short(exc, 300)}
        return repos[repo_id]

    with git_evidence.operation_deadline(deadline):
        for _, record, fp, candidates, all_git_count, prev_legacy in scheduled:
            ref = record["ref"]
            if time.monotonic() >= deadline:
                time_limit_reached = True
                skipped += len(candidates)
                continue
            if checked >= source_limit:
                skipped += len(candidates)
                continue

            rec_results = []
            rec_legacy = dict(prev_legacy)
            interrupted = False
            for pos, (idx, original) in enumerate(candidates):
                if time.monotonic() >= deadline:
                    time_limit_reached = True
                    skipped += len(candidates) - pos
                    interrupted = True
                    break
                item = {
                    "source_index": idx,
                    "status": "unavailable",
                    "source_kind": "structured" if "git" in original else "legacy_file",
                }
                try:
                    source = original
                    if "git" in source:
                        anchor = git_evidence.validate_anchor(source)["git"]
                        repo_id, path, captured = anchor["repo_id"], anchor["path"], anchor["commit"]
                    else:
                        commit, path = git_legacy.parse(source)
                        scope = tuple(git_legacy.project_ids(conn, record, ref, api))
                        key = (scope, commit, path)
                        if key not in resolutions:
                            try:
                                resolutions[key] = git_legacy.resolve(conn, record, ref, source, api, deadline=deadline)
                            except (ValueError, OSError, TimeoutError) as exc:
                                resolutions[key] = {"error": _short(exc, 300)}
                        resolved = resolutions[key]
                        if "error" in resolved:
                            raise ValueError(resolved["error"])
                        repo_id, captured = resolved["repo_id"], resolved["commit"]
                        rec_legacy[str(idx)] = repo_id
                    if project and repo_id != project:
                        total_sources = max(0, total_sources - 1)
                        continue
                    item.update(repo_id=repo_id, path=path, captured_commit=captured)
                    repo = get_repo(repo_id)
                    if "error" in repo:
                        raise ValueError(repo["error"])
                    item["target_commit"] = repo["commit"]
                    if "git" not in original:
                        source = git_evidence.capture(repo["root"], repo_id, path, revision=captured)
                        if original.get("sha256") and original["sha256"] != source["sha256"]:
                            raise ValueError("legacy_hash_mismatch")
                    obs_key = (repo_id, json.dumps(source["git"], sort_keys=True), source["sha256"], repo["commit"])
                    if obs_key not in observations:
                        observations[obs_key] = git_evidence.check(
                            source, repo["root"], target=repo["commit"], worktree=False, artifact_dir=artifact_dir
                        )
                    obs = observations[obs_key]
                    item["status"] = obs["status"]
                    item["ancestry"] = obs.get("ancestry")
                    if obs.get("reason"):
                        item["reason"] = _short(obs["reason"], 300)
                    if obs["status"] == "changed":
                        if obs_key not in diff_cache:
                            try:
                                diff_obj = git_evidence.diff(
                                    source, repo["root"], target=repo["commit"], worktree=False, artifact_dir=artifact_dir
                                )
                                diff_cache[obs_key] = (
                                    {"binary": True, "added": 0, "removed": 0, "lines": 0}
                                    if diff_obj.get("binary")
                                    else _diff_line_stat(diff_obj.get("patch") or "")
                                )
                            except (ValueError, OSError, TimeoutError):
                                diff_cache[obs_key] = None
                        if diff_cache[obs_key] is not None:
                            item["diff_stat"] = diff_cache[obs_key]
                except (ValueError, OSError, MemoryError, TimeoutError) as exc:
                    item["reason"] = _short(exc, 300)
                    if len(errors) < 20:
                        errors.append(ref + "#" + str(idx) + ": " + item["reason"])
                item["checked_at"] = scan_stamp
                rec_results.append(item)
                checked += 1
                if progress:
                    progress("git_checks", done=checked, total=min(total_sources, source_limit))

            if not rec_results:
                continue
            leg_meta = {"legacy_repos": rec_legacy} if rec_legacy else {}
            if interrupted:
                if any(r["status"] in ("changed", "deleted", "unavailable") for r in rec_results):
                    results_by_ref[ref] = dict({
                        "updated_at": record["updated_at"],
                        "sources_fingerprint": fp,
                        "results": rec_results,
                        "complete_checked_at": None,
                        "_partial_merge": True,
                        "_all_git_count": all_git_count,
                    }, **leg_meta)
            else:
                full_record = len(rec_results) >= all_git_count
                results_by_ref[ref] = dict({
                    "updated_at": record["updated_at"],
                    "sources_fingerprint": fp,
                    "results": rec_results,
                    "complete_checked_at": scan_stamp if full_record else None,
                    "_partial_merge": not full_record,
                    "_all_git_count": all_git_count,
                }, **leg_meta)

    complete = skipped == 0 and not time_limit_reached and not errors
    partial = skipped > 0 or time_limit_reached or bool(errors)
    payload = {
        "checked_at": scan_stamp,
        "project": project,
        "checked_sources": checked,
        "skipped_sources": skipped,
        "total_sources": total_sources,
        "time_limit_reached": time_limit_reached,
        "complete": complete,
        "partial": partial,
        "records": {
            ref: {k: v for k, v in entry.items() if not k.startswith("_")}
            for ref, entry in results_by_ref.items()
        },
        "errors": errors,
    }

    if save and database is not None and not diverged_worktree:
        if progress:
            progress("saving", done=checked, total=min(total_sources, source_limit))
        cpath = cache_path(database)
        scan_lock_path = Path(str(cpath) + ".scan")
        lock_timeout = 0.3 if best_effort_save else 5
        try:
            with private_files.locked(scan_lock_path, timeout=lock_timeout):
                with private_files.locked(cpath, timeout=lock_timeout):
                    existing = load_cache(database, conn=conn) or {}
                    merged_records = dict(existing.get("records") or {})
                    if project is None and checked_project is None and complete:
                        merged_records = {k: v for k, v in merged_records.items() if k in active_git_refs}
                    for ref, new_entry in results_by_ref.items():
                        all_cnt = new_entry.get("_all_git_count", 0)
                        clean_entry = {k: v for k, v in new_entry.items() if not k.startswith("_")}
                        prev = merged_records.get(ref) if isinstance(merged_records.get(ref), dict) else None
                        if prev and isinstance(prev.get("updated_at"), str) and prev["updated_at"] > clean_entry["updated_at"]:
                            continue
                        if (new_entry.get("_partial_merge") and prev
                                and prev.get("sources_fingerprint") == clean_entry.get("sources_fingerprint")
                                and isinstance(prev.get("results"), list)):
                            by_idx = {r.get("source_index"): r for r in prev["results"] if isinstance(r, dict)}
                            for r in clean_entry["results"]:
                                by_idx[r.get("source_index")] = r
                            clean_entry["results"] = [by_idx[k] for k in sorted(k for k in by_idx if k is not None)]
                            if isinstance(prev.get("legacy_repos"), dict) or isinstance(clean_entry.get("legacy_repos"), dict):
                                merged_leg = dict(prev.get("legacy_repos") or {})
                                merged_leg.update(clean_entry.get("legacy_repos") or {})
                                clean_entry["legacy_repos"] = merged_leg
                            if clean_entry.get("complete_checked_at") is None:
                                if all_cnt > 0 and len(clean_entry["results"]) >= all_cnt and all(
                                    isinstance(r.get("checked_at"), str) for r in clean_entry["results"]
                                ):
                                    clean_entry["complete_checked_at"] = min(r["checked_at"] for r in clean_entry["results"])
                                elif prev.get("complete_checked_at"):
                                    clean_entry["complete_checked_at"] = prev["complete_checked_at"]
                        merged_records[ref] = clean_entry

                    merged = dict(existing)
                    merged["records"] = merged_records
                    if project is None:
                        merged.update(
                            checked_at=scan_stamp,
                            checked_sources=checked,
                            skipped_sources=skipped,
                            total_sources=total_sources,
                            time_limit_reached=time_limit_reached,
                            complete=complete,
                            partial=partial,
                            errors=errors[:20],
                        )
                    else:
                        proj_checked = dict(existing.get("project_checked_at") or {})
                        proj_checked[project] = scan_stamp
                        proj_scans = dict(existing.get("project_scans") or {})
                        proj_scans[project] = {
                            "checked_at": scan_stamp,
                            "checked_sources": checked,
                            "skipped_sources": skipped,
                            "total_sources": total_sources,
                            "time_limit_reached": time_limit_reached,
                            "complete": complete,
                            "partial": partial,
                            "errors": errors[:20],
                        }
                        merged["project_checked_at"] = proj_checked
                        merged["project_scans"] = proj_scans
                        if "checked_at" not in merged:
                            merged["checked_at"] = None
                    data = dict(merged, version=1, store=_f._store_identity(database, conn=conn))
                    private_files.replace(cpath, json.dumps(data, ensure_ascii=False, sort_keys=True))
                    return dict(data, project=project, checked_at=scan_stamp, checked_sources=checked,
                                skipped_sources=skipped, total_sources=total_sources,
                                complete=complete, partial=partial, errors=errors[:20])
        except (OSError, TimeoutError):
            if not best_effort_save:
                raise
    return payload


# ---------------------------------------------------------------------------
# 1-click record actions (confirm, set override, archive hypothesis)
# ---------------------------------------------------------------------------

def _load_target_record(conn, ref, api):
    git_sources, _ = api.git_helpers()
    family, record = git_sources.load_record(conn, ref, api)
    record["project_ids"] = freshness_project_ids(conn, ref, record)
    return family, record


def _enforce_mutation_project_scope(conn, ref, family, record, checked_project):
    if checked_project is None:
        return
    pids = record.get("project_ids")
    if pids is None:
        pids = freshness_project_ids(conn, ref, record)
    if family == "entity" and record.get("kind") == "artifact":
        if checked_project not in pids:
            raise _error("Artifact %s does not belong to checked project %s" % (ref, checked_project),
                         "project_scope_mismatch")
        return
    if pids and checked_project not in pids:
        raise _error("Record %s belongs to %s, not checked project %s" % (ref, ", ".join(pids), checked_project),
                     "project_scope_mismatch")


def _save_target_record(conn, family, record, expected_updated_at, api, settings=None, checked_project=None):
    payload = {k: v for k, v in record.items() if k not in ("created_at", "updated_at", "history")}
    if family in ("entity", "edge"):
        payload.pop("project_ids", None)
        payload.pop("title", None) if family == "edge" else None
    payload["expected_updated_at"] = expected_updated_at
    if family == "entry":
        return api.entry_put(conn, payload, settings=settings, checked_project=checked_project)
    return api.graph.put(conn, payload, family, api, settings=settings, checked_project=checked_project)


def _prepare_confirm(conn, ref, api, *, expected_updated_at, verified_at, reanchor_git,
                     source_index, repo_override, revision, reason, database,
                     checked_project=None, checked_root=None, as_of=None):
    """Read target state and prepare Git check / re-anchor plan before acquiring BEGIN IMMEDIATE."""
    today = _today_utc(as_of)
    family, record = _load_target_record(conn, ref, api)
    _enforce_mutation_project_scope(conn, ref, family, record, checked_project)
    if family == "entity" and record.get("kind") == "artifact":
        raise _error("Artifact entities are managed by artifact put and cannot be edited via freshness confirm", "managed_artifact")
    if expected_updated_at != record["updated_at"]:
        raise _error("Record update conflict for %s: expected_updated_at does not match; read it again" % ref, "conflict")

    if not reanchor_git and (source_index is not None or (revision is not None and revision != "HEAD")):
        raise _error("--source and --rev require --reanchor-git")
    target_date = today.isoformat() if verified_at is None else api.timestamp(verified_at, "verified_at")
    clean_reason = _clean_reason(reason, required=reanchor_git)
    store = load_store(conn)
    pre_ev = evaluate_record(record, ref, store, as_of=today, project_ids=record.get("project_ids"))
    return {
        "today": today,
        "family": family,
        "record": record,
        "target_date": target_date,
        "clean_reason": clean_reason,
        "store": store,
        "pre_ev": pre_ev,
    }


def _execute_confirm_git_io(conn, ref, prep, api, *, reanchor_git, source_index, repo_override,
                            revision, database, checked_project=None, checked_root=None):
    """Execute bounded local Git checks / captures outside BEGIN IMMEDIATE."""
    from . import git_evidence

    git_sources, _ = api.git_helpers()
    record = prep["record"]
    pre_ev = prep["pre_ev"]
    sources = list(record["sources"])
    reanchored = []
    cache_update = None
    git_unverified_warning = False
    deadline = time.monotonic() + CONFIRM_GIT_DEADLINE_SECONDS

    try:
        with git_evidence.operation_deadline(deadline):
            repo_override_common = git_evidence.identify(repo_override)["common_dir"] if repo_override else None
            if reanchor_git:
                other_verified = []
                diverged_any = False
                if source_index is not None:
                    if type(source_index) is not int or not 1 <= source_index <= len(sources):
                        raise _error("--source must be a 1-based index into the record's sources array")
                    src_sel = sources[source_index - 1]
                    if "git" not in src_sel:
                        if src_sel.get("reference", "").startswith("git:"):
                            raise _error(
                                "Selected source #%d uses a legacy git:<commit>:<path> reference; capture structured evidence via `richi sources capture` and replace it with `put`"
                                % source_index,
                                "legacy_git_drift_requires_upgrade",
                            )
                        raise _error("Selected source #%d is not a structured Git anchor" % source_index)
                    if repo_override:
                        sel_repo = git_evidence.validate_anchor(src_sel)["git"]["repo_id"]
                        git_sources.resolve_repository(conn, sel_repo, repo_override, api)
                    live_all, wt_other = _check_single_record_git(
                        conn, record, ref, api, database, repo_override=repo_override,
                        repo_override_common=repo_override_common,
                        checked_project=checked_project, checked_root=checked_root, deadline=deadline,
                    )
                    diverged_any = diverged_any or wt_other
                    for r in live_all:
                        if r.get("source_index") == source_index:
                            continue
                        st = r.get("status")
                        if st == "deleted":
                            raise _error(
                                "Source #%s (%s) is deleted in HEAD; resolve the deletion before confirming"
                                % (r.get("source_index"), r.get("path") or "git"),
                                "file_deleted_in_head",
                            )
                        if st == "changed":
                            if r.get("source_kind") == "legacy_file":
                                raise _error(
                                    "Source #%s uses a drifted legacy git:<commit>:<path> reference; capture structured evidence via `richi sources capture` and replace it with `put`"
                                    % r.get("source_index"),
                                    "legacy_git_drift_requires_upgrade",
                                )
                            raise _error(
                                "Source #%s (%s) also changed in HEAD; omit --source to re-anchor all structured Git anchors together"
                                % (r.get("source_index"), r.get("path") or "git"),
                                "git_drift_requires_reanchor",
                            )
                        if st == "unavailable":
                            git_unverified_warning = True
                        other_verified.append(r)
                    indices = [source_index]
                else:
                    indices = [i for i, s in enumerate(sources, 1) if "git" in s]
                    has_legacy = any(
                        isinstance(s.get("reference"), str) and s["reference"].startswith("git:")
                        for s in sources if "git" not in s
                    )
                    if not indices:
                        if has_legacy:
                            raise _error(
                                "Record uses legacy git:<commit>:<path> source references; capture structured evidence via `richi sources capture` and replace it with `put`",
                                "legacy_git_drift_requires_upgrade",
                            )
                        raise _error("Record has no structured source.git anchor to re-anchor", "no_git_anchor")
                    if repo_override:
                        target_rids = sorted({git_evidence.validate_anchor(sources[i - 1])["git"]["repo_id"] for i in indices})
                        if not any(_repo_common_dir(conn, rid, api) == repo_override_common for rid in target_rids):
                            git_sources.resolve_repository(conn, target_rids[0], repo_override, api)
                    if has_legacy:
                        live_checks, wt_leg = _check_single_record_git(
                            conn, record, ref, api, database, repo_override=repo_override,
                            repo_override_common=repo_override_common,
                            checked_project=checked_project, checked_root=checked_root, deadline=deadline,
                        )
                        diverged_any = diverged_any or wt_leg
                        for r in live_checks:
                            if r.get("source_kind") != "legacy_file":
                                continue
                            if r.get("status") in ("changed", "deleted"):
                                raise _error(
                                    "Record has a drifted legacy git:<commit>:<path> source that cannot be re-anchored automatically; capture structured evidence via `richi sources capture` and replace it with `put`",
                                    "legacy_git_drift_requires_upgrade",
                                )
                            if r.get("status") == "unavailable":
                                git_unverified_warning = True
                            other_verified.append(r)

                checked_repo_paths = {}
                for r in other_verified:
                    rid = r.get("repo_id")
                    if rid and rid not in checked_repo_paths:
                        checked_repo_paths[rid] = api.require_project(conn, rid).get("repo_path")
                reanchored_results = list(other_verified)
                stamp_now = _now_iso()
                for idx in indices:
                    src = sources[idx - 1]
                    anchor = git_evidence.validate_anchor(src)["git"]
                    repo_id, path = anchor["repo_id"], anchor["path"]
                    proj_row = api.require_project(conn, repo_id)
                    checked_repo_paths[repo_id] = proj_row.get("repo_path")
                    repo_root, head_commit, wt_div = _resolve_repo_checkout(
                        conn, repo_id, api, repo_override=repo_override,
                        repo_override_common=repo_override_common,
                        checked_project=checked_project, checked_root=checked_root,
                    )
                    diverged_any = diverged_any or wt_div
                    commit = head_commit if revision == "HEAD" else git_evidence.resolve_commit(repo_root, revision)
                    if revision != "HEAD" and commit != head_commit:
                        diverged_any = True
                    if git_evidence.commit_blob_oid(repo_root, commit, path) is None:
                        raise _error("File %s is deleted in %s; cannot re-anchor automatically" % (path, commit[:12]),
                                     "file_deleted_in_head")
                    fresh_src = git_evidence.capture(repo_root, repo_id, path, revision=commit, worktree=False)
                    merged = dict(fresh_src)
                    for keep in ("reference", "label", "locator", "measurements"):
                        if keep in src and src[keep] is not None:
                            merged[keep] = src[keep]
                    sources[idx - 1] = merged
                    reanchored.append({"source_index": idx, "path": path, "from_commit": anchor["commit"], "to_commit": commit})
                    reanchored_results.append({
                        "source_index": idx, "source_kind": "structured", "repo_id": repo_id,
                        "path": path, "captured_commit": commit, "target_commit": head_commit,
                        "status": "unchanged", "ancestry": "same_commit", "checked_at": stamp_now,
                    })
                reanchored_results.sort(key=lambda r: r.get("source_index", 0))
                if database is not None:
                    if diverged_any:
                        cache_update = {"drop": True}
                    else:
                        cache_update = {
                            "git_results": reanchored_results,
                            "complete_checked_at": stamp_now,
                        }
                return {
                    "sources": sources,
                    "reanchored": reanchored,
                    "checked_repo_paths": checked_repo_paths,
                    "cache_update": cache_update,
                    "git_unverified_warning": git_unverified_warning,
                }

            # Plain confirm (reanchor_git=False): verify Git anchors against live HEAD unless calendar or exempt
            checked_repo_paths = {}
            if (pre_ev["mode"] not in ("calendar", "exempt")
                    and pre_ev["class"] not in NON_SCANNED_CLASSES and pre_ev["has_git_anchor"]):
                live_results, diverged = _check_single_record_git(
                    conn, record, ref, api, database, repo_override=repo_override,
                    repo_override_common=repo_override_common,
                    checked_project=checked_project, checked_root=checked_root, deadline=deadline,
                )
                if repo_override:
                    checked_rids = sorted({r.get("repo_id") for r in live_results if r.get("repo_id")})
                    if checked_rids and not any(_repo_common_dir(conn, rid, api) == repo_override_common for rid in checked_rids):
                        git_sources.resolve_repository(conn, checked_rids[0], repo_override, api)
                stamp_now = _now_iso()
                for r in live_results:
                    r["checked_at"] = stamp_now
                    rid = r.get("repo_id")
                    if rid and rid not in checked_repo_paths:
                        try:
                            checked_repo_paths[rid] = api.require_project(conn, rid).get("repo_path")
                        except MemoryError:
                            pass
                has_deleted = any(r.get("status") == "deleted" for r in live_results)
                has_changed = any(r.get("status") == "changed" for r in live_results)
                has_unavail = any(r.get("status") == "unavailable" for r in live_results)
                fp = sources_fingerprint(sources)
                if has_deleted or has_changed:
                    if database is not None and not diverged:
                        _update_cached_record(database, ref, record["updated_at"], live_results,
                                              sources_fp=fp, complete_checked_at=stamp_now, conn=conn)
                    if has_deleted:
                        raise _error("Referenced Git file is deleted in HEAD; resolve the deletion before confirming",
                                     "file_deleted_in_head")
                    raise _error(
                        "Referenced Git file changed in HEAD; inspect diff and pass --reanchor-git --reason if valid",
                        "git_drift_requires_reanchor",
                    )
                if has_unavail:
                    if pre_ev["status"] not in ("unverified", "invalid_date", "future_date", "stale"):
                        raise _error("Git source is unavailable locally; cannot verify code freshness",
                                     "git_source_unavailable")
                    git_unverified_warning = True
                    if database is not None and not diverged:
                        cache_update = {"git_results": live_results, "complete_checked_at": stamp_now}
                elif live_results and database is not None and not diverged:
                    cache_update = {"git_results": live_results, "complete_checked_at": stamp_now}

            return {
                "sources": sources,
                "reanchored": [],
                "checked_repo_paths": checked_repo_paths,
                "cache_update": cache_update,
                "git_unverified_warning": git_unverified_warning,
            }
    except git_evidence.GitTimeoutError as exc:
        raise _error(str(exc), "busy") from exc
    except git_evidence.GitEvidenceError as exc:
        raise _error(str(exc), "git_unavailable") from exc
    except TimeoutError as exc:
        raise _error(str(exc), "busy") from exc


def _commit_confirm_write(conn, ref, prep, git_plan, api, *, expected_updated_at, reanchor_git, settings, checked_project, actor):
    family = prep["family"]
    current_family, current_record = _load_target_record(conn, ref, api)
    if current_family != family or current_record["updated_at"] != expected_updated_at:
        raise _error("Record update conflict for %s: expected_updated_at does not match; read it again" % ref, "conflict")
    _enforce_mutation_project_scope(conn, ref, current_family, current_record, checked_project)
    for repo_id, expected_path in git_plan["checked_repo_paths"].items():
        if api.require_project(conn, repo_id).get("repo_path") != expected_path:
            raise _error("Project %s repository path changed during confirmation; retry" % repo_id, "conflict")
    if not reanchor_git and (prep["pre_ev"]["mode"] in ("calendar", "exempt")
                             or prep["pre_ev"]["class"] in NON_SCANNED_CLASSES):
        cur_ev = evaluate_record(current_record, ref, load_store(conn), as_of=prep["today"],
                                 project_ids=current_record.get("project_ids"))
        if (cur_ev["mode"] not in ("calendar", "exempt")
                and cur_ev["class"] not in NON_SCANNED_CLASSES and cur_ev["has_git_anchor"]):
            raise _error("Freshness policy changed during confirmation; retry", "conflict")

    updated = dict(current_record, verified_at=prep["target_date"], sources=git_plan["sources"])
    write_result = _save_target_record(conn, family, updated, expected_updated_at, api,
                                       settings=settings, checked_project=checked_project)
    _, after = _load_target_record(conn, ref, api)
    who = _actor_label(actor)

    ov_key = OVERRIDE_PREFIX + ref
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ov_key,)).fetchone()
    if row is not None:
        ov_data, req_level, err = _decode_row(ov_key, row[0])
        if req_level is None and err is None and ov_data.get("snooze_until") is not None:
            before_ov = dict(ov_data)
            if ov_data.get("mode", "inherit") == "inherit" and ov_data.get("ttl_days") is None and ov_data.get("git_trigger") is None:
                ov_stamp = _next_freshness_time(conn, before_ov.get("updated_at"))
                _delete_metadata(conn, ov_key)
                _append_log(conn, {"action": "override_clear", "key": ov_key, "ref": ref,
                                   "changed_by": who, "before": before_ov, "after": None}, stamp=ov_stamp)
            else:
                for k in ("snooze_until", "snooze_set_at", "snooze_knowledge_state", "snooze_verified_at"):
                    ov_data.pop(k, None)
                ov_data["snooze_until"] = None
                ov_data["snooze_set_at"] = None
                ov_stamp = _next_freshness_time(conn, before_ov.get("updated_at"))
                ov_data["updated_at"] = ov_stamp
                _put_metadata(conn, ov_key, ov_data)
                _append_log(conn, {"action": "override_set", "key": ov_key, "ref": ref,
                                   "changed_by": who, "before": before_ov, "after": dict(ov_data)}, stamp=ov_stamp)

    log_stamp = _next_freshness_time(conn)
    _append_log(conn, {
        "action": "confirm_reanchor" if reanchor_git else "confirm",
        "key": "freshness:confirm:" + ref,
        "ref": ref,
        "changed_by": who,
        "reason": prep["clean_reason"],
        "verified_at": after["verified_at"],
        "reanchored": git_plan["reanchored"],
        "updated_at": after["updated_at"],
    }, stamp=log_stamp, prefix=ACTION_LOG_PREFIX)
    return write_result, after, who


def _finalize_confirm_cache(database, conn, ref, after, git_plan):
    if database is None:
        return
    cu = git_plan.get("cache_update")
    if not cu:
        return
    fp = sources_fingerprint(after.get("sources") or ())
    if cu.get("drop"):
        _update_cached_record(database, ref, after["updated_at"], drop=True, conn=conn)
    else:
        _update_cached_record(
            database, ref, after["updated_at"], cu["git_results"],
            sources_fp=fp, source_index=cu.get("source_index"),
            complete_checked_at=cu.get("complete_checked_at"), conn=conn,
        )


def confirm_record(conn, ref, api, *, expected_updated_at, verified_at=None, reanchor_git=False,
                   source_index=None, repo_override=None, revision="HEAD", reason=None,
                   database=None, settings=None, checked_project=None, checked_root=None,
                   actor=None, as_of=None):
    """Confirm a record's freshness (outside BEGIN IMMEDIATE when conn has no open transaction)."""
    if conn.in_transaction:
        prep = _prepare_confirm(
            conn, ref, api, expected_updated_at=expected_updated_at, verified_at=verified_at,
            reanchor_git=reanchor_git, source_index=source_index, repo_override=repo_override,
            revision=revision, reason=reason, database=database, checked_project=checked_project,
            checked_root=checked_root, as_of=as_of,
        )
        git_plan = _execute_confirm_git_io(
            conn, ref, prep, api, reanchor_git=reanchor_git, source_index=source_index,
            repo_override=repo_override, revision=revision, database=database,
            checked_project=checked_project, checked_root=checked_root,
        )
        write_result, after, who = _commit_confirm_write(
            conn, ref, prep, git_plan, api, expected_updated_at=expected_updated_at,
            reanchor_git=reanchor_git, settings=settings, checked_project=checked_project, actor=actor,
        )
        _finalize_confirm_cache(database, conn, ref, after, git_plan)
    else:
        with api.transaction(conn, write=False):
            api.backend(conn)
            prep = _prepare_confirm(
                conn, ref, api, expected_updated_at=expected_updated_at, verified_at=verified_at,
                reanchor_git=reanchor_git, source_index=source_index, repo_override=repo_override,
                revision=revision, reason=reason, database=database, checked_project=checked_project,
                checked_root=checked_root, as_of=as_of,
            )
            git_plan = _execute_confirm_git_io(
                conn, ref, prep, api, reanchor_git=reanchor_git, source_index=source_index,
                repo_override=repo_override, revision=revision, database=database,
                checked_project=checked_project, checked_root=checked_root,
            )
        with api.transaction(conn, write=True):
            write_result, after, who = _commit_confirm_write(
                conn, ref, prep, git_plan, api, expected_updated_at=expected_updated_at,
                reanchor_git=reanchor_git, settings=settings, checked_project=checked_project, actor=actor,
            )
        _finalize_confirm_cache(database, conn, ref, after, git_plan)

    res = {
        "ref": ref,
        "status": write_result["status"],
        "verified_at": after["verified_at"],
        "updated_at": after["updated_at"],
        "reanchored": git_plan["reanchored"],
        "reason": prep["clean_reason"],
        "changed_by": who,
    }
    if git_plan.get("git_unverified_warning"):
        res["git_unverified"] = True
    return res


def set_override(conn, ref, api, *, pin=False, unpin=False, clear_snooze=False,
                 mode=None, ttl_days=None, git_trigger=None,
                 snooze_days=None, snooze_until=None, clear=False, reason=None,
                 also_confirm=False, expected_updated_at=None, as_of=None,
                 database=None, settings=None, checked_project=None, checked_root=None,
                 actor=None, _prechecked_git=None):
    """Create, update, or selectively clear a per-record freshness override."""
    if also_confirm and not clear and not conn.in_transaction and _prechecked_git is None:
        if expected_updated_at is None:
            raise _error("--also-confirm requires --expected-updated-at")
        prechecked = {"checked_repo_paths": {}, "live_res": None, "diverged": False, "stamp_now": None}
        with api.transaction(conn, write=False):
            api.backend(conn)
            fam_pre, rec_pre = _load_target_record(conn, ref, api)
            _enforce_mutation_project_scope(conn, ref, fam_pre, rec_pre, checked_project)
            if fam_pre == "entity" and rec_pre.get("kind") == "artifact":
                raise _error("Artifact entities cannot be confirmed via freshness set --also-confirm", "managed_artifact")
            if expected_updated_at != rec_pre["updated_at"]:
                raise _error("Record update conflict for %s: expected_updated_at does not match" % ref, "conflict")
            if (not rec_pre.get("verified_at") and mode != "calendar"
                    and rec_pre.get("knowledge_state") != "superseded"):
                srcs_pre = _decode_sources(rec_pre, fam_pre)
                if any("git" in s or s.get("reference", "").startswith("git:") for s in srcs_pre):
                    live_res, diverged = _check_single_record_git(
                        conn, rec_pre, ref, api, database,
                        checked_project=checked_project, checked_root=checked_root,
                    )
                    stamp_now = _now_iso()
                    for r in live_res:
                        r["checked_at"] = stamp_now
                        rid = r.get("repo_id")
                        if rid and rid not in prechecked["checked_repo_paths"]:
                            try:
                                prechecked["checked_repo_paths"][rid] = api.require_project(conn, rid).get("repo_path")
                            except MemoryError:
                                pass
                    prechecked.update(
                        live_res=live_res, diverged=diverged, stamp_now=stamp_now,
                        sources_fp=sources_fingerprint(rec_pre.get("sources") or ()),
                        record_updated_at=rec_pre["updated_at"],
                    )
        try:
            with api.transaction(conn, write=True):
                res = set_override(
                    conn, ref, api, pin=pin, unpin=unpin, clear_snooze=clear_snooze,
                    mode=mode, ttl_days=ttl_days, git_trigger=git_trigger,
                    snooze_days=snooze_days, snooze_until=snooze_until, clear=clear,
                    reason=reason, also_confirm=True, expected_updated_at=expected_updated_at,
                    as_of=as_of, database=database, settings=settings,
                    checked_project=checked_project, checked_root=checked_root,
                    actor=actor, _prechecked_git=prechecked,
                )
        except MemoryError as exc:
            if (exc.code in ("file_deleted_in_head", "git_drift_requires_reanchor")
                    and database is not None and prechecked.get("live_res") and not prechecked.get("diverged")):
                _update_cached_record(
                    database, ref, prechecked["record_updated_at"], prechecked["live_res"],
                    sources_fp=prechecked["sources_fp"], complete_checked_at=prechecked["stamp_now"], conn=conn,
                )
            raise
        if (database is not None and prechecked.get("live_res") and not prechecked.get("diverged")
                and prechecked.get("used") and res.get("confirmed")):
            _update_cached_record(
                database, ref, res["confirmed"]["updated_at"], prechecked["live_res"],
                sources_fp=prechecked["sources_fp"], complete_checked_at=prechecked["stamp_now"], conn=conn,
            )
        return res

    family, record = _load_target_record(conn, ref, api)
    _enforce_mutation_project_scope(conn, ref, family, record, checked_project)
    today = _today_utc(as_of)
    ov_key = OVERRIDE_PREFIX + ref
    row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ov_key,)).fetchone()
    existing = None
    if row is not None:
        existing, req_level, err = _decode_row(ov_key, row[0])
        if req_level is not None:
            raise _error("Override requires a newer Richi (format %d)" % req_level, "unsupported")
        if err is not None:
            existing = None

    who = _actor_label(actor)
    if clear:
        if any(v for v in (pin, unpin, clear_snooze, mode, ttl_days, git_trigger, snooze_days, snooze_until, also_confirm)):
            raise _error("--clear cannot be combined with other override options")
        now = _next_freshness_time(conn, existing.get("updated_at") if existing else None)
        _delete_metadata(conn, ov_key)
        _append_log(conn, {"action": "override_clear", "key": ov_key, "ref": ref,
                           "changed_by": who, "before": existing, "after": None}, stamp=now)
        return {"ref": ref, "status": "cleared" if existing else "unchanged", "override": None}

    if pin and unpin:
        raise _error("Choose --pin or --unpin, not both")
    if pin and mode is not None and mode != "pinned":
        raise _error("Choose --pin or --mode, not conflicting values")
    if unpin and mode is not None and mode != "inherit":
        raise _error("Choose --unpin or --mode, not conflicting values")
    if snooze_days is not None and snooze_until is not None:
        raise _error("Choose --snooze-days or --snooze-until, not both")
    if clear_snooze and (snooze_days is not None or snooze_until is not None):
        raise _error("Choose --clear-snooze or a new snooze window, not both")

    if not any((pin, unpin, clear_snooze, mode is not None, ttl_days is not None,
                git_trigger is not None, snooze_days is not None, snooze_until is not None)):
        raise _error("Specify --pin, --unpin, --mode, --snooze-days, --snooze-until, --clear-snooze or --clear")

    if unpin:
        new_mode = "inherit"
    elif pin:
        new_mode = "pinned"
    elif mode is not None:
        new_mode = mode
    else:
        new_mode = existing.get("mode", "inherit") if existing else "inherit"
    _validate_mode(new_mode, allow_inherit=True)

    if ttl_days is not None:
        _validate_ttl(ttl_days, allow_none=False)
        if new_mode in ("pinned", "git_only"):
            raise _error("ttl_days cannot be set with mode %s" % new_mode)
        if new_mode == "inherit":
            new_mode = "calendar"
    if new_mode in ("pinned", "git_only") or (unpin and ttl_days is None):
        new_ttl = None
    else:
        new_ttl = ttl_days if ttl_days is not None else (existing.get("ttl_days") if existing else None)

    new_trigger = _validate_git_trigger(git_trigger, allow_none=True) if git_trigger is not None else (
        existing.get("git_trigger") if existing else None
    )

    if clear_snooze or new_mode == "pinned":
        new_snooze = None
        new_snooze_set = None
        new_snooze_state = None
        new_snooze_verified = None
    else:
        new_snooze = existing.get("snooze_until") if existing else None
        new_snooze_set = existing.get("snooze_set_at") if existing else None
        new_snooze_state = existing.get("snooze_knowledge_state") if existing else None
        new_snooze_verified = existing.get("snooze_verified_at") if existing else None
        if snooze_days is not None:
            if type(snooze_days) is not int or not 1 <= snooze_days <= 3650:
                raise _error("snooze_days must be an integer between 1 and 3650")
            new_snooze = (today + timedelta(days=snooze_days)).isoformat()
            new_snooze_set = today.isoformat()
            new_snooze_state = record.get("knowledge_state")
            new_snooze_verified = record.get("verified_at")
        elif snooze_until is not None:
            parsed_until = _today_utc(snooze_until)
            if parsed_until <= today:
                raise _error("snooze_until must be strictly later than %s" % today.isoformat())
            new_snooze = parsed_until.isoformat()
            new_snooze_set = today.isoformat()
            new_snooze_state = record.get("knowledge_state")
            new_snooze_verified = record.get("verified_at")

    if (new_mode == "inherit" and new_ttl is None and new_trigger is None and new_snooze is None
            and (unpin or clear_snooze)):
        now = _next_freshness_time(conn, existing.get("updated_at") if existing else None)
        _delete_metadata(conn, ov_key)
        _append_log(conn, {"action": "override_clear", "key": ov_key, "ref": ref,
                           "changed_by": who, "before": existing, "after": None}, stamp=now)
        return {"ref": ref, "status": "cleared" if existing else "unchanged", "override": None}

    if also_confirm:
        if expected_updated_at is None:
            raise _error("--also-confirm requires --expected-updated-at")
        if family == "entity" and record.get("kind") == "artifact":
            raise _error("Artifact entities cannot be confirmed via freshness set --also-confirm", "managed_artifact")
        if expected_updated_at != record["updated_at"]:
            raise _error("Record update conflict for %s: expected_updated_at does not match" % ref, "conflict")

    clean_reason = _clean_reason(reason, required=False)
    now = _next_freshness_time(conn, existing.get("updated_at") if existing else None)
    override_obj = {
        "format": FORMAT,
        "ref": ref,
        "mode": new_mode,
        "ttl_days": new_ttl,
        "git_trigger": new_trigger,
        "snooze_until": new_snooze,
        "snooze_set_at": new_snooze_set,
        "reason": clean_reason if clean_reason is not None else (existing.get("reason") if existing else None),
        "created_at": existing["created_at"] if existing else now,
        "updated_at": now,
        "changed_by": who,
    }
    if new_snooze is not None:
        override_obj["snooze_knowledge_state"] = new_snooze_state
        override_obj["snooze_verified_at"] = new_snooze_verified

    _validate_stored_override(ov_key, override_obj)
    confirmed = None
    if also_confirm:
        if not record.get("verified_at"):
            sim_store = dict(load_store(conn))
            sim_overrides = dict(sim_store["overrides"])
            sim_overrides[ref] = override_obj
            sim_store["overrides"] = sim_overrides
            sim_ev = evaluate_record(record, ref, sim_store, as_of=today, project_ids=record.get("project_ids"))
            if (sim_ev["mode"] not in ("calendar", "exempt")
                    and sim_ev["class"] not in NON_SCANNED_CLASSES and sim_ev["has_git_anchor"]):
                if _prechecked_git is not None:
                    for rid, expected_path in _prechecked_git["checked_repo_paths"].items():
                        if api.require_project(conn, rid).get("repo_path") != expected_path:
                            raise _error("Project %s repository path changed during override; retry" % rid, "conflict")
                    live_res = _prechecked_git["live_res"]
                    if live_res is None:
                        raise _error("Freshness policy changed during override; retry", "conflict")
                    _prechecked_git["used"] = True
                else:
                    live_res, diverged = _check_single_record_git(
                        conn, record, ref, api, database,
                        checked_project=checked_project, checked_root=checked_root,
                    )
                    stamp_now = _now_iso()
                    for r in live_res:
                        r["checked_at"] = stamp_now
                    if database is not None and not diverged and any(r.get("status") in ("deleted", "changed") for r in live_res):
                        _update_cached_record(
                            database, ref, record["updated_at"], live_res,
                            sources_fp=sources_fingerprint(record.get("sources") or ()),
                            complete_checked_at=stamp_now, conn=conn,
                        )
                if any(r.get("status") == "deleted" for r in live_res):
                    raise _error("Referenced Git file is deleted in HEAD; resolve deletion before confirming", "file_deleted_in_head")
                if any(r.get("status") == "changed" for r in live_res):
                    raise _error("Referenced Git file changed in HEAD; inspect diff and use `freshness confirm --reanchor-git`", "git_drift_requires_reanchor")
            updated = dict(record, verified_at=today.isoformat())
            _save_target_record(conn, family, updated, expected_updated_at, api,
                                settings=settings, checked_project=checked_project)
            _, after = _load_target_record(conn, ref, api)
            confirmed = {"verified_at": after["verified_at"], "updated_at": after["updated_at"]}
            if new_snooze is not None:
                override_obj["snooze_verified_at"] = after["verified_at"]
        else:
            confirmed = {"verified_at": record["verified_at"], "updated_at": record["updated_at"]}

    _put_metadata(conn, ov_key, override_obj)
    _append_log(conn, {"action": "override_set", "key": ov_key, "ref": ref, "changed_by": who,
                       "before": existing, "after": override_obj}, stamp=now)

    result = {"ref": ref, "status": "updated" if existing else "created", "override": override_obj}
    if confirmed is not None:
        result["confirmed"] = confirmed
    return result


def archive_hypothesis(conn, ref, api, *, expected_updated_at, reason=None,
                       database=None, settings=None, checked_project=None, actor=None):
    """Transition a non-tracker draft hypothesis to knowledge_state='superseded'."""
    family, record = _load_target_record(conn, ref, api)
    _enforce_mutation_project_scope(conn, ref, family, record, checked_project)
    if family not in ("entry", "entity"):
        raise _error("Only entry or entity hypotheses can be archived", "invalid_target")
    if family == "entity" and record.get("kind") == "artifact":
        raise _error("Artifact entities are managed by artifact put", "managed_artifact")
    if record.get("knowledge_state") != "hypothesis":
        raise _error("Only records in knowledge_state 'hypothesis' can be archived via freshness archive", "not_a_hypothesis")
    if family == "entry" and _table_exists(conn, "tracker_items"):
        row = conn.execute(
            "SELECT project_id, role, state FROM tracker_items WHERE entry_id = ? LIMIT 1",
            (record["id"],),
        ).fetchone()
        if row is not None:
            pid, role, state = row
            if role == "todo":
                raise _error(
                    "Tracker to-do %s is managed by the tracker (state=%s); use `richi tracker defer %s --project %s --request-id KEY` instead"
                    % (record["id"], state, record["id"], pid),
                    "tracker_todo",
                )
            raise _error("Active tracker task %s cannot be archived via freshness archive" % record["id"], "tracker_task")
    if expected_updated_at != record["updated_at"]:
        raise _error("Record update conflict for %s: expected_updated_at does not match" % ref, "conflict")

    clean_reason = _clean_reason(reason, required=False)
    updated = dict(record, knowledge_state="superseded")
    write_result = _save_target_record(conn, family, updated, expected_updated_at, api,
                                       settings=settings, checked_project=checked_project)
    _, after = _load_target_record(conn, ref, api)
    ov_key = OVERRIDE_PREFIX + ref
    ov_row = conn.execute("SELECT value FROM metadata WHERE key = ?", (ov_key,)).fetchone()
    before_ov = _decode_row(ov_key, ov_row[0])[0] if ov_row else None
    _delete_metadata(conn, ov_key)
    who = _actor_label(actor)
    if ov_row is not None:
        ov_now = _next_freshness_time(conn, before_ov.get("updated_at") if before_ov else None)
        _append_log(conn, {"action": "override_clear", "key": ov_key, "ref": ref,
                           "changed_by": who, "before": before_ov, "after": None}, stamp=ov_now)
    now = _next_freshness_time(conn)
    _append_log(conn, {
        "action": "archive_hypothesis",
        "key": "freshness:archive:" + ref,
        "ref": ref,
        "changed_by": who,
        "reason": clean_reason,
        "updated_at": after["updated_at"],
    }, stamp=now, prefix=ACTION_LOG_PREFIX)
    return {
        "ref": ref,
        "status": write_result["status"],
        "knowledge_state": after["knowledge_state"],
        "updated_at": after["updated_at"],
        "reason": clean_reason,
        "changed_by": who,
    }


# ---------------------------------------------------------------------------
# Status, Show, and Knowledge Auditor handoff packet
# ---------------------------------------------------------------------------

def inspect_status(conn, api, database, *, project=None, check_git=False, group=None,
                   limit=20, offset=0, max_chars=16000, as_of=None, progress=None,
                   checked_project=None, checked_root=None):
    """Build bounded freshness summary and paginated actionable queue."""
    today = _today_utc(as_of)
    eff_project = project if project is not None else checked_project
    if eff_project is not None:
        eff_project = api.identifier(eff_project, "project")
        api.require_project(conn, eff_project)
    if type(limit) is not int or not 1 <= limit <= 200:
        raise _error("limit must be between 1 and 200")
    if type(offset) is not int or offset < 0:
        raise _error("offset must be a nonnegative integer")
    if type(max_chars) is not int or not 2000 <= max_chars <= 100000:
        raise _error("max_chars must be between 2000 and 100000")

    scan_meta_override = None
    if check_git:
        scan = scan_git_drift(
            conn, api, database, project=eff_project, progress=progress,
            save=True, best_effort_save=True, checked_project=checked_project, checked_root=checked_root,
        )
        cache = load_cache(database, conn=conn) or scan
        scan_meta_override = scan
    else:
        cache = load_cache(database, conn=conn) if database is not None else None

    store = load_store(conn)
    records = _collect_scoped_records(conn, api, project=eff_project, include_edges=True)
    tracker_ids = store["tracker_todos"] | store["tracker_tasks"]

    summary = {
        "total": sum(1 for r in records if r["family"] in ("entry", "entity")),
        "actionable": 0,
        "git_drift": 0,
        "ttl_expired": 0,
        "hypothesis_quarantine": 0,
        "unverified": 0,
        "pinned": 0,
        "snoozed": 0,
        "fresh": 0,
        "exempt": 0,
        "unanchored_code": 0,
        "decision_git_drift": 0,
    }
    actionable_items = []

    for record in records:
        ref = record["ref"]
        family = record["family"]
        git_results = cached_git_for(ref, record, cache)
        ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results,
                             project_ids=record.get("project_ids"))
        if family == "edge" and ev["status"] == "exempt":
            continue
        if ev["unanchored_code"] and family != "edge":
            summary["unanchored_code"] += 1
        bucket = _item_bucket(ev["status"])
        if bucket is not None:
            summary["actionable"] += 1
            summary[bucket] += 1
            if ev["status"] == "git_drift" and family == "entry" and record.get("kind") in ("decision", "procedure"):
                summary["decision_git_drift"] += 1
            if group is None or group == bucket:
                drifted = [
                    r for r in (git_results or []) if r.get("status") in ("changed", "deleted", "unavailable")
                ]
                has_legacy_drift = any(
                    r.get("source_kind") == "legacy_file" and r.get("status") in ("changed", "deleted")
                    for r in drifted
                )
                large_diff = (
                    (ev.get("git_summary") or {}).get("max_diff_lines", 0) > GIT_DIFF_LARGE_LINES
                    or len((ev.get("git_summary") or {}).get("drifted_paths", ())) > 1
                )
                is_tracker = family == "entry" and record["id"] in tracker_ids
                actionable_items.append({
                    "ref": ref,
                    "id": record["id"],
                    "family": family,
                    "kind": record["kind"],
                    "title": _short(record.get("title", record["id"]), 220),
                    "knowledge_state": record["knowledge_state"],
                    "work_state": record.get("work_state"),
                    "project_ids": record.get("project_ids", [])[:8],
                    "verified_at": record.get("verified_at"),
                    "updated_at": record["updated_at"],
                    "expected_updated_at": record["updated_at"],
                    "bucket": bucket,
                    "freshness": ev,
                    "git_details": drifted[:5],
                    "has_legacy_git_drift": has_legacy_drift,
                    "large_diff": large_diff,
                    "allowed_actions": _allowed_actions(
                        record, ev, family, git_results, is_tracker_item=is_tracker, override=store["overrides"].get(ref),
                    ),
                })
        elif ev["status"] in ("pinned", "snoozed", "fresh", "exempt"):
            summary[ev["status"]] += 1

    bucket_rank = {"git_drift": 0, "ttl_expired": 1, "hypothesis_quarantine": 2, "unverified": 3}
    actionable_items.sort(key=lambda item: (
        bucket_rank.get(item["bucket"], 9),
        -(item["freshness"].get("age_days") or 0),
        item["ref"],
    ))

    total_matching = len(actionable_items)
    page = actionable_items[offset:offset + limit]
    eff = effective_workspace_settings(store, eff_project)
    git_scan_meta = None
    if scan_meta_override is not None:
        git_scan_meta = {
            "checked_at": scan_meta_override.get("checked_at"),
            "workspace_checked_at": cache.get("checked_at") if cache else None,
            "checked_sources": scan_meta_override.get("checked_sources", 0),
            "skipped_sources": scan_meta_override.get("skipped_sources", 0),
            "total_sources": scan_meta_override.get("total_sources", 0),
            "complete": bool(scan_meta_override.get("complete")),
            "partial": bool(scan_meta_override.get("partial")),
            "stale_cache": False,
            "errors": (scan_meta_override.get("errors") or [])[:5],
        }
    elif cache:
        pscan = (cache.get("project_scans") or {}).get(eff_project) if eff_project else None
        src_meta = pscan if isinstance(pscan, dict) else (cache if cache.get("checked_at") else None)
        if src_meta is not None:
            git_scan_meta = {
                "checked_at": src_meta.get("checked_at"),
                "workspace_checked_at": cache.get("checked_at"),
                "checked_sources": src_meta.get("checked_sources", 0),
                "skipped_sources": src_meta.get("skipped_sources", 0),
                "total_sources": src_meta.get("total_sources", 0),
                "complete": bool(src_meta.get("complete")),
                "partial": bool(src_meta.get("partial")),
                "stale_cache": cache_is_stale(cache, project=eff_project),
                "errors": (src_meta.get("errors") or [])[:5],
            }

    response = {
        "as_of": today.isoformat(),
        "project": eff_project,
        "group": group,
        "summary": summary,
        "notify_threshold": eff["notify_threshold"],
        "notify_on_decision_git_drift": eff["notify_on_decision_git_drift"],
        "last_git_scan": git_scan_meta,
        "total_items": total_matching,
        "offset": offset,
        "items": page,
        "invalid_policies": store["invalid_policies"],
        "unsupported_policies": store["unsupported_policies"],
    }
    return _fit_status(response, total_matching, offset, max_chars)


def show_record(conn, ref, api, database, *, check_git=False, as_of=None,
                checked_project=None, checked_root=None):
    """Inspect complete freshness evaluation and inheritance trace for one record."""
    today = _today_utc(as_of)
    family, record = _load_target_record(conn, ref, api)
    store = load_store(conn)
    if check_git:
        git_results, _ = _check_single_record_git(
            conn, record, ref, api, database, checked_project=checked_project, checked_root=checked_root,
        )
    else:
        cache = load_cache(database, conn=conn) if database is not None else None
        git_results = cached_git_for(ref, record, cache)

    ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results,
                         project_ids=record.get("project_ids"))
    is_tracker = family == "entry" and record["id"] in (store["tracker_todos"] | store["tracker_tasks"])
    return {
        "ref": ref,
        "id": record["id"],
        "family": family,
        "kind": record.get("kind"),
        "title": record.get("title") or (
            "%s -[%s]-> %s" % (record["from_ref"], record["kind"], record["to_ref"]) if family == "edge" else ref
        ),
        "knowledge_state": record.get("knowledge_state"),
        "work_state": record.get("work_state"),
        "verified_at": record.get("verified_at"),
        "updated_at": record.get("updated_at"),
        "expected_updated_at": record.get("updated_at"),
        "project_ids": record.get("project_ids", []),
        "as_of": today.isoformat(),
        "freshness": ev,
        "override": store["overrides"].get(ref),
        "git_checks": git_results or [],
        "allowed_actions": _allowed_actions(
            record, ev, family, git_results, is_tracker_item=is_tracker, override=store["overrides"].get(ref),
        ),
    }


def build_handoff(conn, api, database, *, project=None, group=None, refs=None, as_of=None,
                  workspace=None, output_format="json", checked_project=None):
    """Generate a deterministic review packet and prompt for the Knowledge Auditor service chat."""
    today = _today_utc(as_of)
    if project is not None:
        project = api.identifier(project, "project")
        api.require_project(conn, project)
    if group is not None and group not in ("git_drift", "ttl_expired", "hypothesis_quarantine", "unverified"):
        raise _error("Invalid freshness group")
    eff_project = project if project is not None else (checked_project if not refs else None)
    scope_guard_project = project if project is not None else checked_project
    cache = load_cache(database, conn=conn) if database is not None else None
    store = load_store(conn)
    selected_items = []
    omitted_refs = 0

    if refs:
        deduped = list(dict.fromkeys(refs))
        if len(deduped) > MAX_HANDOFF_REFS:
            raise _error("At most %d --ref values may be supplied to freshness handoff" % MAX_HANDOFF_REFS, "limit")
        if len(deduped) > HANDOFF_BUNDLE_LIMIT:
            omitted_refs = len(deduped) - HANDOFF_BUNDLE_LIMIT
            deduped = deduped[:HANDOFF_BUNDLE_LIMIT]
        for ref in deduped:
            fam, record = _load_target_record(conn, ref, api)
            if scope_guard_project is not None:
                _enforce_mutation_project_scope(conn, ref, fam, record, scope_guard_project)
            git_results = cached_git_for(ref, record, cache)
            ev = evaluate_record(record, ref, store, as_of=today, git_results=git_results,
                                 project_ids=record.get("project_ids"))
            selected_items.append((record, ev, git_results or []))
    else:
        report = inspect_status(conn, api, database, project=eff_project, check_git=False, group=group,
                                limit=HANDOFF_BUNDLE_LIMIT, offset=0, max_chars=80000, as_of=today)
        omitted_refs = max(0, report["total_items"] - len(report["items"]))
        for item in report["items"]:
            selected_items.append((item, item["freshness"], item.get("git_details") or []))

    bundle_items = []
    lines = [
        "Разбери пакет устаревших или изменившихся карточек знаний в пространстве Richi %s (на %s)."
        % (workspace or "(локальная база)", today.isoformat()),
        "Правила проверки: прочитай полные карточки, проверь актуальный код/тесты или первоисточники, "
        "не обновляй verified_at без фактической проверки. Для календарного старения без дрейфа кода используй "
        "`richi freshness confirm REF --expected-updated-at TS`; при подтверждённом изменении существующего файла в Git — "
        "`richi freshness confirm REF --expected-updated-at TS --reanchor-git --reason \"...\"`; для legacy `git:<sha>:<path>` "
        "сними новый якорь через `richi sources capture` и замени источник через `put`. "
        "Если вывод устарел — подготовь замену (`superseded`) с сохранением истории.",
        "",
    ]

    for record, ev, git_details in selected_items:
        ref = ev["ref"]
        title = _short(record.get("title", ref), 160)
        expected = record.get("updated_at")
        drifted = [d for d in git_details if d.get("status") in ("changed", "deleted")]
        has_legacy = any(d.get("source_kind") == "legacy_file" for d in drifted)
        qref = shlex.quote(ref)
        commands = ["richi fetch --ref " + qref]
        for detail in drifted[:3]:
            commands.append("richi sources diff --ref %s --source %d" % (qref, detail["source_index"]))
        bundle_items.append({
            "ref": ref,
            "title": title,
            "status": ev["status"],
            "class": ev["class"],
            "reason": ev["recheck_reason"],
            "expected_updated_at": expected,
            "drifted_sources": drifted,
            "has_legacy_git_drift": has_legacy,
            "commands": commands,
        })
        detail_bits = [ev["status"], ev["class"]]
        if ev.get("age_days") is not None and ev.get("ttl_days") is not None:
            detail_bits.append("%dd/%dd" % (ev["age_days"], ev["ttl_days"]))
        if drifted:
            paths = ", ".join(
                "%s (%s%s%s)" % (
                    d.get("path", "?"),
                    d["status"],
                    ", legacy-git" if d.get("source_kind") == "legacy_file" else "",
                    ", +%d/-%d" % (d["diff_stat"]["added"], d["diff_stat"]["removed"]) if d.get("diff_stat") else "",
                )
                for d in drifted[:3]
            )
            detail_bits.append(paths)
        lines.append("- %s | %s | %s | expected_updated_at=%s" % (ref, title, " · ".join(detail_bits), expected))
        for cmd in commands[1:]:
            lines.append("    " + cmd)

    if omitted_refs:
        lines.append("... ещё записей вне пакета: %d." % omitted_refs)
    if not bundle_items:
        lines.append("Карточек, требующих разбора, не найдено.")

    result = {
        "as_of": today.isoformat(),
        "workspace": workspace,
        "project": eff_project,
        "count": len(bundle_items),
        "truncated": omitted_refs > 0,
        "omitted_refs": omitted_refs,
        "prompt": "\n".join(lines),
    }
    if output_format != "prompt":
        result["items"] = bundle_items
    return result


# ---------------------------------------------------------------------------
# CLI dispatcher (manages tight read/write transactions outside Git I/O)
# ---------------------------------------------------------------------------

def run_cli(conn, args, api, database, settings, *, project_path=None):
    """Execute `richi freshness ...` CLI commands with short SQLite transaction phases."""
    checked_project = checked_root = None
    if project_path is not None:
        with api.transaction(conn, write=False):
            checked_project, checked_root = api.resolve_project_checkout(
                conn, project_path, expected_id=getattr(args, "project", None),
            )

    act = args.action
    if act == "status":
        with api.transaction(conn, write=False):
            return inspect_status(
                conn, api, database, project=args.project, check_git=args.check_git,
                group=args.group, limit=args.limit, offset=args.offset,
                max_chars=args.max_chars, as_of=args.as_of,
                checked_project=checked_project, checked_root=checked_root,
            )
    if act == "show":
        with api.transaction(conn, write=False):
            return show_record(
                conn, args.ref, api, database, check_git=args.check_git, as_of=args.as_of,
                checked_project=checked_project, checked_root=checked_root,
            )
    if act == "confirm":
        return confirm_record(
            conn, args.ref, api, expected_updated_at=args.expected_updated_at,
            verified_at=args.verified_at, reanchor_git=args.reanchor_git,
            source_index=args.source, repo_override=args.repo, revision=args.rev,
            reason=args.reason, database=database, settings=settings,
            checked_project=checked_project, checked_root=checked_root,
        )
    if act == "set":
        if args.also_confirm and not args.clear:
            return set_override(
                conn, args.ref, api, pin=args.pin, unpin=args.unpin, clear_snooze=args.clear_snooze,
                mode=args.mode, ttl_days=args.ttl_days, git_trigger=args.git_trigger,
                snooze_days=args.snooze_days, snooze_until=args.snooze_until,
                clear=args.clear, reason=args.reason, also_confirm=True,
                expected_updated_at=args.expected_updated_at, database=database,
                settings=settings, checked_project=checked_project, checked_root=checked_root,
            )
        with api.transaction(conn, write=True):
            return set_override(
                conn, args.ref, api, pin=args.pin, unpin=args.unpin, clear_snooze=args.clear_snooze,
                mode=args.mode, ttl_days=args.ttl_days, git_trigger=args.git_trigger,
                snooze_days=args.snooze_days, snooze_until=args.snooze_until,
                clear=args.clear, reason=args.reason, also_confirm=args.also_confirm,
                expected_updated_at=args.expected_updated_at, database=database,
                settings=settings, checked_project=checked_project, checked_root=checked_root,
            )
    if act == "archive":
        with api.transaction(conn, write=True):
            return archive_hypothesis(
                conn, args.ref, api, expected_updated_at=args.expected_updated_at,
                reason=args.reason, database=database, settings=settings,
                checked_project=checked_project,
            )
    if act == "policy":
        pa = args.policy_action
        if pa == "show":
            with api.transaction(conn, write=False):
                return policy_show(conn, api, project=args.project or checked_project)
        scope = "workspace" if getattr(args, "policy_workspace", False) else "project"
        with api.transaction(conn, write=True):
            if pa == "set":
                notify_drift = None if args.notify_drift is None else (args.notify_drift == "on")
                return policy_set(
                    conn, api, scope=scope, project=args.project,
                    code_git_mode=args.code_git_mode, code_git_days=args.code_git_days,
                    clear_code_git_days=bool(getattr(args, "clear_code_git_days", False)),
                    external_days=args.external_days, hypothesis_days=args.hypothesis_days,
                    living_days=args.living_days, mixed_mode=args.mixed_mode,
                    notify_threshold=args.notify_threshold, notify_on_decision_git_drift=notify_drift,
                    checked_project=checked_project,
                )
            if pa == "reset":
                return policy_reset(
                    conn, api, scope=scope, project=args.project, checked_project=checked_project,
                )
            if pa == "rule-add":
                return rule_add(
                    conn, api, args.id, scope=scope, project=args.project,
                    mode=args.mode, ttl_days=args.ttl_days, path_globs=args.paths,
                    kinds=args.kinds, source_types=args.source_types,
                    arch_node_ids=args.arch_nodes, arch_zones=args.arch_zones,
                    git_trigger=args.git_trigger, priority=args.priority, reason=args.reason,
                    checked_project=checked_project,
                )
            return rule_remove(
                conn, args.id, expected_updated_at=args.expected_updated_at,
                checked_project=checked_project,
            )
    if act == "handoff":
        with api.transaction(conn, write=False):
            return build_handoff(
                conn, api, database, project=args.project, refs=args.refs,
                as_of=args.as_of, workspace=settings.workspace,
                output_format=args.output_format, checked_project=checked_project,
            )
    raise _error("Unknown freshness command: " + str(act))


# ---------------------------------------------------------------------------
# Map HTTP API (/api/freshness/*)
# ---------------------------------------------------------------------------

_FRESHNESS_HTTP_ERRORS = {
    "not_found": 404,
    "conflict": 409,
    "exists": 409,
    "busy": 503,
    "io_error": 503,
    "unavailable": 503,
    "codec_unavailable": 503,
    "unsupported_filesystem": 503,
    "git_unavailable": 503,
    "git_source_unavailable": 409,
    "git_drift_requires_reanchor": 409,
    "legacy_git_drift_requires_upgrade": 409,
    "project_scope_mismatch": 409,
    "store_changed": 409,
    "reason_required": 400,
    "file_deleted_in_head": 409,
    "not_a_hypothesis": 409,
    "tracker_todo": 409,
    "tracker_task": 409,
    "managed_artifact": 409,
    "no_git_anchor": 400,
    "unsupported": 409,
    "limit": 400,
}


def _build_refresh_report(on_refresh, conn, api, database):
    if on_refresh is None:
        return None
    try:
        from . import punisher
        return punisher.workspace_map_report(conn, api, database=database)
    except (MemoryError, OSError, ValueError, sqlite3.Error):
        return None


def _parse_status_query(query_str):
    from urllib.parse import parse_qs

    parsed = parse_qs(query_str or "", keep_blank_values=False)
    allowed = {"project", "group", "page", "limit"}
    if set(parsed) - allowed:
        raise _error("Unknown freshness status query parameter")
    project = parsed["project"][0] if "project" in parsed else None
    group = parsed["group"][0] if "group" in parsed else None
    if group is not None and group not in ("git_drift", "ttl_expired", "hypothesis_quarantine", "unverified"):
        raise _error("Invalid freshness group")
    limit = 5
    if "limit" in parsed:
        try:
            limit = int(parsed["limit"][0])
        except ValueError as exc:
            raise _error("Invalid limit") from exc
        if not 1 <= limit <= 50:
            raise _error("limit must be between 1 and 50")
    page = 1
    if "page" in parsed:
        try:
            page = int(parsed["page"][0])
        except ValueError as exc:
            raise _error("Invalid page") from exc
        if page < 1 or page > 10000:
            raise _error("page must be between 1 and 10000")
    return project, group, page, limit


def _map_status_view(conn, api, database, *, project=None, group=None, page=1, limit=5, editing=False):
    total_probe = inspect_status(
        conn, api, database, project=project, check_git=False, group=group,
        limit=limit, offset=(page - 1) * limit, max_chars=80000,
    )
    total_items = total_probe["total_items"]
    max_page = max(1, (total_items + limit - 1) // limit)
    eff_page = min(page, max_page)
    if eff_page != page:
        status_data = inspect_status(
            conn, api, database, project=project, check_git=False, group=group,
            limit=limit, offset=(eff_page - 1) * limit, max_chars=80000,
        )
    else:
        status_data = total_probe
    pol_data = policy_show(conn, api, project=None)
    projects = [
        {"id": r[0], "name": r[1]}
        for r in conn.execute("SELECT id, name FROM projects ORDER BY id")
    ]
    return dict(status_data, policy=pol_data, projects=projects, page=eff_page, limit=limit, editing=editing)


def _extract_view(body, *, default_project=None):
    if not isinstance(body, dict):
        return default_project, None, 1, 5
    vp = body.get("view_project", default_project)
    vg = body.get("view_group")
    if vp is not None and not isinstance(vp, str):
        vp = default_project
    if vg not in (None, "git_drift", "ttl_expired", "hypothesis_quarantine", "unverified"):
        vg = None
    try:
        page = max(1, min(10000, int(body.get("view_page", 1))))
    except (TypeError, ValueError, OverflowError):
        page = 1
    try:
        limit = max(1, min(50, int(body.get("view_limit", 5))))
    except (TypeError, ValueError, OverflowError):
        limit = 5
    return vp, vg, page, limit


def map_freshness_request(action, *, api, settings, database, workspace=None, store_key=None, expected_store=None,
                          body=None, query="", editing=False, progress=None, lock=None, db_matches=None, on_refresh=None):
    """Execute one /api/freshness/* request for the local map server."""
    from . import artifact_workspace, git_evidence

    _, git_legacy = api.git_helpers()

    if (settings is None or settings.database.resolve() != Path(database).resolve()
            or (workspace is not None and settings.workspace != workspace)):
        return 409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"}
    if store_key is not None and expected_store != store_key and (expected_store is not None or action != "status"):
        return 409, {"error": "The map now serves a different store", "code": "store_changed"}
    if action == "progress":
        if db_matches is not None and not db_matches():
            return 409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"}
        return 200, progress.snapshot() if progress is not None else {"state": "idle"}

    changing = action in ("check", "action", "policy")
    if changing and lock is not None and not lock.acquire(blocking=False):
        return 503, {"error": "A freshness operation is already in progress", "code": "busy"}

    partial = None
    refresh_report = None
    http_result = None
    if action == "check" and progress is not None:
        progress.start("freshness")

    try:
        with artifact_workspace.operation_lock(settings):
            artifact_workspace.check_pending(settings)
            if db_matches is not None and not db_matches():
                return 409, {"error": "Reopen the map in the selected workspace", "code": "store_changed"}

            if action == "status":
                project, group, page, limit = _parse_status_query(query)
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    return 200, _map_status_view(
                        conn, api, database, project=project, group=group, page=page, limit=limit, editing=editing,
                    )

            if action == "handoff":
                if not isinstance(body, dict) or set(body) - {"project", "group", "refs"}:
                    return 400, {"error": "Invalid handoff request", "code": "invalid_request"}
                refs = body.get("refs")
                if refs is not None and (not isinstance(refs, list) or not all(isinstance(r, str) for r in refs)):
                    return 400, {"error": "refs must be a list of strings", "code": "invalid_request"}
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    packet = build_handoff(
                        conn, api, database, project=body.get("project"), group=body.get("group"),
                        refs=refs or None, workspace=settings.workspace, output_format="json",
                    )
                return 200, packet

            if action == "check":
                if not isinstance(body, dict) or set(body) - {"project", "view_group", "view_page", "view_limit"}:
                    return 400, {"error": "Invalid check request", "code": "invalid_request"}
                project = body.get("project")
                if project is not None and not isinstance(project, str):
                    return 400, {"error": "project must be a string or null", "code": "invalid_request"}
                vp, vg, page, limit = _extract_view(body, default_project=project)
                with closing(api.connect_workspace(database, readonly=True)) as conn:
                    with api.transaction(conn, write=False):
                        api.backend(conn)
                        scan = scan_git_drift(
                            conn, api, database, project=project,
                            progress=progress.update if progress else None, save=True,
                        )
                    partial = bool(scan.get("partial"))
                    with api.transaction(conn, write=False):
                        api.backend(conn)
                        http_result = (200, _map_status_view(
                            conn, api, database, project=vp, group=vg, page=page, limit=limit, editing=True,
                        ))
                        refresh_report = _build_refresh_report(on_refresh, conn, api, database)

            elif action == "action":
                if not isinstance(body, dict) or not isinstance(body.get("action"), str) or not isinstance(body.get("ref"), str):
                    return 400, {"error": "Supply action and ref", "code": "invalid_request"}
                op = body["action"]
                ref = body["ref"]
                vp, vg, page, limit = _extract_view(body)
                if op in ("confirm", "confirm_reanchor"):
                    with closing(api.connect_workspace(database, readonly=False)) as conn:
                        act_res = confirm_record(
                            conn, ref, api, expected_updated_at=body.get("expected_updated_at"),
                            verified_at=body.get("verified_at") if op == "confirm" else None,
                            reanchor_git=(op == "confirm_reanchor"),
                            source_index=body.get("source") if op == "confirm_reanchor" else None,
                            reason=body.get("reason"), database=database, settings=settings, actor="richi map",
                        )
                elif op == "pin":
                    with closing(api.connect_workspace(database, readonly=False)) as conn:
                        with api.transaction(conn, write=False):
                            api.backend(conn)
                            fam, rec = _load_target_record(conn, ref, api)
                        is_artifact = fam == "entity" and rec.get("kind") == "artifact"
                        want_confirm = (
                            bool(body.get("also_confirm", not is_artifact and not rec.get("verified_at")))
                            and body.get("expected_updated_at") is not None
                        )
                        if want_confirm:
                            act_res = set_override(
                                conn, ref, api, pin=True, reason=body.get("reason"),
                                also_confirm=True, expected_updated_at=body.get("expected_updated_at"),
                                database=database, settings=settings, actor="richi map",
                            )
                        else:
                            with api.transaction(conn, write=True):
                                api.backend(conn)
                                act_res = set_override(
                                    conn, ref, api, pin=True, reason=body.get("reason"),
                                    also_confirm=False, database=database, settings=settings, actor="richi map",
                                )
                else:
                    with closing(api.connect_workspace(database, readonly=False)) as conn, api.transaction(conn, write=True):
                        api.backend(conn)
                        if op == "unpin":
                            act_res = set_override(conn, ref, api, unpin=True, database=database, settings=settings, actor="richi map")
                        elif op == "clear_snooze":
                            act_res = set_override(conn, ref, api, clear_snooze=True, database=database, settings=settings, actor="richi map")
                        elif op == "clear":
                            act_res = set_override(conn, ref, api, clear=True, database=database, settings=settings, actor="richi map")
                        elif op == "snooze":
                            days = body.get("snooze_days", 30)
                            act_res = set_override(
                                conn, ref, api, snooze_days=days, reason=body.get("reason"),
                                database=database, settings=settings, actor="richi map",
                            )
                        elif op == "archive_hypothesis":
                            act_res = archive_hypothesis(
                                conn, ref, api, expected_updated_at=body.get("expected_updated_at"),
                                reason=body.get("reason"), database=database, settings=settings, actor="richi map",
                            )
                        else:
                            return 400, {"error": "Unknown freshness action: " + op, "code": "invalid_request"}
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    view = _map_status_view(
                        conn, api, database, project=vp, group=vg, page=page, limit=limit, editing=True,
                    )
                    refresh_report = _build_refresh_report(on_refresh, conn, api, database)
                http_result = (200, dict(view, action_result=act_res))

            elif action == "policy":
                if not isinstance(body, dict) or not isinstance(body.get("op"), str):
                    return 400, {"error": "Supply policy op", "code": "invalid_request"}
                op = body["op"]
                vp, vg, page, limit = _extract_view(body, default_project=body.get("project"))
                with closing(api.connect_workspace(database, readonly=False)) as conn, api.transaction(conn, write=True):
                    api.backend(conn)
                    if op == "set":
                        op_res = policy_set(
                            conn, api, scope=body.get("scope", "workspace"), project=body.get("project"),
                            code_git_mode=body.get("code_git_mode"), code_git_days=body.get("code_git_days"),
                            clear_code_git_days=bool(body.get("clear_code_git_days", False)),
                            external_days=body.get("external_days"), hypothesis_days=body.get("hypothesis_days"),
                            living_days=body.get("living_days"), mixed_mode=body.get("mixed_mode"),
                            notify_threshold=body.get("notify_threshold"),
                            notify_on_decision_git_drift=body.get("notify_on_decision_git_drift"),
                            actor="richi map",
                        )
                    elif op == "reset":
                        op_res = policy_reset(
                            conn, api, scope=body.get("scope", "workspace"), project=body.get("project"),
                            actor="richi map",
                        )
                    elif op == "rule-add":
                        op_res = rule_add(
                            conn, api, body.get("id"), scope=body.get("scope", "workspace"),
                            project=body.get("project"), mode=body.get("mode"), ttl_days=body.get("ttl_days"),
                            path_globs=body.get("path_globs"), kinds=body.get("kinds"),
                            source_types=body.get("source_types"), git_trigger=body.get("git_trigger"),
                            priority=body.get("priority", 0), reason=body.get("reason"), actor="richi map",
                        )
                    elif op == "rule-remove":
                        op_res = rule_remove(
                            conn, body.get("id"), expected_updated_at=body.get("expected_updated_at"),
                            actor="richi map",
                        )
                    else:
                        return 400, {"error": "Unknown policy operation: " + op, "code": "invalid_request"}
                with closing(api.connect_workspace(database, readonly=True)) as conn, api.transaction(conn, write=False):
                    api.backend(conn)
                    view = _map_status_view(
                        conn, api, database, project=vp, group=vg, page=page, limit=limit, editing=True,
                    )
                    refresh_report = _build_refresh_report(on_refresh, conn, api, database)
                http_result = (200, dict(view, result=op_res))
            else:
                return 400, {"error": "Unknown freshness endpoint", "code": "invalid_request"}

        if refresh_report is not None and on_refresh is not None:
            try:
                on_refresh(refresh_report)
            except (MemoryError, OSError, ValueError, sqlite3.Error):
                pass
        return http_result
    except MemoryError as exc:
        code = exc.code or "invalid_request"
        default_status = 409 if isinstance(exc, ArtifactError) else 400
        return _FRESHNESS_HTTP_ERRORS.get(code, default_status), {"error": str(exc), "code": code}
    except git_evidence.GitTimeoutError as exc:
        return 503, {"error": str(exc), "code": "busy"}
    except git_legacy.LegacyGitError as exc:
        return exc.status, {"error": str(exc), "code": exc.code}
    except git_evidence.GitEvidenceError as exc:
        return 503, {"error": str(exc), "code": "git_unavailable"}
    except (ValueError, TypeError, OverflowError) as exc:
        return 400, {"error": str(exc), "code": "invalid_request"}
    except TimeoutError as exc:
        return 503, {"error": str(exc), "code": "busy"}
    except (sqlite3.Error, OSError) as exc:
        code = "busy" if _errors.store_busy(exc) else "unavailable"
        return 503, {"error": str(exc), "code": code}
    finally:
        if action == "check" and progress is not None:
            progress.finish(partial)
        if changing and lock is not None:
            lock.release()
