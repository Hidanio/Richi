"""Execution statistics and the provenance of work in scenario forks."""
import json

from . import scenario_format, scenario_registry
from .scenario_steps import _parse_iso, decode_run_meta, failed_retry_counts, set_run_meta


def _journal_frozen_steps(conn, run_id):
    row = conn.execute(
        "SELECT detail_json FROM scenario_events WHERE run_id = ? AND action = 'run_forked' ORDER BY id LIMIT 1",
        (run_id,),
    ).fetchone()
    if row:
        try:
            ids = json.loads(row[0]).get("frozen")
        except (ValueError, TypeError, AttributeError):
            return None
        if isinstance(ids, list):
            return set(sid for sid in ids if isinstance(sid, str))
    return None


def begin_frozen_step_work(conn, run, step):
    """Keep the original retry budget and counters when a copied failure is reopened or skipped."""
    if not run["parent_run_id"] or step["status"] != "failed":
        return
    meta = decode_run_meta(run)
    offsets = meta.get("reopened_rejections", {})
    key = step["step_key"]
    if key in offsets:
        return
    frozen = meta.get("frozen_steps")
    if frozen is None:
        frozen = _journal_frozen_steps(conn, run["id"])
        if frozen is None:
            if not step["finished_at"] or step["finished_at"] >= run["created_at"]:
                return
        elif conn.execute(
            "SELECT 1 FROM scenario_events WHERE run_id = ? AND step_key = ? AND action = 'retried' LIMIT 1",
            (run["id"], key),
        ).fetchone():
            return
    if frozen is not None and step["step_id"] not in frozen:
        return
    offsets[key] = step["rejections"]
    set_run_meta(conn, run["id"], {"reopened_rejections": offsets})
    conn.execute("UPDATE scenario_steps SET started_at = NULL WHERE run_id = ? AND step_key = ?", (run["id"], key))


def _duration_sec(start_iso, end_iso):
    if not start_iso or not end_iso:
        return None
    try:
        dt = (_parse_iso(end_iso) - _parse_iso(start_iso)).total_seconds()
        return round(max(0.0, dt), 2)
    except (ValueError, TypeError):
        return None


def _median(values):
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return round(float(ordered[mid]), 2)
    return round((float(ordered[mid - 1]) + float(ordered[mid])) / 2.0, 2)


def _fork_activity(conn, run, meta):
    frozen = meta.get("frozen_steps")
    activity = {}
    recomputed = set()
    if frozen is None:
        # Older forks recorded their partition and any subsequent work in the journal.
        frozen = _journal_frozen_steps(conn, run["id"])
        if frozen is None:
            # The cut and its descendants restart in every historical fork format.
            raw, = conn.execute("SELECT definition_json FROM scenario_runs WHERE id = ?", (run["id"],)).fetchone()
            ancestors = scenario_format.ancestors(json.loads(raw))
            cut = run["fork_from"]
            recomputed = {sid for sid, parents in ancestors.items() if sid == cut or cut in parents}
        for key, rejected, started in conn.execute(
            "SELECT step_key, SUM(action = 'report_rejected'), MIN(CASE WHEN action = 'claimed' THEN at END) "
            "FROM scenario_events WHERE run_id = ? AND action IN "
            "('retried', 'step_skipped', 'claimed', 'report_rejected') GROUP BY step_key", (run["id"],),
        ):
            activity[key] = (rejected, started, False)
    return frozen, meta.get("reopened_rejections", {}), activity, recomputed


def _step_work(conn, row, run, fork):
    """Local rejections, start time and whether rejections are a lower bound."""
    local = row["rejections"] or 0, row["started_at"], False
    if fork is None:
        return local
    frozen, offsets, activity, recomputed = fork
    key = row["step_key"]
    if key in offsets:
        return local[0] - offsets[key], local[1], False
    if frozen is not None:
        return activity.get(key) if row["step_id"] in frozen else local
    # Pruned older fork. Timestamps on copied rows may predate the branch. A
    # failure reopened there can have a local finish and an inherited start.
    created = run["created_at"]
    start, finish = row["started_at"], row["finished_at"]
    if row["step_id"] in recomputed or (start and start > created):
        return local
    observed = activity.get(key)
    if observed or (finish and finish > created):
        if start and start <= created:
            # A copied failure retained the parent's original start. Its
            # counter at the fork is still known if that failure is intact.
            source = conn.execute(
                "SELECT rejections FROM scenario_steps WHERE run_id = ? AND step_key = ? "
                "AND status = 'failed' AND started_at = ? AND finished_at < ?",
                (run["parent_run_id"], key, start, created),
            ).fetchone()
            confirmed, local_start, _ = observed or (0, None, False)
            if source and local[0] - source[0] >= confirmed:
                return local[0] - source[0], local_start, False
            return confirmed, local_start, confirmed < local[0]
        return observed or local
    return None


