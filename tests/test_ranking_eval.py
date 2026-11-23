"""Per-question quality gates for the public paired ranking runner."""
import importlib
import json
import math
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

    def test_compact_candidate_uses_its_own_card_for_evidence(self):
        phrase = "Release only after inspection."
        case = {"id": "release", "query": "release", "expected_refs": ["entry:a", "entry:b"],
                "evidence": {"entry:b": phrase}}
        records = [{"id": ref, "knowledge_state": "confirmed", "summary": phrase} for ref in ("a", "b")]
        fixture = {"entry": records, "cases": [case]}
        cards = [dict(record, ref="entry:" + record["id"], summary_excerpt=excerpt)
                 for record, excerpt in zip(records, (phrase, "Partial excerpt."))]
        response = {"results": cards, "budget": {"output_chars": 0}, "no_match": False}

        def compact_cli(database, *args, python):
            self.assertEqual(python, Path("candidate"))
            if args == ("config", "show"):
                return "", {"runtime": {"version": "test", "identity": "test", "mode": "release"}}
            self.assertEqual(args, ("--compact-json", "brief", "release", "--max-chars", "8000"))
            while True:
                raw = json.dumps(response, separators=(",", ":")) + "\n"
                if response["budget"]["output_chars"] == len(raw):
                    return raw, response
                response["budget"]["output_chars"] = len(raw)

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / ranking.COMPACT_ACCEPTANCE).write_text(json.dumps(fixture))
            with patch.object(ranking, "HERE", root), patch.object(ranking, "seed"), \
                    patch.object(ranking, "cli", side_effect=compact_cli), \
                    patch.object(ranking, "SUITES", {ranking.COMPACT_ACCEPTANCE: [("brief", 8000)]}):
                code = ranking.main(["--baseline-python", "old", "--candidate-python", "candidate",
                                     "--output-dir", str(root / "report")])
            report = json.loads((root / "report/ranking.json").read_text())
            self.assertEqual((code, report["status"]), (1, "failed"))
            row, = report["cases"]
            self.assertNotIn("baseline", row)
            self.assertEqual(row["output_format"], "compact")
            self.assertEqual(row["losses"], ["missing evidence entry:b"])
            self.assertIn("entry:b", row["candidate"]["refs"])
            self.assertIn("compact JSON, candidate acceptance", (root / "report/ranking.md").read_text())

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
