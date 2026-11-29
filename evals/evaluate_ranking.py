#!/usr/bin/env python3
"""Compare installed Richi runtimes on identical, disposable public ranking cases."""
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile

from evaluate_recall import HERE, validate


K = 5
COMPACT_ACCEPTANCE = "ranking_compact_brief_cases.json"
SUITES = {
    "recall_cases.json": [("recall", 16000), ("brief", 4000), ("brief", 16000)],
    "recall_issue_key_cases.json": [("recall", 16000)],
    "recall_technical_token_cases.json": [("recall", 16000)],
    "ranking_brief_cases.json": [("brief", 4000), ("brief", 16000)],
    COMPACT_ACCEPTANCE: [("brief", 8000)],
}
METRICS = ("recall_at_5", "reciprocal_rank_at_5", "ndcg_at_5")


class UnsupportedCompactFlag(ValueError):
    """The pre-compact Richi parser rejected the global flag."""


def cli(database, *args, payload=None, timeout=30, python=sys.executable):
    """Run an installed CLI with this fixture's database, configuration and home."""
    home = database.parent / "home"
    env = {key: value for key, value in os.environ.items()
           if not key.startswith(("RICHI_", "PYTHON")) and key not in
           {"CODEX_THREAD_ID", "CURSOR_AGENT", "CLAUDECODE", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "ZDOTDIR",
            "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_APP_DATA_DIR"}}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
               XDG_DATA_HOME=str(home / ".local" / "share"))
    result = subprocess.run(
        [str(python), "-I", "-B", "-m", "richi", "--config", str(database.parent / "config.json"),
         "--db", str(database), *args],
        input=None if payload is None else json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", timeout=timeout, env=env,
    )
    if result.returncode:
        # The runtime predating compact JSON emits this exact parser error on stderr.
        unsupported = "unrecognized arguments: --compact-json"
        if (args[:1] == ("--compact-json",) and result.returncode == 1
                and result.stderr.strip() == json.dumps({"error": unsupported})):
            raise UnsupportedCompactFlag(unsupported)
        raise ValueError(result.stderr.strip() or "Richi returned an error")
    return result.stdout, json.loads(result.stdout)


def seed(database, document, *, python=sys.executable, timeout=30):
    (database.parent / "config.json").write_text("{}\n", encoding="utf-8")
    cli(database, "init", timeout=timeout, python=python)
    for family in ("project", "entry", "entity", "edge"):
        if document.get(family):
            cli(database, family, "upsert" if family == "project" else "put", "--json", "-",
                payload=document[family], timeout=timeout, python=python)


def observe(database, python, case, catalog, command, budget, *, compact_json=False):
    args = [command, case["query"], "--max-chars", str(budget)]
    if compact_json:
        args.insert(0, "--compact-json")
    if command == "recall":
        args += ["--limit", "8"]
    if case.get("project"):
        args += ["--project", case["project"]]
    if case.get("include_hypotheses"):
        args.append("--include-hypotheses")
    raw, response = cli(database, *args, python=python)
    if compact_json and raw != json.dumps(response, ensure_ascii=False, separators=(",", ":")) + "\n":
        raise ValueError("Expected compact JSON output for " + case["id"])
    cards = response["results"]
    refs = [card["ref"] for card in cards]
    output_chars = len(raw)
    if output_chars > budget:
        raise ValueError("Serialized output exceeds budget for " + case["id"])
    declared_chars = response["budget"]["output_chars"]
    if type(declared_chars) is not int:
        raise ValueError("Expected an integer budget.output_chars for " + case["id"])
    if len(refs) != len(set(refs)):
        raise ValueError("Duplicate returned ref for " + case["id"])

    violations = []
    if declared_chars != output_chars:
        violations.append("incorrect declared output_chars")
    if case.get("expected_no_match"):
        if refs or response["no_match"] is not True:
            violations.append("expected explicit no-match and empty results")
    elif response["no_match"]:
        violations.append("unexpected no-match")
    for ref in case.get("excluded_refs", []):
        if ref in refs:
            violations.append("excluded result " + ref)
    if "expected_ambiguity" in case and case["expected_ambiguity"] != response.get("ambiguity", {}).get("detected", False):
        violations.append("incorrect ambiguity")
    for card in cards:
        ref = card["ref"]
        if (card.get("knowledge_state") != catalog[ref]["knowledge_state"]
                or card.get("work_state") != catalog[ref].get("work_state")):
            violations.append("incorrect state " + ref)
        if case.get("expected_recheck") and ref in case["expected_refs"] and not card.get("needs_recheck"):
            violations.append("missing recheck " + ref)
    excerpts = {card["ref"]: card["summary_excerpt"] for card in cards}
    evidence = {ref: phrase in excerpts.get(ref, "")
                for ref, phrase in case.get("evidence", {}).items()}
    width_limit = case.get("brief_max_cards") if command == "brief" else None
    return {"refs": refs, "width_ok": len(refs) <= width_limit if width_limit is not None else None,
            "retrieval_scores": {card["ref"]: card["retrieval_score"] for card in cards if "retrieval_score" in card},
            "positions": {ref: refs.index(ref) + 1 if ref in refs else None for ref in case.get("expected_refs", [])},
            "evidence": evidence, "violations": violations, "output_chars": output_chars,
            "declared_output_chars": declared_chars,
            "no_match": response["no_match"]}


