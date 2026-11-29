"""Exercise paired patch scoring with synthetic SWE-ContextBench v2 reports."""
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "evals" / "score_context_patches.py"
spec = importlib.util.spec_from_file_location("score_context_patches", SCRIPT)
scorer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scorer)


def manifest(*ids):
    return {"version": 1, "dataset_revision": "a" * 40, "harness_revision": "b" * 40,
            "instance_ids": list(ids)}


def official_report(**outcomes):
    resolved = [i for i, state in outcomes.items() if state == "resolved"]
    unresolved = [i for i in outcomes if i not in resolved]
    result = {"schema_version": 2, "total_instances": len(outcomes),
              "submitted_instances": len(outcomes), "completed_instances": len(outcomes),
              "resolved_instances": len(resolved), "unresolved_instances": len(unresolved),
              "resolved_ids": resolved, "unresolved_ids": unresolved}
    for i, state in outcomes.items():
        result[i] = {"instance_id": i, "resolved": state == "resolved", "patch_applied": True}
        if state == "evaluation_error":
            result[i].update(error="Example verifier failed", failure_type="verifier_setup_failed")
        else:
            result[i]["tests_status"] = {"FAIL_TO_PASS": {"success": ["example"] if state == "resolved" else [],
                                                          "failure": ["example"] if state != "resolved" else []},
                                         "PASS_TO_PASS": {"success": [], "failure": []}}
    return result


