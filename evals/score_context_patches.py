#!/usr/bin/env python3
"""Pair SWE-ContextBench v2 grader reports against a frozen target roster."""

import argparse
from collections import Counter
import json
from pathlib import Path
import re


ARMS = ("baseline", "richi")
REPORT_FIELDS = {"schema_version", "total_instances", "submitted_instances", "completed_instances",
                 "resolved_instances", "unresolved_instances", "resolved_ids", "unresolved_ids"}


def ids(items):
    if not isinstance(items, list) or any(not isinstance(x, str) or not x for x in items):
        raise ValueError("Expected a list of nonempty IDs")
    if len(set(items)) != len(items):
        raise ValueError("Duplicate instance IDs")
    return set(items)


def outcomes(report, roster, submitted):
    if report.get("schema_version") != 2:
        raise ValueError("Expected official grader schema version 2")
    resolved = ids(report["resolved_ids"])
    unresolved = ids(report["unresolved_ids"])
    seen = resolved | unresolved
    if (resolved & unresolved or seen - roster or set(report) - REPORT_FIELDS != seen
            or report["resolved_instances"] != len(resolved) or report["unresolved_instances"] != len(unresolved)):
        raise ValueError("Official per-instance results disagree with the roster or totals")
    if (report["submitted_instances"] != len(seen) or report["completed_instances"] != len(seen)
            or type(report["total_instances"]) is not int or report["total_instances"] < len(seen)):
        raise ValueError("Unexpected official v2 instance counts")
    if submitted is not None and (submitted - roster or seen - submitted):
        raise ValueError("Submission IDs disagree with the roster or grader")
    result = {}
    for key in roster:
        if key in seen:
            row = report[key]
            if row.get("instance_id") != key or row.get("resolved") is not (key in resolved):
                raise ValueError("Official row disagrees with the result for " + key)
            error = row.get("error")
            if key in unresolved and error in ("Patch failed", "No patch"):
                result[key] = "invalid_patch"
            elif error or row.get("failure_type") == "verifier_setup_failed":
                # The upstream grader can include setup failures in unresolved_ids.
                if key in resolved:
                    raise ValueError("Resolved result contains grader errors")
                result[key] = "evaluation_error"
            else:
                result[key] = "resolved" if key in resolved else "unresolved"
        elif submitted is None:
            result[key] = "unknown"
        else:
            result[key] = "missing_grade" if key in submitted else "unsubmitted"
    return result


TEST_GROUPS = ("FAIL_TO_PASS", "PASS_TO_PASS")


def expected_tests(manifest, roster):
    groups = manifest.get("expected_tests")
    if not isinstance(groups, dict) or set(groups) != roster:
        raise ValueError("Strict scoring requires frozen expected_tests for the full roster")
    result = {}
    for key, row in groups.items():
        if Path(key).name != key or key in (".", "..") or not isinstance(row, dict) or set(row) != set(TEST_GROUPS):
            raise ValueError("Invalid instance or expected test groups for " + key)
        fix, regression = (ids(row[name]) for name in TEST_GROUPS)
        if not fix or fix & regression:
            raise ValueError("Expected a fix test and disjoint test groups for " + key)
        result[key] = dict(zip(TEST_GROUPS, (fix, regression)))
    return result


def parse_phases(lines, required):
    phases = {}
    for i, line in enumerate(lines):
        if line not in ("Tests BEFORE model patch", "Tests AFTER model patch"):
            continue
        phase = line.split()[1]
        if phase in phases or (phase == "AFTER" and "BEFORE" not in phases):
            raise ValueError("Repeated or out-of-order phase " + phase)
        if i + 2 >= len(lines) or lines[i + 1] != "=" * 60:
            raise ValueError("Incomplete phase header for " + phase)
        count = re.fullmatch(r"Collected (\d+) test\(s\)", lines[i + 2])
        if not count:
            raise ValueError("Missing collected count for " + phase)
        observations = {}
        for row in lines[i + 3:]:
            if not row.startswith("  "):
                break
            name, delimiter, status = row[2:].rpartition(": ")
            if not delimiter or not name or name in observations:
                raise ValueError("Malformed or duplicate observation in " + phase + ": " + row)
            observations[name] = status
        if len(observations) != int(count[1]):
            raise ValueError("Collected count disagrees with the test log in " + phase)
        phases[phase] = observations
    if set(phases) != set(required):
        raise ValueError("Expected test log sections: " + ", ".join(required))
    return phases


