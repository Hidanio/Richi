"""Per-question quality gates for the public paired ranking runner."""
import importlib
import json
import math
import subprocess
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


EVALS = Path(__file__).resolve().parents[1] / "evals"
with patch.object(sys, "path", [str(EVALS), *sys.path]):
    ranking = importlib.import_module("evaluate_ranking")


def observation(positions, evidence=None):
    return {"positions": positions, "scores": ranking.scores(positions), "violations": [], "width_ok": None,
            "evidence": evidence or {}, "output_chars": 100, "no_match": False,
            "refs": sorted((ref for ref, rank in positions.items() if rank is not None), key=positions.get)}


class RankingReportTests(unittest.TestCase):
    def test_metrics_at_five_and_abstentions(self):
        result = ranking.scores({"a": 2, "b": 6, "c": None})
        self.assertEqual(result["recall_at_5"], 1 / 3)
        self.assertEqual(result["reciprocal_rank_at_5"], 1 / 2)
        ideal = 1 + 1 / math.log2(3) + 1 / math.log2(4)
        self.assertAlmostEqual(result["ndcg_at_5"], (1 / math.log2(3)) / ideal)
        self.assertEqual(ranking.scores({}), {})
        refused = observation({})
        refused.update(no_match=True)
        answered = dict(refused, refs=["irrelevant"], no_match=False,
                        violations=["expected explicit no-match and empty results"])
        self.assertTrue(ranking.compare({}, refused, answered)[1])

    def test_substituting_another_required_ref_can_leave_all_metrics_flat(self):
        old, new = observation({"a": 1, "b": None}), observation({"a": None, "b": 1})
        self.assertEqual(old["scores"], new["scores"])
        gains, losses = ranking.compare({}, old, new)
        self.assertEqual(gains, ["top 5 coverage b"])
        self.assertEqual(losses, ["top 5 coverage a"])

    def test_judged_order_and_evidence(self):
        old = observation({"a": 1, "b": 2}, {"b": True})
        new = observation({"a": 2, "b": 1}, {"b": True})
        self.assertEqual(ranking.compare({}, old, new), ([], []))
        new["evidence"]["b"] = False
        self.assertEqual(ranking.compare({"expected_first": "a"}, old, new),
                         ([], ["primary rank", "evidence b"]))

    def test_extra_cards_on_an_exact_ref_can_regress_with_the_same_ranks(self):
        old = dict(observation({"a": 1}), width_ok=True)
        new = dict(old, refs=["a", "b"], width_ok=False)
        self.assertEqual(ranking.compare({}, old, new), ([], ["brief card limit"]))

    def test_regression_writes_both_reports_even_with_flat_aggregate(self):
        # One query improves from rank 2 to rank 1 while another regresses by the same amount.
        fixture = {"entry": [{"id": "a"}], "cases": [
            {"id": label, "query": label, "expected_refs": ["entry:a"]} for label in ("west", "east")]}

        def observe(database, python, case, catalog, command, budget, *, compact_json=False):
            self.assertFalse(compact_json)
            rank = 1 if (case["id"] == "west") == (str(python) == "base") else 2
            return observation({"entry:a": rank})

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "fixture.json").write_text(json.dumps(fixture))
            output = root / "report"
            runtime = {"version": "test", "identity": "example", "mode": "release"}
            with patch.object(ranking, "HERE", root), patch.object(ranking, "seed"), \
                    patch.object(ranking, "cli", return_value=("", {"runtime": runtime})), \
                    patch.object(ranking, "observe", side_effect=observe), \
                    patch.object(ranking, "SUITES", {"fixture.json": [("brief", 4000)]}):
                code = ranking.main(["--baseline-python", "base", "--candidate-python", "new",
                                     "--output-dir", str(output)])
            report = json.loads((output / "ranking.json").read_text())
            self.assertEqual((code, report["status"]), (1, "regression"))
            stats = report["summary"]["brief / 4000"]
            self.assertEqual(stats["baseline"], stats["candidate"])
            self.assertEqual((stats["improved"], stats["regressed"]), (1, 1))
            self.assertEqual(len(report["fixtures"]["fixture.json"]), 64)
            rendered = (output / "ranking.md").read_text()
            self.assertIn("REGRESSION", rendered)
            self.assertIn("`entry:a` 1 → 2", rendered)

    def test_existing_pretty_contract_failure_is_distinct_from_a_regression(self):
        fixture = {"entry": [{"id": "a"}],
                   "cases": [{"id": "clay", "query": "clay", "expected_refs": ["entry:a"]}]}
        violation = "incorrect ambiguity"
        runtime = {"version": "test", "identity": "example", "mode": "release"}
        for old, new, paired, status, regressed, improved in [
            (True, True, True, "failed", 0, 0), (False, True, True, "regression", 1, 0),
            (True, False, True, "passed", 0, 1), (False, True, False, "failed", 0, 0),
        ]:
            with self.subTest(old=old, new=new, paired=paired), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                (root / "fixture.json").write_text(json.dumps(fixture))

                def observe(db, python, *args, **kwargs):
                    invalid = old if python == Path("old") else new
                    return dict(observation({"entry:a": 1}), violations=[violation] if invalid else [])

                baseline = ["--baseline-python", "old"] if paired else ["--bootstrap"]
                with patch.object(ranking, "HERE", root), patch.object(ranking, "seed"), \
                        patch.object(ranking, "cli", return_value=("", {"runtime": runtime})), \
                        patch.object(ranking, "observe", side_effect=observe), \
                        patch.object(ranking, "SUITES", {"fixture.json": [("brief", 4000)]}):
                    code = ranking.main([*baseline, "--candidate-python", "new", "--output-dir", str(root / "out")])
                report = json.loads((root / "out/ranking.json").read_text())
                row, = report["cases"]
                stats = report["summary"]["brief / 4000"]
                self.assertEqual((code, report["status"]), (int(new), status))
                self.assertEqual((stats["regressed"], stats["improved"], stats["acceptance_failed"]),
                                 (regressed, improved, int(new)))
                self.assertEqual(row["relative_losses"], [violation] if regressed else [])
                self.assertEqual(row["acceptance_failures"], [violation] if new else [])
                rendered = (root / "out/ranking.md").read_text()
                self.assertIn("Regressions | Failed requirements", rendered)
                if old and new:
                    self.assertIn("| — | — | incorrect ambiguity |", rendered)

    def compact_report(self, candidate="ab", baseline="ab", missing_evidence=(), probe_error=None,
                       change_output=None):
        phrase = "Release only after inspection."
        case = {"id": "release", "query": "release", "expected_refs": ["entry:a", "entry:b"],
                "evidence": {"entry:b": phrase}}
        records = {ref: {"id": ref, "knowledge_state": "confirmed", "summary": phrase} for ref in "abcd"}
        fixture = {"entry": list(records.values()), "cases": [case]}

        def command(argv, **kwargs):
            arm = argv[0]
            args = argv[argv.index("--db") + 2:]
            if args == ["config", "show"]:
                result = {"runtime": {"version": "test", "identity": arm, "mode": "release"}}
            elif args == ["--compact-json", "check"]:
                self.assertEqual(arm, "baseline")
                if probe_error is not None:
                    return subprocess.CompletedProcess(argv, 1, "", json.dumps({"error": probe_error}))
                result = {"status": "ok"}
            else:
                self.assertEqual(args, ["--compact-json", "brief", "release", "--max-chars", "8000"])
                if arm == "baseline":
                    self.assertIsNone(probe_error, "A legacy baseline must skip only compact queries.")
                order = baseline if arm == "baseline" else candidate
                cards = []
                for ref in order:
                    excerpt = "Partial excerpt." if ref == "b" and arm in missing_evidence else phrase
                    cards.append(dict(records[ref], ref="entry:" + ref, summary_excerpt=excerpt))
                result = {"results": cards, "budget": {"output_chars": 0}, "no_match": False}
                while True:
                    size = len(json.dumps(result, separators=(",", ":")) + "\n")
                    if size == result["budget"]["output_chars"]:
                        break
                    result["budget"]["output_chars"] = size
            raw = json.dumps(result, separators=(",", ":")) + "\n"
            if change_output and "results" in result:
                raw = change_output(arm, raw)
            return subprocess.CompletedProcess(argv, 0, raw, "")

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ranking.COMPACT_ACCEPTANCE).write_text(json.dumps(fixture))
            with patch.object(ranking, "HERE", root), patch.object(ranking, "seed"), \
                    patch.object(ranking.subprocess, "run", side_effect=command), \
                    patch.object(ranking, "SUITES", {ranking.COMPACT_ACCEPTANCE: [("brief", 8000)]}):
                code = ranking.main(["--baseline-python", "baseline", "--candidate-python", "candidate",
                                     "--output-dir", str(root / "report")])
            report = json.loads((root / "report/ranking.json").read_text())
            return code, report, (root / "report/ranking.md").read_text()

    def test_declared_length_repair_shared_failure_and_regression(self):
        violation = "incorrect declared output_chars"
        for old_offset, new_offset, status in [(-1, 0, "passed"), (-1, 2, "failed"), (0, 2, "regression")]:
            with self.subTest(status=status):
                def change_output(arm, raw):
                    response = json.loads(raw)
                    response["budget"]["output_chars"] += old_offset if arm == "baseline" else new_offset
                    return json.dumps(response, separators=(",", ":")) + "\n"

                code, report, markdown = self.compact_report(change_output=change_output)
                self.assertEqual((code, report["status"]), (int(bool(new_offset)), status))
                row, = report["cases"]
                for arm, offset in (("baseline", old_offset), ("candidate", new_offset)):
                    self.assertEqual(row[arm]["declared_output_chars"], row[arm]["output_chars"] + offset)
                self.assertEqual(row["gains"], ["fixed: " + violation] if status == "passed" else [])
                self.assertEqual(row["relative_losses"], [violation] if status == "regression" else [])
                self.assertEqual(row["acceptance_failures"], [violation] if new_offset else [])
                self.assertIn(violation, markdown)

    def test_excess_output_and_unreadable_responses_prevent_comparison(self):
        for raw, message in [
                ("{", "Expecting"),
                ('{"results":[],"budget":{"output_chars":"12"}}\n', "Expected an integer"),
                (json.dumps({"results": [], "budget": {"output_chars": 10}, "padding": "x" * 8000},
                            separators=(",", ":")) + "\n", "exceeds budget")]:
            with self.subTest(message=message):
                code, report, _ = self.compact_report(change_output=lambda arm, text: raw)
                self.assertEqual((code, report["status"], report["cases"]), (1, "error", []))
                self.assertIn(message, report["error"])

    def test_compact_relative_regression_with_all_refs_and_evidence_visible(self):
        code, report, rendered = self.compact_report(candidate="cdab")
        self.assertEqual((code, report["status"]), (1, "regression"))
        row, = report["cases"]
        self.assertEqual(row["acceptance_failures"], [])
        self.assertEqual(row["relative_losses"], ["reciprocal_rank_at_5", "ndcg_at_5"])
        self.assertTrue(row["candidate"]["evidence"]["entry:b"])
        self.assertEqual(row["candidate"]["positions"], {"entry:a": 3, "entry:b": 4})
        self.assertIn("Paired compact rankings", rendered)
        self.assertIn("`entry:a` 1 → 3", rendered)

    def test_compact_absolute_evidence_still_required_when_both_arms_miss_it(self):
        code, report, _ = self.compact_report(missing_evidence=("baseline", "candidate"))
        self.assertEqual((code, report["status"]), (1, "failed"))
        row, = report["cases"]
        self.assertEqual(row["relative_losses"], [])
        self.assertEqual(row["losses"], ["missing evidence entry:b"])
        summary = report["summary"]["brief / 8000 (compact JSON)"]
        self.assertEqual((summary["regressed"], summary["acceptance_failed"]), (0, 1))

    def test_compact_relative_evidence_loss_with_flat_ranks(self):
        code, report, _ = self.compact_report(missing_evidence=("candidate",))
        self.assertEqual((code, report["status"]), (1, "regression"))
        row, = report["cases"]
        self.assertEqual(row["relative_losses"], ["evidence entry:b"])
        self.assertEqual(row["acceptance_failures"], ["missing evidence entry:b"])

    def test_compact_probe_skips_only_an_explicitly_unsupported_baseline(self):
        error = "unrecognized arguments: --compact-json"
        for missing, expected in (((), (0, "passed")), (("candidate",), (1, "failed"))):
            with self.subTest(missing=missing):
                code, report, rendered = self.compact_report(probe_error=error, missing_evidence=missing)
                self.assertEqual((code, report["status"]), expected)
                row, = report["cases"]
                self.assertNotIn("baseline", row)
                self.assertEqual(row["candidate"]["evidence"]["entry:b"], not missing)
                self.assertIn(error, report["compact_comparison"])
                self.assertIn(error, rendered)
        other = error + " --some-other-flag"
        code, report, rendered = self.compact_report(probe_error=other)
        self.assertEqual((code, report["status"]), (1, "error"))
        self.assertIn(other, report["error"])
        self.assertIn("Comparison incomplete.", rendered)

    def test_compact_mode_rejects_pretty_stdout(self):
        response = {"results": []}
        with patch.object(ranking, "cli", return_value=(json.dumps(response, indent=2) + "\n", response)):
            with self.assertRaisesRegex(ValueError, "Expected compact JSON"):
                ranking.observe(None, None, {"id": "format", "query": "example"}, {}, "brief", 8000,
                                compact_json=True)

    def test_unavailable_runtime_emits_error_and_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report"
            code = ranking.main(["--baseline-python", str(root / "missing"), "--output-dir", str(output)])
            report = json.loads((output / "ranking.json").read_text())
            self.assertEqual((code, report["status"]), (1, "error"))
            self.assertIn("Comparison incomplete.", (output / "ranking.md").read_text())

    def test_bootstrap_has_no_paired_claim_and_checks_required_refs(self):
        case = {"expected_first": "a"}
        self.assertEqual(ranking.compare(case, None, observation({"a": 1})), ([], []))
        self.assertIn("missing from top 5: a", ranking.compare(case, None, observation({"a": None}))[1])
        report = {"status": "bootstrap", "builds": {"candidate": {"revision": "root"}}, "cases": [], "summary": {}}
        self.assertIn("Candidate-only bootstrap", ranking.markdown(report))