class ContextPatchScoresTests(unittest.TestCase):
    def test_frozen_roster_includes_unsubmitted_and_missing_grades(self):
        reports = {"baseline": official_report(alpha="resolved", beta="unresolved"),
                   "richi": official_report(beta="resolved", gamma="evaluation_error")}
        submissions = {"baseline": ["alpha", "beta", "gamma"], "richi": ["alpha", "beta", "gamma"]}
        result = scorer.score(manifest("alpha", "beta", "gamma", "delta"), reports, submissions)
        self.assertEqual(result["cases"], {
            "alpha": {"baseline": "resolved", "richi": "missing_grade"},
            "beta": {"baseline": "unresolved", "richi": "resolved"},
            "gamma": {"baseline": "missing_grade", "richi": "evaluation_error"},
            "delta": {"baseline": "unsubmitted", "richi": "unsubmitted"},
        })
        self.assertEqual(result["targets"], 4)
        self.assertEqual(result["pairs"], {"richi_only": 1, "incomplete": 3})

    def test_paired_wins_losses_shared_outcomes_and_invalid_patch(self):
        baseline = official_report(alpha="resolved", beta="unresolved", gamma="resolved", delta="unresolved")
        candidate = official_report(alpha="unresolved", beta="resolved", gamma="resolved", delta="unresolved")
        candidate["delta"] = {"instance_id": "delta", "resolved": False, "error": "No patch"}
        result = scorer.score(manifest("alpha", "beta", "gamma", "delta"),
                              {"baseline": baseline, "richi": candidate}, {})
        self.assertEqual(result["cases"]["delta"]["richi"], "invalid_patch")
        self.assertEqual(result["pairs"], {"baseline_only": 1, "richi_only": 1, "both_resolved": 1,
                                          "both_unresolved": 1})

    def test_absent_grade_without_submission_roster_has_unknown_cause(self):
        result = scorer.score(manifest("alpha"), {"baseline": official_report(), "richi": official_report()}, {})
        self.assertEqual(result["cases"]["alpha"], {"baseline": "unknown", "richi": "unknown"})

    def test_rejects_duplicate_or_out_of_manifest_ids(self):
        empty = official_report()
        with self.assertRaises(ValueError):
            scorer.score(manifest("alpha", "alpha"), {"baseline": empty, "richi": empty}, {})
        with self.assertRaises(ValueError):
            scorer.score(manifest("alpha"), {"baseline": empty, "richi": official_report(beta="resolved")}, {})
        with self.assertRaises(ValueError):
            scorer.score(manifest("alpha"), {"baseline": dict(empty, completed_instances=1), "richi": empty}, {})

    def test_full_dataset_can_contain_targets_outside_the_prediction_subset(self):
        report = dict(official_report(alpha="resolved"), total_instances=2)
        result = scorer.score(manifest("alpha"), dict.fromkeys(scorer.ARMS, report), {})
        self.assertEqual((result["targets"], result["pairs"]), (1, {"both_resolved": 1}))
        for bad in (dict(report, total_instances=0), dict(report, total_instances=True),
                    official_report(alpha="resolved", elsewhere="unresolved")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                scorer.score(manifest("alpha"), {"baseline": report, "richi": bad}, {})


class TestEvidenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.logs = {arm: self.root / arm for arm in scorer.ARMS}
        self.manifest = dict(manifest("alpha"), expected_tests={
            "alpha": {"FAIL_TO_PASS": ["example"], "PASS_TO_PASS": ["stable[one: two]"]}})
        self.reports = {arm: official_report(alpha="resolved") for arm in scorer.ARMS}
        self.before = [("example", "FAILED"), ("stable[one: two]", "PASSED")]
        self.after = [("example", "PASSED"), ("stable[one: two]", "PASSED")]
        for arm in scorer.ARMS:
            self.reports[arm]["alpha"]["tests_status"]["PASS_TO_PASS"]["success"] = ["stable[one: two]"]
            self.write_log(arm, self.before, self.after)

    def write_log(self, arm, before, after):
        path = self.logs[arm] / "alpha" / "test_output.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["Applying test patch"]
        for phase, rows in (("BEFORE", before), ("AFTER", after)):
            lines += ["", "=" * 60, "Tests " + phase + " model patch", "=" * 60,
                      "Collected " + str(len(rows)) + " test(s)"]
            lines += ["  " + test + ": " + status for test, status in rows]
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    def paired(self):
        return scorer.score(self.manifest, self.reports, {}, self.logs)

    def write_apply_failure(self, arm, before, code, output):
        directory = self.logs[arm] / "alpha"
        path = self.write_log(arm, before, [])
        start = path.read_text().split("Tests AFTER model patch")[0]
        (directory / "run_instance.log").write_text(f"ERROR: Model patch failed to apply (code {code})\n")
        path.write_text(start + f"Applying model patch\n{'=' * 60}\n{output}\nERROR: Patch failed to apply\n")
        return path

    def test_same_missing_test_in_both_phases_cannot_produce_a_win(self):
        for absent in ("absent", "MISSING", "TIMEOUT", "ERROR"):
            with self.subTest(absent=absent):
                stable = [] if absent == "absent" else [("stable[one: two]", absent)]
                self.write_log("richi", [self.before[0]] + stable, [self.after[0]] + stable)
                result = self.paired()
                self.assertEqual(result["pairs"], {"incomplete": 1})
                self.assertEqual(result["cases"]["alpha"]["richi"], "inconclusive_tests")
                self.assertIn("stable[one: two]", result["test_evidence_issues"]["alpha"]["richi"])

    def test_inert_change_cannot_solve_an_already_passing_case(self):
        for initial_status in ("PASSED", "SKIPPED"):
            with self.subTest(initial_status=initial_status):
                self.write_log("richi", [("example", initial_status), self.before[1]], self.after)
                result = self.paired()
                self.assertEqual(result["pairs"], {"incomplete": 1})
                self.assertIn("No expected FAIL_TO_PASS", result["test_evidence_issues"]["alpha"]["richi"])

    def test_each_phase_requires_each_id_even_if_the_record_count_matches(self):
        other = ("unrelated", "PASSED")
        for before, after in ((self.before, [self.after[0], other]), ([self.before[0], other], self.after),
                              (self.before, [self.after[0], self.after[0]])):
            with self.subTest(before=before, after=after):
                self.write_log("baseline", before, after)
                self.assertEqual(self.paired()["pairs"], {"incomplete": 1})
        path = self.write_log("baseline", self.before, self.after)
        path.write_text(path.read_text().replace("Collected 2 test(s)", "Collected 3 test(s)", 1))
        self.assertEqual(self.paired()["pairs"], {"incomplete": 1})

    def test_observed_failure_and_unchanged_skips_follow_upstream_outcomes(self):
        self.reports["baseline"] = official_report(alpha="unresolved")
        self.reports["baseline"]["alpha"]["tests_status"]["PASS_TO_PASS"]["success"] = ["stable[one: two]"]
        for arm in self.logs:
            stable = ("stable[one: two]", "SKIPPED")
            self.write_log(arm, [self.before[0], stable],
                           [self.before[0] if arm == "baseline" else self.after[0], stable])
        self.assertEqual(self.paired()["pairs"], {"richi_only": 1})
        self.write_log("baseline", self.before, self.after)
        self.assertEqual(self.paired()["pairs"], {"incomplete": 1})  # Another arm's log

    def test_incompatible_starts_are_incomplete_in_either_direction(self):
        stable = "stable[one: two]"
        final = [self.after[0], (stable, "FAILED")]
        for winner in scorer.ARMS:
            for arm in scorer.ARMS:
                wins = arm == winner
                self.reports[arm] = official_report(alpha="resolved" if wins else "unresolved")
                self.reports[arm]["alpha"]["tests_status"] = {
                    "FAIL_TO_PASS": {"success": ["example"], "failure": []},
                    "PASS_TO_PASS": {"success": [stable] if wins else [], "failure": [] if wins else [stable]}}
                self.write_log(arm, [self.before[0], (stable, "FAILED" if wins else "PASSED")], final)
            result = self.paired()
            self.assertEqual(result["pairs"], {"incomplete": 1})
            self.assertEqual(result["cases"]["alpha"][winner], "resolved")
            self.assertEqual(result["pair_before_mismatches"], {"alpha": {stable: {
                arm: "FAILED" if arm == winner else "PASSED" for arm in scorer.ARMS}}})

    def test_fix_test_start_differences_also_exclude_a_pair_with_matching_verdicts(self):
        self.manifest["expected_tests"]["alpha"]["FAIL_TO_PASS"].append("another")
        for arm in scorer.ARMS:
            self.reports[arm]["alpha"]["tests_status"]["FAIL_TO_PASS"]["success"].append("another")
            self.write_log(arm, self.before + [("another", "PASSED" if arm == "baseline" else "SKIPPED")],
                           self.after + [("another", "PASSED")])
        result = self.paired()
        self.assertEqual(result["pairs"], {"incomplete": 1})
        self.assertEqual(result["pair_before_mismatches"]["alpha"]["another"],
                         {"baseline": "PASSED", "richi": "SKIPPED"})

    def test_strict_patch_rejections_require_model_application_receipts(self):
        directory = self.logs["baseline"] / "alpha"
        self.reports["baseline"] = official_report(alpha="unresolved")
        self.reports["baseline"]["alpha"].update(error="Patch failed", patch_applied=False)
        self.assertEqual(self.paired()["pairs"], {"incomplete": 1})  # Missing run log
        apply = "ENSURE_PATCH_STAGE=reset_before_model\nENSURE_PATCH_STAGE=apply_model_patch\n"
        rejection = "error: module.py: patch does not apply"
        for code, output, state in [
            (125, "docker: Cannot connect to the Docker daemon.", "evaluation_error"),
            (125, rejection, "evaluation_error"),
            (1, "Unknown error", "inconclusive_tests"),
            (128, "fatal: unable to create .git/index.lock", "inconclusive_tests"),
            (1, apply + "ENSURE_PATCH_STAGE=apply_official_test_patch\n" + rejection, "inconclusive_tests"),
            (1, apply + rejection, "invalid_patch"),
            (1, rejection, "invalid_patch"),
            (128, "error: corrupt patch at line 3", "invalid_patch"),
        ]:
            with self.subTest(code=code, output=output):
                self.write_apply_failure("baseline", self.before, code, output)
                result = self.paired()
                self.assertEqual(result["cases"]["alpha"]["baseline"], state)
                self.assertEqual(result["pairs"], {"richi_only" if state == "invalid_patch" else "incomplete": 1})
        self.reports["baseline"]["alpha"]["error"] = "No patch"
        (directory / "run_instance.log").unlink()
        (directory / "test_output.txt").unlink()
        self.assertEqual(self.paired()["pairs"], {"richi_only": 1})
        self.reports["baseline"] = official_report(alpha="evaluation_error")
        self.assertEqual(self.paired()["pairs"], {"incomplete": 1})

    def test_verified_rejected_patch_needs_comparable_before_for_a_paired_verdict(self):
        stable = "stable[one: two]"
        for rejected, other in (("baseline", "richi"), ("richi", "baseline")):
            self.reports[other] = official_report(alpha="resolved")
            self.reports[other]["alpha"]["tests_status"]["PASS_TO_PASS"]["success"] = [stable]
            self.write_log(other, self.before, self.after)
            self.reports[rejected] = official_report(alpha="unresolved")
            self.reports[rejected]["alpha"].update(error="Patch failed", patch_applied=False)
            for initial, expected in [("PASSED", other + "_only"), ("FAILED", "incomplete"),
                                      ("MISSING", "incomplete"), ("broken header", "incomplete"),
                                      ("no BEFORE", "incomplete")]:
                with self.subTest(rejected=rejected, initial=initial):
                    path = self.write_apply_failure(rejected, [self.before[0], (stable, initial)], 1,
                                                    "error: module.py: patch does not apply")
                    if initial == "broken header":
                        path.write_text(path.read_text().replace("Collected 2 test(s)", "Collected 3 test(s)"))
                    elif initial == "no BEFORE":
                        path.write_text("Applying model patch" + path.read_text().split("Applying model patch")[1])
                    result = self.paired()
                    self.assertEqual(result["cases"]["alpha"], {other: "resolved", rejected: "invalid_patch"})
                    self.assertEqual(result["pairs"], {expected: 1})
                    if initial == "FAILED":
                        self.assertEqual(result["pair_before_mismatches"]["alpha"][stable],
                                         {rejected: "FAILED", other: "PASSED"})
                    elif expected == "incomplete":
                        self.assertIn(rejected, result["test_evidence_issues"]["alpha"])

    def test_cli_uses_frozen_manifest_and_rejects_ambiguous_ids(self):
        args = [sys.executable, str(SCRIPT), str(self.root / "manifest.json")]
        (self.root / "manifest.json").write_text(json.dumps(self.manifest))
        for arm, report in self.reports.items():
            path = self.root / (arm + ".json")
            path.write_text(json.dumps(report))
            args += ["--" + arm, str(path)]
        args += ["--test-logs", str(self.logs["baseline"]), str(self.logs["richi"])]
        result = json.loads(subprocess.check_output(args))
        self.assertEqual(result["pairs"], {"both_resolved": 1})
        self.assertEqual(result["test_evidence_issues"], {})
        self.manifest["expected_tests"]["alpha"]["FAIL_TO_PASS"] *= 2
        with self.assertRaises(ValueError):
            self.paired()
        with self.assertRaises(ValueError):
            scorer.score(manifest("alpha"), self.reports, {}, self.logs)

    def test_cli_reports_partial_32_of_45_after_patch_and_fails_the_gate(self):
        regression = ["test_stable_" + str(i) for i in range(44)]
        self.manifest["expected_tests"]["alpha"]["PASS_TO_PASS"] = regression
        before = [self.before[0]] + [(name, "PASSED") for name in regression]
        after = [self.after[0]] + before[1:]
        (self.root / "manifest.json").write_text(json.dumps(self.manifest))
        args = [sys.executable, str(SCRIPT), str(self.root / "manifest.json")]
        for arm, report in self.reports.items():
            report["alpha"]["tests_status"]["PASS_TO_PASS"]["success"] = regression
            path = self.root / (arm + ".json")
            path.write_text(json.dumps(report))
            args += ["--" + arm, str(path)]
            self.write_log(arm, before, after if arm == "baseline" else after[:32])
        self.assertEqual(json.loads(subprocess.check_output(args))["pairs"], {"both_resolved": 1})
        output = self.root / "checked.json"
        process = subprocess.run(args + ["--test-logs", str(self.logs["baseline"]), str(self.logs["richi"]),
                                         "--output", str(output)], check=False)
        self.assertEqual(process.returncode, 1)
        result = json.loads(output.read_text())
        self.assertEqual(result["pairs"], {"incomplete": 1})
        self.assertIn("test_stable_43", result["test_evidence_issues"]["alpha"]["richi"])


if __name__ == "__main__":
    unittest.main()