def scores(positions):
    if not positions:
        return {}  # Negative queries are assessed by the explicit abstention contract.
    ranks = [rank for rank in positions.values() if rank is not None and rank <= K]
    dcg = sum(1 / math.log2(rank + 1) for rank in sorted(ranks))
    ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(K, len(positions)) + 1))
    return {"recall_at_5": len(ranks) / len(positions),
            "reciprocal_rank_at_5": 1 / min(ranks) if ranks else 0.0, "ndcg_at_5": dcg / ideal}


def compare(case, before, after):
    """Unordered relevant refs share a grade. An explicit primary has its own rank guard."""
    gains, losses = [], list(after["violations"])
    if before is None:
        if after["width_ok"] is False:
            losses.append("brief card limit")
        for ref, rank in after["positions"].items():
            if rank is None or rank > K:
                losses.append(f"missing from top {K}: {ref}")
        if case.get("expected_first") and after["positions"][case["expected_first"]] != 1:
            losses.append("expected primary at rank 1")
        losses.extend("missing evidence " + ref for ref, shown in after["evidence"].items() if not shown)
        return gains, losses
    if before["width_ok"] != after["width_ok"]:
        (gains if after["width_ok"] else losses).append("brief card limit")
    for metric, value in after["scores"].items():
        old = before["scores"][metric]
        if not math.isclose(value, old):
            (gains if value > old else losses).append(metric)
    for ref, rank in after["positions"].items():
        old_rank = before["positions"][ref]
        was_visible = old_rank is not None and old_rank <= K
        visible = rank is not None and rank <= K
        if visible != was_visible:
            (gains if visible else losses).append(f"top {K} coverage {ref}")
    primary = case.get("expected_first")
    if primary:
        old = min(before["positions"][primary] or K + 1, K + 1)
        new = min(after["positions"][primary] or K + 1, K + 1)
        if new != old:
            (gains if new < old else losses).append("primary rank")
    for ref, shown in after["evidence"].items():
        if before["evidence"][ref] != shown:
            (gains if shown else losses).append("evidence " + ref)
    gains.extend("fixed: " + violation for violation in before["violations"] if violation not in losses)
    return gains, losses


