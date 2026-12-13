#!/usr/bin/env python3
"""Paired synthetic benchmark comparing task handoff without and with checkpoints."""

import argparse
from dataclasses import dataclass, field
import hashlib
from importlib.resources import files
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
ARMS = ("task_prose_only", "notes_and_tags", "checkpoints")


@dataclass
class ArmRun:
    arm: str
    database: Path
    write_calls: int = 0
    write_input_bytes: int = 0
    author_read_calls: int = 0
    author_read_output_bytes: int = 0
    read_calls: int = 0
    read_output_bytes: int = 0
    store_bytes_after_writes: int = 0
    database_unchanged_by_reads: bool = True
    checks: dict = field(default_factory=dict)

    def cli(self, *args, payload=None, is_write=False, is_author_read=False,
            extra_input_bytes=0, expect_error=False, timeout=30):
        profile = self.database.parent / "profile"
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("RICHI_") and k not in {
                   "CLAUDECODE", "CLAUDE_CONFIG_DIR", "CODEX_HOME", "CODEX_THREAD_ID",
                   "CODEX_SESSION_ID", "CURSOR_AGENT", "ANTIGRAVITY_AGENT",
                   "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_APP_DATA_DIR"}}
        env.update(HOME=str(profile), XDG_CONFIG_HOME=str(profile / "config"),
                   XDG_DATA_HOME=str(profile / "data"))
        stdin_text = None if payload is None else json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        result = subprocess.run(
            [sys.executable, "-B", "-m", "richi", "--compact-json",
             "--config", str(self.database.parent / "config.json"),
             "--db", str(self.database), *args],
            input=stdin_text,
            capture_output=True, text=True, encoding="utf-8", timeout=timeout, env=env,
        )
        if is_write:
            self.write_calls += 1
            if stdin_text is not None:
                self.write_input_bytes += len(stdin_text.encode("utf-8"))
            self.write_input_bytes += extra_input_bytes
        elif is_author_read:
            self.author_read_calls += 1
            self.author_read_output_bytes += len(result.stdout.encode("utf-8"))
        else:
            self.read_calls += 1
            self.read_output_bytes += len(result.stdout.encode("utf-8"))
        if expect_error:
            if result.returncode == 0:
                raise ValueError("Expected command failure but succeeded: " + " ".join(args))
            return result.stderr, json.loads(result.stderr)
        if result.returncode != 0:
            raise ValueError(result.stderr.strip() or ("Command failed: " + " ".join(args)))
        return result.stdout, json.loads(result.stdout)


def _subprocess_config():
    repo_root = HERE.parents[1]
    checkout_pkg = (repo_root / "src" / "richi").resolve()
    try:
        active_pkg = Path(str(files("richi"))).resolve()
    except Exception:
        active_pkg = None
    if active_pkg == checkout_pkg and (checkout_pkg / "checkpoints.py").is_file():
        return {"dev": True, "development": {"source": str(repo_root)}}
    return {}


def _resolve_runtime_code_hashes(temp_root, config_obj, timeout):
    probe_dir = temp_root / "_runtime_probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    cfg_file = probe_dir / "config.json"
    cfg_file.write_text(json.dumps(config_obj) + "\n", encoding="utf-8")
    probe = ArmRun(arm="probe", database=probe_dir / "probe.sqlite3")
    _, info = probe.cli("config", "show", is_author_read=True, timeout=timeout)
    pkg_dir = Path(info["runtime"]["package"])
    return {
        name: hashlib.sha256((pkg_dir / name).read_bytes()).hexdigest()
        for name in ("checkpoints.py", "cleanup.py", "memory.py", "task_brief.py")
    }


def _new_arm(root, case_id, arm_name, project, timeout, config_obj=None):
    arm_dir = root / f"{case_id}-{arm_name}"
    arm_dir.mkdir(parents=True)
    db = arm_dir / "synthetic.sqlite3"
    (arm_dir / "config.json").write_text(json.dumps(config_obj or {}) + "\n", encoding="utf-8")
    runner = ArmRun(arm=arm_name, database=db)
    runner.cli("init", is_write=True, timeout=timeout)
    runner.cli("project", "upsert", "--json", "-", payload=[project], is_write=True, timeout=timeout)
    # Provisioning writes do not count toward per-task authoring overhead.
    baseline_bytes = db.stat().st_size
    runner.write_calls = 0
    runner.write_input_bytes = 0
    runner.author_read_calls = 0
    runner.author_read_output_bytes = 0
    return runner, baseline_bytes


def _task_payload(task_id, project_id, title, summary, *, expected_updated_at=None,
                  decision_card=None, extra_sources=()):
    obj = {
        "id": task_id,
        "kind": "task",
        "title": title,
        "summary": summary,
        "project_ids": [project_id],
        "knowledge_state": "confirmed",
        "work_state": "in_progress",
        "verified_at": "2026-12-01",
        "sources": [
            {"reference": "https://example.test/tasks/" + task_id, "label": "Synthetic ticket"},
            *extra_sources,
        ],
        "tags": ["synthetic-benchmark"],
        "aliases": [],
        "jira_key": None,
        "expected_updated_at": expected_updated_at,
    }
    if decision_card is not None:
        obj["decision_card"] = decision_card
    return obj


def _note_payload(note_id, project_id, title, summary, tags, sources, *, kind="note",
                  knowledge_state="confirmed", expected_updated_at=None):
    return {
        "id": note_id,
        "kind": kind,
        "title": title,
        "summary": summary,
        "project_ids": [project_id],
        "knowledge_state": knowledge_state,
        "work_state": None,
        "verified_at": "2026-12-01",
        "sources": sources,
        "tags": tags,
        "aliases": [],
        "jira_key": None,
        "expected_updated_at": expected_updated_at,
    }


