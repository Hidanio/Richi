"""Optional semantic evidence: opt-in index, stored questions, other formulations, freshness, filters and budgets."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import re
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_recall as fixtures

from richi import compact
from richi import memory
from richi import recall
from richi import semantic_index


# Words of one concept share a dimension, so a paraphrase or a translation lands
# near its card although no word is shared. Other words get small hashed noise.
CONCEPTS = {"retry": 0, "retries": 0, "retried": 0, "повтор": 0, "повторы": 0, "повторяем": 0, "again": 0,
            "payment": 1, "payments": 1, "оплата": 1, "платежи": 1, "списание": 1, "charge": 1,
            "cache": 2, "кэш": 2, "кэша": 2, "warm": 2, "прогрев": 2,
            "night": 3, "ночью": 3, "quiet": 3, "тихие": 3,
            "backup": 4, "бэкап": 4, "резервная": 4, "копия": 4}
DIMS = 16


def fake_vector(text):
    vector = [0.0] * DIMS
    for word in re.findall(r"\w+", text.casefold()):
        if word in CONCEPTS:
            vector[CONCEPTS[word]] += 1.0
        else:
            vector[8 + sum(map(ord, word)) % 8] += 0.05
    vector[15] += 0.01
    return vector


class FakeEmbeddings(BaseHTTPRequestHandler):
    calls = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeEmbeddings.calls.append(body)
        if self.path == "/v1/rerank":
            payload = {"results": [{"index": i, "relevance_score": i - 10}
                                   for i in reversed(range(len(body["documents"])))]}
        elif self.path == "/v1/embeddings":
            payload = {"data": [{"index": i, "embedding": fake_vector(text)} for i, text in enumerate(body["input"])],
                       "model": body["model"]}
        elif self.path == "/v1/redirect":
            self.send_response(302)
            self.send_header("Location", "/v1/embeddings")
            self.end_headers()
            return
        else:
            self.send_error(404)
            return

        data = json.dumps(payload).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_request(self, code="-", size="-"):
        self.server.requests.append((self.command, self.path))

    def log_message(self, *args):
        pass


class SemanticIndexTests(unittest.TestCase):
    process = fixtures.RecallTests.process
    cli = fixtures.RecallTests.cli
    put = fixtures.RecallTests.put
    entry = fixtures.RecallTests.entry

    def setUp(self):
        fixtures.RecallTests.setUp(self)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeEmbeddings)
        self.server.requests = []
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.endpoint = "http://127.0.0.1:%d/v1" % self.server.server_address[1]
        FakeEmbeddings.calls = []
        self.put("entry", [
            self.entry("fact:n1", title="Повторы вызовов", summary="Повторяем вызов три раза с паузой."),
            self.entry("fact:n2", title="Прогрев кэша", summary="Прогрев кэша перед открытием магазина."),
            self.entry("fact:n3", title="Тихие часы", summary="Ночью рассылки не отправляются.",
                       project_ids=["beta"]),
            self.entry("fact:n4", title="Старое списание", summary="Списание до перехода на новую схему.",
                       knowledge_state="superseded"),
        ])

    def run_semantic(self, action, **options):
        args = SimpleNamespace(action=action, endpoint=None, model=None, template=None, rebuild=False)
        for key, value in options.items():
            setattr(args, key, value)
        conn = memory.connect(self.db, readonly=action == "status")
        try:
            return semantic_index.run(conn, args, memory)
        finally:
            conn.close()

    def build(self, **options):
        options.setdefault("endpoint", self.endpoint)
        options.setdefault("model", "fake-embed")
        return self.run_semantic("build", **options)

    def recall(self, query, **options):
        args = SimpleNamespace(query=query, limit=8, max_chars=16000)
        for key, value in options.items():
            setattr(args, key, value)
        conn = memory.connect(self.db, readonly=True)
        try:
            value = recall.recall(conn, args, memory)
        finally:
            conn.close()
        self.assertLessEqual(len(compact.rendered(value)), args.max_chars)
        self.assertEqual(value["budget"]["output_chars"], len(compact.rendered(value)))
        return value

    def candidate_refs(self, value):
        return [item["ref"] for item in value.get("candidates", [])]

    def test_without_an_index_recall_is_unchanged(self):
        self.assertEqual(self.run_semantic("status")["status"], "absent")
        value = self.recall("how often do we retry?")
        self.assertNotIn("candidates", value)
        self.assertNotIn("semantic", value["selection"])
        self.assertEqual(FakeEmbeddings.calls, [])

    def test_build_is_incremental_and_tracks_edited_cards(self):
        report = self.build()
        self.assertEqual((report["status"], report["records"], report["indexed"], report["embedded"]), ("ready", 4, 4, 4))
        self.assertEqual((report["fragments"], report["embedded_fragments"]), (4, 4))
        self.assertEqual(self.build()["embedded"], 0)
        self.put("entry", self.entry("fact:n1", title="Повторы вызовов", summary="Повторяем вызов пять раз."))
        status = self.run_semantic("status")
        self.assertEqual((status["indexed"], status["stale_or_missing"]), (3, 1))
        self.assertEqual(self.build()["embedded"], 1)
        self.assertEqual(self.run_semantic("status")["stale_or_missing"], 0)

    def test_paraphrase_without_shared_words_appears_as_labelled_candidate(self):
        self.build()
        value = self.recall("how often do we retry?")
        self.assertEqual(value["results"], [])
        self.assertTrue(value["no_match"])
        self.assertEqual(self.candidate_refs(value)[0], "entry:fact:n1")
        top = value["candidates"][0]
        self.assertGreater(top["similarity"], 0.9)
        self.assertEqual(top["read_more"], {"command": "entry get", "id": "fact:n1"})
        self.assertEqual((top["fragment_start"], top["is_excerpt"]), (0, False))
        self.assertEqual(top["summary_excerpt"], "Повторяем вызов три раза с паузой.")
        self.assertEqual(top["found_by"], ["meaning"])
        self.assertIn("Unverified", value["candidates_note"])
        self.assertEqual(value["selection"]["semantic"]["status"], "ok")

    def test_semantic_candidates_preserve_concept_and_tool_projects(self):
        records = fixtures.RecallTests()
        self.put("entity", [records.entity("symbol"), records.entity("utility", kind="tool")])
        self.put("entry", self.entry("trial", knowledge_state="hypothesis", project_ids=["gamma"]))
        self.put("edge", [records.edge("scope", "entity:symbol", "project:beta", kind="used_in"),
                          records.edge("use", "entry:trial", "entity:utility", kind="uses_tool")])
        self.build()

        def scopes(**options):
            leads = self.recall("paraphrase", **options)["candidates"]
            return {lead["ref"]: lead["project_ids"] for lead in leads}

        self.assertEqual(scopes(where="project = 'beta'")["entity:symbol"], ["beta"])
        self.assertEqual(scopes()["entity:utility"], [])
        self.assertEqual(scopes(include_hypotheses=True)["entity:utility"], ["gamma"])

    def test_read_order_scores_scoped_sources_and_returns_verbatim_passages(self):
        self.build()
        value = self.cli("recall", "quiet night", "--where", "project = 'beta'",
                         "--read-order", self.endpoint, "--rerank-model", "scorer")
        self.assertEqual(value["selection"]["read_order"], {"status": "ok", "model": "scorer", "scored": 1})
        top, = value["read_order"]
        self.assertEqual(top["ref"], "entry:fact:n3")
        text = "Ночью рассылки не отправляются."
        self.assertEqual(top["passages"], [{"start": 0, "end": len(text), "text": text}])
        self.assertEqual(FakeEmbeddings.calls[-1]["documents"], ["Тихие часы\n" + text])
        self.assertEqual(value["no_match"], not value["results"])

    def test_read_order_skips_stale_sources_and_obeys_output_budget(self):
        self.build()
        self.put("entry", self.entry("fact:n1", title="Повторы вызовов", summary="Unindexed replacement"))
        result = self.recall("how often do we retry?", read_order=self.endpoint, max_chars=2000)
        self.assertNotIn("entry:fact:n1", [r["ref"] for r in result.get("read_order", [])])
        self.assertFalse(any("Unindexed replacement" in s for s in FakeEmbeddings.calls[-1]["documents"]))
        self.assertFalse(any("Старое списание" in s for s in FakeEmbeddings.calls[-1]["documents"]))
        one = self.recall("how often do we retry?", read_order=self.endpoint, limit=1)
        self.assertEqual(len(one["read_order"]), 1)
        self.assertGreater(one["selection"]["read_order"]["scored"], 1)
        self.assertFalse(one["results"])

    def test_minimum_budget_fallback_counts_all_omitted_leads_and_passages(self):
        project_ids = ["p" * 199 + str(i) for i in range(8)]
        self.put("project", [{"id": p, "name": p, "source": "fixture"} for p in project_ids], action="upsert")
        self.put("entry", self.entry("q" * 200, title="Quasar", project_ids=project_ids,
                                     sources=[{"reference": "https://example.test/" + "r" * 8000}]))
        self.build()
        for command, options in (("recall", ["--read-order", self.endpoint]), ("discover", [])):
            with self.subTest(command=command):
                args = (command, "quasar", *options)
                full = self.cli(*args, "--max-chars", "100000")
                raw = self.process(*args, "--max-chars", "2000").stdout
                small = json.loads(raw)
                budget = small["budget"]
                self.assertEqual(budget["output_chars"], len(raw))
                self.assertLessEqual(len(raw), 2000)
                self.assertFalse(small["no_match"])
                self.assertEqual(small["results"], [])
                self.assertGreater(len(full["candidates"]), 0)
                self.assertEqual(budget["omitted_candidates"], len(full["candidates"]))
                if command == "recall":
                    self.assertEqual(budget["omitted_read_order"], len(full["read_order"]))
                    self.assertEqual(budget["omitted_passages"], 1)

    def test_read_order_protected_and_unavailable_paths(self):
        q = "how often do we retry?"
        self.assertEqual(self.recall(q, read_order=self.endpoint)["selection"]["read_order"]["status"],
                         "semantic_unavailable")
        self.build()
        count = len(FakeEmbeddings.calls)
        exact = self.recall("fact:n1", read_order=self.endpoint)
        self.assertEqual(exact["selection"]["read_order"]["status"], "protected_lookup")
        self.assertEqual(len(FakeEmbeddings.calls), count)
        expected = self.recall(q)
        fallback = self.recall(q, read_order=self.endpoint + "/missing")
        self.assertEqual(fallback["selection"]["read_order"]["status"], "unavailable")
        self.assertEqual(fallback["results"], expected["results"])
        self.assertNotIn("read_order", fallback)
        for invalid in ({"read_order": "https://example.org/v1"}, {"rerank_model": "unused"},
                        {"read_order": self.endpoint, "no_semantic": True}):
            with self.assertRaises(memory.MemoryError):
                self.recall(q, **invalid)

    def test_read_order_validates_all_scores_and_breaks_ties_by_pool_position(self):
        from richi.read_order import ordered_indices
        def response(*pairs):
            return {"results": [{"index": i, "relevance_score": s} for i, s in pairs]}
        self.assertEqual(ordered_indices(response((1, -3), (0, -3)), 2), [0, 1])
        for bad in ({}, response((0, 1)), response((True, 1), (0, 0)), response((0, 1), (0, 2)),
                    response((2, 1), (0, 0)), response((0, float("nan")), (1, 1)),
                    response((0, 1), (1, True))):
            with self.assertRaises(semantic_index.Unavailable):
                ordered_indices(bad, 2)

    def test_read_order_exposes_best_body_windows_for_long_cards(self):
        body = "Обычный факт. " * 180 + " Бэкап носителя ночью. " * 30
        self.put("entry", self.entry("fact:backup", title="Архив", summary=body, project_ids=["gamma"]))
        self.build()
        result = self.recall("backup", where="project = 'gamma'", read_order=self.endpoint)
        top, = result["read_order"]
        self.assertEqual(top["ref"], "entry:fact:backup")
        self.assertEqual(len(top["passages"]), 2)
        self.assertGreater(top["passages"][0]["start"], 0)
        for item in top["passages"]:
            self.assertEqual(body[item["start"]:item["end"]], item["text"])
        self.assertEqual(FakeEmbeddings.calls[-1]["documents"], ["Архив\n" + top["passages"][0]["text"]])

    def test_read_order_keeps_shared_concept_alias_ambiguous(self):
        for name in ("one", "two"):
            self.put("entity", fixtures.RecallTests.entity(self, "concept:" + name, aliases=["cold path"]))
        self.build()
        before = len(FakeEmbeddings.calls)
        result = self.recall("cold path", read_order=self.endpoint, limit=1)
        self.assertEqual(result["ambiguity"]["concept_count"], 2)
        self.assertEqual(result["selection"]["read_order"]["status"], "protected_lookup")
        self.assertEqual(len(FakeEmbeddings.calls), before)

    def test_fragments_cover_the_summary_with_overlap(self):
        size, step = semantic_index.FRAGMENT_CHARS, semantic_index.FRAGMENT_STEP
        self.assertEqual(semantic_index.fragments(""), [(0, "")])
        self.assertEqual(semantic_index.fragments("x" * size), [(0, "x" * size)])
        self.assertEqual([(start, len(body)) for start, body in semantic_index.fragments("x" * (size + 1))],
                         [(0, size), (step, size + 1 - step)])
        text = "".join(chr(0x430 + index % 32) for index in range(5 * size + 7))
        pieces = semantic_index.fragments(text)
        self.assertEqual([start for start, _ in pieces], list(range(0, len(pieces) * step, step)))
        self.assertTrue(all(body == text[start:start + size] and body for start, body in pieces))
        self.assertEqual(pieces[-1][0] + len(pieces[-1][1]), len(text))
        self.assertTrue(all(len(body) == size for _, body in pieces[:-1]))

    def test_detail_deep_in_a_long_card_is_found_through_its_fragment(self):
        filler = "Обычная запись о планировании работ. "
        passage = "Резервная копия снимается раз в сутки, бэкап хранится неделю. "
        summary = (filler * 100)[:2750] + passage + (filler * 60)[:2000]
        self.put("entry", self.entry("fact:long", title="План работ на квартал", summary=summary))
        report = self.build()
        self.assertEqual((report["records"], report["indexed"], report["fragments"]), (5, 5, 8))
        value = self.recall("backup")
        self.assertEqual(value["results"], [])
        top = value["candidates"][0]
        self.assertEqual((top["ref"], top["fragment_start"], top["summary_chars"]), ("entry:fact:long", 2400, len(summary)))
        self.assertTrue(top["is_excerpt"])
        self.assertTrue(top["summary_excerpt"].startswith("[…] "))
        self.assertLessEqual(len(top["summary_excerpt"]), semantic_index.EXCERPT_CHARS + 10)
        self.assertIn(passage.strip(), summary[top["fragment_start"]:top["fragment_start"] + semantic_index.FRAGMENT_CHARS])
        # One card is one candidate, however many of its fragments are near the question.
        self.assertEqual(self.candidate_refs(value).count("entry:fact:long"), 1)
        self.assertEqual(value["selection"]["semantic"]["fragments"], 7)
        # An edit invalidates every fragment of the card at once.
        self.put("entry", self.entry("fact:long", title="План работ на квартал", summary=summary + " Дополнение."))
        self.assertNotIn("entry:fact:long", self.candidate_refs(self.recall("backup")))
        self.assertEqual(self.build()["embedded_fragments"], 4)
        self.assertEqual(self.candidate_refs(self.recall("backup"))[0], "entry:fact:long")

    def test_index_of_an_older_layout_is_ignored_until_rebuilt(self):
        conn = memory.connect(self.db)
        try:
            with memory.transaction(conn, write=True):
                conn.execute("CREATE TABLE richi_semantic_vectors (ref TEXT PRIMARY KEY, content_hash TEXT NOT NULL, "
                             "vector BLOB NOT NULL) WITHOUT ROWID")
                conn.executemany("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                                 [("richi_semantic_version", "1"), ("richi_semantic_endpoint", self.endpoint),
                                  ("richi_semantic_model", "fake-embed"), ("richi_semantic_template", "plain"),
                                  ("richi_semantic_dims", "16")])
        finally:
            conn.close()
        self.assertEqual(self.run_semantic("status")["status"], "unsupported")
        value = self.recall("how often do we retry?")
        self.assertNotIn("candidates", value)
        self.assertEqual(value["selection"]["semantic"]["status"], "unavailable")
        self.assertIn("--rebuild", value["selection"]["semantic"]["reason"])
        self.assertEqual(FakeEmbeddings.calls, [])
        # The recorded endpoint and model are reused, so one command upgrades the index.
        report = self.run_semantic("build")
        self.assertEqual((report["status"], report["rebuilt"], report["indexed"]), ("ready", True, 4))
        conn = memory.connect(self.db, readonly=True)
        try:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'richi_semantic_vectors'").fetchone())
        finally:
            conn.close()
        self.assertEqual(self.candidate_refs(self.recall("how often do we retry?"))[0], "entry:fact:n1")

    def test_candidates_never_repeat_results_and_respect_states_and_filters(self):
        self.build()
        value = self.recall("Прогрев кэша")
        self.assertEqual([item["ref"] for item in value["results"]][:1], ["entry:fact:n2"])
        self.assertNotIn("entry:fact:n2", self.candidate_refs(value))
        self.assertNotIn("entry:fact:n4", self.candidate_refs(self.recall("payment charge")))
        self.assertIn("entry:fact:n4", self.candidate_refs(self.recall("payment charge", include_superseded=True)))
        scoped = self.recall("quiet night", where="project = 'beta'")
        self.assertEqual(set(self.candidate_refs(scoped)), {"entry:fact:n3"})

    def test_edited_card_is_not_served_from_its_old_vector(self):
        self.build()
        self.put("entry", self.entry("fact:n1", title="Повторы вызовов", summary="Повторяем вызов пять раз."))
        value = self.recall("how often do we retry?")
        self.assertNotIn("entry:fact:n1", self.candidate_refs(value))
        self.assertEqual(value["selection"]["semantic"]["not_indexed"], 1)

    def test_issue_keys_exact_routes_and_opt_out_skip_semantic_search(self):
        self.put("entry", self.entry("task:DEMO-17", kind="task", jira_key="DEMO-17"))
        self.build()
        FakeEmbeddings.calls = []
        for query, options in (("DEMO-17 retry", {}), ("fact:n1", {}), ("how often do we retry?", {"no_semantic": True})):
            with self.subTest(query=query):
                value = self.recall(query, **options)
                self.assertNotIn("candidates", value)
        self.assertEqual(FakeEmbeddings.calls, [])

    def test_question_that_mentions_an_issue_key_still_gets_leads(self):
        self.put("entry", self.entry("task:DEMO-42", kind="task", jira_key="DEMO-42", title="DEMO-42: ночные рассылки"))
        self.build()
        value = self.recall("DEMO-42 how often do we retry calls again")
        self.assertEqual(value["selection"]["jira_mode"], "required_whole_key")
        self.assertEqual([item["ref"] for item in value["results"]], ["entry:task:DEMO-42"])
        self.assertEqual(self.candidate_refs(value)[0], "entry:fact:n1")
        # The bare key and a short lookup with it stay scoped to the issue.
        for query in ("DEMO-42", "DEMO-42 retry"):
            with self.subTest(query=query):
                self.assertNotIn("candidates", self.recall(query))

    def test_unreachable_endpoint_keeps_lexical_recall(self):
        self.build()
        self.server.shutdown()
        self.server.server_close()
        value = self.recall("Прогрев кэша")
        self.assertEqual([item["ref"] for item in value["results"]][:1], ["entry:fact:n2"])
        self.assertEqual(value["selection"]["semantic"]["status"], "unavailable")
        self.assertNotIn("candidates", value)

    def test_local_request_does_not_follow_redirects(self):
        with self.assertRaises(semantic_index.Unavailable) as error:
            semantic_index.local_request(self.endpoint, "/redirect", {"model": "fake-embed", "input": ["test"]}, timeout=2)
        self.assertEqual(self.server.requests, [("POST", "/v1/redirect")])
        self.assertEqual(error.exception.__cause__.code, 302)

    def test_only_local_endpoints_and_explicit_model_changes(self):
        for endpoint in ("http://example.com/v1", "http://10.0.0.5:1234/v1", "ftp://127.0.0.1/v1"):
            with self.subTest(endpoint=endpoint), self.assertRaisesRegex(memory.MemoryError, "Semantic endpoint must"):
                self.build(endpoint=endpoint)
        self.build()
        with self.assertRaisesRegex(memory.MemoryError, "pass --rebuild"):
            self.build(model="another-model")
        self.assertEqual(self.build(model="another-model", rebuild=True)["embedded"], 4)
        self.assertEqual(self.run_semantic("status")["model"], "another-model")

    def test_drop_during_rebuild_keeps_index_disabled(self):
        self.build()
        embed = semantic_index.embed

        def embed_after_drop(*args):
            self.run_semantic("drop")
            return embed(*args)

        with patch.object(semantic_index, "embed", side_effect=embed_after_drop):
            with self.assertRaisesRegex(memory.MemoryError, "settings changed"):
                self.build(rebuild=True)
        self.assertEqual(self.run_semantic("status")["status"], "absent")

    def test_drop_removes_index_and_settings(self):
        self.build()
        self.assertTrue(self.run_semantic("drop")["dropped"])
        self.assertEqual(self.run_semantic("status")["status"], "absent")
        self.assertNotIn("candidates", self.recall("how often do we retry?"))

    def test_tight_budget_drops_semantic_candidates_before_results(self):
        self.put("entry", [self.entry("fact:m" + str(number), title="Повторы " + "ж" * 180,
                                      summary="Повторяем " + "ш" * 900) for number in range(5)])
        self.build()
        value = self.recall("how often do we retry?", max_chars=2000)
        omitted = value["budget"].get("omitted_candidates", 0)
        self.assertEqual(omitted + len(value.get("candidates", [])), recall.CANDIDATES)
        self.assertTrue(omitted)
        self.assertTrue(value["truncated"])

    def questions(self, refs):
        return self.run_semantic("questions", json=None, refs=refs)

    def put_questions(self, payload):
        conn = memory.connect(self.db)
        try:
            return semantic_index.questions_put(conn, payload, memory)
        finally:
            conn.close()

    def test_stored_question_brings_its_card_and_is_shown_as_the_match(self):
        self.build()
        self.assertNotEqual(self.candidate_refs(self.recall("backup"))[:1], ["entry:fact:n2"])
        report = self.put_questions([{"ref": "entry:fact:n2", "questions": ["Where is the backup kept?", "  Where is the  backup kept? "]}])
        self.assertEqual((report["cards_with_questions"], report["questions"], report["questions_without_vector"]), (1, 1, 1))
        # A question is a search hint only after it is embedded.
        self.assertFalse(any("matched_question" in item for item in self.recall("backup").get("candidates", [])))
        built = self.build()
        self.assertEqual((built["embedded"], built["embedded_questions"], built["questions_without_vector"]), (0, 1, 0))
        value = self.recall("backup")
        top = value["candidates"][0]
        self.assertEqual((top["ref"], top["matched_question"], top["found_by"]), ("entry:fact:n2", "Where is the backup kept?", ["meaning"]))
        self.assertEqual(value["results"], [])
        self.assertTrue(value["no_match"])
        self.assertEqual(value["selection"]["semantic"]["questions"], 1)
        self.assertEqual(self.questions(["entry:fact:n2"]),
                         {"cards": [{"ref": "entry:fact:n2", "questions": ["Where is the backup kept?"], "embedded": 1}]})
        # The question was embedded under the card's title, so a new title needs a new vector.
        self.put("entry", self.entry("fact:n2", title="Прогрев кэша перед открытием", summary="Прогрев кэша перед открытием магазина."))
        self.assertEqual(self.run_semantic("status")["questions_without_vector"], 1)
        self.build()
        self.assertEqual(self.recall("backup")["candidates"][0]["matched_question"], "Where is the backup kept?")
        # Dropping the index keeps the handwritten questions; an empty list removes them.
        self.assertEqual(self.run_semantic("drop")["questions_kept"], 1)
        self.assertEqual(self.run_semantic("status")["questions"], 1)
        self.assertEqual(self.put_questions([{"ref": "entry:fact:n2", "questions": []}])["questions"], 0)

    def test_historical_recall_uses_card_vectors_but_ignores_undated_questions(self):
        self.build()
        cutoff = memory.now()
        before = self.recall("backup", max_edge_updated_at=cutoff)
        self.assertGreater(before["selection"]["semantic"]["fragments"], 0)
        self.assertNotEqual(self.candidate_refs(before)[0], "entry:fact:n2")

        question = "Where is the backup kept?"
        self.put_questions([{"ref": "entry:fact:n2", "questions": [question]}])
        self.assertEqual(self.build()["embedded_questions"], 1)
        live = self.recall("backup")["candidates"][0]
        self.assertEqual((live["ref"], live["matched_question"]), ("entry:fact:n2", question))
        self.assertEqual(self.recall("backup", max_edge_updated_at=cutoff), before)

    def test_stored_questions_are_validated(self):
        too_many = ["question %d" % number for number in range(semantic_index.MAX_QUESTIONS + 1)]
        for payload, message in (([{"ref": "entry:missing", "questions": ["q"]}], "Unknown card"),
                                 ([{"ref": "entry:fact:n1", "questions": too_many}], "at most"),
                                 ([{"ref": "entry:fact:n1", "questions": ["x" * (semantic_index.MAX_QUESTION_CHARS + 1)]}], "at most"),
                                 ([{"ref": "entry:fact:n1", "questions": [""]}], "nonempty"),
                                 ([{"ref": "entry:fact:n1"}], "ref and questions"),
                                 ([{"ref": "entry:fact:n1", "questions": ["a"]}, {"ref": "entry:fact:n1", "questions": ["b"]}], "Duplicate")):
            with self.subTest(message=message), self.assertRaisesRegex(memory.MemoryError, message):
                self.put_questions(payload)
        self.assertEqual(self.run_semantic("status")["questions"], 0)

    def test_other_formulations_feed_candidates_and_never_results(self):
        # Without an index the words of another formulation still find the card, as an unverified lead.
        value = self.recall("how often do we retry?", also=["повторы вызовов", "How often do we retry?"])
        self.assertEqual(value["results"], [])
        self.assertTrue(value["no_match"])
        self.assertEqual([(item["ref"], item["found_by"]) for item in value["candidates"]], [("entry:fact:n1", ["also:1"])])
        self.assertNotIn("similarity", value["candidates"][0])
        self.assertEqual(value["selection"]["formulations"], 2)
        self.assertNotIn("semantic", value["selection"])
        self.assertEqual(FakeEmbeddings.calls, [])
        # With an index one request embeds every formulation, and agreement of meaning and words ranks first.
        self.build()
        FakeEmbeddings.calls = []
        value = self.recall("how often do we retry?", also=["повторы вызовов"])
        self.assertEqual(FakeEmbeddings.calls, [{"model": "fake-embed", "input": ["how often do we retry?", "повторы вызовов"]}])
        self.assertEqual((value["candidates"][0]["ref"], value["candidates"][0]["found_by"]), ("entry:fact:n1", ["meaning", "also:1"]))
        self.assertEqual(value["results"], [])
        with self.assertRaisesRegex(memory.MemoryError, "At most"):
            self.recall("how often do we retry?", also=["a", "b", "c", "d"])

    def test_meaning_reorders_results_without_changing_their_set(self):
        direct = [{"ref": ref, "reasons": []} for ref in ("entry:a", "entry:b", "entry:c", "entry:d")]
        ranked = [{"ref": "entry:c"}, {"ref": "entry:x"}, {"ref": "entry:b"}]
        ordered = recall.evidence_order(direct, ranked)
        self.assertEqual([item["ref"] for item in ordered], ["entry:c", "entry:b", "entry:a", "entry:d"])
        self.assertEqual([item["reasons"] for item in ordered], [["semantic_rank:1"], ["semantic_rank:3"], [], []])
        self.build()
        value = self.recall("Прогрев кэша перед открытием магазина")
        self.assertEqual(value["selection"]["order"], "words_and_meaning")
        self.assertIn("semantic_rank:1", value["results"][0]["match_reasons"])
        self.assertNotIn("order", self.recall("Прогрев кэша перед открытием магазина", no_semantic=True)["selection"])
        # A lookup of one or two words keeps the lexical order.
        short = self.recall("Прогрев кэша")
        self.assertNotIn("order", short["selection"])
        self.assertFalse(any(reason.startswith("semantic_rank") for reason in short["results"][0]["match_reasons"]))

    def test_meaning_preserves_lexical_graph_seeds_and_result_limit(self):
        query = "widget queue ledger"
        self.put("entry", [self.entry("source-" + str(n), title=query, summary="Generic fact.")
                           for n in range(4)] + [self.entry("edge-only", title="Zucchini", summary="Orchard diagram.")])
        self.put("edge", fixtures.RecallTests.edge(self, "link", "entry:source-3", "entry:edge-only"))
        self.build()
        rank = semantic_index.rank

        def favor_fourth(*args, **kwargs):
            rows, info = rank(*args, **kwargs)
            return [item for item in rows if item["ref"] == "entry:source-3"], info

        for limit in (1, 15):
            with self.subTest(limit=limit), patch.object(semantic_index, "rank", side_effect=favor_fourth):
                lexical = self.recall(query, no_semantic=True, limit=limit, max_chars=100000)
                semantic = self.recall(query, limit=limit, max_chars=100000)
                self.assertEqual(lexical["candidate_count"], 4)
                self.assertEqual(semantic["candidate_count"], lexical["candidate_count"])
                self.assertEqual(semantic["edges"], lexical["edges"])
                self.assertEqual({r["ref"] for r in semantic["results"]}, {r["ref"] for r in lexical["results"]})
                if limit == 15:
                    self.assertEqual(semantic["results"][0]["ref"], "entry:source-3")

    def test_embedding_response_indices_are_a_permutation_before_publication(self):
        def response(indices):
            return {"data": [{"index": index, "embedding": [1, n + 1]} for n, index in enumerate(indices)]}

        for indices in ([0, 0, 2, 3], [1, 2, 3, 4], [False, 1, 2, 3]):
            with self.subTest(indices=indices), patch.object(semantic_index, "local_request", return_value=response(indices)):
                with self.assertRaisesRegex(memory.MemoryError, "each input index exactly once"):
                    self.build()
                self.assertFalse(self.run_semantic("status")["available"])
        with patch.object(semantic_index, "local_request", return_value=response([1, 0])):
            first, second = semantic_index.embed(self.endpoint, "test", ["one", "two"], 1)
            self.assertAlmostEqual(first[1] / first[0], 2)
            self.assertAlmostEqual(second[1] / second[0], 1)

    def test_cli_build_and_recall_do_not_write_during_recall(self):
        built = self.cli("semantic-index", "build", "--endpoint", self.endpoint, "--model", "fake-embed")
        self.assertEqual(built["indexed"], 4)
        before = self.db.read_bytes()
        value = self.cli("recall", "how often do we retry?")
        self.assertEqual(value["candidates"][0]["ref"], "entry:fact:n1")
        self.assertEqual(self.db.read_bytes(), before)
        discovered = self.cli("discover", "how often do we retry?")
        self.assertEqual(discovered["candidates"][0]["ref"], "entry:fact:n1")
        self.assertEqual(discovered["candidates"][0]["fragment_start"], 0)
        self.assertEqual(self.cli("semantic-index", "status")["status"], "ready")
        stored = self.cli("semantic-index", "questions", "--json", "-",
                          payload=[{"ref": "entry:fact:n2", "questions": ["Where is the backup kept?"]}])
        self.assertEqual(stored["questions_without_vector"], 1)
        self.assertEqual(self.cli("semantic-index", "build")["embedded_questions"], 1)
        self.assertEqual(self.cli("semantic-index", "questions", "--ref", "entry:fact:n2")["cards"][0]["embedded"], 1)
        value = self.cli("discover", "backup", "--also", "повторы вызовов")
        found = {item["ref"]: item for item in value["candidates"]}
        self.assertEqual(found["entry:fact:n2"]["matched_question"], "Where is the backup kept?")
        self.assertEqual(found["entry:fact:n1"]["found_by"], ["meaning", "also:1"])


if __name__ == "__main__":
    unittest.main()
