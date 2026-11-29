#!/usr/bin/env python3
"""Measure ranked recall on a bilingual synthetic corpus, per query class and split.

This is a measurement, not an acceptance gate (see evaluate_recall.py for that):
lexical recall is expected to miss paraphrase and cross-lingual questions. The
same fixture and harness compare retrieval modes; --compare reports paired
differences and fails when a guard class (exact IDs, scope, state, dense
neighbours, graph evidence) regresses.
"""

import argparse
import hashlib
from importlib.resources import files
import json
import math
import os
from pathlib import Path
import random
import re
import shlex
import statistics
import subprocess
import sys
import tempfile
import time


HERE = Path(__file__).resolve().parent
GROUPS = {"exact": "guard", "scope": "guard", "state": "guard", "dense": "guard", "graph": "guard",
          "morphology": "lexical_variation", "paraphrase": "semantic", "cross_lingual": "semantic",
          "long_text": "long_text", "no_answer": "no_answer"}
NO_SHARED_STEMS = {"paraphrase", "cross_lingual"}
SPLITS = ("dev", "holdout")
LANGS = {"ru", "en", "id"}
CASE_FIELDS = {"id", "class", "split", "lang", "query", "project", "expected_refs", "expected_first",
               "excluded_refs", "acceptable_refs", "expected_no_match", "include_hypotheses",
               "include_superseded"}
TOP_K = 8
DEPTH = 30
STEM_CHARS = 5
BOOTSTRAP_SAMPLES = 1000
SEED = "richi-semantic-recall"
LIMITATIONS = [
    "Synthetic corpus of about sixty cards; absolute scores do not estimate production recall.",
    "The holdout split is public: it stays meaningful only if nobody tunes on it.",
    "Latency includes a fresh CLI process per query and is not an engine benchmark.",
    "Sources are fictional example.test references; nothing is fetched.",
    "Each run seeds an explicit disposable database and never reads the user's memory.",
]


def cli(database, *args, payload=None, timeout=30):
    """Run as a terminal inside the disposable store's own home and registry."""
    home = database.parent / "home"
    environment = {key: value for key, value in os.environ.items()
                   if not key.startswith("RICHI_") and key not in {
                       "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CODEX_HOME", "CLAUDECODE", "CLAUDE_CONFIG_DIR",
                       "CURSOR_AGENT", "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_APP_DATA_DIR",
                   }}
    environment.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"),
                       XDG_DATA_HOME=str(home / ".local" / "share"))
    result = subprocess.run(
        [sys.executable, "-B", "-m", "richi", "--config", str(database.parent / "config.json"),
         "--db", str(database), *args],
        input=None if payload is None else json.dumps(payload, ensure_ascii=False),
        capture_output=True, text=True, encoding="utf-8", timeout=timeout,
        env=environment,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or "Richi returned an error")
    return result.stdout, json.loads(result.stdout)


def expand(document):
    """Fill fixture defaults so cards stay readable; payloads match `put` exactly."""
    defaults = document.get("defaults", {})
    base = defaults.get("source_base", "https://example.test/semantic/")

    def fill(record, family):
        record = dict(record)
        record.setdefault("knowledge_state", defaults.get("knowledge_state", "confirmed"))
        record.setdefault("verified_at", defaults.get("verified_at"))
        record.setdefault("sources", [{"reference": base + family + "/" + record["id"], "type": "synthetic"}])
        return record

    return {
        "project": [dict(row, source=row.get("source", "Synthetic semantic recall fixture"))
                    for row in document.get("project", [])],
        "entry": [fill(row, "entry") for row in document.get("entry", [])],
        "entity": [fill(row, "entity") for row in document.get("entity", [])],
        "edge": [fill(row, "edge") for row in document.get("edge", [])],
    }


def stems(text):
    """Crude shared-word detector for fixture labels, independent of recall scoring."""
    from richi import recall

    result = set()
    for token in recall.WORDS.findall(recall.normalize(text)):
        for part in re.split(r"[-_.:/]", token):
            if len(part) >= 3 and part not in recall.STOPWORDS:
                result.add(part[:STEM_CHARS])
    return result