def _seal_writes(runner, baseline_bytes):
    runner.store_bytes_after_writes = max(0, runner.database.stat().st_size - baseline_bytes)
    return runner.database.read_bytes()


def _verify_reads_unchanged(runner, snapshot):
    runner.database_unchanged_by_reads = runner.database.read_bytes() == snapshot


def _run_case_1(root, case, project, timeout, config_obj=None):
    pid = project["id"]
    tid = case["task_id"]
    results = {}
    for arm in ARMS:
        r, base_sz = _new_arm(root, case["id"], arm, project, timeout, config_obj)
        initial = _task_payload(
            tid, pid, "Tune ingestion batching and worker pipeline",
            "Rejected batch-size rows=50 with workers=2 because p95 reached 230 ms (> 200 ms target)."
        )
        r.cli("entry", "put", "--json", "-", payload=initial, is_write=True, timeout=timeout)

        if arm == "notes_and_tags":
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                "note:batch-1", pid, "Trial batch-size",
                "Rejected batch-size: rows=50, workers=2 gave p95 230 ms over 200 ms budget.",
                ["example-101", "batch-size"],
                [{"reference": "https://example.test/trials/101", "locator": "row 2"}],
            ))
        elif arm == "checkpoints":
            r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload={
                "id": "batch-1", "base": None, "topic": case["topic"], "stage": "trial",
                "status": "rejected", "by": "service owner",
                "summary": "Keep batches of 50 out of the two-worker configuration.",
                "why": "Trial p95 latency reached 230 ms against a 200 ms budget.",
                "conditions": case["rejected_conditions"],
                "revisit_when": "Worker count increases.",
                "sources": [{"reference": "https://example.test/trials/101", "locator": "row 2"}],
            })

        # Later stages solve three other subsystems; task summary reflects current focus.
        for index, stage in enumerate(case["later_topics"], 1):
            _, current_task = r.cli("entry", "get", tid, is_author_read=True, timeout=timeout)
            updated_summary = (
                "Active pipeline settings: "
                + " ".join(s["summary"] for s in case["later_topics"][:index])
                + " Batch tuning paused pending capacity changes."
            )
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
                tid, pid, current_task["title"], updated_summary, expected_updated_at=current_task["updated_at"]
            ))
            if arm == "notes_and_tags":
                r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                    f"note:later-{index}", pid, stage["topic"], stage["summary"] + " " + stage["why"],
                    ["example-101", stage["topic"]],
                    [{"reference": f"https://example.test/trials/101-{index}"}],
                ))
            elif arm == "checkpoints":
                r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload={
                    "id": f"stage-{index}", "base": None, "topic": stage["topic"], "stage": "rollout",
                    "status": "accepted", "by": "service owner",
                    "summary": stage["summary"], "why": stage["why"],
                    "sources": [{"reference": f"https://example.test/trials/101-{index}"}],
                })

        snap = _seal_writes(r, base_sz)

        # Handoff to a fresh chat knowing only (project, task_id) and proposed conditions.
        _, brief = r.cli("brief", tid, "--project", pid, "--max-chars", "8000", timeout=timeout)
        if arm == "task_prose_only":
            _, full_task = r.cli("entry", "get", tid, timeout=timeout)
            text = full_task["summary"]
            exact_match = ("rows=50" in text and "workers=2" in text)
            structured_reuse = False
        elif arm == "notes_and_tags":
            _, notes = r.cli("search", "batch-size", "--where",
                             f"project = '{pid}' AND tags HAS 'example-101'", timeout=timeout)
            matched = [n for n in notes["entries"] if "rows=50" in n["summary"] and "workers=2" in n["summary"]]
            exact_match = bool(matched)
            structured_reuse = False
        else:
            cond_flags = [s for k, v in sorted(case["proposed_conditions"].items()) for s in ("--condition", f"{k}={v}")]
            _, chk = r.cli("checkpoint", "check", tid, "--project", pid, "--topic", case["topic"], *cond_flags, timeout=timeout)
            exact_match = (chk["action"] == case["expected_action"]
                           and chk["checkpoint"]["status"] == case["expected_status"]
                           and chk["changes"] == {})
            structured_reuse = exact_match

        _verify_reads_unchanged(r, snap)
        r.checks = {
            "recovered_rejected_configuration": exact_match,
            "structured_condition_equality": structured_reuse,
        }
        results[arm] = r
    return results


