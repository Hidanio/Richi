"""CLI contracts for comparisons of immutable files and their exact dependencies."""

from contextlib import closing
from unittest.mock import patch
import unittest
import uuid

import test_artifact_storage
from artifact_legacy_fixture import previous_artifact_layout
from richi import artifact_objects, memory, output


class ArtifactDiffTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.art = self.store.art
        self.reject = self.store.assertCode
        self.run1 = self.store.publish()

    def update_run(self):
        return self.art("put", self.store.source, "--id", "bench", "--base", self.run1["version_uid"],
                        "--request-id", "run2", "--project", "search")

    def report(self, request, base, *uses):
        report = self.store.root / "report.md"
        report.write_text("p95 is within the 10 ms budget.")
        return self.art("put", report, "--id", "report", "--type", "report", "--title", "Report",
                        "--base", base, "--project", "other", "--request-id", request,
                        *(word for uri in uses for word in ("--uses", report.name, uri)))

    def test_equal_report_bytes_and_new_exact_source_with_project_visibility(self):
        # Both *target* versions also have identical bytes. Their URIs still identify different evidence.
        run2 = self.update_run()
        old, new = self.run1["files"][0], run2["files"][0]
        self.assertEqual(old["sha256"], new["sha256"])
        common = self.run1["files"][1]["uri"]
        report1 = self.report("report1", "0", old["uri"], common)
        report2 = self.report("report2", report1["version_uid"], new["uri"], common)
        args = ("diff", report1["version_uri"], report2["version_uri"])
        with patch.object(artifact_objects, "blob_path", side_effect=AssertionError("diff read an object")):
            page = self.art(*args)
            self.assertEqual(page["files"], [])
            self.assertFalse(page["has_more"])
            expected = {("removed", old["uri"]), ("added", new["uri"])}
            self.assertEqual({(r["change"], r["target_uri"]) for r in page["uses"]}, expected)
            self.assertEqual({r["sha256"] for r in page["uses"]}, {old["sha256"]})
            hidden = self.art(*args, "--project", "other")
            self.assertEqual(hidden, self.store.run_cli("--project-path", self.store.root / "other", "artifact", *args))
            for row in hidden["uses"]:
                self.assertEqual(row, dict(change=row["change"], source_path="report.md", relation="uses",
                                           target_uri=row["target_uri"], external_project=True))
            self.assertEqual({(r["change"], r["target_uri"]) for r in hidden["uses"]}, expected)
            self.reject("not_found", self.art, *args, "--project", "search")
            self.reject("project_mismatch", self.store.run_cli, "--project-path", self.store.root / "repo",
                        "artifact", *args, "--project", "other")
        # Card membership makes both exact versions visible in the importing project.
        self.art("link", "report", "--project", "search")
        self.assertEqual(self.art(*args, "--project", "search"), page)
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 6)
        self.assertEqual(self.art(*args, "--project", "other"), hidden)

    def test_paths_sizes_digests_and_renames(self):
        self.store.metrics.write_text('{"p95_ms":7.9}')
        (self.store.source / "run.log").rename(self.store.source / "new.log")
        run2 = self.update_run()
        old, new = self.run1["files"], run2["files"]
        args = ("diff", self.run1["version_uri"], run2["version_uri"])
        view = self.art(*args)
        self.assertEqual(view["uses"], [])
        self.assertEqual([r["path"] for r in view["files"]], ["metrics.json", "new.log", "run.log"])

        def metadata(file):
            return {key: file[key] for key in ("sha256", "size_bytes")}

        self.assertEqual(view["files"], [
            dict(path="metrics.json", change="changed", before=metadata(old[0]), after=metadata(new[0])),
            dict(path="new.log", change="added", after=metadata(new[1])),
            dict(path="run.log", change="removed", before=metadata(old[1])),
        ])
        reverse = self.art("diff", args[2], args[1])
        self.assertEqual((view["before_uri"], view["after_uri"]), (args[1], args[2]))
        self.assertEqual((reverse["before_uri"], reverse["after_uri"]), (args[2], args[1]))
        self.assertEqual([r["change"] for r in reverse["files"]], ["changed", "removed", "added"])
        self.assertEqual(reverse["files"][0]["before"], metadata(new[0]))
        same = self.art("diff", args[1], args[1])
        self.assertEqual((same["files"], same["uses"], same["next_after"]), ([], [], None))
        report = self.report("report", "0")
        self.reject("invalid_reference", self.art, "diff", args[1], report["version_uri"])
        self.reject("invalid_reference", self.art, "diff", args[1], new[0]["uri"])
        self.reject("invalid_reference", self.art, "diff", "bench", args[1])
        self.reject("not_found", self.art, "diff", args[1], args[2].replace(run2["version_uid"], str(uuid.uuid4())))
        foreign = args[2].replace(args[2].split("/")[3], str(uuid.uuid4()))
        self.reject("workspace_mismatch", self.art, "diff", foreign, args[2])

    def test_shared_targets_across_source_paths_when_membership_expands_between_pages(self):
        run2 = self.update_run()
        names = ("a.md", "b.md", "c.md")
        src = self.store.root / "reports"
        src.mkdir()
        for name in names:
            (src / name).write_text("See the benchmark.")
        old, new = self.run1["files"][0]["uri"], run2["files"][0]["uri"]

        def publish(key, base, targets):
            flags = [word for name, uri in zip(names, targets) for word in ("--uses", name, uri)]
            return self.art("put", src, "--project", "other", "--id", "report", "--type", "report",
                            "--title", "Report", "--request-id", key, "--base", base, *flags)

        r1 = publish("report1", "0", [old, old, old])
        r2 = publish("report2", r1["version_uid"], [new, old, new])
        pair = ("diff", r1["version_uri"], r2["version_uri"])
        complete = self.art(*pair)
        expected = [(path, kind, uri) for path in ("a.md", "c.md") for kind, uri in (("added", new), ("removed", old))]
        self.assertCountEqual([(r["source_path"], r["change"], r["target_uri"]) for r in complete["uses"]], expected)
        self.assertEqual([r["source_path"] for r in complete["uses"]], ["a.md", "a.md", "c.md", "c.md"])
        first = self.art(*pair, "--project", "other", "--limit", 1)
        self.assertTrue(first["uses"][0]["external_project"])
        self.assertNotIn("sha256", first["uses"][0])
        self.art("link", "bench", "--project", "other")
        r3 = publish("report3", r2["version_uid"], [new, old, new])
        self.art("link", "report", "--project", "search")
        self.art("link", r3["version_uri"], "--task", "task:compare", "--role", "used", "--project", "search")
        scoped = ("--project-path", self.store.root / "other", "artifact", *pair)
        cursor = first["next_after"]
        while cursor:
            page = self.store.run_cli(*scoped, "--after", cursor, "--limit", 1)
            row, = page["uses"]
            self.assertEqual(row, complete["uses"][len(first["uses"])])
            first["uses"].append(row)
            cursor = page["next_after"]
        self.assertEqual(len(first["uses"]), len(expected))
        same = self.art("diff", r2["version_uri"], r3["version_uri"])
        self.assertEqual((same["files"], same["uses"], same["has_more"], same["next_after"]), ([], [], False, None))

    def test_paging_over_both_kinds_and_budget_at_exact_serialized_size(self):
        # One source path, several targets, including a long URI whose escaped bytes must fit intact.
        name = "/".join(["?" * 240] * 4)
        with patch("sys.stdin") as stdin:
            stdin.buffer.read.side_effect = [b"{}", b""]
            long_file = self.art("put", "-", "--name", name, "--id", "long", "--base", "0",
                                 "--title", "Long", "--type", "json", "--project", "search", "--request-id", "long")
        report1 = self.report("report1", "0")
        (self.store.root / "report.md").write_text("revised")
        report2 = self.art("put", self.store.root / "report.md", "--id", "report", "--base", report1["version_uid"],
                           "--request-id", "report2", "--project", "other", "--uses", "report.md",
                           self.run1["files"][0]["uri"], "--uses", "report.md", self.run1["files"][1]["uri"],
                           "--uses", "report.md", long_file["files"][0]["uri"])
        args = ("diff", report1["version_uri"], report2["version_uri"])
        whole = self.art(*args)
        first = self.art(*args, "--limit", 1)
        self.assertEqual(first["files"], whole["files"])
        self.assertEqual(first["uses"], [])
        cursor = first["next_after"]
        self.reject("invalid_cursor", self.art, "diff", args[2], args[1], "--after", cursor)
        self.reject("invalid_cursor", self.art, *args, "--project", "other", "--after", cursor)
        self.reject("invalid_cursor", self.art, *args, "--after", "malformed")
        self.reject("invalid_cursor", self.art, *args, "--after", cursor[:-1] + ("1" if cursor[-1] == "0" else "0"))
        for compact in (True, False):
            with self.subTest(compact=compact), output.json_mode(compact=compact):
                second = self.art(*args, "--after", cursor, "--max-chars", 2000)
                self.assertLessEqual(len(output.rendered(second)), 2000)
                self.assertEqual(second["files"], [])
                self.assertEqual(second["uses"], whole["uses"][:2])
                with self.assertRaises(memory.MemoryError) as error:
                    self.art(*args, "--after", second["next_after"], "--max-chars", 2000)
                self.assertEqual(error.exception.code, "budget_too_small")
                required = error.exception.details["required_chars"]
                last = self.art(*args, "--after", second["next_after"], "--max-chars", required)
                self.assertEqual(len(output.rendered(last)), required)
                self.assertEqual(last["uses"], whole["uses"][2:])
                self.assertFalse(last["has_more"])
                self.assertIsNone(last["next_after"])
                for page in (first, second, last):
                    self.assertEqual((page["before_uri"], page["after_uri"]), args[1:])
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("UPDATE metadata SET value=? WHERE key='artifact_generation'", (str(uuid.uuid4()),))
        self.reject("invalid_cursor", self.art, *args, "--after", cursor)

    def test_cursor_is_bound_to_each_version_even_if_its_boundary_row_is_shared(self):
        first = self.run1["version_uri"]
        self.store.metrics.rename(self.store.source / "a-new.json")
        tail = self.store.source / "z.txt"
        tail.write_text("second")
        second = self.update_run()
        pair = ("diff", first, second["version_uri"])
        added = self.art(*pair, "--limit", 1)
        removed = self.art(*pair, "--limit", 1, "--after", added["next_after"])
        self.assertEqual([(page["files"][0]["path"], page["files"][0]["change"]) for page in (added, removed)],
                         [("a-new.json", "added"), ("metrics.json", "removed")])
        tail.write_text("third")
        third = self.art("put", self.store.source, "--id", "bench", "--base", second["version_uid"],
                         "--request-id", "run3", "--project", "search")["version_uri"]
        # The added row belongs to the unchanged right endpoint. The removed row belongs to the left.
        self.reject("invalid_cursor", self.art, "diff", third, second["version_uri"], "--after", added["next_after"])
        self.reject("invalid_cursor", self.art, "diff", first, third, "--after", removed["next_after"])
        self.assertEqual(self.art(*pair, "--after", removed["next_after"])["files"][0]["path"], "z.txt")

    def test_late_pages_seek_within_manifests_and_within_one_sources_many_targets(self):
        source = self.report("report1", "0")
        # All synthetic files share one blob, and one report file references every target.
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            def open_version(card):
                uid = str(uuid.uuid4())
                entity = "artifact:" + card["artifact_id"]
                conn.execute("""INSERT INTO artifact_versions
                    (entity_id,version,version_uid,parent_uid,request_id,digest,project_id,created_at)
                    VALUES (?,2,?,?,?,'fixture',?,'2026-01-01')""",
                             (entity, uid, card["version_uid"], uid, card["project_id"]))
                return entity, uid

            entity, targets = open_version(self.run1)
            sha = self.run1["files"][0]["sha256"]
            names = [f"file{i:04}" for i in range(900)]
            conn.executemany("INSERT INTO artifact_files VALUES (?,?,?,?,'text/plain')",
                             ((entity, targets, name, sha) for name in names))
            conn.execute("UPDATE artifact_versions SET closed=1 WHERE version_uid=?", (targets,))
            report, report_uid = open_version(source)
            conn.execute("INSERT INTO artifact_files VALUES (?,?,'report.md',?,'text/markdown')",
                         (report, report_uid, source["files"][0]["sha256"]))
            conn.executemany("INSERT INTO artifact_file_links VALUES (?,?,'report.md','uses',?,?,?)",
                             ((report, report_uid, entity, targets, name) for name in names))
            conn.execute("UPDATE artifact_versions SET closed=1 WHERE version_uid=?", (report_uid,))
            conn.execute("ANALYZE")

        for card, uid, section in ((self.run1, targets, "files"), (source, report_uid, "uses")):
            with self.subTest(section=section):
                old_uri = card["version_uri"]
                args = ("diff", old_uri, old_uri.replace(card["version_uid"], uid))
                cursor = []
                for _ in range(4):
                    page = self.art(*args, "--limit", 200, "--max-chars", 100000, *cursor)
                    self.assertEqual(len(page[section]), 200)
                    cursor = ["--after", page["next_after"]]
                conn = memory.connect(self.store.db, readonly=True)
                conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
                # The next row needs two short index ranges. Replaying the 800-row prefix exceeds this budget.
                conn.set_progress_handler(lambda: 1, 6000)
                with patch.object(memory, "connect", return_value=conn):
                    page = self.art(*args, "--limit", 1, *cursor)
                row, = page[section]
                self.assertEqual(row.get("path") or row["target_uri"].rsplit("/", 1)[1], "file0800")

    def test_multi_entity_uses_and_foreign_rowid_cursors(self):
        from richi import artifact_diff
        from richi.artifact_format import digest

        # Ensure alpha_uid > beta_uid while "artifact:alpha" < "artifact:beta" so paired() relies on entity_id order.
        with patch("richi.artifacts.uuid.uuid4", side_effect=[
            uuid.UUID("ffffffff-0000-4000-8000-000000000001"),
            uuid.UUID("00000000-0000-4000-8000-000000000002"),
        ]):
            alpha = self.art("put", self.store.metrics, "--id", "alpha", "--type", "benchmark",
                             "--title", "Alpha", "--project", "search", "--base", "0", "--request-id", "alpha-1")
            beta = self.art("put", self.store.metrics, "--id", "beta", "--type", "benchmark",
                            "--title", "Beta", "--project", "search", "--base", "0", "--request-id", "beta-1")
        self.assertGreater(alpha["version_uid"], beta["version_uid"])

        rpt = self.store.root / "multi.md"
        rpt.write_text("v1")
        v1 = self.art("put", rpt, "--id", "multi", "--type", "report", "--title", "Multi", "--project", "search",
                      "--base", "0", "--request-id", "m1", "--uses", "multi.md", alpha["files"][0]["uri"],
                      "--uses", "multi.md", beta["files"][0]["uri"])
        v2 = self.art("put", rpt, "--id", "multi", "--project", "search", "--base", v1["version_uid"],
                      "--request-id", "m2", "--uses", "multi.md", beta["files"][0]["uri"])
        diff = self.art("diff", v1["version_uri"], v2["version_uri"])
        self.assertEqual([(u["change"], u["target_uri"]) for u in diff["uses"]],
                         [("removed", alpha["files"][0]["uri"])])

        secret = self.store.root / "secret-roadmap.md"
        secret.write_text("confidential")
        foreign = self.art("put", secret, "--id", "secret", "--type", "report", "--title", "Secret",
                           "--project", "other", "--base", "0", "--request-id", "sec-1",
                           "--uses", "secret-roadmap.md", alpha["files"][0]["uri"])
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            foreign_rowid = conn.execute(
                "SELECT rowid FROM artifact_files WHERE entity_id='artifact:secret' AND version_uid=?",
                (foreign["version_uid"],),
            ).fetchone()[0]
            foreign_use = conn.execute(
                "SELECT rowid, src_path, dst_id AS entity_id, dst_version_uid AS version_uid, dst_path AS path "
                "FROM artifact_file_links WHERE src_id='artifact:secret' AND src_version_uid=?",
                (foreign["version_uid"],),
            ).fetchone()
            generation = conn.execute("SELECT value FROM metadata WHERE key='artifact_generation'").fetchone()[0]
        store_uuid = v1["version_uri"].split("/")[3]
        scope = digest(["diff", store_uuid, generation, "search", "artifact:multi",
                        v1["version_uid"], v2["version_uid"]])
        forged = artifact_diff.continuation(scope, "files", foreign_rowid, "secret-roadmap.md")
        self.reject("invalid_cursor", self.art, "diff", v1["version_uri"], v2["version_uri"],
                    "--project", "search", "--after", forged)
        forged_use = artifact_diff.continuation(scope, "uses", foreign_use["rowid"],
                                                artifact_diff.use_key(foreign_use))
        self.reject("invalid_cursor", self.art, "diff", v1["version_uri"], v2["version_uri"],
                    "--project", "search", "--after", forged_use)