def card_stems(record):
    texts = [record["id"], record["title"], record["summary"], record.get("jira_key") or ""]
    texts += record.get("aliases", []) + record.get("tags", [])
    return set().union(*(stems(text) for text in texts))


def shared_stems(query_stems, record_stems):
    """Recall matches query terms as word prefixes, so a short query stem inside a card stem counts.

    The reverse direction (pool/pooling) also counts from four characters, so that
    a three-letter card word such as "раз" does not flag "размер".
    """
    return sorted(query for query in query_stems
                  if any(card.startswith(query) or (len(card) >= 4 and query.startswith(card))
                         for card in record_stems))


def validate(document):
    """Return the expanded catalog by ref, or raise ValueError listing every problem."""
    seeds = expand(document)
    catalog = {family + ":" + row["id"]: row for family in ("entry", "entity") for row in seeds[family]}
    projects = {row["id"] for row in seeds["project"]}
    cases = document.get("cases", [])
    problems = []
    if not cases:
        problems.append("Provide at least one case")
    seen = set()
    for index, case in enumerate(cases):
        name = str(case.get("id", "#" + str(index)))

        def problem(message):
            problems.append(name + ": " + message)

        if name in seen:
            problem("duplicate case id")
        seen.add(name)
        if set(case) - CASE_FIELDS:
            problem("unknown fields " + ", ".join(sorted(set(case) - CASE_FIELDS)))
        if case.get("class") not in GROUPS:
            problem("class must be one of " + ", ".join(sorted(GROUPS)))
        if case.get("split") not in SPLITS:
            problem("split must be dev or holdout")
        if case.get("lang") not in LANGS:
            problem("lang must be one of " + ", ".join(sorted(LANGS)))
        query = case.get("query")
        if not isinstance(query, str) or not query.strip() or len(query) > 2000:
            problem("query must be a nonempty string of at most 2000 characters")
            continue
        expected = case.get("expected_refs", [])
        excluded = case.get("excluded_refs", [])
        acceptable = case.get("acceptable_refs", [])
        no_match = case.get("expected_no_match", False)
        if bool(expected) == bool(no_match):
            problem("specify expected_refs or expected_no_match, not both")
        for ref in expected + excluded + acceptable:
            if ref not in catalog:
                problem("unknown reference " + ref)
        for left, right, label in ((expected, excluded, "expected/excluded"),
                                   (expected, acceptable, "expected/acceptable"),
                                   (excluded, acceptable, "excluded/acceptable")):
            if set(left) & set(right):
                problem(label + " overlap: " + ", ".join(sorted(set(left) & set(right))))
        if no_match and acceptable:
            problem("a no-answer case cannot list acceptable results")
        first = case.get("expected_first")
        if first is not None and first not in expected:
            problem("expected_first must be an expected reference")
        if case.get("project") is not None and case["project"] not in projects:
            problem("unknown project " + str(case["project"]))
        for flag in ("include_hypotheses", "include_superseded", "expected_no_match"):
            if flag in case and not isinstance(case[flag], bool):
                problem(flag + " must be a boolean")
        kind = case.get("class")
        if kind in {"exact", "scope", "dense", "graph"} and not first:
            problem(kind + " cases require expected_first")
        if kind == "scope" and not case.get("project"):
            problem("scope cases require a project")
        if kind == "no_answer" and not no_match:
            problem("no_answer cases require expected_no_match")
        if kind in NO_SHARED_STEMS:
            query_stems = stems(query)
            for ref in expected:
                if ref in catalog:
                    shared = shared_stems(query_stems, card_stems(catalog[ref]))
                    if shared:
                        problem("shares words with " + ref + ": " + ", ".join(shared))
    if problems:
        raise ValueError("Invalid fixture:\n" + "\n".join(problems))
    return catalog


def recall_command(case, extra):
    command = ["recall", case["query"]]
    if case.get("project"):
        command += ["--project", case["project"]]
    if case.get("include_hypotheses"):
        command.append("--include-hypotheses")
    if case.get("include_superseded"):
        command.append("--include-superseded")
    return command + list(extra)