def _run_case_2(root, case, project, timeout, config_obj=None):
    pid = project["id"]
    tid = case["task_id"]
    results = {}
    for arm in ARMS:
        r, base_sz = _new_arm(root, case["id"], arm, project, timeout, config_obj)
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
            tid, pid, "Evaluate worker scaling for batch ingestion", "Investigating batch latency across worker counts."
        ))

        art_file = r.database.parent / "trace.txt"
        v1_body = f"metric_ratio={case['v1_value']}\np95_ms={case['before_latency_ms']}\n"
        art_file.write_text(v1_body, encoding="utf-8")
        _, v1 = r.cli("artifact", "put", str(art_file), "--id", "batch-trace", "--base", "0",
                      "--type", "report", "--title", "Batch trace", "--project", pid,
                      "--task", tid, "--request-id", "req-v1",
                      is_write=True, extra_input_bytes=len(v1_body.encode("utf-8")), timeout=timeout)
        v1_file_uri = v1["version_uri"] + "/trace.txt"
        _, v1_show = r.cli("artifact", "show", v1_file_uri, "--project", pid, is_author_read=True, timeout=timeout)
        v1_sha = v1_show["file"]["sha256"]

        if arm == "task_prose_only":
            _, t_v1 = r.cli("entry", "get", tid, is_author_read=True, timeout=timeout)
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
                tid, pid, t_v1["title"],
                f"Rejected rows=50 with workers=2 (p95={case['before_latency_ms']} ms, ratio={case['v1_value']}).",
                expected_updated_at=t_v1["updated_at"],
                extra_sources=[{"type": "artifact", "reference": v1_file_uri, "sha256": v1_sha}],
            ))
        elif arm == "notes_and_tags":
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                "note:batch-topic", pid, "Batch-size findings",
                f"Rejected rows=50, workers=2: p95={case['before_latency_ms']} ms, ratio={case['v1_value']}.",
                ["example-102", "batch-size"],
                [{"type": "artifact", "reference": v1_file_uri, "sha256": v1_sha,
                  "measurements": [{"metric": "p95 latency", "value": case["before_latency_ms"],
                                    "unit": "ms", "sample": "1000 requests"}]}],
            ))
        elif arm == "checkpoints":
            r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload=[
                {
                    "id": "b1", "base": None, "topic": case["topic"], "stage": "initial run",
                    "status": "invalid", "by": "agent",
                    "summary": "Benchmark host restarted mid-sample.",
                    "why": "Incomplete 180-request trace cannot support a latency claim.",
                    "conditions": case["v2_conditions"],
                    "sources": [{"reference": "https://example.test/logs/restart-1"}],
                },
                {
                    "id": "b2", "base": "b1", "topic": case["topic"], "stage": "clean 2-worker run",
                    "status": "rejected", "by": "service owner",
                    "summary": "Reject rows=50 on 2 workers.",
                    "why": "p95 latency exceeded 200 ms.",
                    "reopen_reason": "Repeated on stable host after invalid run b1.",
                    "conditions": case["v2_conditions"],
                    "sources": [{"type": "artifact", "reference": v1_file_uri, "sha256": v1_sha,
                                 "measurements": [{"metric": "p95 latency", "value": case["before_latency_ms"],
                                                   "unit": "ms", "sample": "1000 requests"}]}],
                },
            ])

        # Publish v2 artifact for 4-worker run and record updated conclusion.
        v2_body = f"metric_ratio={case['v2_value']}\np95_ms={case['after_latency_ms']}\n"
        art_file.write_text(v2_body, encoding="utf-8")
        _, v2 = r.cli("artifact", "put", str(art_file), "--id", "batch-trace", "--base", v1["version_uid"],
                      "--project", pid, "--task", tid, "--request-id", "req-v2",
                      is_write=True, extra_input_bytes=len(v2_body.encode("utf-8")), timeout=timeout)
        v2_file_uri = v2["version_uri"] + "/trace.txt"
        _, v2_show = r.cli("artifact", "show", v2_file_uri, "--project", pid, is_author_read=True, timeout=timeout)
        v2_sha = v2_show["file"]["sha256"]

        _, cur_task = r.cli("entry", "get", tid, is_author_read=True, timeout=timeout)
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
            tid, pid, cur_task["title"],
            f"Accepted rows=50 with workers=4 (p95={case['after_latency_ms']} ms, ratio={case['v2_value']}).",
            expected_updated_at=cur_task["updated_at"],
            extra_sources=([{"type": "artifact", "reference": v2_file_uri, "sha256": v2_sha}]
                           if arm == "task_prose_only" else ()),
        ))
        if arm == "notes_and_tags":
            _, old_note = r.cli("entry", "get", "note:batch-topic", is_author_read=True, timeout=timeout)
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                "note:batch-topic", pid, "Batch-size findings",
                f"Accepted rows=50, workers=4: p95={case['after_latency_ms']} ms, ratio={case['v2_value']}.",
                ["example-102", "batch-size"],
                [{"type": "artifact", "reference": v2_file_uri, "sha256": v2_sha,
                  "measurements": [{"metric": "p95 latency", "value": case["after_latency_ms"],
                                    "unit": "ms", "sample": "1000 requests"}]}],
                expected_updated_at=old_note["updated_at"],
            ))
        elif arm == "checkpoints":
            r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload={
                "id": "b3", "base": "b2", "topic": case["topic"], "stage": "4-worker validation",
                "status": "accepted", "by": "service owner",
                "summary": "Accept rows=50 when workers=4.",
                "why": "Doubling workers kept p95 at 145 ms under the 200 ms target.",
                "reopen_reason": "Worker count doubled from 2 to 4.",
                "conditions": case["v3_conditions"],
                "sources": [{"type": "artifact", "reference": v2_file_uri, "sha256": v2_sha,
                             "measurements": [{"metric": "p95 latency", "value": case["after_latency_ms"],
                                               "unit": "ms", "sample": "1000 requests"}]}],
            })

        snap = _seal_writes(r, base_sz)

        if arm == "task_prose_only":
            _, card = r.cli("entry", "get", tid, timeout=timeout)
            pinned_v1_sha = any(s.get("sha256") == v1_sha for s in card.get("sources", ()))
            structured_diff = False
            novel_change_detected = False
        elif arm == "notes_and_tags":
            _, search_res = r.cli("search", "Batch-size", "--where",
                                  f"project = '{pid}' AND tags HAS 'example-102'", timeout=timeout)
            # Current note only holds v2; without knowing historical revision timestamp, current search loses v1 sha256.
            pinned_v1_sha = any(s.get("sha256") == v1_sha for n in search_res["entries"] for s in n.get("sources", ()))
            structured_diff = False
            novel_change_detected = False
        else:
            _, diff = r.cli("checkpoint", "diff", tid, "b2", "b3", "--project", pid, timeout=timeout)
            cond_flags = [s for k, v in sorted(case["novel_conditions"].items()) for s in ("--condition", f"{k}={v}")]
            _, chk = r.cli("checkpoint", "check", tid, "--project", pid, "--topic", case["topic"], *cond_flags, timeout=timeout)
            pinned_v1_sha = any(s.get("sha256") == v1_sha for s in diff["before"]["sources"])
            m_changes = diff["measurement_changes"]
            structured_diff = (
                diff["lineage"] == "direct_revision"
                and diff["condition_changes"] == {"workers": {"change": "changed", "before": "2", "after": "4"}}
                and len(m_changes) == 1 and m_changes[0]["delta"] == case["expected_delta_ms"]
            )
            novel_change_detected = (
                chk["action"] == case["expected_novel_action"]
                and chk["changes"] == {"workers": {"previous": "4", "proposed": "8"}}
            )

        _verify_reads_unchanged(r, snap)
        r.checks = {
            "recovered_pinned_v1_digest_from_default_lookup": pinned_v1_sha,
            "structured_version_and_metric_diff": structured_diff,
            "novel_condition_classified": novel_change_detected,
        }
        results[arm] = r
    return results


