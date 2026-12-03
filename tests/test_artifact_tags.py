"""Card tags use graph history and leave published versions intact."""

import json
import unittest

import test_artifact_storage
from richi import memory


class ArtifactTagTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.version = self.store.publish()

    def card(self, *args):
        return self.store.run_cli("entity", "get", "artifact:bench", *args)

    def tag(self, timestamp, *args):
        return self.store.art("tag", "bench", "--expected-updated-at", timestamp, *args)

    def test_edit_and_retry_preserve_files_source_and_graph_history(self):
        card = self.card()
        original_time = card["updated_at"]
        added = self.tag(original_time, "--add", "индексы", "--add", "p95", "--add", "p95")
        self.assertEqual((added["status"], added["artifact_id"], added["tags"]),
                         ("updated", "bench", ["p95", "индексы"]))
        self.assertNotEqual(added["updated_at"], original_time)
        retry = self.tag(original_time, "--add", "индексы", "--add", "p95")
        self.assertEqual(retry, dict(added, status="unchanged"))
        self.store.assertCode("version_conflict", self.tag, original_time, "--remove", "p95")
        self.assertEqual(self.card()["tags"], added["tags"])

        updated = self.tag(added["updated_at"], "--remove", "p95", "--add", "latency")
        history = self.card("--history")["history"]
        self.assertEqual(len(history), 3)
        self.assertEqual(history[-1]["before"]["tags"], added["tags"])
        self.assertEqual(history[-1]["after"]["tags"], ["latency", "индексы"])
        self.assertEqual(self.card()["updated_at"], updated["updated_at"])
        self.assertEqual(self.card()["sources"], card["sources"])
        self.assertEqual(self.store.art("receipt", "run1")["version_uri"], self.version["version_uri"])
        versions = self.store.art("list", "--all-versions")["rows"]
        self.assertEqual([row["matched_version_uri"] for row in versions], [self.version["version_uri"]])
        self.assertEqual(self.store.art("cat", self.version["files"][0]["uri"])["text"], '{"p95_ms":8.4}')
        self.assertEqual(self.store.run_cli("query", "count", "--family", "entity", "--project", "search",
                                           "--where", "tags HAS 'latency'")["count"], 1)

    def test_generic_put_and_explicit_or_bound_project_membership(self):
        store = self.store
        card = self.card()
        stamp = card.pop("updated_at")
        del card["created_at"]
        payload = dict(card, expected_updated_at=stamp, title="Measured", tags=["shared"])
        path = store.root / "payload.json"
        path.write_text(json.dumps(payload))
        store.assertCode("not_found", self.tag, stamp, "--project", "other", "--add", "shared")
        store.assertCode("not_found", store.run_cli, "--project-path", store.root / "other", "artifact",
                         "tag", "bench", "--expected-updated-at", stamp, "--add", "shared")
        store.assertCode("not_found", store.run_cli, "--project-path", store.root / "other", "entity",
                         "put", "--json", path)
        for bad in (dict(payload, summary="unmanaged"), dict(card, tags=["missing timestamp"])):
            with self.assertRaises(memory.MemoryError):
                store.sqlwrite("entity", bad)
        self.assertEqual(self.card()["updated_at"], stamp)
        store.art("link", "bench", "--project", "other")
        store.run_cli("--project-path", store.root / "other", "entity", "put", "--json", path)
        self.assertEqual(self.card()["title"], "Measured")
        edited = self.tag(self.card()["updated_at"], "--project", "search", "--add", "also shared")
        self.assertEqual(edited["tags"], ["also shared", "shared"])

    def test_invalid_requests_leave_no_changes(self):
        card = self.card()
        stamp = card["updated_at"]
        for args in ([], ["--add", ""], ["--add", "x", "--remove", "x"],
                     ["--remove", "absent", "--add", "  "]):
            with self.subTest(args=args):
                self.store.assertCode("invalid_reference", self.tag, stamp, *args)
        self.assertEqual(self.card(), card)

    def test_large_existing_tag_does_not_prevent_edit_or_retry(self):
        long_tag = "x" * 120000
        card = self.card()
        card["expected_updated_at"] = card.pop("updated_at")
        del card["created_at"]
        self.store.sqlwrite("entity", dict(card, tags=[long_tag]))
        stamp = self.card()["updated_at"]
        result = self.tag(stamp, "--add", "extra", "--max-chars", 2000)
        self.assertEqual(result["status"], "updated")
        self.assertTrue(result["tags_truncated"])
        self.assertEqual(result["tags"], [])
        self.assertNotEqual(result["updated_at"], stamp)
        target = self.store.run_cli(*result["read_more"]["args"])
        self.assertEqual((target["tags"], target["updated_at"]), (["extra", long_tag], result["updated_at"]))
        self.assertEqual(self.tag(stamp, "--add", "extra"), dict(result, status="unchanged"))