def score(case, top, deep, no_match, weak=(), semantic=()):
    """Per-case metrics. Acceptable refs are neutral: removed before ranking.

    Weak candidates are labelled non-answers, so they never count as results or
    false positives; they are measured separately.
    """
    acceptable = set(case.get("acceptable_refs", []))
    result = {"excluded_returned": sorted(set(case.get("excluded_refs", [])) & set(top))}
    if case.get("expected_no_match"):
        result["false_positive"] = not no_match
        result["weak_output"] = bool(weak)
        result["semantic_output"] = bool(semantic)
        return result
    relevant = set(case["expected_refs"])
    result["weak_hit_at_3"] = bool(relevant & set(weak[:3]))
    # Candidates are unverified leads: measured apart from results. The first five
    # keep the comparison with runtimes that showed five; newer ones show eight.
    result["semantic_hit_at_5"] = bool(relevant & set(semantic[:5]))
    result["reachable_at_8_plus_5"] = bool(relevant & (set(top) | set(semantic[:5])))
    result["candidate_hit_at_8"] = bool(relevant & set(semantic[:8]))
    result["reachable_at_8_plus_8"] = bool(relevant & (set(top) | set(semantic[:8])))
    ranked = [ref for ref in top if ref not in acceptable]
    positions = [index for index, ref in enumerate(ranked) if ref in relevant]
    first = case.get("expected_first")
    ideal = sum(1 / math.log2(index + 2) for index in range(min(len(relevant), TOP_K)))
    result.update(
        rank=positions[0] + 1 if positions else None,
        hit_at_1=bool(ranked) and (ranked[0] == first if first else ranked[0] in relevant),
        reciprocal_rank=1 / (positions[0] + 1) if positions else 0.0,
        recall_at_8=len(relevant & set(ranked)) / len(relevant),
        all_at_8=relevant <= set(ranked),
        ndcg_at_8=sum(1 / math.log2(index + 2) for index in positions) / ideal,
        recall_at_30=len(relevant & set(deep)) / len(relevant),
    )
    return result


def wilson(successes, total, z=1.96):
    if not total:
        return None
    rate = successes / total
    centre = (rate + z * z / (2 * total)) / (1 + z * z / total)
    margin = z * math.sqrt(rate * (1 - rate) / total + z * z / (4 * total * total)) / (1 + z * z / total)
    return [round(max(0.0, centre - margin), 4), round(min(1.0, centre + margin), 4)]


def bootstrap(values, key):
    """Deterministic percentile interval for a mean; the seed depends only on key."""
    if len(values) < 2:
        return None
    generator = random.Random(SEED + ":" + key)
    means = sorted(sum(generator.choice(values) for _ in values) / len(values)
                   for _ in range(BOOTSTRAP_SAMPLES))
    return [round(means[int(0.025 * len(means))], 4), round(means[int(0.975 * len(means)) - 1], 4)]


def rate(rows, field):
    hits = sum(bool(row.get(field)) for row in rows)
    return {"value": round(hits / len(rows), 4), "count": hits, "ci95": wilson(hits, len(rows))}


def mean(rows, field):
    return round(sum(row[field] for row in rows) / len(rows), 4)


def metrics(rows, key):
    answerable = [row for row in rows if "reciprocal_rank" in row]
    abstain = [row for row in rows if "false_positive" in row]
    result = {"cases": len(rows), "excluded_violations": sum(bool(row["excluded_returned"]) for row in rows)}
    if answerable:
        mrr = [row["reciprocal_rank"] for row in answerable]
        result["answerable"] = {
            "cases": len(answerable), "hit_at_1": rate(answerable, "hit_at_1"),
            "mrr_at_8": {"value": round(sum(mrr) / len(mrr), 4), "ci95": bootstrap(mrr, key)},
            "recall_at_8": mean(answerable, "recall_at_8"), "all_at_8": rate(answerable, "all_at_8"),
            "ndcg_at_8": mean(answerable, "ndcg_at_8"), "recall_at_30": mean(answerable, "recall_at_30"),
            "weak_hit_at_3": rate(answerable, "weak_hit_at_3"),
            "semantic_hit_at_5": rate(answerable, "semantic_hit_at_5"),
            "reachable_at_8_plus_5": rate(answerable, "reachable_at_8_plus_5"),
            "candidate_hit_at_8": rate(answerable, "candidate_hit_at_8"),
            "reachable_at_8_plus_8": rate(answerable, "reachable_at_8_plus_8"),
        }
    if abstain:
        result["no_answer"] = {"cases": len(abstain), "false_positive": rate(abstain, "false_positive"),
                               "weak_output": rate(abstain, "weak_output"),
                               "semantic_output": rate(abstain, "semantic_output")}
    return result


