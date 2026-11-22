"""Stemming, ё folding, whole-token numbers and the IDF coverage gate in recall."""
from types import SimpleNamespace
import unittest

import test_recall as fixtures

from richi import compact
from richi import memory
from richi import recall
from richi import stemming


class StemmerTests(unittest.TestCase):
    def test_russian_snowball_reference_words(self):
        for word, expected in (("вагонов", "вагон"), ("важная", "важн"), ("важнейшие", "важн"),
                               ("важничал", "важнича"), ("каменный", "камен"), ("камень", "камен"),
                               ("соединениями", "соединен"), ("соединения", "соединен"),
                               ("поздними", "поздн"), ("поздние", "поздн"), ("отчёты", "отчет")):
            with self.subTest(word=word):
                self.assertEqual(stemming.russian(word), expected)

    def test_english_porter2_reference_words(self):
        for word, expected in (("consignment", "consign"), ("generously", "generous"), ("running", "run"),
                               ("hoping", "hope"), ("happily", "happili"), ("relational", "relat"),
                               ("conditional", "condit"), ("electricity", "electr"), ("ponies", "poni"),
                               ("skies", "sky"), ("retried", "retri"), ("retry", "retri"),
                               ("partitioned", "partit"), ("rotation", "rotat"), ("rotating", "rotat")):
            with self.subTest(word=word):
                self.assertEqual(stemming.english(word), expected)

    def test_only_plain_words_are_stemmed(self):
        for token in ("atl-301", "device_id", "p99", "30", "api", "ok", "accessтокен"):
            with self.subTest(token=token):
                self.assertEqual(stemming.stem(token), token)
        self.assertEqual(stemming.stem("дежурствами"), stemming.stem("дежурства"))


class MatchingHelperTests(unittest.TestCase):
    def test_numbers_match_whole_tokens_only(self):
        self.assertFalse(recall.matches_term("30", "task:atl-3010"))
        self.assertFalse(recall.matches_term("30", "300 rps"))
        self.assertTrue(recall.matches_term("30", "30 дней"))
        self.assertTrue(recall.matches_term("30", "a 30-day window"))
        self.assertTrue(recall.matches_term("retr", "retry schedule"))

    def test_shortlist_prefixes_cover_stems_and_yo(self):
        self.assertEqual(recall.search_prefixes("отчет"), ["отчет", "отчёт"])
        self.assertIn("соединен", recall.search_prefixes("соединениями"))
        self.assertIn("retr", recall.search_prefixes("retried"))
        self.assertEqual(recall.search_prefixes("30"), ["30"])