def evaluate(report, runtimes, fixtures):
    for filename, modes in SUITES.items():
        compact_json = filename == COMPACT_ACCEPTANCE
        data = (fixtures / filename).read_bytes()
        document = json.loads(data)
        catalog = validate(document)
        for case in document["cases"]:
            for ref, phrase in case.get("evidence", {}).items():
                if ref not in case.get("expected_refs", []) or not phrase or phrase not in catalog[ref]["summary"]:
                    raise ValueError("Invalid expected evidence in " + case["id"])
        report["fixtures"][filename] = hashlib.sha256(data).hexdigest()
        with tempfile.TemporaryDirectory(prefix="richi-ranking-") as temporary:
            stores = {}
            for arm, python in runtimes.items():
                home = Path(temporary) / arm
                home.mkdir()
                db = home / "fixture.sqlite3"
                seed(db, document, python=python)
                stores[arm] = db
                if "runtime" not in report["builds"][arm]:
                    runtime = cli(db, "config", "show", python=python)[1]["runtime"]
                    report["builds"][arm]["runtime"] = {key: runtime[key] for key in ("version", "identity", "mode")}
            if compact_json:
                if "baseline" in stores:
                    try:
                        cli(stores["baseline"], "--compact-json", "check", python=runtimes["baseline"])
                        report["compact_comparison"] = "Paired compact rankings and absolute candidate checks."
                    except UnsupportedCompactFlag as exc:
                        del stores["baseline"]
                        report["compact_comparison"] = f"Candidate-only compact checks. Baseline reported: {exc}."
                else:
                    report["compact_comparison"] = "Candidate-only compact checks for a bootstrap with no baseline."
            for command, budget in modes:
                for case in document["cases"]:
                    row = {"id": filename + "/" + case["id"], "query": case["query"], "command": command,
                           "budget": budget, "output_format": "compact" if compact_json else "pretty",
                           "primary": case.get("expected_first")}
                    for arm, db in stores.items():
                        seen = observe(db, runtimes[arm], case, catalog, command, budget, compact_json=compact_json)
                        seen["scores"] = scores(seen["positions"])
                        row[arm] = seen
                    baseline = row.get("baseline")
                    candidate = row["candidate"]
                    gains, losses = compare(case, baseline, candidate)
                    relative = [loss for loss in losses if loss not in baseline["violations"]] if baseline else []
                    if baseline is None:
                        acceptance = losses
                    elif compact_json:
                        _, acceptance = compare(case, None, candidate)
                    else:
                        acceptance = candidate["violations"]
                    row.update(gains=gains, losses=list(dict.fromkeys(losses + acceptance)),
                               relative_losses=relative, acceptance_failures=acceptance)
                    report["cases"].append(row)


def mode_label(row):
    label = f"{row['command']} / {row['budget']}"
    return label + " (compact JSON)" if row["output_format"] == "compact" else label


def summarize(report):
    groups = {}
    for row in report["cases"]:
        groups.setdefault(mode_label(row), []).append(row)
    result = {}
    for key, rows in groups.items():
        result[key] = {"cases": len(rows),
                       "positive": sum(bool(r["candidate"]["positions"]) for r in rows),
                       "improved": sum(bool(r["gains"]) for r in rows),
                       "regressed": sum(bool(r["relative_losses"]) for r in rows),
                       "acceptance_failed": sum(bool(r["acceptance_failures"]) for r in rows)}
        for arm in report["builds"]:
            if arm not in rows[0]:
                continue
            scored = [r[arm]["scores"] for r in rows if r[arm]["scores"]]
            arm_stats = {metric: statistics.mean(r[metric] for r in scored) for metric in METRICS} if scored else {}
            arm_stats["mean_output_chars"] = statistics.mean(r[arm]["output_chars"] for r in rows)
            arm_stats["mean_cards"] = statistics.mean(len(r[arm]["refs"]) for r in rows)
            negatives = [r[arm] for r in rows if not r[arm]["positions"]]
            arm_stats["abstained"] = sum(bool(r["no_match"] and not r["refs"]) for r in negatives)
            arm_stats["negative"] = len(negatives)
            arm_stats["evidence_observed"] = sum(sum(r[arm]["evidence"].values()) for r in rows)
            arm_stats["evidence_total"] = sum(len(r[arm]["evidence"]) for r in rows)
            result[key][arm] = arm_stats
    return result