def summarize(rows):
    scored = [row for row in rows if not row.get("error")]
    summary = {}
    for split in SPLITS + ("all",):
        subset = [row for row in scored if split == "all" or row["split"] == split]
        if not subset:
            continue
        part = {"overall": metrics(subset, split), "groups": {}, "classes": {}}
        for group in sorted(set(GROUPS.values())):
            chosen = [row for row in subset if GROUPS[row["class"]] == group]
            if chosen:
                part["groups"][group] = metrics(chosen, split + ":" + group)
        for kind in sorted(GROUPS):
            chosen = [row for row in subset if row["class"] == kind]
            if chosen:
                part["classes"][kind] = metrics(chosen, split + ":" + kind)
        summary[split] = part
    return summary


def percentile(values, fraction):
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(math.ceil(fraction * len(ordered))) - 1)], 2)


def load_case_args(path, document):
    """Optional {case_id: [recall arguments]} file, e.g. agent-supplied query variants."""
    if path is None:
        return {}
    value = json.loads(path.read_text(encoding="utf-8"))
    known = {case["id"] for case in document["cases"]}
    if not isinstance(value, dict) or not all(
            isinstance(items, list) and all(isinstance(item, str) for item in items) for items in value.values()):
        raise ValueError("--case-args must map case IDs to lists of strings")
    unknown = sorted(set(value) - known)
    if unknown:
        raise ValueError("--case-args names unknown cases: " + ", ".join(unknown[:10]))
    return value


def signals(response):
    """Calibration signals Richi reports itself: lexical coverage of results and weak candidates."""
    found = {}
    for item in response.get("results", []):
        for reason in item.get("match_reasons", []):
            if reason.startswith("coverage:"):
                found[item["ref"]] = float(reason.partition(":")[2])
    for item in response.get("weak_candidates", []):
        if "coverage" in item:
            found[item["ref"]] = item["coverage"]
    return found