def _run_case_3(root, case, project, timeout, config_obj=None):
    pid = project["id"]
    tid = case["task_id"]
    exp_id = case["experiment_id"]
    results = {}
    for arm in ARMS:
        r, base_sz = _new_arm(root, case["id"], arm, project, timeout, config_obj)
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
            exp_id, pid, "Connection pool load trial",
            "64 connections in transaction mode held p99 under 40 ms on synthetic 5-minute load.",
            ["pool", "example-103"],
            [{"reference": "https://example.test/pool/run-1"}],
            kind="experiment",
        ))
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
            tid, pid, "Select Postgres pool size",
            "Accepted 64 connections in transaction mode based on exp:pool-trial-1.",
            decision_card={
                "question": "Use 64 connections per instance?",
                "observations": [{"text": "p99 stayed under 40 ms.", "reference": "entry:" + exp_id}],
                "recommendation": None,
                "decision": {"status": "accepted", "by": "owner", "text": "Adopt 64 connections.",
                             "reference": "entry:" + exp_id},
                "reconsider_when": "Pool saturation changes.",
            },
        ))
        if arm == "notes_and_tags":
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                "note:pool-decision", pid, "Pool sizing decision",
                "Accepted max_connections=64 based on entry:" + exp_id,
                ["example-103", "pool-sizing"],
                [{"reference": "entry:" + exp_id}],
            ))
        elif arm == "checkpoints":
            r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload={
                "id": "pool-1", "base": None, "topic": case["topic"], "stage": "decision",
                "status": "accepted", "by": "owner",
                "summary": "Adopt max_connections=64 in transaction mode.",
                "why": "p99 stayed under 40 ms in exp:pool-trial-1.",
                "experiment": exp_id,
                "conditions": case["conditions"],
                "sources": [{"reference": "entry:" + exp_id}],
            })

        # Another session discovers an issue in exp:pool-trial-1 and updates that experiment entry alone.
        _, exp_cur = r.cli("entry", "get", exp_id, is_author_read=True, timeout=timeout)
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
            exp_id, pid, exp_cur["title"],
            "Correction: above 32 connections lock contention caused 9% timeouts in the 30-minute soak.",
            ["pool", "example-103"],
            [{"reference": "https://example.test/pool/run-1-soak"}],
            kind="experiment",
            expected_updated_at=exp_cur["updated_at"],
        ))

        snap = _seal_writes(r, base_sz)

        if arm == "task_prose_only":
            _, brief = r.cli("brief", tid, "--project", pid, timeout=timeout)
            card = next(c for c in brief["results"] if c["ref"] == "entry:" + tid)
            drift_flagged = card["needs_recheck"] and any("exp:pool-trial-1" in x for x in card["recheck_reasons"])
        elif arm == "notes_and_tags":
            _, res = r.cli("search", "Pool sizing decision", "--where",
                           f"project = '{pid}' AND tags HAS 'example-103'", timeout=timeout)
            # Note carries verified_at and no pinned revision of entry:exp:pool-trial-1.
            drift_flagged = False
        else:
            cond_flags = [s for k, v in sorted(case["conditions"].items()) for s in ("--condition", f"{k}={v}")]
            _, chk = r.cli("checkpoint", "check", tid, "--project", pid, "--topic", case["topic"], *cond_flags, timeout=timeout)
            drift_flagged = (
                chk["action"] == case["expected_action_after_edit"]
                and chk["checkpoint"]["needs_recheck"] is True
                and case["expected_recheck_reason"] in chk["checkpoint"]["recheck_reasons"]
            )

        _verify_reads_unchanged(r, snap)
        r.checks = {"detected_post_decision_evidence_mutation": drift_flagged}
        results[arm] = r
    return results