class CoverageRecallTests(unittest.TestCase):
    setUp = fixtures.RecallTests.setUp
    process = fixtures.RecallTests.process
    cli = fixtures.RecallTests.cli
    put = fixtures.RecallTests.put
    entry = fixtures.RecallTests.entry
    entity = fixtures.RecallTests.entity
    edge = fixtures.RecallTests.edge

    def recall(self, query, **options):
        args = SimpleNamespace(query=query, limit=8, max_chars=16000)
        for key, value in options.items():
            setattr(args, key, value)
        conn = memory.connect(self.db)
        try:
            value = recall.recall(conn, args, memory)
        finally:
            conn.close()
        self.assertLessEqual(len(compact.rendered(value)), args.max_chars)
        self.assertEqual(value["budget"]["output_chars"], len(compact.rendered(value)))
        return value

    def refs(self, value):
        return [item["ref"] for item in value["results"]]

    def seed(self):
        self.put("entry", [
            self.entry("fact:pool", title="Пул соединений к базе", summary="Каждый под держит не больше 20 соединений."),
            self.entry("fact:report", title="Поздние события", summary="Отчёт за день пересчитываем трижды."),
            self.entry("fact:push", title="Push provider fallback",
                       summary="Switch to the backup provider after two minutes of errors."),
            self.entry("task:ATL-3010", title="ATL-3010 webhook dashboard", jira_key="ATL-3010",
                       summary="Lists recent webhook deliveries."),
            self.entry("fact:alias", title="Settlement job", summary="Reconciles balances monthly.",
                       aliases=["monthly settlement run"]),
        ])

    def test_word_forms_and_yo_reach_cards_through_the_shortlist(self):
        self.seed()
        self.assertEqual(self.refs(self.recall("соединениями"))[:1], ["entry:fact:pool"])
        self.assertEqual(self.refs(self.recall("отчеты"))[:1], ["entry:fact:report"])
        self.assertEqual(self.refs(self.recall("поздними событиями"))[:1], ["entry:fact:report"])

    def test_number_in_question_does_not_score_issue_ids(self):
        self.seed()
        value = self.recall("30 webhook")
        card = next(item for item in value["results"] if item["ref"] == "entry:task:ATL-3010")
        self.assertNotIn("30", next(reason for reason in card["match_reasons"] if reason.startswith("keywords:")))

    def test_incidental_word_becomes_a_labelled_weak_candidate(self):
        self.seed()
        value = self.recall("what is the push open rate target for marketing?")
        self.assertTrue(value["no_match"])
        self.assertEqual(value["results"], [])
        self.assertEqual(value["candidate_count"], 0)
        self.assertEqual(value["selection"]["abstention_reason"], "below_coverage_threshold")
        weak = value["weak_candidates"]
        self.assertEqual([item["ref"] for item in weak], ["entry:fact:push"])
        self.assertLess(weak[0]["coverage"], recall.COVERAGE_THRESHOLD)
        self.assertEqual(weak[0]["matched_terms"], ["push"])
        self.assertIn("target", weak[0]["unmatched_terms"])
        self.assertIn("target", value["selection"]["absent_terms"])
        self.assertIn("not answers", value["weak_candidates_note"])

    def test_confident_results_carry_coverage_and_hide_weak_candidates(self):
        self.seed()
        value = self.recall("push provider fallback errors")
        self.assertEqual(self.refs(value)[:1], ["entry:fact:push"])
        self.assertTrue(any(reason.startswith("coverage:") for reason in value["results"][0]["match_reasons"]))
        self.assertNotIn("weak_candidates", value)
        self.assertEqual(value["selection"]["coverage_gate"]["threshold"], recall.COVERAGE_THRESHOLD)

    def test_exact_routes_bypass_the_gate(self):
        self.seed()
        for query, ref in (("ATL-3010", "entry:task:ATL-3010"),
                           ("entry:fact:push", "entry:fact:push"),
                           ("monthly settlement run", "entry:fact:alias")):
            with self.subTest(query=query):
                self.assertEqual(self.refs(self.recall(query))[:1], [ref])

    def test_weak_cards_never_seed_graph_expansion(self):
        self.seed()
        self.put("entry", self.entry("fact:neighbour", title="Unrelated neighbour", summary="Only linked."))
        self.put("edge", self.edge("push-neighbour", "entry:fact:push", "entry:fact:neighbour"))
        value = self.recall("what is the push open rate target for marketing?")
        self.assertEqual(value["results"], [])
        self.assertNotIn("entry:fact:neighbour", [item["ref"] for item in value["weak_candidates"]])

    def test_expected_target_reports_coverage_guard(self):
        self.seed()
        value = self.recall("what is the push open rate target for marketing?", expect="entry:fact:push")
        self.assertEqual(value["explain"]["expected"]["outcome"], "coverage_guard")

    def test_tight_budget_drops_weak_candidates_first_and_says_so(self):
        long_title = "push " + "x" * 190
        self.put("entry", [self.entry("fact:push-" + str(number), title=long_title,
                                      summary="push " + "y" * 900) for number in range(3)])
        value = self.recall("what is the push open rate target for marketing?", max_chars=2000)
        self.assertTrue(value["no_match"])
        self.assertLessEqual(len(value.get("weak_candidates", [])), 3)
        self.assertEqual(value["budget"]["omitted_weak_candidates"], 3 - len(value.get("weak_candidates", [])))
        if value["budget"]["omitted_weak_candidates"]:
            self.assertTrue(value["truncated"])


if __name__ == "__main__":
    unittest.main()