def run(args):
    fixture_bytes = args.cases.read_bytes()
    document = json.loads(fixture_bytes)
    validate(document)
    seeds = expand(document)
    cases = [case for case in document["cases"] if args.split == "all" or case["split"] == args.split]
    if not cases:
        raise ValueError("No cases in split " + args.split)
    extra = shlex.split(args.recall_args)
    per_case = load_case_args(args.case_args, document)
    code = {name: hashlib.sha256(files("richi").joinpath(name).read_bytes()).hexdigest()
            for name in ("memory.py", "recall.py", "search_index.py", "compact.py", "stemming.py", "semantic_index.py")
            if files("richi").joinpath(name).is_file()}
    rows, methods = [], set()
    with tempfile.TemporaryDirectory(prefix="richi-semantic-eval-") as temporary:
        database = Path(temporary) / "synthetic.sqlite3"
        (database.parent / "config.json").write_text("{}\n", encoding="utf-8")
        cli(database, "init", timeout=args.timeout)
        for family in ("project", "entry", "entity", "edge"):
            if seeds[family]:
                cli(database, family, "upsert" if family == "project" else "put", "--json", "-",
                    payload=seeds[family], timeout=args.timeout)
        for command in args.prepare:
            cli(database, *shlex.split(command), timeout=args.timeout)
        before = database.read_bytes()
        for case in cases:
            row = {key: case.get(key) for key in ("id", "class", "split", "lang", "query")}
            command = recall_command(case, extra + per_case.get(case["id"], []))
            try:
                started = time.monotonic()
                _, ordinary = cli(database, *command, "--limit", str(TOP_K), "--max-chars", str(args.max_chars),
                                  timeout=args.timeout)
                row["elapsed_ms"] = round((time.monotonic() - started) * 1000, 2)
                top = [item["ref"] for item in ordinary["results"]]
                deep = top
                if not case.get("expected_no_match"):
                    _, response = cli(database, *command, "--limit", str(DEPTH), "--max-chars", "100000",
                                      timeout=args.timeout)
                    deep = [item["ref"] for item in response["results"]]
                selection = ordinary.get("selection", {})
                methods.add((selection.get("method"), selection.get("search_backend")))
                weak = [item["ref"] for item in ordinary.get("weak_candidates", [])]
                # "candidates" holds leads by meaning and by other formulations; older runtimes call the tier semantic_candidates.
                semantic = [item["ref"] for item in ordinary.get("candidates", ordinary.get("semantic_candidates", []))]
                row.update(returned_refs=top, no_match=ordinary.get("no_match"), weak_refs=weak, semantic_refs=semantic,
                           semantic_status=ordinary.get("selection", {}).get("semantic", {}).get("status"),
                           budget_omitted_results=ordinary.get("budget", {}).get("omitted_results", 0),
                           signals=signals(ordinary))
                row.update(score(case, top, deep, ordinary.get("no_match"), weak, semantic))
            except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
                row["error"] = str(exc)
            rows.append(row)
        unchanged = database.read_bytes() == before
    elapsed = [row["elapsed_ms"] for row in rows if "elapsed_ms" in row]
    report = {
        "schema_version": 1, "fixture_sha256": hashlib.sha256(fixture_bytes).hexdigest(),
        "code_sha256": code, "recall_args": extra, "prepare": list(args.prepare), "split": args.split,
        "case_args_sha256": hashlib.sha256(args.case_args.read_bytes()).hexdigest() if args.case_args else None,
        "observed_selection": [{"method": method, "search_backend": backend} for method, backend in sorted(methods, key=str)],
        "database_unchanged_by_recall": unchanged, "errors": sum(bool(row.get("error")) for row in rows),
        "latency_ms": {"p50": percentile(elapsed, 0.5), "p95": percentile(elapsed, 0.95)} if elapsed else None,
        "summary": summarize(rows), "cases": rows, "limitations": LIMITATIONS,
    }
    return report, 0 if unchanged and not report["errors"] else 1


GUARD_CHECKS = (("hit_at_1", "lost first result"), ("all_at_8", "lost a required result"))


def paired(old_rows, new_rows, key):
    pairs = [(old["reciprocal_rank"], new["reciprocal_rank"]) for old, new in zip(old_rows, new_rows)
             if "reciprocal_rank" in old and "reciprocal_rank" in new]
    result = {"cases": len(old_rows)}
    if pairs:
        deltas = [new - old for old, new in pairs]
        result["mrr_delta"] = {"value": round(sum(deltas) / len(deltas), 4), "ci95": bootstrap(deltas, key),
                               "improved": sum(delta > 0 for delta in deltas),
                               "worsened": sum(delta < 0 for delta in deltas)}
    abstain = [(old["false_positive"], new["false_positive"]) for old, new in zip(old_rows, new_rows)
               if "false_positive" in old and "false_positive" in new]
    if abstain:
        result["false_positive_delta"] = {"new": sum(new and not old for old, new in abstain),
                                          "fixed": sum(old and not new for old, new in abstain)}
    return result