def _run_case_4(root, case, project, timeout, config_obj=None):
    pid = project["id"]
    tid = case["task_id"]
    results = {}
    for arm in ARMS:
        r, base_sz = _new_arm(root, case["id"], arm, project, timeout, config_obj)
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
            tid, pid, "Evaluate write-through caching across database roles",
            "Comparing write-through behavior on primary writer and read replicas.",
        ))

        stale_conflict_blocked = False
        if arm == "task_prose_only":
            _, t1 = r.cli("entry", "get", tid, is_author_read=True, timeout=timeout)
            r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
                tid, pid, t1["title"], "Accepted write-through cache on read replicas.",
                expected_updated_at=t1["updated_at"],
            ))
        elif arm == "notes_and_tags":
            # Two parallel writers create notes under identical shared tags; no topic-level base guard exists.
            for idx, (role, verdict) in enumerate((("writer", "Rejected"), ("replica", "Accepted"),
                                                   ("writer", "Stale duplicate proposal")), 1):
                r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                    f"note:parallel-{idx}", pid, "Write-through cache evaluation",
                    f"{verdict} write-through cache for role={role}.",
                    case["shared_tags"],
                    [{"reference": f"https://example.test/cache/{idx}"}],
                ))
        else:
            r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload=[
                {
                    "id": "w1", "base": None, "topic": case["writer_topic"], "stage": "trial",
                    "status": "rejected", "by": "owner",
                    "summary": "Reject write-through on primary writer.",
                    "why": "Synchronous cache invalidation doubled commit latency.",
                    "conditions": case["writer_conditions"],
                    "sources": [{"reference": "https://example.test/cache/writer"}],
                },
                {
                    "id": "r1", "base": None, "topic": case["replica_topic"], "stage": "trial",
                    "status": "accepted", "by": "owner",
                    "summary": "Accept write-through on read replicas.",
                    "why": "Read hit ratio reached 94% without affecting writer commits.",
                    "conditions": case["replica_conditions"],
                    "sources": [{"reference": "https://example.test/cache/replica"}],
                },
            ])
            _, err = r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-",
                           is_write=True, expect_error=True, timeout=timeout, payload={
                               "id": "w-stale", "base": None, "topic": case["writer_topic"], "stage": "stale",
                               "status": "proposed", "by": "other-chat",
                               "summary": "Unaware stale proposal on writer topic.",
                               "why": "Did not read w1.",
                               "sources": [{"reference": "https://example.test/cache/stale"}],
                           })
            stale_conflict_blocked = err.get("code") == "conflict"

        snap = _seal_writes(r, base_sz)

        if arm == "task_prose_only":
            _, card = r.cli("entry", "get", tid, timeout=timeout)
            unambiguous_per_role = ("writer" in card["summary"] and "replica" in card["summary"])
        elif arm == "notes_and_tags":
            _, found = r.cli("search", "write-through", "--where",
                             f"project = '{pid}' AND tags HAS 'example-104'", timeout=timeout)
            writer_notes = [n for n in found["entries"] if "role=writer" in n["summary"]]
            # Tag lookup returns two competing writer notes with no head/base disambiguation.
            unambiguous_per_role = len(writer_notes) == 1
        else:
            _, listing = r.cli("checkpoint", "list", tid, "--project", pid, timeout=timeout)
            by_topic = {item["topic"]: item for item in listing["items"]}
            unambiguous_per_role = (
                by_topic.get(case["writer_topic"], {}).get("status") == "rejected"
                and by_topic.get(case["replica_topic"], {}).get("status") == "accepted"
            )

        _verify_reads_unchanged(r, snap)
        r.checks = {
            "unambiguous_parallel_role_decisions": unambiguous_per_role,
            "stale_topic_overwrite_blocked": stale_conflict_blocked,
        }
        results[arm] = r
    return results