def observed_phases(path):
    return parse_phases(path.read_text(encoding="utf-8").splitlines(), ("BEFORE", "AFTER"))


def named_observations(phase, observations, groups):
    expected = sorted(groups["FAIL_TO_PASS"] | groups["PASS_TO_PASS"])
    named = {test: observations.get(test, "MISSING") for test in expected}
    missing = [f"{test} ({status})" for test, status in named.items()
               if status not in ("PASSED", "FAILED", "SKIPPED")]
    if missing:
        raise ValueError(phase + " missing or inconclusive: " + ", ".join(missing))
    return named


def check_test_evidence(path, groups, row):
    """Require both actual observations and agreement with the pinned Python grader."""
    if row.get("patch_applied") is not True:
        raise ValueError("No applied patch for a test verdict")
    if not path.is_file():
        raise ValueError("Missing test_output.txt")
    phases = observed_phases(path)
    before = named_observations("BEFORE", phases["BEFORE"], groups)
    after = named_observations("AFTER", phases["AFTER"], groups)
    if all(before[test] != "FAILED" for test in groups["FAIL_TO_PASS"]):
        raise ValueError("No expected FAIL_TO_PASS test failed before the patch")
    solved = True
    reported = row.get("tests_status")
    if not isinstance(reported, dict) or set(reported) != set(TEST_GROUPS):
        raise ValueError("Missing or invalid official test groups")
    for group, expected in groups.items():
        successes = {test for test in expected if after[test] == "PASSED"
                     or (group == "PASS_TO_PASS" and before[test] == after[test])}
        failures = expected - successes
        official = reported[group]
        if not isinstance(official, dict):
            raise ValueError("Invalid official " + group)
        if ids(official.get("success")) != successes or ids(official.get("failure")) != failures:
            raise ValueError("Recorded observations disagree with official " + group)
        if failures:
            solved = False
    if row["resolved"] != solved:
        raise ValueError("Recorded observations disagree with the official verdict")
    return before


def patch_failure(directory, groups):
    """Classify the official generic failure using receipts from this application step."""
    run = (directory / "run_instance.log").read_text(encoding="utf-8")
    codes = re.findall(r"^ERROR: Model patch failed to apply \(code ([0-9]+)\)$", run, re.MULTILINE)
    if len(codes) != 1:
        raise ValueError("Missing or ambiguous model patch application exit code")
    if codes[0] in ("125", "126", "127"):
        return "evaluation_error", None, "Container failed to run the patch command (exit " + codes[0] + ")"
    output = (directory / "test_output.txt").read_text(encoding="utf-8").splitlines()
    if (output.count("Applying model patch") != 1 or not output
            or output[-1] != "ERROR: Patch failed to apply"):
        raise ValueError("Missing or ambiguous model patch application section")
    start = output.index("Applying model patch")
    application = output[start + 1:-1]
    stages = [line for line in application if line.startswith("ENSURE_PATCH_STAGE=")]
    if stages or "ERROR: ensure_patch pipeline failed" in run:
        if stages != ["ENSURE_PATCH_STAGE=reset_before_model", "ENSURE_PATCH_STAGE=apply_model_patch"]:
            raise ValueError("Rejection cannot be attributed to the model patch in the ensure_patch pipeline")
        application = application[application.index(stages[-1]) + 1:]
    # Other git/runner errors can be caused by the checkout, filesystem or environment.
    rejection = r"error: (?:.+: patch does not apply|corrupt patch at line [0-9]+|No valid patches in input.*)"
    if codes[0] not in ("1", "128") or not any(re.fullmatch(rejection, line) for line in application):
        raise ValueError("No confirmed Git rejection of the model patch")
    try:
        phases = parse_phases(output[:start], ("BEFORE",))
        before = named_observations("BEFORE", phases["BEFORE"], groups)
    except ValueError as exc:
        # Git rejected the patch. Its individual outcome survives an unverified starting state.
        return "invalid_patch", None, str(exc)
    return "invalid_patch", before, None