def markdown(report):
    lines = ["# Richi ranking evaluation", "", f"**{report['status'].upper()}**", "",
             f"Candidate `{report['builds']['candidate']['revision']}`"]
    if "baseline" in report["builds"]:
        lines.extend(["", f"Baseline `{report['builds']['baseline']['revision']}` ({report['baseline_source']})"])
    else:
        lines.extend(["", "Candidate-only bootstrap. There is no baseline comparison."])
    if "compact_comparison" in report:
        lines.extend(["", report["compact_comparison"]])
    if report.get("error"):
        lines.extend(["", "Evaluation error", "", "    " + report["error"].replace("\n", "\n    ")])
    if report.get("fixture_set_sha256"):
        lines.extend(["", f"Fixture set SHA-256 `{report['fixture_set_sha256']}`"])
    lines.extend(["", "| Operation / budget | Build | Cases (positive) | Recall@5 | MRR@5 | nDCG@5 | Correct no-match | Evidence shown | Mean cards | Mean chars |",
                  "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"])
    for group, stats in report["summary"].items():
        for arm in report["builds"]:
            if arm not in stats:
                continue
            data = stats[arm]
            metrics = " | ".join(f"{data[m]:.3f}" if m in data else "—" for m in METRICS)
            lines.append(f"| {group} | {arm} | {stats['cases']} ({stats['positive']}) | {metrics} | "
                         f"{data['abstained']}/{data['negative']} | {data['evidence_observed']}/{data['evidence_total']} | "
                         f"{data['mean_cards']:.1f} | {data['mean_output_chars']:.0f} |")
    changes = [r for r in report["cases"] if r["gains"] or r["losses"]]
    lines += ["", "## Changes by question", ""]
    if changes:
        lines.extend(["| Case | Operation / budget | Changed positions | Cards | Gains | Regressions | Failed requirements |", "|---|---|---|---:|---|---|---|"])
        for r in changes:
            positions = []
            counts = str(len(r["candidate"]["refs"]))
            if "baseline" in r:
                counts = f"{len(r['baseline']['refs'])} → {counts}"
                for ref, rank in r["candidate"]["positions"].items():
                    previous = r["baseline"]["positions"][ref]
                    if rank != previous:
                        positions.append(f"`{ref}` {previous or '∅'} → {rank or '∅'}")
            lines.append(f"| {r['id']} | {mode_label(r)} | {', '.join(positions) or '—'} | {counts} | "
                         f"{', '.join(r['gains']) or '—'} | {', '.join(r['relative_losses']) or '—'} | "
                         f"{', '.join(r['acceptance_failures']) or '—'} |")
    else:
        if report["status"] == "error":
            lines.append("Comparison incomplete.")
        else:
            lines.append("No measured changes." if "baseline" in report["builds"] else "No paired comparison.")
    lines += ["", "The JSON artifact includes ranked refs, judged positions, evidence checks and fixture hashes.",
              "Paired comparisons use the candidate fixtures for both builds. Review changed expectations and removed cases independently.",
              "These synthetic scores measure retrieval and evidence visibility. Agent plans are evaluated separately.", ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate-python", type=Path, default=Path(sys.executable))
    parser.add_argument("--candidate-revision", default="local candidate")
    arm = parser.add_mutually_exclusive_group(required=True)
    arm.add_argument("--baseline-python", type=Path)
    arm.add_argument("--bootstrap", action="store_true", help="Record a candidate with no previous revision")
    parser.add_argument("--baseline-revision", default="local baseline")
    parser.add_argument("--baseline-source", default="specified installation")
    parser.add_argument("--output-dir", required=True, type=Path, help="New directory for JSON and Markdown reports")
    args = parser.parse_args(argv)
    args.output_dir.mkdir(parents=True, exist_ok=False)
    runtimes = {}
    if args.baseline_python:
        runtimes["baseline"] = args.baseline_python
    runtimes["candidate"] = args.candidate_python
    report = {"schema_version": 1, "status": "error", "baseline_source": None if args.bootstrap else args.baseline_source,
              "builds": {name: {"revision": getattr(args, name + "_revision")} for name in runtimes},
              "fixtures": {}, "cases": []}
    try:
        evaluate(report, runtimes, HERE)
        failures = [row for row in report["cases"] if row["losses"]]
        if failures:
            regressed = any(row["relative_losses"] for row in failures)
            report["status"] = "regression" if regressed else "failed"
        else:
            report["status"] = "bootstrap" if args.bootstrap else "passed"
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        report["error"] = str(exc)
    if len(report["fixtures"]) == len(SUITES):
        serialized = json.dumps(report["fixtures"], sort_keys=True, separators=(",", ":")).encode("ascii")
        report["fixture_set_sha256"] = hashlib.sha256(serialized).hexdigest()
    report["summary"] = summarize(report)
    (args.output_dir / "ranking.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (args.output_dir / "ranking.md").write_text(markdown(report), encoding="utf-8")
    print(f"Ranking evaluation {report['status']}; report: {args.output_dir}")
    return int(report["status"] not in {"passed", "bootstrap"})


if __name__ == "__main__":
    sys.exit(main())