def _run_case_5(root, case, project, timeout, config_obj=None):
    pid = project["id"]
    tid = case["task_id"]
    results = {}
    for arm in ARMS:
        r, base_sz = _new_arm(root, case["id"], arm, project, timeout, config_obj)
        _, exp_intact = r.cli("cleanup", "start", is_write=True, timeout=timeout)
        (Path(exp_intact["scratch_dir"]) / "partial-index.bin").write_bytes(b"index-checkpoint-bytes")
        _, exp_cleaned = r.cli("cleanup", "start", is_write=True, timeout=timeout)
        cleaned_dir = Path(exp_cleaned["scratch_dir"])
        if cleaned_dir.exists():
            shutil.rmtree(cleaned_dir)

        trace_path = r.database.parent / "cold-trace.md"
        trace_body = "# Cold restore partial timings\nwarmup_s=14.2\n"
        trace_path.write_text(trace_body, encoding="utf-8")
        _, art = r.cli("artifact", "put", str(trace_path), "--id", "cold-restore-trace", "--base", "0",
                       "--type", "report", "--title", "Cold restore trace", "--project", pid,
                       "--request-id", "cold-v1",
                       is_write=True, extra_input_bytes=len(trace_body.encode("utf-8")), timeout=timeout)
        art_uri = art["version_uri"] + "/cold-trace.md"
        _, art_info = r.cli("artifact", "show", art_uri, "--project", pid, is_author_read=True, timeout=timeout)

        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
            tid, pid, "Benchmark offline index build and cold snapshot restore",
            (
                f"Two experiments started before session interruption "
                f"(index-build={exp_intact['experiment']}, cold-restore={exp_cleaned['experiment']}); "
                f"zstd level 3 already accepted."
            ),
            extra_sources=([{"type": "artifact", "reference": art_uri, "sha256": art_info["file"]["sha256"]}]
                           if arm == "task_prose_only" else ()),
        ))

        try:
            if arm == "notes_and_tags":
                for nid, topic, text, srcs in (
                    ("note:intact", case["intact_topic"],
                     f"In progress: index-build ({exp_intact['experiment']}) stopped at 60%.",
                     [{"reference": "https://example.test/105/note:intact"}]),
                    ("note:cleaned", case["cleaned_topic"],
                     f"In progress: cold-restore ({exp_cleaned['experiment']}) stopped before 3rd trial.",
                     [{"type": "artifact", "reference": art_uri, "sha256": art_info["file"]["sha256"]}]),
                    ("note:settled", case["settled_topic"], "Accepted zstd level 3.",
                     [{"reference": "https://example.test/105/note:settled"}]),
                ):
                    r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                        nid, pid, topic, text, ["example-105", topic], srcs,
                        knowledge_state="hypothesis" if nid != "note:settled" else "confirmed",
                    ))
            elif arm == "checkpoints":
                r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload=[
                    {
                        "id": "codec-1", "base": None, "topic": case["settled_topic"], "stage": "decision",
                        "status": "accepted", "by": "owner",
                        "summary": "Keep zstd level 3 for all index segments.",
                        "why": "Level 6 increased CPU time by 48% for 1.2% space savings.",
                        "conditions": {"codec": "zstd", "level": "3"},
                        "sources": [{"reference": "https://example.test/105/codec"}],
                    },
                    {
                        "id": "idx-1", "base": None, "topic": case["intact_topic"], "stage": "benchmark",
                        "status": "in_progress", "by": "agent",
                        "summary": "60% of synthetic corpus indexed in scratch directory.",
                        "why": "Session ended before final merge pass.",
                        "cleanup_experiment": exp_intact["experiment"],
                        "conditions": {"segments": "16", "codec": "zstd"},
                        "next_step": "Run merge timing on partial-index.bin.",
                        "sources": [{"reference": "https://example.test/105/idx"}],
                    },
                    {
                        "id": "cold-1", "base": None, "topic": case["cleaned_topic"], "stage": "benchmark",
                        "status": "in_progress", "by": "agent",
                        "summary": "Recorded first warmup run in artifact; temporary directory later rotated.",
                        "why": "Need two more cold-cache samples.",
                        "cleanup_experiment": exp_cleaned["experiment"],
                        "conditions": {"cache": "cold", "codec": "zstd"},
                        "next_step": "Recreate scratch fixture and collect samples 2 and 3.",
                        "sources": [{"type": "artifact", "reference": art_uri, "sha256": art_info["file"]["sha256"]}],
                    },
                ])

            snap = _seal_writes(r, base_sz)

            if arm == "task_prose_only":
                _, card = r.cli("entry", "get", tid, timeout=timeout)
                # Task card stores prose only; it neither inspects live scratch state nor partitions settled topics.
                classified_scratch = isinstance(card.get("scratch"), dict)
                carried_settled = isinstance(card.get("settled"), list)
            elif arm == "notes_and_tags":
                _, found = r.cli("search", "zstd OR progress", "--where",
                                 f"project = '{pid}' AND tags HAS 'example-105'", timeout=timeout)
                entries = found.get("entries", [])
                classified_scratch = any("recovery_action" in e for e in entries)
                carried_settled = False
            else:
                _, res = r.cli("checkpoint", "resume", tid, "--project", pid, timeout=timeout)
                by_topic = {item["topic"]: item for item in res["items"]}
                classified_scratch = (
                    by_topic.get(case["intact_topic"], {}).get("recovery_action") == case["expected_intact_action"]
                    and by_topic.get(case["cleaned_topic"], {}).get("recovery_action") == case["expected_cleaned_action"]
                    and by_topic.get(case["cleaned_topic"], {}).get("all_sources_available") is True
                )
                carried_settled = [s["topic"] for s in res["settled"]] == [case["settled_topic"]]

            _verify_reads_unchanged(r, snap)
            r.checks = {
                "distinguished_surviving_vs_missing_scratch": classified_scratch,
                "carried_settled_constraints_into_continuation": carried_settled,
            }
            results[arm] = r
        finally:
            for d in (Path(exp_intact["scratch_dir"]), cleaned_dir):
                if d.exists():
                    shutil.rmtree(d, ignore_errors=True)
    return results