def score(manifest, reports, submissions, test_logs=None):
    roster = ids(manifest["instance_ids"])
    if not roster or manifest.get("version") != 1 or not all(
            manifest.get(key) for key in ("dataset_revision", "harness_revision")):
        raise ValueError("A nonempty pinned roster is required")
    issues = {}
    before = {arm: {} for arm in ARMS}
    mismatches = {}
    if test_logs is not None:
        tests = expected_tests(manifest, roster)
        if set(test_logs) != set(ARMS) or Path(test_logs["baseline"]).resolve() == Path(test_logs["richi"]).resolve():
            raise ValueError("Provide separate test log directories for the two arms")
    arms, counts = {}, {}
    for arm in ARMS:
        submitted = ids(submissions[arm]) if arm in submissions else None
        arms[arm] = outcomes(reports[arm], roster, submitted)
        if test_logs is not None:
            for key, state in arms[arm].items():
                directory = Path(test_logs[arm]) / key
                row = reports[arm].get(key, {})
                try:
                    if state in ("resolved", "unresolved"):
                        before[arm][key] = check_test_evidence(directory / "test_output.txt", tests[key], row)
                    elif state == "invalid_patch" and row.get("error") == "Patch failed":
                        if row.get("patch_applied") is not False:
                            raise ValueError("Patch failed row lacks confirmation that the patch was not applied")
                        arms[arm][key], initial, reason = patch_failure(directory, tests[key])
                        if initial is not None:
                            before[arm][key] = initial
                        if reason:
                            issues.setdefault(key, {})[arm] = reason
                except (OSError, ValueError) as exc:
                    arms[arm][key] = "inconclusive_tests"
                    issues.setdefault(key, {})[arm] = str(exc)
        counts[arm] = dict(Counter(arms[arm].values()))
    rows, pairs = {}, Counter()
    for key in manifest["instance_ids"]:
        a, b = (arms[arm][key] for arm in ARMS)
        rows[key] = dict(zip(ARMS, (a, b)))
        evaluated = {"resolved", "unresolved", "invalid_patch"}
        if key in before["baseline"] and key in before["richi"]:
            base, candidate = before["baseline"][key], before["richi"][key]
            differences = {test: {"baseline": base[test], "richi": candidate[test]}
                           for test in sorted(base) if base[test] != candidate[test]}
            if differences:
                mismatches[key] = differences
        if key in mismatches or key in issues or a not in evaluated or b not in evaluated:
            pairs["incomplete"] += 1
        elif a != "resolved" and b != "resolved":
            pairs["both_unresolved"] += 1
        elif a == b:
            pairs["both_resolved"] += 1
        else:
            pairs["baseline_only" if a == "resolved" else "richi_only"] += 1
    result = {"manifest": manifest, "targets": len(roster), "arms": counts, "pairs": dict(pairs), "cases": rows}
    if test_logs is not None:
        result["test_evidence_issues"] = issues
        result["pair_before_mismatches"] = mismatches
    return result


def read(path):
    def unique(fields):
        result = dict(fields)
        if len(result) != len(fields):
            raise ValueError("Duplicate JSON key in " + str(path))
        return result
    return json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--test-logs", type=Path, nargs=2, metavar=("BASELINE_DIR", "RICHI_DIR"),
                        help="Check each arm's INSTANCE_ID/test_output.txt against the manifest's expected_tests.")
    for arm in ARMS:
        parser.add_argument("--" + arm, required=True, type=Path)
        parser.add_argument("--" + arm + "-submissions", type=Path)
    args = parser.parse_args()
    reports = {arm: read(getattr(args, arm)) for arm in ARMS}
    submissions = {arm: read(getattr(args, arm + "_submissions")) for arm in ARMS
                   if getattr(args, arm + "_submissions")}
    logs = dict(zip(ARMS, args.test_logs)) if args.test_logs else None
    result = score(read(args.manifest), reports, submissions, logs)
    encoded = json.dumps(result, indent=2, ensure_ascii=False)
    if args.output:
        with args.output.open("x", encoding="utf-8") as out:
            out.write(encoded + "\n")
    else:
        print(encoded)
    return 1 if logs and result["pairs"].get("incomplete") else 0


if __name__ == "__main__":
    raise SystemExit(main())