def scenario_stats(conn, api, *, scenario_id=None, project_id=None, version=None, last_n=None, run_kind="prod"):
    """Aggregate execution metrics across runs, scenarios, and steps (SQL JOIN, p50, run_kind isolation)."""
    schema_version = conn.execute("PRAGMA user_version").fetchone()[0]
    empty = {
        "view": "scenario-stats",
        "schema_version": schema_version,
        "run_kind": run_kind,
        "total_runs": 0,
        "by_status": {},
        "completion_rate": None,
        "abort_rate": None,
        "first_pass_rate": None,
        "agent_active_p50_sec": None,
        "human_wait_p50_sec": None,
        "per_scenario": [],
        "per_step": [],
    }
    if not scenario_registry.has_scenario_tables(conn):
        return empty
    if project_id is not None:
        api.require_project(conn, project_id)
    clauses, params = [], []
    if scenario_id is not None:
        clauses.append("r.scenario_id = ?")
        params.append(scenario_id)
    if project_id is not None:
        clauses.append("r.project_id = ?")
        params.append(project_id)
    if version is not None:
        clauses.append("r.scenario_version = ?")
        params.append(int(version))
    if run_kind and run_kind != "all":
        clauses.append("r.run_kind = ?")
        params.append(run_kind)
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    limit_sql = ""
    run_params = list(params)
    if last_n is not None and int(last_n) > 0:
        limit_sql = " LIMIT ?"
        run_params.append(int(last_n))
    run_rows = conn.execute(
        "SELECT r.id, r.scenario_id, r.scenario_version, r.project_id, r.status, r.created_at, r.meta_json, "
        "r.run_kind, r.parent_run_id, r.fork_from "
        "FROM scenario_runs r"
        + where + " ORDER BY r.created_at DESC, r.id DESC" + limit_sql,
        run_params,
    ).fetchall()
    if not run_rows:
        return empty

    selected_id_list = [r["id"] for r in run_rows]
    selected_ids = set(selected_id_list)
    run_scenario = {r["id"]: r["scenario_id"] for r in run_rows}
    run_meta = {r["id"]: decode_run_meta(r) for r in run_rows}
    runs_by_id = {r["id"]: r for r in run_rows}
    forks = {r["id"]: _fork_activity(conn, r, run_meta[r["id"]]) for r in run_rows if r["parent_run_id"]}
    legacy_events = {rid: [] for rid, meta in run_meta.items() if "failed_retries" not in meta}

    # Chunk IN(...) queries to stay well below SQLITE_MAX_VARIABLE_NUMBER (999) and avoid scanning unselected history.
    step_rows = []
    ev_rows = []
    for offset in range(0, len(selected_id_list), 500):
        chunk = selected_id_list[offset:offset + 500]
        ph = ",".join("?" for _ in chunk)
        step_rows.extend(conn.execute(
            "SELECT run_id, step_key, step_id, type, executor_role, status, attempts, rejections, reason, started_at, finished_at "
            f"FROM scenario_steps WHERE run_id IN ({ph})",
            chunk,
        ).fetchall())
        ev_rows.extend(conn.execute(
            "SELECT run_id, step_key, detail_json "
            f"FROM scenario_events WHERE run_id IN ({ph}) AND action = 'step_failed'",
            chunk,
        ).fetchall())
        old_ids = [rid for rid in chunk if rid in legacy_events]
        if old_ids:
            marks = ",".join("?" for _ in old_ids)
            for rid, action, key in conn.execute(
                f"SELECT run_id, action, step_key FROM scenario_events WHERE run_id IN ({marks}) "
                "AND action IN ('run_started', 'step_failed', 'retried') ORDER BY run_id, id", old_ids,
            ):
                legacy_events[rid].append((action, key))

    by_status = {}
    scn_buckets = {}
    run_rejections = {rid: 0 for rid in selected_ids}
    steps_by_run = {rid: [] for rid in selected_ids}
    run_agent_sec = {rid: 0.0 for rid in selected_ids}
    run_human_sec = {rid: 0.0 for rid in selected_ids}
    run_has_agent = set()
    run_has_human = set()
    step_buckets = {}
    step_failed_ev_keys = set()
    local_rows = []

    for sr in step_rows:
        rid = sr["run_id"]
        run_rejections[rid] = run_rejections.get(rid, 0) + int(sr["rejections"] or 0)
        steps_by_run[rid].append(sr)
        work = _step_work(conn, sr, runs_by_id[rid], forks.get(rid))
        if work is None:
            continue
        rejections, started_at, rejections_incomplete = work
        if sr["status"] in ("pending", "ready") and started_at is None:
            continue
        local_rows.append(sr)
        sid = sr["step_id"]
        sc_id = run_scenario[rid]
        sb = step_buckets.setdefault((sc_id, sid), {
            "scenario_id": sc_id, "step_id": sid, "type": sr["type"], "executions": 0, "done": 0, "failed": 0,
            "skipped": 0, "blocked": 0, "rejections": 0, "_durs": [], "_reasons": {},
        })
        sb["executions"] += 1
        st = sr["status"]
        if st in ("done", "failed", "skipped", "blocked"):
            sb[st] += 1
        sb["rejections"] += rejections
        if rejections_incomplete:
            sb["rejections_incomplete"] = True
        dur = _duration_sec(started_at, sr["finished_at"])
        if dur is not None:
            sb["_durs"].append(dur)
            role = sr["executor_role"]
            if role == "human":
                run_human_sec[rid] = run_human_sec.get(rid, 0.0) + dur
                run_has_human.add(rid)
            elif role == "agent":
                run_agent_sec[rid] = run_agent_sec.get(rid, 0.0) + dur
                run_has_agent.add(rid)

    # Collect step_failed reasons from scenario_events once (survives retries, avoids double-counting).
    for ev in ev_rows:
        rid = ev["run_id"]
        sc_id = run_scenario.get(rid)
        sk = (ev["step_key"] or "").split(".", 1)[0]
        bucket = step_buckets.get((sc_id, sk))
        if bucket is None:
            continue
        try:
            det = json.loads(ev["detail_json"] or "{}")
        except (ValueError, TypeError):
            continue
        reason = det.get("reason")
        if reason:
            step_failed_ev_keys.add((rid, ev["step_key"]))
            key = str(reason)[:120]
            bucket["_reasons"][key] = bucket["_reasons"].get(key, 0) + 1

    # Add blocked reasons (and fallback failed reasons only when no step_failed event recorded a reason).
    for sr in local_rows:
        st = sr["status"]
        if not sr["reason"]:
            continue
        if st == "blocked" or (st == "failed" and (sr["run_id"], sr["step_key"]) not in step_failed_ev_keys):
            bucket = step_buckets[(run_scenario[sr["run_id"]], sr["step_id"])]
            key = str(sr["reason"])[:120]
            bucket["_reasons"][key] = bucket["_reasons"].get(key, 0) + 1

    terminal = 0
    done_total = 0
    cancelled_total = 0
    first_pass_done = 0
    done_agent_durs = []
    done_human_durs = []
    for r in run_rows:
        st = r["status"]
        by_status[st] = by_status.get(st, 0) + 1
        sc = scn_buckets.setdefault(r["scenario_id"], {
            "scenario_id": r["scenario_id"], "total": 0, "done": 0, "failed": 0,
            "active": 0, "cancelled": 0, "_durs": [],
        })
        sc["total"] += 1
        if st == "done":
            sc["done"] += 1
            done_total += 1
            terminal += 1
            meta = run_meta[r["id"]]
            steps = steps_by_run[r["id"]]
            retries = failed_retry_counts(conn, r["id"], meta, steps, events=legacy_events.get(r["id"]))
            if not run_rejections[r["id"]] and not retries:
                first_pass_done += 1
            completed_at = meta.get("completed_at")
            if completed_at is None:
                # Legacy completed runs retain the scheduler's UTC timestamps on terminal steps.
                completed_at = max((s["finished_at"] for s in steps if s["finished_at"]), default=None)
            dur = _duration_sec(r["created_at"], completed_at)
            if dur is not None:
                sc["_durs"].append(dur)
            if r["id"] in run_has_agent:
                done_agent_durs.append(run_agent_sec[r["id"]])
            if r["id"] in run_has_human:
                done_human_durs.append(run_human_sec[r["id"]])
        elif st == "failed":
            sc["failed"] += 1
            terminal += 1
        elif st == "cancelled":
            sc["cancelled"] += 1
            cancelled_total += 1
            terminal += 1
        else:
            sc["active"] += 1

    per_scenario = []
    for sc in sorted(scn_buckets.values(), key=lambda x: (-x["total"], x["scenario_id"])):
        durs = sc.pop("_durs")
        sc["avg_duration_sec"] = round(sum(durs) / len(durs), 2) if durs else None
        sc["p50_duration_sec"] = _median(durs)
        per_scenario.append(sc)

    per_step = []
    for sb in sorted(step_buckets.values(), key=lambda x: (-(x["failed"] + x["rejections"]), -x["executions"], x["scenario_id"], x["step_id"])):
        durs = sb.pop("_durs")
        reasons = sb.pop("_reasons")
        sb["avg_duration_sec"] = round(sum(durs) / len(durs), 2) if durs else None
        sb["p50_duration_sec"] = _median(durs)
        sb["top_failure_reasons"] = [
            {"reason": k, "count": v}
            for k, v in sorted(reasons.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
        ]
        per_step.append(sb)

    return {
        "view": "scenario-stats",
        "schema_version": schema_version,
        "run_kind": run_kind,
        "total_runs": len(run_rows),
        "by_status": by_status,
        "completion_rate": round(done_total / terminal, 4) if terminal else None,
        "abort_rate": round(cancelled_total / terminal, 4) if terminal else None,
        "first_pass_rate": round(first_pass_done / done_total, 4) if done_total else None,
        "agent_active_p50_sec": _median(done_agent_durs),
        "human_wait_p50_sec": _median(done_human_durs),
        "per_scenario": per_scenario,
        "per_step": per_step[:30],
        **({"rejections_incomplete": True} if any(s.get("rejections_incomplete") for s in per_step) else {}),
    }