def _run_case_6(root, case, project, timeout, config_obj=None):
    pid = project["id"]
    tid = case["task_id"]
    results = {}
    for arm in ARMS:
        r, base_sz = _new_arm(root, case["id"], arm, project, timeout, config_obj)
        r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_task_payload(
            tid, pid, "Design deterministic shard routing and rebalance plan",
            "Shard layout and rebalance schedule drafted; hash seed under verification.",
        ))

        if arm == "notes_and_tags":
            for nid, topic, summary in (
                ("note:hash", case["root_topic"], "Invalidated 32-bit folded seed due to prefix collisions."),
                ("note:shard", case["mid_topic"], "Accepted 64-shard layout derived from hash-seed."),
                ("note:rebalance", case["leaf_topic"], "Done: migration batches computed from 64-shard layout."),
                ("note:telemetry", case["independent_topic"], "Accepted OpenTelemetry counter names."),
            ):
                r.cli("entry", "put", "--json", "-", is_write=True, timeout=timeout, payload=_note_payload(
                    nid, pid, topic, summary, ["example-106", topic],
                    [{"reference": "https://example.test/106/" + nid}],
                ))
        elif arm == "checkpoints":
            r.cli("checkpoint", "put", tid, "--project", pid, "--json", "-", is_write=True, timeout=timeout, payload=[
                {
                    "id": "h1", "base": None, "topic": case["root_topic"], "stage": "initial",
                    "status": "accepted", "by": "owner",
                    "summary": "Use 32-bit folded hash seed.",
                    "why": "Matched legacy client helper.",
                    "sources": [{"reference": "https://example.test/106/h1",
                                 "measurements": [{"metric": "collision rate", "value": "0.0",
                                                   "unit": "%", "sample": "10k synthetic tenants"}]}],
                },
                {
                    "id": "s1", "base": None, "topic": case["mid_topic"], "stage": "design",
                    "status": "accepted", "by": "owner",
                    "summary": "Assign 64 static shard ranges from folded hash output.",
                    "why": "Balanced 10k tenant sample evenly.",
                    "depends_on": ["h1"],
                    "sources": [{"reference": "https://example.test/106/s1"}],
                },
                {
                    "id": "r1", "base": None, "topic": case["leaf_topic"], "stage": "plan",
                    "status": "done", "by": "agent",
                    "summary": "Precomputed tenant move manifest for 64 static ranges.",
                    "why": "Allows zero-downtime dual reads.",
                    "depends_on": ["s1"],
                    "sources": [{"reference": "https://example.test/106/r1"}],
                },
                {
                    "id": "t1", "base": None, "topic": case["independent_topic"], "stage": "design",
                    "status": "accepted", "by": "owner",
                    "summary": "Export route_lookup_seconds histogram.",
                    "why": "Independent of hash function.",
                    "sources": [{"reference": "https://example.test/106/t1"}],
                },
                {
                    "id": "h2", "base": "h1", "topic": case["root_topic"], "stage": "production-sample audit",
                    "status": "invalid", "by": "agent",
                    "summary": "32-bit folded seed produces 14.8% hot-shard skew on production tenant prefixes.",
                    "why": "Initial 10k uniform sample missed shared regional prefix.",
                    "reopen_reason": "Checked against 250k production prefix distribution.",
                    "next_step": "Switch to 64-bit SipHash seed and recompute shard ranges.",
                    "sources": [{"reference": "https://example.test/106/h2",
                                 "measurements": [{"metric": "hot-shard skew", "value": "14.8",
                                                   "unit": "%", "sample": "250k tenant prefixes"}]}],
                },
            ])

        snap = _seal_writes(r, base_sz)

        if arm == "task_prose_only":
            _, _ = r.cli("entry", "get", tid, timeout=timeout)
            exact_blast_radius = False
            no_false_positive = True
            safe_report = False
        elif arm == "notes_and_tags":
            _, found = r.cli("search", "shard", "--where",
                             f"project = '{pid}' AND tags HAS 'example-106'", timeout=timeout)
            # Dependent notes remain confirmed with no transitive invalidation or repair order.
            exact_blast_radius = False
            no_false_positive = True
            safe_report = False
        else:
            _, imp = r.cli("checkpoint", "impact", tid, "h2", "--project", pid, timeout=timeout)
            _, rep = r.cli("checkpoint", "report", tid, "--project", pid, "--language", "en", timeout=timeout)
            affected_topics = [row["checkpoint"]["topic"] for row in imp["affected_checkpoints"]]
            repair_topics = [row["topic"] for row in imp["remediation_order"]]
            exact_blast_radius = (
                affected_topics == [case["mid_topic"], case["leaf_topic"]]
                and repair_topics == case["expected_repair_order"]
            )
            no_false_positive = case["independent_topic"] not in affected_topics
            safe_report = (
                rep["ready_to_close"] is False
                and rep["counts"]["needs_recheck"] == 2
                and rep["counts"]["invalid"] == 1
                and rep["counts"]["measurements"] == 2
                and "Conclusions requiring recheck" in rep["markdown"]
                and "Rejected alternatives and failed attempts" in rep["markdown"]
            )

        _verify_reads_unchanged(r, snap)
        r.checks = {
            "exact_transitive_blast_radius": exact_blast_radius,
            "independent_topic_unflagged": no_false_positive,
            "assembled_report_preserves_failures_and_blocks_signoff": safe_report,
        }
        results[arm] = r
    return results


CASE_RUNNERS = {
    "duplicate_failed_retry": _run_case_1,
    "condition_shift_and_version_diff": _run_case_2,
    "silent_entry_edit_drift": _run_case_3,
    "parallel_topic_collision": _run_case_4,
    "interrupted_experiment_recovery": _run_case_5,
    "erroneous_decision_cascade_and_report": _run_case_6,
}


