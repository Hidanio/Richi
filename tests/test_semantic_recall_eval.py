"""The semantic recall measurement must keep honest labels, metrics and isolation."""
import importlib.util
import json
import math
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cli_environment import cli_environment


EVALS = Path(__file__).resolve().parents[1] / "evals"
RUNNER = EVALS / "evaluate_semantic_recall.py"
CASES = EVALS / "semantic_recall_cases.json"


def load_runner():
    spec = importlib.util.spec_from_file_location("semantic_recall_eval_under_test", RUNNER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load_runner()


def fixture():
    return json.loads(CASES.read_text(encoding="utf-8"))


def case(document, case_id):
    return next(item for item in document["cases"] if item["id"] == case_id)


def row(case_id, kind, split="dev", **values):
    result = {"id": case_id, "class": kind, "split": split, "excluded_returned": []}
    result.update(values)
    return result


def report(rows, fixture_hash="fixture"):
    return {"fixture_sha256": fixture_hash, "recall_args": [], "code_sha256": {}, "cases": rows}


class SemanticFixtureTests(unittest.TestCase):
    def test_fixture_is_valid_bilingual_synthetic_and_split_per_class(self):
        document = fixture()
        catalog = runner.validate(document)
        self.assertGreaterEqual(len(document["cases"]), 120)
        for kind in runner.GROUPS:
            splits = {item["split"] for item in document["cases"] if item["class"] == kind}
            self.assertEqual(splits, set(runner.SPLITS), kind)
        for kind in sorted(runner.NO_SHARED_STEMS | {"no_answer", "morphology"}):
            for split in runner.SPLITS:
                languages = [item["lang"] for item in document["cases"]
                             if item["class"] == kind and item["split"] == split]
                # Neither split may hide a language effect behind the split effect.
                self.assertGreaterEqual(min(languages.count("ru"), languages.count("en")), 2, (kind, split))
        for record in catalog.values():
            self.assertTrue(all(source["reference"].startswith("https://example.test/")
                                for source in record["sources"]), record["id"])

    def test_scale_fixture_is_valid_and_extends_the_base_fixture(self):
        scale = json.loads((EVALS / "semantic_recall_scale_cases.json").read_text(encoding="utf-8"))
        runner.validate(scale)
        base = fixture()
        self.assertGreaterEqual(len(scale["entry"]), 250)
        self.assertTrue({item["id"] for item in base["cases"]} <= {item["id"] for item in scale["cases"]})

    def test_shared_word_in_semantic_class_is_rejected(self):
        document = fixture()
        case(document, "para-en-sms-batching")["query"] = "did batching text messages save money?"
        with self.assertRaisesRegex(ValueError, "para-en-sms-batching: shares words .*batch"):
            runner.validate(document)

    def test_query_word_that_prefixes_a_card_word_is_rejected(self):
        document = fixture()
        case(document, "para-en-outbox")["query"] = "how does a message go out with the commit?"
        with self.assertRaisesRegex(ValueError, "para-en-outbox: shares words .*out"):
            runner.validate(document)

    def test_inconsistent_labels_are_reported_together(self):
        document = fixture()
        exact = case(document, "exact-atl-301")
        exact["acceptable_refs"] = list(exact["expected_refs"])
        case(document, "none-kafka")["expected_refs"] = ["entry:task:ATL-301"]
        case(document, "scope-pool-comet")["project"] = "unknown"
        with self.assertRaises(ValueError) as raised:
            runner.validate(document)
        message = str(raised.exception)
        self.assertIn("exact-atl-301: expected/acceptable overlap", message)
        self.assertIn("none-kafka: specify expected_refs or expected_no_match", message)
        self.assertIn("scope-pool-comet: unknown project", message)


class SemanticMetricTests(unittest.TestCase):
    def test_acceptable_refs_are_neutral_and_expected_first_binds(self):
        item = {"expected_refs": ["entry:a", "entry:b"], "expected_first": "entry:b",
                "acceptable_refs": ["entry:x"]}
        result = runner.score(item, ["entry:x", "entry:a", "entry:y", "entry:b"], ["entry:a", "entry:b"], False)
        self.assertFalse(result["hit_at_1"])
        self.assertEqual((result["rank"], result["reciprocal_rank"]), (1, 1.0))
        self.assertTrue(result["all_at_8"])
        self.assertAlmostEqual(result["ndcg_at_8"], (1 + 1 / math.log2(4)) / (1 + 1 / math.log2(3)))

    def test_missing_answer_and_abstention(self):
        miss = runner.score({"expected_refs": ["entry:a"]}, ["entry:z"], ["entry:z", "entry:a"], False)
        self.assertEqual((miss["rank"], miss["reciprocal_rank"], miss["recall_at_30"]), (None, 0.0, 1.0))
        self.assertFalse(miss["hit_at_1"])
        abstain = {"expected_no_match": True, "excluded_refs": ["entry:h"]}
        self.assertEqual(runner.score(abstain, [], [], True),
                         {"excluded_returned": [], "false_positive": False, "weak_output": False,
                          "semantic_output": False})
        self.assertEqual(runner.score(abstain, ["entry:h"], [], False),
                         {"excluded_returned": ["entry:h"], "false_positive": True, "weak_output": False,
                          "semantic_output": False})

    def test_weak_candidates_are_measured_but_never_count_as_answers(self):
        abstain = runner.score({"expected_no_match": True}, [], [], True, ["entry:w"])
        self.assertEqual((abstain["false_positive"], abstain["weak_output"]), (False, True))
        answer = runner.score({"expected_refs": ["entry:a"]}, [], [], True, ["entry:x", "entry:y", "entry:z", "entry:a"])
        self.assertEqual((answer["reciprocal_rank"], answer["weak_hit_at_3"]), (0.0, False))
        answer = runner.score({"expected_refs": ["entry:a"]}, [], [], True, ["entry:x", "entry:a"])
        self.assertTrue(answer["weak_hit_at_3"])

    def test_semantic_candidates_are_measured_apart_from_results(self):
        answer = runner.score({"expected_refs": ["entry:a"]}, ["entry:x"], ["entry:x"], False, (),
                              ["entry:y", "entry:a"])
        self.assertEqual((answer["reciprocal_rank"], answer["semantic_hit_at_5"], answer["reachable_at_8_plus_5"]),
                         (0.0, True, True))
        sixth = runner.score({"expected_refs": ["entry:a"]}, [], [], True, (), ["entry:%d" % n for n in range(5)] + ["entry:a"])
        self.assertEqual((sixth["semantic_hit_at_5"], sixth["candidate_hit_at_8"], sixth["reachable_at_8_plus_8"]),
                         (False, True, True))
        abstain = runner.score({"expected_no_match": True}, [], [], True, (), ["entry:y"])
        self.assertEqual((abstain["false_positive"], abstain["semantic_output"]), (False, True))

    def test_case_args_must_name_known_cases(self):
        document = {"cases": [{"id": "known"}]}
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "args.json"
            path.write_text(json.dumps({"known": ["--also", "x"]}))
            self.assertEqual(runner.load_case_args(path, document), {"known": ["--also", "x"]})
            path.write_text(json.dumps({"unknown": ["x"]}))
            with self.assertRaisesRegex(ValueError, "unknown cases"):
                runner.load_case_args(path, document)
            path.write_text(json.dumps({"known": "not a list"}))
            with self.assertRaisesRegex(ValueError, "lists of strings"):
                runner.load_case_args(path, document)

    def test_summary_view_hides_case_ids_and_queries(self):
        view = runner.summary_view({"summary": {"all": {}}, "cases": [{"id": "secret", "query": "q"}],
                                    "guard_regressions": [{"id": "secret", "class": "exact"}]})
        self.assertEqual(view["cases"], 1)
        self.assertEqual(view["guard_regressions"], {"count": 1, "by_class": {"exact": 1}})
        self.assertNotIn("secret", json.dumps(view))

    def test_intervals_are_bounded_and_deterministic(self):
        self.assertEqual(runner.wilson(0, 10)[0], 0.0)
        self.assertEqual(runner.wilson(10, 10)[1], 1.0)
        low, high = runner.wilson(5, 10)
        self.assertAlmostEqual(low, 0.2366, places=3)
        self.assertAlmostEqual(high, 0.7634, places=3)
        values = [0.0, 1.0, 0.5, 1.0, 0.0, 1.0]
        interval = runner.bootstrap(values, "key")
        self.assertEqual(interval, runner.bootstrap(values, "key"))
        self.assertLessEqual(interval[0], sum(values) / len(values))
        self.assertGreaterEqual(interval[1], sum(values) / len(values))
        self.assertIsNone(runner.bootstrap([1.0], "key"))


class SemanticCompareTests(unittest.TestCase):
    def test_guard_regression_fails_while_semantic_gain_is_paired(self):
        base = report([row("e", "exact", reciprocal_rank=1.0, hit_at_1=True, all_at_8=True),
                       row("p", "paraphrase", "holdout", reciprocal_rank=0.0, hit_at_1=False, all_at_8=False),
                       row("n", "no_answer", false_positive=False)])
        new = report([row("e", "exact", reciprocal_rank=0.5, hit_at_1=False, all_at_8=True),
                      row("p", "paraphrase", "holdout", reciprocal_rank=1.0, hit_at_1=True, all_at_8=True),
                      row("n", "no_answer", false_positive=True)])
        result, status = runner.compare(base, new)
        self.assertEqual(status, 1)
        self.assertEqual(result["guard_regressions"],
                         [{"id": "e", "class": "exact", "split": "dev", "reasons": ["lost first result"]}])
        gain = result["splits"]["holdout"]["classes"]["paraphrase"]["mrr_delta"]
        self.assertEqual((gain["value"], gain["improved"], gain["worsened"]), (1.0, 1, 0))
        self.assertEqual(result["splits"]["all"]["classes"]["no_answer"]["false_positive_delta"],
                         {"new": 1, "fixed": 0})

    def test_state_case_that_stops_abstaining_regresses(self):
        base = report([row("s", "state", false_positive=False)])
        new = report([row("s", "state", false_positive=True, excluded_returned=["entry:h"])])
        result, status = runner.compare(base, new)
        self.assertEqual(status, 1)
        self.assertEqual(result["guard_regressions"][0]["reasons"],
                         ["returned an excluded result", "stopped abstaining"])

    def test_reports_must_share_fixture_and_cases(self):
        with self.assertRaisesRegex(ValueError, "different fixtures"):
            runner.compare(report([row("a", "exact")]), report([row("a", "exact")], "other"))
        with self.assertRaisesRegex(ValueError, "different cases"):
            runner.compare(report([row("a", "exact")]), report([row("b", "exact")]))


class SemanticRunTests(unittest.TestCase):
    def run_eval(self, *args, env=None):
        return subprocess.run([sys.executable, "-B", str(RUNNER), *args],
                              capture_output=True, text=True, timeout=180, env=env)

    def test_isolated_run_passes_recall_args_and_compare_catches_guard_regression(self):
        keep = {"exact-atl-301", "para-ru-quiet-hours", "none-kafka", "state-hypothesis-default"}
        with tempfile.TemporaryDirectory(prefix="richi-semantic-eval-test-") as temporary:
            root = Path(temporary)
            document = fixture()
            document["cases"] = [item for item in document["cases"] if item["id"] in keep]
            cases = root / "small.json"
            cases.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
            database = root / "user-memory.sqlite3"
            original = b"User memory must never be opened by a public eval."
            database.write_bytes(original)
            config = root / "user-config.json"
            config.write_text("deliberately invalid user config")
            env = cli_environment(root, RICHI_DB=str(database), RICHI_CONFIG=str(config),
                                  ANTIGRAVITY_AGENT="1", ANTIGRAVITY_CONVERSATION_ID="synthetic-eval-chat")

            base_path, new_path = root / "base.json", root / "new.json"
            result = self.run_eval("--cases", str(cases), "--output", str(base_path), env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            base = json.loads(base_path.read_text(encoding="utf-8"))
            self.assertEqual(json.loads(result.stdout), base)
            self.assertEqual(database.read_bytes(), original)
            self.assertTrue(base["database_unchanged_by_recall"])
            self.assertEqual(base["errors"], 0)
            self.assertTrue(base["observed_selection"])
            rows = {item["id"]: item for item in base["cases"]}
            self.assertTrue(rows["exact-atl-301"]["hit_at_1"])
            self.assertEqual(rows["exact-atl-301"]["excluded_returned"], [])
            self.assertFalse(rows["state-hypothesis-default"]["false_positive"])
            self.assertEqual(set(base["summary"]), {"dev", "holdout", "all"})

            result = self.run_eval("--cases", str(cases), "--recall-args=--include-hypotheses",
                                   "--output", str(new_path), env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            new = json.loads(new_path.read_text(encoding="utf-8"))
            self.assertEqual(new["recall_args"], ["--include-hypotheses"])

            result = self.run_eval("--compare", str(base_path), str(new_path), env=env)
            self.assertEqual(result.returncode, 1, result.stderr)
            regressions = json.loads(result.stdout)["guard_regressions"]
            self.assertEqual([(item["id"], item["reasons"]) for item in regressions],
                             [("state-hypothesis-default", ["returned an excluded result", "stopped abstaining"])])

    def test_existing_report_is_preserved(self):
        with tempfile.TemporaryDirectory(prefix="richi-semantic-eval-report-") as temporary:
            existing = Path(temporary) / "report.json"
            existing.write_text("existing report")
            result = self.run_eval("--validate-only", "--output", str(existing))
            self.assertEqual(result.returncode, 1)
            self.assertIn("Refusing to overwrite", json.loads(result.stderr)["error"])
            self.assertEqual(existing.read_text(), "existing report")


if __name__ == "__main__":
    unittest.main()
