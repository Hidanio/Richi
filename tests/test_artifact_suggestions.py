"""Catalog autocomplete uses visible version metadata, including historical task results."""

from contextlib import closing, redirect_stdout
import io
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_artifact_storage
from richi import artifact_objects, artifact_suggestions, memory, output


class ArtifactSuggestionTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def put(self, identity, title, *, project="search", path=None):
        return self.store.art("put", path or self.store.metrics, "--id", identity, "--base", "0",
                              "--request-id", identity, "--type", "report", "--title", title,
                              "--project", project)

    def mark(self, identity, tag):
        card = self.store.run_cli("entity", "get", "artifact:" + identity)
        self.store.art("tag", identity, "--add", tag, "--expected-updated-at", card["updated_at"])

    def test_type_filter_preserves_the_local_producer_and_exact_file_uri(self):
        bench = self.store.publish()
        self.put("report", "Report")  # Same project and filename as the benchmark.
        hits = self.store.art("suggest", "metr", "--project", "search", "--type", "benchmark")["suggestions"]
        self.assertEqual([hit["file_uri"] for hit in hits], [bench["files"][0]["uri"]])
        self.assertEqual((hits[0]["project_id"], hits[0]["task_id"]), ("search", "task:compare"))

    def test_ranking_only_reads_titles_and_tags_of_selected_cards(self):
        store = self.store
        bench = store.publish()
        self.mark("bench", "Bench mark")
        store.art("link", "bench", "--project", "other")
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")
        for i in range(32):
            self.put(f"trial-{i}", f"Trial {i}", project="other")

        def measure():
            conn = memory.connect(store.db, readonly=True)
            conn.execute("SELECT id FROM projects LIMIT 1").fetchone()  # Load planner statistics before metering.
            steps = 0

            def progress():
                nonlocal steps
                steps += 100
                return 0

            conn.set_progress_handler(progress, 100)
            with patch.object(memory, "connect", return_value=conn), patch.object(
                    artifact_suggestions, "folded", wraps=artifact_suggestions.folded) as folded:
                hits = store.art("suggest", "ben", "--project", "other", "--general")["suggestions"]
            self.assertEqual([(h["kind"], h["label"]) for h in hits], [("title", "Bench"), ("tag", "Bench mark")])
            self.assertEqual(hits[0]["matched_version_uri"], bench["version_uri"])
            return steps, {args[0] for args, _ in folded.call_args_list}

        baseline, _ = measure()
        # Only the workspace grows. Re-scanning entities for each selected title or
        # tag now costs several times as much as handling the visible project itself.
        store.sqlwrite("entity", [
            dict(id=f"concept:hidden-{i}", kind="concept", title=f"Hidden title {i}", summary="Unrelated",
                 tags=[f"Hidden tag {j}" for j in range(8)])
            for i in range(160)
        ])
        steps, ranked = measure()
        self.assertIn("Bench", ranked)
        self.assertIn("Bench mark", ranked)
        self.assertFalse(any(value.startswith("Hidden") for value in ranked))
        self.assertLess(steps, 2 * baseline)

    def test_used_task_returns_exact_files_and_hides_other_projects(self):
        store = self.store
        store.sqlwrite("entry", dict(id="task:audit", kind="task", project_ids=["other"],
                                     title="Audit", summary="Compare baseline"))
        for directory in ("cold", "warm"):
            (store.source / directory).mkdir()
            (store.source / directory / "metrics.json").write_text("baseline")
        first = store.publish()
        store.art("link", "bench", "--project", "other")
        store.art("link", first["version_uri"], "--project", "other", "--task", "task:audit", "--role", "used")
        store.metrics.write_text("updated")
        second = store.art("put", store.metrics, "--id", "bench", "--base", first["version_uid"],
                           "--request-id", "second", "--project", "search", "--task", "task:compare")
        self.put("secret", "Secret metrics", project="search")
        with patch.object(artifact_objects, "regular", side_effect=AssertionError("opened an object")):
            for scope in (("--task", "task:audit", "--role", "used"),
                          ("--project", "other", "--task", "task:audit")):
                result = store.art("suggest", "METR", *scope)
                files = result["suggestions"]
                self.assertEqual(len(files), 3)
                self.assertEqual({row["file_uri"] for row in files},
                                 {f["uri"] for f in first["files"] if f["path"].endswith("metrics.json")})
                for row in files:
                    self.assertEqual((row["kind"], row["version"], row["matched_version_uri"], row["latest_version_uri"]),
                                     ("file", 1, first["version_uri"], second["version_uri"]))
                    self.assertEqual((row["project_id"], row["task_id"]), ("other", "task:audit"))
                    self.assertTrue(row["external_project"])
                    self.assertNotIn("publication_project", row)
            # The same globally latest version is visible through a linked project,
            # but its publishing task belongs to a different project.
            scoped = store.art("suggest", "metr", "--project", "other", "--general")["suggestions"]
            self.assertEqual([(r["version"], r["project_id"], r["task_id"]) for r in scoped], [(2, "other", None)])
            self.assertTrue(scoped[0]["external_project"])
            self.assertFalse(store.art("suggest", "secret", "--project", "other")["suggestions"])
            self.assertFalse(store.art("suggest", "cold", "--project", "other", "--task", "task:audit")["suggestions"])

        # A task may itself belong to two projects. A task-only suggestion
        # must not invent a single project when there are two matching uses.
        task = store.run_cli("entry", "get", "task:audit")
        task["expected_updated_at"] = task.pop("updated_at")
        task.pop("created_at")
        store.sqlwrite("entry", dict(task, project_ids=["search", "other"]))
        store.art("link", first["version_uri"], "--project", "search", "--task", "task:audit", "--role", "used")
        ambiguous = store.art("suggest", "metr", "--task", "task:audit", "--role", "used")
        self.assertEqual({r["project_id"] for r in ambiguous["suggestions"]}, {None})

    def test_word_prefixes_tags_and_full_filtered_catalog(self):
        store = self.store
        self.put("aaa", "Первый")
        self.put("bbb", "Второй")
        self.put("zzz", "Итоговыи\u0306 ОТЧЁТ по индексам")
        self.put("hidden", "Отчёт другой команды", project="other")
        self.mark("aaa", "Ёмкость")
        self.mark("zzz", "Ёмкость")
        self.mark("zzz", "Рабочая ёмкость")
        self.mark("hidden", "Ёмкость скрытая")
        with patch.object(artifact_objects, "regular", side_effect=AssertionError("opened an object")):
            for prefix in ("отче", "ОТЧЁ", "итоговый"):
                result = store.art("suggest", prefix, "--project", "search", "--tag", "Ёмкость", "--limit", 1)
                self.assertEqual([r["artifact_id"] for r in result["suggestions"]], ["zzz"])
                self.assertFalse(result["truncated"])
            tags = store.art("suggest", "емк", "--project", "search")["suggestions"]
            self.assertEqual(tags, [{"kind": "tag", "label": "Ёмкость"},
                                    {"kind": "tag", "label": "Рабочая ёмкость"}])
            self.assertFalse(store.art("suggest", "ндекса", "--project", "search")["suggestions"])
            self.assertFalse(store.art("suggest", "%", "--project", "search")["suggestions"])
            files = store.art("suggest", "metrics.json", "--project", "search", "--limit", 2)
            self.assertTrue(files["truncated"])
            self.assertEqual(len(files["suggestions"]), 2)
            store.assertCode("invalid_reference", store.art, "suggest", " ")

    def test_marks_inside_words_and_separators_in_titles_files_and_tags(self):
        store = self.store
        accented = "Прове\u0301рено"
        filename = store.source / (accented + ".json")
        filename.write_text("{}")
        self.put("accented", accented, path=filename)
        self.mark("accented", accented)
        # Spacing and enclosing marks can have a combining class of zero.
        self.mark("accented", "कारण")
        self.mark("accented", "1\u20e3score")
        for prefix in ("рено", "रण", "score"):
            with self.subTest(prefix=prefix):
                self.assertEqual(store.art("suggest", prefix)["suggestions"], [])

        filename = store.source / "План-Реновации.json"
        filename.write_text("{}")
        self.put("plan", "План Реновации", path=filename)
        self.mark("plan", "План_Реновации")
        hits = store.art("suggest", "рено")["suggestions"]
        self.assertEqual([(r["kind"], r["label"]) for r in hits],
                         [("title", "План Реновации"), ("file", filename.name), ("tag", "План_Реновации")])
        for label, prefix in (("☀\ufe0fСводка", "свод"), (accented + "-Рено-Рено", "рено-рено")):
            with self.subTest(label=label):
                self.mark("plan", label)
                self.assertEqual(store.art("suggest", prefix)["suggestions"], [{"kind": "tag", "label": label}])

    def test_word_joiner_preserves_word_prefixes_and_default_ranking(self):
        joined = "Прове\u2060рено"
        filename = self.store.source / (joined + ".json")
        filename.write_text("{}")
        receipt = self.put("joined", joined, path=filename)
        self.mark("joined", joined)
        self.mark("joined", "Benchmark")
        for index in range(7):
            self.put(f"neighbor-{index}", joined)
        self.put("renovation", "Я Реновация")

        result = self.store.art("suggest", "рено")
        self.assertEqual([row["label"] for row in result["suggestions"]], ["Я Реновация"])
        self.assertFalse(result["truncated"])
        for prefix in ("проверено", "про\u2060верено"):
            with self.subTest(prefix=prefix):
                hits = self.store.art("suggest", prefix, "--tag", joined)["suggestions"]
                self.assertEqual([(row["kind"], row["label"]) for row in hits],
                                 [("title", joined), ("tag", joined), ("file", filename.name)])
                self.assertEqual(hits[-1]["file_uri"], receipt["files"][0]["uri"])
        self.assertEqual(self.store.art("suggest", "ben\u2060ch")["suggestions"],
                         [{"kind": "tag", "label": "Benchmark"}])

    def test_soft_hyphen_and_join_controls_are_transparent_inside_words(self):
        soft_hyphen = "Прове\u00adрено"
        filename = self.store.source / (soft_hyphen + ".json")
        filename.write_text("{}")
        self.put("checked", soft_hyphen, path=filename)
        conjunct = "क्\u200dषमा"
        persian = "می\u200cدانم"
        separated = "Отчёт\u200bПлан"
        for label in (conjunct, persian, separated):
            self.mark("checked", label)

        for prefix in ("рено", "षमा", "دانم", "отчётплан"):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.store.art("suggest", prefix)["suggestions"], [])
        for prefix in ("проверено", "пров\u00adерено"):
            hits = self.store.art("suggest", prefix)["suggestions"]
            self.assertEqual([(r["kind"], r["label"]) for r in hits], [("title", soft_hyphen), ("file", filename.name)])
        for prefix, label in (("क्षमा", conjunct), ("میدانم", persian), ("план", separated)):
            with self.subTest(prefix=prefix):
                self.assertEqual(self.store.art("suggest", prefix)["suggestions"], [{"kind": "tag", "label": label}])
        self.store.assertCode("invalid_reference", self.store.art, "suggest", "\u200d \u00ad\u200c")

    def test_accented_word_suffixes_do_not_fill_the_default_suggestion_limit(self):
        for i in range(8):
            self.put("checked-%d" % i, "Прове\u0301рено %d" % i)
        self.put("renovation", "Я Реновация")
        result = self.store.art("suggest", "рено")
        self.assertEqual([r["label"] for r in result["suggestions"]], ["Я Реновация"])
        self.assertFalse(result["truncated"])

    def test_response_honors_character_budget_and_retains_file_identity(self):
        store = self.store
        for index in range(7):
            self.put("trial-" + str(index), "Long " + "x" * 250)
        result = store.art("suggest", "metr", "--max-chars", 2000)
        self.assertTrue(result["suggestions"])
        self.assertTrue(result["truncated"])
        self.assertLessEqual(len(output.rendered(result)), 2000)
        for row in result["suggestions"]:
            self.assertEqual(store.art("show", row["file_uri"])["file"]["path"], row["path"])

    def suggest_stdout(self, compact, prefix, *args):
        flags = ["--compact-json"] if compact else []
        with redirect_stdout(io.StringIO()) as stdout:
            status = memory.main(["--db", str(self.store.db), *flags, "artifact", "suggest", prefix, *map(str, args)])
        self.assertEqual(status, 0)
        raw = stdout.getvalue()
        self.assertTrue(raw.endswith("\n"))
        return json.loads(raw), len(raw)

    def test_exact_budget_accounts_for_truncation_when_ranking_tags(self):
        self.put("report", "Report")
        preferred = "z" + "я" * 2100
        short = "other zorro"
        self.mark("report", preferred)
        for has_alternative in (False, True):
            if has_alternative:
                self.mark("report", short)
            for compact in (False, True):
                full, boundary = self.suggest_stdout(compact, "z", "--limit", 1)
                self.assertEqual([r["label"] for r in full["suggestions"]], [preferred])
                self.assertEqual(full["truncated"], has_alternative)
                for delta in (-1, 0, 1):
                    with self.subTest(alternative=has_alternative, compact=compact, delta=delta):
                        budget = boundary + delta
                        actual, length = self.suggest_stdout(compact, "z", "--limit", 1, "--max-chars", budget)
                        self.assertLessEqual(length, budget)
                        if delta < 0:
                            self.assertEqual([r["label"] for r in actual["suggestions"]],
                                             [short] if has_alternative else [])
                            self.assertTrue(actual["truncated"])
                        else:
                            self.assertEqual(actual, full)
                            self.assertEqual(length, boundary)

    def test_exact_budget_preserves_ranked_file_uris(self):
        directory = self.store.source / "repeated-measurements-before-the-release"
        directory.mkdir()
        for i in range(8):
            (directory / f"sample-{i}.csv").write_text("1")
        receipt = self.put("matrix", "Release measurement matrix", path=self.store.source)
        uris = [f["uri"] for f in receipt["files"] if f["path"].endswith(".csv")]
        for compact in (False, True):
            first, boundary = self.suggest_stdout(compact, "sample", "--limit", 4)
            self.assertEqual([r["file_uri"] for r in first["suggestions"]], uris[:4])
            self.assertTrue(first["truncated"])
            for delta in (-1, 0, 1):
                with self.subTest(compact=compact, delta=delta):
                    actual, length = self.suggest_stdout(compact, "sample", "--max-chars", boundary + delta)
                    self.assertLessEqual(length, boundary + delta)
                    self.assertTrue(actual["truncated"])
                    self.assertEqual(actual["suggestions"], first["suggestions"][:3 if delta < 0 else 4])
                    if delta >= 0:
                        self.assertEqual(length, boundary)

    def test_actionable_title_survives_higher_ranked_oversized_tags(self):
        store = self.store
        self.put("zorro", "Old Zorro")
        card = store.run_cli("entity", "get", "artifact:zorro")
        card["expected_updated_at"] = card.pop("updated_at")
        card.pop("created_at")
        long_tags = ["z" + "x" * 100001] + ["z" + str(i) + '"' * 1500 for i in range(12)]
        store.sqlwrite("entity", dict(card, tags=long_tags))
        result = store.art("suggest", "z", "--limit", 1, "--max-chars", 2000)
        self.assertTrue(result["truncated"])
        self.assertEqual([(r["kind"], r["label"]) for r in result["suggestions"]], [("title", "Old Zorro")])
        only_oversized = store.art("suggest", "zx", "--max-chars", 2000)
        self.assertEqual(only_oversized, dict(status="ok", suggestions=[], truncated=True))

    def test_budget_skips_file_paths_whose_exact_uri_will_not_fit(self):
        store = self.store
        directory = store.source
        for i in range(4):
            directory = directory / ("в" * 88)
            directory.mkdir()
        for i in range(4):
            (directory / ("z%d.json" % i)).write_text("{}")
        self.put("zorro", "Old Zorro", path=store.source)
        result = store.art("suggest", "z", "--limit", 1, "--max-chars", 2000)
        self.assertEqual([r["label"] for r in result["suggestions"]], ["Old Zorro"])
        self.assertTrue(result["truncated"])

    def test_tag_readers_report_json1_capability_when_unavailable(self):
        store = self.store
        self.put("report", "Report")
        for action in (("list", "--tag", "trial"), ("suggest", "report")):
            conn = memory.connect(store.db, readonly=True)
            conn.set_authorizer(lambda event, name, function, db, trigger:
                                sqlite3.SQLITE_DENY if event == sqlite3.SQLITE_FUNCTION and
                                function == "json_array_length" else sqlite3.SQLITE_OK)
            with self.subTest(action=action), patch.object(memory, "connect", return_value=conn):
                with self.assertRaisesRegex(memory.MemoryError, "SQLite JSON1 support"):
                    store.art(*action)

    def test_prefix_reaches_beyond_first_catalog_page(self):
        store = self.store
        for index in range(50):
            self.put("a-%02d" % index, "Earlier card")
        filename = store.root / "прогон_отчёт.JSON"
        filename.write_text("{}")
        receipt = self.put("last", "Last card", path=filename)
        with patch.object(artifact_objects, "regular", side_effect=AssertionError("opened an object")):
            result = store.art("suggest", "ОТЧЕ", "--limit", 1)
            self.assertFalse(result["truncated"])
            self.assertEqual([r["file_uri"] for r in result["suggestions"]], [receipt["files"][0]["uri"]])