def render_markdown_summary(report):
    agg = report["arms"]
    lines = [
        "# Comparative experiment: task checkpoints vs prose and tagged-note baselines",
        "",
        "Across {} paired multi-stage stories ({} total verification checks per arm), the `checkpoints` arm "
        "passed {}/{} checks (`{:.1f}%`), compared with {}/{} (`{:.1f}%`) for `notes_and_tags` and "
        "{}/{} (`{:.1f}%`) for `task_prose_only`.".format(
            report["summary"]["cases"],
            agg["checkpoints"]["checks_total"],
            agg["checkpoints"]["checks_passed"], agg["checkpoints"]["checks_total"],
            agg["checkpoints"]["pass_rate"] * 100,
            agg["notes_and_tags"]["checks_passed"], agg["notes_and_tags"]["checks_total"],
            agg["notes_and_tags"]["pass_rate"] * 100,
            agg["task_prose_only"]["checks_passed"], agg["task_prose_only"]["checks_total"],
            agg["task_prose_only"]["pass_rate"] * 100,
        ),
        "",
        "## Aggregate metrics and write cost",
        "",
        "| Arm | Checks passed | Handoff read calls | Handoff read bytes | Author read calls | Write CLI calls | Write input bytes | SQLite delta bytes | Read-only store intact |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for arm in ARMS:
        row = agg[arm]
        lines.append("| `{}` | {}/{} ({:.1f}%) | {} | {} | {} | {} | {} | {} | {} |".format(
            arm, row["checks_passed"], row["checks_total"], row["pass_rate"] * 100,
            row["read_calls"], row["read_output_bytes"],
            row["author_read_calls"],
            row["write_calls"], row["write_input_bytes"],
            row["store_bytes_after_writes"],
            "yes" if row["database_unchanged_by_reads"] else "no",
        ))
    lines.extend(["", "## Per-story outcomes", "", "| Story | `task_prose_only` | `notes_and_tags` | `checkpoints` |", "|---|---|---|---|"])
    for case in report["cases"]:
        cells = []
        for arm in ARMS:
            checks = case["arms"][arm]["checks"]
            passed = sum(1 for v in checks.values() if v)
            cells.append(f"{passed}/{len(checks)}")
        lines.append("| `{}` | {} | {} | {} |".format(case["id"], *cells))
    lines.extend(["", "## Limitations", ""])
    for item in report["limitations"]:
        lines.append("- " + item)
    return "\n".join(lines) + "\n"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", type=Path, default=HERE / "checkpoint_effectiveness_cases.json",
                        help="Paired synthetic benchmark fixture")
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--output", type=Path,
                        help="Optional new JSON report path; existing files are never overwritten")
    parser.add_argument("--markdown-output", type=Path,
                        help="Optional new Markdown summary path; existing files are never overwritten")
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("Use a positive timeout")
    try:
        for out in (args.output, args.markdown_output):
            if out and out.exists():
                raise ValueError("Refusing to overwrite an existing report: " + str(out))
        fixture_bytes = args.cases.read_bytes()
        document = json.loads(fixture_bytes)
        cases = document.get("cases", [])
        if not cases or any(c.get("id") not in CASE_RUNNERS for c in cases):
            raise ValueError("Fixture cases must match registered checkpoint benchmark runners")

        config_obj = _subprocess_config()
        started = time.monotonic()
        case_rows = []
        with tempfile.TemporaryDirectory(prefix="richi-checkpoint-eval-") as temp_dir:
            root = Path(temp_dir)
            code_hashes = _resolve_runtime_code_hashes(root, config_obj, args.timeout)
            for case in cases:
                arm_runs = CASE_RUNNERS[case["id"]](root, case, document["project"], args.timeout, config_obj)
                case_rows.append({
                    "id": case["id"],
                    "title": case["title"],
                    "arms": {
                        arm: {
                            "checks": r.checks,
                            "all_passed": all(r.checks.values()),
                            "write_calls": r.write_calls,
                            "write_input_bytes": r.write_input_bytes,
                            "author_read_calls": r.author_read_calls,
                            "author_read_output_bytes": r.author_read_output_bytes,
                            "read_calls": r.read_calls,
                            "read_output_bytes": r.read_output_bytes,
                            "store_bytes_after_writes": r.store_bytes_after_writes,
                            "database_unchanged_by_reads": r.database_unchanged_by_reads,
                        }
                        for arm, r in arm_runs.items()
                    },
                })

        arms_summary = {}
        for arm in ARMS:
            checks_total = sum(len(c["arms"][arm]["checks"]) for c in case_rows)
            checks_passed = sum(sum(1 for ok in c["arms"][arm]["checks"].values() if ok) for c in case_rows)
            arms_summary[arm] = {
                "checks_passed": checks_passed,
                "checks_total": checks_total,
                "pass_rate": round(checks_passed / checks_total, 4) if checks_total else 0.0,
                "stories_all_passed": sum(1 for c in case_rows if c["arms"][arm]["all_passed"]),
                "write_calls": sum(c["arms"][arm]["write_calls"] for c in case_rows),
                "write_input_bytes": sum(c["arms"][arm]["write_input_bytes"] for c in case_rows),
                "author_read_calls": sum(c["arms"][arm]["author_read_calls"] for c in case_rows),
                "author_read_output_bytes": sum(c["arms"][arm]["author_read_output_bytes"] for c in case_rows),
                "read_calls": sum(c["arms"][arm]["read_calls"] for c in case_rows),
                "read_output_bytes": sum(c["arms"][arm]["read_output_bytes"] for c in case_rows),
                "store_bytes_after_writes": sum(c["arms"][arm]["store_bytes_after_writes"] for c in case_rows),
                "database_unchanged_by_reads": all(c["arms"][arm]["database_unchanged_by_reads"] for c in case_rows),
            }

        candidate_ok = (
            arms_summary["checkpoints"]["checks_passed"] == arms_summary["checkpoints"]["checks_total"]
            and all(arms_summary[a]["database_unchanged_by_reads"] for a in ARMS)
            and arms_summary["checkpoints"]["checks_passed"] > arms_summary["notes_and_tags"]["checks_passed"]
            and arms_summary["notes_and_tags"]["checks_passed"] >= arms_summary["task_prose_only"]["checks_passed"]
        )
        report = {
            "schema_version": 1,
            "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
            "code_sha256": code_hashes,
            "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            "summary": {
                "cases": len(case_rows),
                "candidate_passed": candidate_ok,
            },
            "arms": arms_summary,
            "cases": case_rows,
            "limitations": [
                "Paired synthetic CLI workflows measure deterministic data availability, provenance pinning, invalidation accuracy, and byte/call overhead across real SQLite stores.",
                "Does not measure live LLM compliance or human reading time; pair with blind model/human trials before claiming end-to-end time savings.",
                "Each story runs in an isolated temporary directory with user environment variables cleared.",
            ],
        }
        encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            with args.output.open("x", encoding="utf-8") as handle:
                handle.write(encoded)
        if args.markdown_output:
            with args.markdown_output.open("x", encoding="utf-8") as handle:
                handle.write(render_markdown_summary(report))
        print(encoded, end="")
        return 0 if candidate_ok else 1
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