def compare(base, new):
    if base.get("fixture_sha256") != new.get("fixture_sha256"):
        raise ValueError("Reports were produced from different fixtures")
    old_by_id = {row["id"]: row for row in base["cases"]}
    new_by_id = {row["id"]: row for row in new["cases"]}
    if set(old_by_id) != set(new_by_id):
        raise ValueError("Reports cover different cases; rerun both with the same split")
    if any(row.get("error") for row in base["cases"] + new["cases"]):
        raise ValueError("A report contains failed cases; rerun it before comparing")
    ids = sorted(old_by_id)
    regressions = []
    for case_id in ids:
        old, current = old_by_id[case_id], new_by_id[case_id]
        if GROUPS[old["class"]] != "guard":
            continue
        reasons = [label for field, label in GUARD_CHECKS if old.get(field) and not current.get(field)]
        if set(current["excluded_returned"]) - set(old["excluded_returned"]):
            reasons.append("returned an excluded result")
        if current.get("false_positive") and not old.get("false_positive"):
            reasons.append("stopped abstaining")
        if reasons:
            regressions.append({"id": case_id, "class": old["class"], "split": old["split"], "reasons": reasons})
    result = {"schema_version": 1, "fixture_sha256": base["fixture_sha256"],
              "base": {"recall_args": base["recall_args"], "code_sha256": base["code_sha256"]},
              "new": {"recall_args": new["recall_args"], "code_sha256": new["code_sha256"]},
              "guard_regressions": regressions, "splits": {}}
    for split in SPLITS + ("all",):
        chosen = [case_id for case_id in ids if split == "all" or old_by_id[case_id]["split"] == split]
        if not chosen:
            continue
        part = {"overall": paired([old_by_id[i] for i in chosen], [new_by_id[i] for i in chosen], split),
                "groups": {}, "classes": {}}
        for label, name_of in (("groups", lambda kind: GROUPS[kind]), ("classes", lambda kind: kind)):
            for name in sorted({name_of(old_by_id[i]["class"]) for i in chosen}):
                subset = [i for i in chosen if name_of(old_by_id[i]["class"]) == name]
                part[label][name] = paired([old_by_id[i] for i in subset], [new_by_id[i] for i in subset],
                                           split + ":" + name)
        result["splits"][split] = part
    return result, 1 if regressions else 0


def summary_view(report):
    """Stdout for a private holdout: aggregates only, never case IDs or queries."""
    view = {key: value for key, value in report.items() if key not in {"cases", "guard_regressions"}}
    if "cases" in report and isinstance(report["cases"], list):
        view["cases"] = len(report["cases"])
    if "guard_regressions" in report:
        counts = {}
        for item in report["guard_regressions"]:
            counts[item["class"]] = counts.get(item["class"], 0) + 1
        view["guard_regressions"] = {"count": len(report["guard_regressions"]), "by_class": counts}
    return view


def write(report, output, summary_only=False):
    encoded = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if output:
        with output.open("x", encoding="utf-8") as handle:
            handle.write(encoded)
    print(json.dumps(summary_view(report), ensure_ascii=False, indent=2) + "\n" if summary_only else encoded, end="")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", type=Path, default=HERE / "semantic_recall_cases.json")
    parser.add_argument("--split", choices=SPLITS + ("all",), default="all")
    parser.add_argument("--recall-args", default="", help="Extra recall arguments, e.g. --recall-args='--mode hybrid'")
    parser.add_argument("--prepare", action="append", default=[],
                        help="Richi command run once after seeding, before the snapshot (repeatable)")
    parser.add_argument("--max-chars", type=int, default=16000)
    parser.add_argument("--timeout", type=float, default=30)
    parser.add_argument("--validate-only", action="store_true", help="Check fixture labels and print case counts")
    parser.add_argument("--compare", nargs=2, type=Path, metavar=("BASE", "NEW"),
                        help="Paired comparison of two reports; exits 1 on guard regressions")
    parser.add_argument("--case-args", type=Path,
                        help="JSON object mapping case IDs to extra recall arguments for that case only")
    parser.add_argument("--summary-only", action="store_true",
                        help="Print aggregates only (for private holdouts); --output still receives the full report")
    parser.add_argument("--output", type=Path, help="Optional new JSON report; existing files are never overwritten")
    args = parser.parse_args(argv)
    if args.max_chars < 2000 or args.timeout <= 0:
        parser.error("Use max-chars >= 2000 and a positive timeout")
    try:
        if args.output and args.output.exists():
            raise ValueError("Refusing to overwrite an existing report")
        if args.compare:
            base, new = (json.loads(path.read_text(encoding="utf-8")) for path in args.compare)
            report, status = compare(base, new)
        elif args.validate_only:
            document = json.loads(args.cases.read_bytes())
            validate(document)
            counts = {}
            for case in document["cases"]:
                counts.setdefault(case["class"], {"dev": 0, "holdout": 0})[case["split"]] += 1
            report, status = {"valid": True, "cases": len(document["cases"]), "classes": counts}, 0
        else:
            report, status = run(args)
        write(report, args.output, args.summary_only)
        return status
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
