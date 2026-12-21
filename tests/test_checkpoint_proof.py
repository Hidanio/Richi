"""Regression cases for evidence and environment checks during task handoff."""

from contextlib import closing
import json
import shlex
import shutil
import unittest
from unittest.mock import patch

from richi import artifact_backup, artifact_objects, artifact_workspace, checkpoints, memory
from richi.errors import ArtifactError
import test_checkpoints


point = test_checkpoints.point


class CheckpointProofTests(unittest.TestCase):
    def setUp(self):
        fixture = test_checkpoints.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.store, self.cli, self.put = fixture.store, fixture.cli, fixture.put
        self.scope = (fixture.task, "--project", "search")

    def resume(self, *args):
        return self.cli("checkpoint", "resume", *self.scope, *args)

    def test_resume_verifies_file_and_version_once_and_propagates_loss_through_settled_topics(self):
        self.store.metrics.write_text("latency\n" * 10000)
        publication = self.store.publish()
        file = publication["files"][0]
        record = next(iter(artifact_workspace.registry().values()))
        blob = artifact_objects.blob_path(artifact_workspace.store_root(record), file["sha256"])
        self.assertTrue(blob.resolve().is_relative_to(self.store.root))
        self.put([
            point("root", topic="baseline", status="accepted",
                  sources=[dict(type="artifact", reference=file["uri"], sha256=file["sha256"])]),
            point("middle", topic="choice", status="done", depends_on=["root"]),
            point("version", topic="manifest", sources=[dict(type="artifact", reference=publication["version_uri"])]),
            point("child", topic="follow-up", status="in_progress", depends_on=["middle"]),
        ])
        with patch.object(artifact_objects, "verified", wraps=artifact_objects.verified) as verify:
            result = self.resume()
            self.assertEqual(verify.call_count, len(publication["files"]))
        self.assertEqual(result["settled_count"], 3)
        self.assertEqual(result["items"][0]["recovery_action"], "resume_step")
        with patch.object(artifact_objects, "MAX_FILES", 0):
            self.assertEqual(self.resume("--topic", "baseline")["items"][0]["recovery_action"], "recheck_evidence")
        moved = blob.rename(blob.with_name("saved"))
        for state in ("missing", "corrupt"):
            with self.subTest(state=state):
                if state == "corrupt":
                    data = moved.read_bytes()
                    blob.write_bytes(bytes([data[0] ^ 1]) + data[1:])
                result = self.resume()
                self.assertEqual(result["settled_count"], 0)
                self.assertEqual(result["resumable_count"], 4)
                for item in result["items"]:
                    self.assertEqual(item["recovery_action"], "recheck_evidence")
                    if item["topic"] in ("manifest", "baseline"):
                        self.assertIs(item["all_sources_available"], False)
                        self.assertEqual(item["verified_sources"][0]["status"], "unavailable")
                child = self.resume("--topic", "follow-up")["items"][0]
                self.assertIn("dependency_evidence:root", child["checkpoint"]["recheck_reasons"])

    def test_foreign_entity_and_external_link_are_not_verified(self):
        self.store.art("put", self.store.metrics, "--id", "foreign", "--type", "report",
                       "--title", "Outside", "--base", "0", "--project", "other", "--request-id", "foreign")
        self.put(point(status="in_progress", sources=[{"reference": "entity:artifact:foreign"},
                                                     {"reference": "https://example.test/data"}]))
        item = self.resume()["items"][0]
        self.assertFalse(item["all_sources_available"])
        self.assertEqual(item["recovery_action"], "recheck_evidence")
        self.assertEqual([s["status"] for s in item["verified_sources"]], ["outside_project", "external"])
        self.assertNotIn("Outside", json.dumps(item))

    def test_replaced_tracked_path_prevents_resume_but_manual_review_does_not(self):
        prefix = ("--project-path", self.store.root / "repo", "cleanup")
        receipt = self.cli(*prefix, "start")
        self.addCleanup(shutil.rmtree, receipt["scratch_dir"], ignore_errors=True)
        path = self.store.root / "external"
        path.write_text("measurements")
        self.cli(*prefix, "track", receipt["experiment"], path, "--kind", "temp")
        self.put(point(status="in_progress", cleanup_experiment=receipt["experiment"]))
        item = self.resume()["items"][0]
        self.assertEqual(item["scratch"]["live_items"][0]["status"], "review")
        self.assertEqual(item["recovery_action"], "resume_scratch")
        path.rename(self.store.root / "saved")
        path.write_text("replacement")
        item = self.resume()["items"][0]
        self.assertEqual(item["scratch"]["status"], "partial")
        self.assertTrue(item["scratch"]["live_items"][0]["identity_changed"])
        self.assertEqual(item["recovery_action"], "recreate_environment")

    def test_restore_rejects_malformed_historical_sources_and_receipts(self):
        publication = self.store.publish()
        file = publication["files"][0]
        source = dict(type="artifact", reference=file["uri"], sha256=file["sha256"])
        version = dict(type="artifact", reference=publication["version_uri"])
        foreign = self.store.art("put", self.store.metrics, "--id", "foreign", "--type", "report",
                                 "--title", "Outside", "--base", "0", "--project", "other", "--request-id", "foreign")
        self.put([point(sources=[source, version]), point("next", base="c1")])
        bundle = self.store.root / "malformed"
        self.store.art("backup", "--output", bundle)
        db = bundle / "database.sqlite3"
        db.chmod(0o600)
        manifest = bundle / "manifest.json"
        manifest.chmod(0o600)
        self.store.lose_db()
        key = checkpoints.POINTS + checkpoints.scope_key("search", self.scope[0]) + "c1"
        with closing(memory.connect(db)) as conn:
            original = json.loads(conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()[0])
        for changes in ({"cleanup_experiment": "wrong"}, {"sources": [{"reference": "a", "locator": {}}]},
                        {"conditions": {"workers=3": "2"}}, {"next_step": []},
                        {"sources": [dict(source, sha256="0" * 64)]},
                        {"sources": [dict(version, reference=file["uri"])]},
                        {"sources": [dict(version, sha256=file["sha256"])]},
                        {"sources": [dict(source, reference=file["uri"] + ".missing")]},
                        {"sources": [dict(version, reference=foreign["version_uri"])]},
                        {"sources": [{"reference": "ra:AAAAAAAAAAAAAAAA"}]}):
            with self.subTest(changes=changes):
                with closing(memory.connect(db)) as conn, conn:
                    conn.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps(dict(original, **changes)), key))
                size, sha = artifact_backup.size_digest(db)
                data = json.loads(manifest.read_text())
                data["database"].update(size_bytes=size, sha256=sha)
                manifest.write_text(json.dumps(data))
                with self.assertRaises(ArtifactError) as caught:
                    self.store.art("restore", bundle)
                self.assertEqual(caught.exception.code, "invalid_bundle")

    def test_continuation_commands_roundtrip_flag_like_values(self):
        self.put(point(topic="-baseline", conditions={"--workers": "4", "key": "x ' y"}, status="in_progress"))
        for cmd in self.resume()["continuation"]["commands"]:
            args = shlex.split(cmd)
            res = self.cli(*args[1:])
            if args[1:3] == ["checkpoint", "check"]:
                self.assertEqual(res["action"], "resume")
                self.assertEqual(res["checkpoint"]["topic"], "-baseline")
        for cmd in checkpoints._build_continuation({"id": "-id", "title": "test"}, "--p", [], [], "en")["commands"]:
            self.store.parser.parse_args(shlex.split(cmd)[1:])

    def test_report_links_failures_to_sources_and_preserves_minimal_open_topic(self):
        active = point("active", topic="run", status="in_progress", why="missing shard",
                       by="tester", summary="Collect more data", conditions={"items": "8"})
        del active["revisit_when"]
        self.put([point("first", sources=[{"reference": "one.log", "locator": "line 4"}]),
                  point("second", base="first", sources=[{"reference": "two.log", "locator": "line 8"}]),
                  active])
        report = self.cli("checkpoint", "report", *self.scope)
        failed = {r["checkpoint"]["id"]: r["checkpoint"]["sources"][0] for r in report["rejected_and_failed"]}
        self.assertEqual(failed["first"], {"reference": "one.log", "locator": "line 4"})
        self.assertEqual(failed["second"], {"reference": "two.log", "locator": "line 8"})
        open_item = next(r for r in report["open_items"] if r["id"] == "active")
        for key in ("why", "by", "summary", "conditions", "sources"):
            self.assertEqual(open_item[key], active[key])
        for text in ("missing shard", "tester", "Collect more data", "items=8", "one.log", "line 8"):
            self.assertIn(text, report["markdown"])
        with patch.object(checkpoints, "_REPORT_FAILED_LIMIT", 1):
            limited = self.cli("checkpoint", "report", *self.scope)
            self.assertEqual(limited["rejected_and_failed_omitted"], 1)
            history = self.cli(*shlex.split(limited["history_command"])[1:])
            self.assertIn("first", [p["id"] for p in history["items"]])
