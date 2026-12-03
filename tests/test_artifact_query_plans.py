"""Exact verification and version sealing use the immutable manifest's composite key."""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import unittest
import uuid
from unittest.mock import patch

import test_artifact_storage
from artifact_legacy_fixture import previous_artifact_layout
from richi import artifact_objects, memory


# Definition distributed in the artifact draft and the first schema 6 stores.
OLD_CLOSE = """CREATE TRIGGER artifact_version_close BEFORE UPDATE OF closed ON artifact_versions WHEN NEW.closed=1 AND
(NOT EXISTS(SELECT 1 FROM artifact_files WHERE version_uid=NEW.version_uid)
 OR (NEW.entry_path IS NOT NULL AND NOT EXISTS(SELECT 1 FROM artifact_files WHERE version_uid=NEW.version_uid AND path=NEW.entry_path)))
BEGIN
    SELECT RAISE(ABORT,'Artifact version requires a complete manifest');
END"""


def close_definition(conn):
    return conn.execute("SELECT sql FROM sqlite_master WHERE type='trigger' AND name='artifact_version_close'").fetchone()[0]


class ArtifactQueryPlans(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.first = self.store.publish()

    def install_previous_layout(self, version):
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("DROP TRIGGER artifact_version_close")
            conn.execute(OLD_CLOSE)
            previous_artifact_layout(conn, version)

    def assert_current_trigger(self):
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], memory.SCHEMA)
            self.assertEqual(close_definition(conn), memory.graph.artifact_close_sql())
        self.assertEqual(self.store.art("receipt", "run1")["version_uid"], self.first["version_uid"])
        self.assertEqual(self.store.run_cli("migrate")["status"], "existing")

    def check_migration(self, version):
        self.install_previous_layout(version)
        self.assertEqual(self.store.run_cli("check")["schema_version"], version)
        with closing(memory.connect(self.store.db, readonly=True)) as before:
            self.assertEqual(close_definition(before), OLD_CLOSE)
        result = self.store.run_cli("migrate")
        self.assertEqual((result["status"], result["from_version"]), ("migrated", version))
        with closing(memory.connect(Path(result["backup"]), readonly=True)) as saved:
            self.assertEqual(close_definition(saved), OLD_CLOSE)
        self.assert_current_trigger()

    def test_explicit_migrate_updates_early_schema_6_trigger_once(self):
        self.check_migration(6)

    def test_draft_migration_updates_the_stored_trigger(self):
        self.check_migration(4)

    def check_restored_trigger(self, version):
        self.install_previous_layout(version)
        bundle = self.store.root / "bundle"
        with patch.object(memory, "SCHEMA", version):
            self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        self.assertEqual(self.store.art("restore", bundle)["status"], "restored")
        self.assert_current_trigger()
        with closing(sqlite3.connect((bundle / "database.sqlite3").as_uri() + "?immutable=1", uri=True)) as saved:
            self.assertEqual(close_definition(saved), OLD_CLOSE)

    def test_draft_bundle_restores_with_current_trigger(self):
        self.check_restored_trigger(4)

    def test_early_schema_6_bundle_restores_with_current_trigger(self):
        self.check_restored_trigger(6)

    def test_verify_seeks_by_manifest_and_optional_path(self):
        cases = [(self.first["version_uri"], 2, "entity_id=? AND version_uid=?"),
                 (self.first["files"][0]["uri"], 1, "entity_id=? AND version_uid=? AND path=?")]
        for uri, count, key in cases:
            with self.subTest(key=key):
                statements = []
                checked = memory.connect(self.store.db, readonly=True)
                checked.set_trace_callback(statements.append)
                with patch.object(memory, "connect", return_value=checked):
                    self.assertEqual(self.store.art("verify", uri)["checked"], count)
                sql = next(s for s in statements if s.startswith("SELECT DISTINCT f.sha256"))
                with closing(memory.connect(self.store.db, readonly=True)) as conn:
                    plan = [r[3] for r in conn.execute("EXPLAIN QUERY PLAN " + sql)]
                self.assertTrue(any("SEARCH f " in step and "(" + key + ")" in step for step in plan), plan)

    def extend_history(self, receipt, last_version, *, produced):
        entity = "artifact:" + receipt["artifact_id"]
        sha = receipt["files"][0]["sha256"]
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            start, parent = conn.execute("""SELECT version,version_uid FROM artifact_versions
                                         WHERE entity_id=? ORDER BY version DESC LIMIT 1""", (entity,)).fetchone()
            for version in range(start + 1, last_version + 1):
                uid = str(uuid.uuid4())
                conn.execute("""INSERT INTO artifact_versions
                    (entity_id,version,version_uid,parent_uid,request_id,digest,project_id,created_at)
                    VALUES (?,?,?,?,?,'trial','search','2026-01-01')""", (entity, version, uid, parent, uid))
                conn.execute("INSERT INTO artifact_files VALUES (?,?,'record',?,'text/plain')", (entity, uid, sha))
                if produced:
                    conn.execute("INSERT INTO artifact_tasks VALUES (?,?,'search','task:compare','produced')",
                                 (entity, uid))
                conn.execute("UPDATE artifact_versions SET closed=1 WHERE version_uid=?", (uid,))
                parent = uid
        return parent

    def test_task_listing_does_not_rescan_a_sibling_cards_history(self):
        sibling = self.store.art("put", self.store.metrics, "--id", "sibling", "--project", "search",
                                 "--type", "benchmark", "--title", "Sibling", "--base", "0",
                                 "--request-id", "sibling", "--task", "task:compare")
        self.extend_history(self.first, 129, produced=False)
        self.extend_history(sibling, 129, produced=True)

        for flags in ([], ["--all-versions"]):
            checked = memory.connect(self.store.db, readonly=True)
            # One scan of either history is fine. Scanning 129 task facts per
            # version exceeds this budget even when only one result is requested.
            checked.set_progress_handler(lambda: 1, 40000)
            with self.subTest(flags=flags), patch.object(memory, "connect", return_value=checked):
                page = self.store.art("list", "--id", "bench", "--project", "search", "--task", "task:compare",
                                      "--role", "produced", "--limit", 1, *flags)
                self.assertEqual([r["matched_version_uri"] for r in page["rows"]], [self.first["version_uri"]])

    def measured(self, *args):
        steps = 0

        def progress():
            nonlocal steps
            steps += 100
            return 0

        checked = memory.connect(self.store.db, readonly=True)
        checked.execute("SELECT id FROM projects LIMIT 1").fetchone()  # Load the schema and planner statistics.
        checked.set_progress_handler(progress, 100)
        with patch.object(memory, "connect", return_value=checked):
            result = self.store.art(*args)
        return result, steps

    def test_workspace_task_history_resolves_each_versions_project_and_roles(self):
        task = self.store.run_cli("entry", "get", "task:compare")
        task["expected_updated_at"] = task.pop("updated_at")
        del task["created_at"]
        task["project_ids"] = ["search", "other"]
        self.store.sqlwrite("entry", task)
        self.store.art("link", "bench", "--project", "other")
        self.store.art("link", self.first["version_uri"], "--project", "other",
                       "--task", "task:compare", "--role", "used")
        self.store.art("put", self.store.metrics, "--id", "a-neighbor", "--title", "Neighbor",
                       "--project", "search", "--type", "note", "--base", 0, "--request-id", "neighbor")
        self.store.run_cli("storage", "optimize", "--apply")
        for size in (96, 256):
            self.extend_history(self.first, size, produced=True)
            for role, project, roles in ((None, None, ["produced", "used"]),
                                         ("produced", "search", ["produced"])):
                flags = ("--role", role) if role else ()
                with self.subTest(versions=size, role=role):
                    page, steps = self.measured("list", "--task", "task:compare", "--all-versions",
                                                "--limit", 1, *flags)
                    row, = page["rows"]
                    self.assertEqual((row["matched_version_uri"], row["project_id"], row["roles"]),
                                     (self.first["version_uri"], project, roles))
                    # Ordering may inspect the whole history once. Resolving each
                    # version's roles by scanning the entire task grows quadratically.
                    self.assertLess(steps, 400 * size + 5000)

    def count_work(self, flags, expected):
        result, steps = self.measured("list", "--count", *flags)
        self.assertEqual(result["count"], expected)
        return steps

    def test_exact_task_count_bounds_irrelevant_facts(self):
        self.check_exact_task_count(legacy=False)

    def test_exact_task_count_bounds_irrelevant_facts_on_schema_six(self):
        self.check_exact_task_count(legacy=True)

    def check_exact_task_count(self, *, legacy):
        store = self.store
        store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                     title="Compare", summary="Compare runs"))
        store.art("link", "bench", "--project", "other")
        flags = ("--id", "bench", "--task", "task:compare")
        second = store.art("put", store.metrics, "--id", "bench", "--project", "search",
                           "--base", self.first["version_uid"], "--request-id", "second")
        store.art("link", second["version_uri"], "--project", "other", "--task", "task:compare", "--role", "used")
        sibling = store.art("put", store.metrics, "--id", "sibling", "--project", "search",
                            "--base", 0, "--request-id", "sibling", "--type", "note", "--title", "Sibling")
        if legacy:
            self.install_previous_layout(6)
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")
        # v1 was produced in search, v2 was used in other. Count both units
        # across projects and check each project/role intersection.
        cases = {}
        for project in (None, "search", "other"):
            for role in (None, "produced", "used"):
                scope = (*flags, *(("--project", project) if project else ()), *(("--role", role) if role else ()))
                versions = sum(project in (None, p) and role in (None, r)
                               for p, r in (("search", "produced"), ("other", "used")))
                cases[scope] = min(1, versions)
                cases[(*scope, "--all-versions")] = versions
        small = {scope: self.count_work(scope, count) for scope, count in cases.items()}

        # One task has a long history on a different card, while many other
        # tasks all share the selected version. Neither is relevant to the count.
        self.extend_history(sibling, 512, produced=True)
        with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
            tasks = [(f"task:reader-{i}",) for i in range(512)]
            conn.executemany("""INSERT INTO entries(id,kind,title,summary,knowledge_state,created_at,updated_at)
                             VALUES (?,'task','Reader','Read runs','hypothesis','2026','2026')""", tasks)
            conn.executemany("INSERT INTO entry_projects VALUES (?,'other')", tasks)
            conn.executemany("INSERT INTO artifact_tasks VALUES ('artifact:bench',?,'other',?,'used')",
                             ((second["version_uid"], task) for task, in tasks))
        for fresh in (False, True):
            if fresh:
                with closing(memory.connect(store.db)) as conn:
                    conn.execute("ANALYZE")
            for scope, count in cases.items():
                with self.subTest(fresh=fresh, scope=scope):
                    self.assertLess(self.count_work(scope, count), small[scope] + 600)

    def test_imported_task_history_skips_unrelated_entry_memberships(self):
        store = self.store
        store.run_cli("storage", "optimize", "--apply")
        imports = [f"reader-{i}" for i in range(8)]
        store.sqlwrite("project", [dict(id=p, name=p) for p in imports])
        store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", *imports[:2]],
                                     title="Compare", summary="Compare runs"))
        for project in imports:
            store.art("link", "bench", "--project", project)
        head = self.extend_history(self.first, 16, produced=True)
        last = store.art("receipt", head)["version_uri"]
        for uri in (self.first["version_uri"], last):
            store.art("link", uri, "--project", imports[0], "--task", "task:compare", "--role", "used")

        def check_page():
            command = ("list", "--task", "task:compare", "--role", "used", "--all-versions", "--limit", 1)
            page, steps = self.measured(*command)
            row, = page["rows"]
            self.assertEqual((row["matched_version_uri"], row["project_id"], row["roles"]),
                             (self.first["version_uri"], imports[0], ["used"]))
            self.assertTrue(page["has_more"])
            # The task and card are unchanged when unrelated entries join the projects.
            self.assertLess(steps, 20000)
            end = store.art(*command, "--after", page["next_after"])
            self.assertEqual([r["matched_version_uri"] for r in end["rows"]], [last])
            self.assertFalse(end["has_more"])

        note_projects = ("search", imports[0])
        for start, end in ((0, 128), (128, 512)):
            store.sqlwrite("entry", [dict(id=f"note:{i}", kind="note", title="Note", summary="Unrelated",
                                          project_ids=[note_projects[i % 2]]) for i in range(start, end)])
            with self.subTest(notes=end, fresh=False):
                check_page()
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")
        with self.subTest(notes=512, fresh=True):
            check_page()

    def test_latest_general_pages_and_suggestions_search_each_produced_history_once(self):
        store = self.store
        # Older SQLite releases may skip ANALYZE during a public optimize.
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")
        cards = [store.art("put", store.metrics, "--id", name, "--title", name, "--type", "note",
                           "--project", "search", "--base", 0, "--request-id", name) for name in ("middle", "tail")]
        store.art("link", cards[0]["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        flags = ("--general", "--project", "search", "--limit", 1)
        first = store.art("list", *flags)
        second = store.art("list", *flags, "--after", first["next_after"])
        hit = store.art("suggest", "middle", *flags)
        for result, key, card in ((first, "rows", cards[0]), (second, "rows", cards[1]),
                                  (hit, "suggestions", cards[0])):
            self.assertEqual([r["matched_version_uri"] for r in result[key]], [card["version_uri"]])
        commands = [(("list", *flags), first), (("list", *flags, "--after", first["next_after"]), second),
                    (("suggest", "middle", *flags), hit)]
        for size in (128, 256):
            parent = self.extend_history(self.first, size, produced=True)
            for command, expected in commands:
                with self.subTest(size=size, command=command):
                    result, steps = self.measured(*command)
                    self.assertEqual(result, expected)
                    # The leading card can require a producer lookup per version.
                    self.assertLess(steps, 100 * size)

        # A matching head ends the descending lookup immediately, even though
        # the same card has hundreds of older versions.
        eligible = store.art("put", store.metrics, "--id", "bench", "--project", "search",
                             "--base", parent, "--request-id", "eligible")
        for refresh in (False, True):
            if refresh:
                with closing(memory.connect(store.db)) as conn:
                    conn.execute("ANALYZE")
            page, steps = self.measured("list", *flags)
            self.assertEqual(page["rows"][0]["matched_version_uri"], eligible["version_uri"])
            self.assertLess(steps, 3000)

    def test_task_counts_seek_each_closed_version_with_stale_and_fresh_statistics(self):
        store = self.store
        store.art("put", store.metrics, "--id", "second", "--title", "Second", "--type", "note", "--project", "search",
                  "--base", 0, "--request-id", "second", "--task", "task:compare")
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")
        flags = ("--task", "task:compare")
        for size, refresh in ((128, False), (256, False), (256, True)):
            self.extend_history(self.first, size, produced=True)
            if refresh:
                with closing(memory.connect(store.db)) as conn:
                    conn.execute("ANALYZE")
            for extra, expected in (((), 2), (("--all-versions",), size + 1)):
                with self.subTest(size=size, extra=extra, refreshed=refresh):
                    self.assertLess(self.count_work(flags + extra, expected), 100 * size)

    def test_tagged_task_counts_parse_tags_once_per_participating_card(self):
        store = self.store
        store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                     title="Compare", summary="Index trials", knowledge_state="confirmed"))
        store.art("link", "bench", "--project", "other")
        for project in ("search", "other"):
            store.art("link", self.first["version_uri"], "--project", project, "--task", "task:compare", "--role", "used")
        parent = self.extend_history(self.first, 256, produced=True)
        with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
            # Unsealed versions can already have task facts.
            conn.execute("""INSERT INTO artifact_versions
                (entity_id,version,version_uid,parent_uid,request_id,digest,project_id,created_at)
                VALUES ('artifact:bench',257,'open',?,'open','trial','search','2026-01-01')""", (parent,))
            conn.execute("INSERT INTO artifact_tasks VALUES ('artifact:bench','open','search','task:compare','produced')")
            conn.execute("ANALYZE")
        flags = ("--id", "bench", "--task", "task:compare", "--tag")
        costs = []
        for padding in ([], [f"tag-{i}" for i in range(64)]):
            with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
                conn.execute("UPDATE entities SET tags=? WHERE id='artifact:bench'", (json.dumps(padding + ["match"]),))
            costs.append([self.count_work((*flags, tag, *extra), expected) for tag, extra, expected in (
                ("match", (), 1), ("match", ("--all-versions",), 256), ("absent", (), 0),
                ("absent", ("--all-versions",), 0))])
        for short, long in zip(*costs):
            self.assertLess(long, short + 1000)

    def test_scoped_history_counts_skip_unrelated_versions(self):
        self.check_scoped_history_counts(early_analyze=False)

    def test_scoped_history_counts_skip_unrelated_versions_after_early_analyze(self):
        self.check_scoped_history_counts(early_analyze=True)

    def check_scoped_history_counts(self, *, early_analyze):
        store = self.store
        store.art("put", store.metrics, "--id", "bench", "--project", "search", "--base", self.first["version_uid"],
                  "--request-id", "second")
        store.art("link", "bench", "--project", "other")
        revision = store.art("list", "--id", "bench")["rows"][0]["updated_at"]
        store.art("tag", "bench", "--add", "common", "--expected-updated-at", revision)
        # Both published versions are imported into "other". The task produced
        # the first version in "search", so both belong to General in "other".
        cases = [
            (("--project", "other"), 2),
            (("--project", "other", "--general"), 2),
            (("--project", "search", "--task", "task:compare"), 1),
            (("--project", "search", "--task", "task:compare", "--tag", "common"), 1),
            (("--project", "search", "--id", "bench"), 2),
        ]

        cases = [(("--all-versions", *flags), expected) for flags, expected in cases]
        if early_analyze:
            with closing(memory.connect(store.db)) as conn:
                conn.execute("ANALYZE")
        baseline = [self.count_work(flags, expected) for flags, expected in cases]
        for index in range(64):
            card = f"neighbor-{index}"
            store.art("put", store.metrics, "--id", card, "--project", "search", "--type", "note",
                      "--title", card, "--request-id", card, "--base", "0")
        with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
            conn.execute("""UPDATE entities SET tags='["common"]' WHERE kind='artifact'""")
        for (flags, expected), before in zip(cases, baseline):
            with self.subTest(flags=flags):
                self.assertLessEqual(self.count_work(flags, expected), before + 300)

    def test_task_and_metadata_counts_skip_unrelated_history_before_and_after_analyze(self):
        store = self.store
        store.art("link", "bench", "--project", "other")
        revision = store.art("list", "--id", "bench")["rows"][0]["updated_at"]
        store.art("tag", "bench", "--expected-updated-at", revision, "--add", "needle")
        sibling = store.art("put", store.metrics, "--id", "sibling", "--project", "search", "--type", "note",
                            "--title", "Sibling", "--request-id", "sibling", "--base", "0")

        cases = [("--project", "search", "--task", "task:compare"),
                 ("--task", "task:compare", "--role", "produced", "--tag", "needle"),
                 ("--all-versions", "--id", "bench"),
                 ("--all-versions", "--project", "other", "--id", "bench"),
                 ("--all-versions", "--tag", "needle")]
        for project in ("search", "other"):
            for metadata in (("--type", "benchmark"), ("--tag", "needle")):
                cases.append(("--all-versions", "--project", project, *metadata))
        cases.append(("--all-versions", "--project", "other", "--general", "--tag", "needle"))
        baseline = [self.count_work(flags, 1) for flags in cases]
        for index in range(96):
            sibling = store.art("put", store.metrics, "--id", "sibling", "--project", "search",
                                "--base", sibling["version_uid"], "--request-id", f"sibling-{index}")
        for analyzed in (False, True):
            if analyzed:
                with closing(memory.connect(store.db)) as conn:
                    conn.execute("ANALYZE")
            for flags, before in zip(cases, baseline):
                with self.subTest(flags=flags, analyzed=analyzed):
                    self.assertLessEqual(self.count_work(flags, 1), before + 300)

    def test_hashing_all_verification_scopes_releases_the_wal_snapshot(self):
        store = self.store
        read = artifact_objects.verified
        cases = [((), 2), ((self.first["version_uri"],), 2), ((self.first["files"][0]["uri"],), 1)]
        for index, (scope, expected) in enumerate(cases):
            with self.subTest(scope=scope), closing(memory.connect(store.db)) as writer:
                writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                checkpoints = []

                def verify_after_write(*args, **kwargs):
                    with memory.transaction(writer):
                        memory.project_put(writer, dict(id=f"checkpoint-{index}-{len(checkpoints)}", name="Trial"))
                    _, pages, copied = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                    self.assertGreater(pages, 0)
                    self.assertEqual(copied, pages)
                    checkpoints.append(copied)
                    return read(*args, **kwargs)

                with patch.object(artifact_objects, "verified", verify_after_write):
                    self.assertEqual(store.art("verify", *scope)["checked"], expected)
                self.assertEqual(len(checkpoints), expected)

    def test_workspace_verify_covers_multiple_digest_pages_and_counts_duplicates_once(self):
        for index in range(260):
            (self.store.source / str(index)).write_text(str(index))
        self.store.art("put", self.store.source, "--id", "bench", "--base", self.first["version_uid"],
                       "--project", "search", "--request-id", "many")
        self.assertEqual(self.store.art("verify")["checked"], 262)

    def test_explicit_empty_scope_and_restore_attempts_fail_without_scanning(self):
        with patch.object(artifact_objects, "verified", side_effect=AssertionError("unexpected file read")):
            self.store.assertCode("invalid_path", self.store.art, "verify", "")
            self.store.assertCode("invalid_path", self.store.run_cli, "--project-path", self.store.root / "repo",
                                  "artifact", "verify", "")
            self.store.assertCode("invalid_path", self.store.art, "restore", "")
            for flag in ("--resume-pending", "--abort-pending"):
                self.store.assertCode("restore_conflict", self.store.art, "restore", flag, "")

    def test_close_checks_only_the_version_being_sealed(self):
        # The last version in index order has one file; the previous one has 1000.
        bulk = "00000000-0000-4000-8000-000000000001"
        last = "ffffffff-ffff-4fff-bfff-ffffffffffff"
        sha = self.first["files"][0]["sha256"]
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            def start(number, uid, parent, entry):
                conn.execute("""INSERT INTO artifact_versions
                    (entity_id,version,version_uid,parent_uid,request_id,digest,project_id,entry_path,created_at)
                    VALUES ('artifact:bench',?,?,?,?,'test','search',?,'2026-01-01')""",
                    (number, uid, parent, uid, entry))

            def add_files(uid, names):
                conn.executemany("INSERT INTO artifact_files VALUES ('artifact:bench',?,?,?,'text/plain')",
                                 ((uid, name, sha) for name in names))

            def seal(uid):
                conn.execute("UPDATE artifact_versions SET closed=1 WHERE version_uid=?", (uid,))

            start(2, bulk, self.first["version_uid"], None)
            add_files(bulk, (str(i) for i in range(1000)))
            seal(bulk)
            start(3, last, bulk, "record")
            # A full scan of the preceding manifest would exceed 1000 VM instructions.
            conn.set_progress_handler(lambda: 1, 1000)
            try:
                with self.assertRaisesRegex(sqlite3.IntegrityError, "complete manifest"):
                    seal(last)
                add_files(last, ["another"])
                with self.assertRaisesRegex(sqlite3.IntegrityError, "complete manifest"):
                    seal(last)
                add_files(last, ["record"])
                seal(last)
            finally:
                conn.set_progress_handler(None, 0)

    def test_general_history_pages_skip_foreign_versions_and_seek_each_producer(self):
        store = self.store

        def append(previous, project, name, *flags):
            return store.art("put", store.metrics, "--id", previous["artifact_id"], "--project", project,
                             "--base", previous["version_uid"], "--request-id", name, *flags)

        first = append(self.first, "search", "first-general")
        second = append(first, "search", "second-general")
        foreign = store.art("put", store.metrics, "--id", "a-foreign", "--project", "other",
                            "--type", "note", "--title", "Foreign history", "--base", "0", "--request-id", "foreign")
        for i in range(256):
            foreign = append(foreign, "other", f"foreign-{i}")
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")
        store.art("link", first["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        latest = second
        for i in range(96):
            latest = append(latest, "search", f"produced-{i}", "--task", "task:compare")

        for refresh in (False, True):
            if refresh:
                with closing(memory.connect(store.db)) as conn:
                    conn.execute("ANALYZE")
            with self.subTest(refreshed_statistics=refresh):
                cursor = None
                for expected, has_more in ((first, True), (second, False)):
                    checked = memory.connect(store.db, readonly=True)
                    checked.execute("SELECT id FROM projects LIMIT 1").fetchone()
                    # The last page can inspect the 96 produced versions once.
                    # Rescanning their task facts for every candidate exceeds this budget.
                    checked.set_progress_handler(lambda: 1, 8000)
                    with patch.object(memory, "connect", return_value=checked):
                        page = store.art("list", "--project", "search", "--general", "--all-versions",
                                         "--limit", 1, *(("--after", cursor) if cursor else ()))
                    self.assertEqual([r["matched_version_uri"] for r in page["rows"]], [expected["version_uri"]])
                    self.assertEqual(page["rows"][0]["latest_version_uri"], latest["version_uri"])
                    cursor = page["next_after"]
                    self.assertEqual(bool(cursor), has_more)

    def test_rare_task_and_small_project_reads_seek_past_long_correction_histories(self):
        store = self.store
        store.sqlwrite("entry", dict(id="task:reader", kind="task", project_ids=["other"],
                                     title="Review", summary="Review runs"))
        store.art("link", "bench", "--project", "other")
        flags = ("--task", "task:reader", "--role", "used")
        store.art("link", self.first["version_uri"], "--project", "other", *flags)
        sibling = store.art("put", store.metrics, "--id", "sibling", "--project", "search",
                            "--type", "note", "--title", "Other runs", "--base", 0, "--request-id", "sibling")
        commands = [("list", *flags), ("list", *flags, "--project", "other", "--all-versions"),
                    ("list", *flags, "--all-versions", "--count"), ("suggest", "metrics", *flags),
                    ("list", "--project", "other", "--all-versions", "--count"), ("suggest", "metrics", "--project", "other")]
        baseline = {}
        for start, stop in ((1, 2), (3, 1024)):
            self.extend_history(sibling, stop, produced=True)
            with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
                conn.executemany("""INSERT INTO artifact_task_events
                    VALUES ('artifact:bench',?,'other','task:reader','used',?,?,?,'2026-01-01T10:00:00Z',
                            (SELECT value FROM metadata WHERE key='artifact_generation'))""",
                    ((self.first["version_uid"], n, "revoked" if n % 2 else "reinstated", "Verified trial")
                     for n in range(start, stop + 1)))
            for fresh in (False, True):
                if fresh:
                    with closing(memory.connect(store.db)) as conn:
                        conn.execute("ANALYZE")
                with closing(memory.connect(store.db, readonly=True)) as conn:
                    source = memory.graph.artifact_task_source(conn)
                    conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
                    # Both incident-link lookups must seek the selected scope,
                    # including when the corrected fact has a thousand revisions.
                    conn.set_progress_handler(lambda: 1, 1500)
                    for ref, origin, kind in (("entry:task:reader", "artifact_task", "used_artifact"),
                                              ("project:other", None, "belongs_to_project")):
                        links = memory.graph.links_at(conn, source, ref, "other", origin)
                        self.assertEqual([r["kind"] for r in links if r["origin"].startswith("artifact_")], [kind])
                for command in commands:
                    with self.subTest(revisions=stop, fresh=fresh, command=command):
                        result, steps = self.measured(*command)
                        if "--count" in command:
                            self.assertEqual(result["count"], 1)
                        else:
                            rows = result["suggestions"] if command[0] == "suggest" else result["rows"]
                            self.assertEqual([r["matched_version_uri"] for r in rows], [self.first["version_uri"]])
                        if stop == 2:
                            baseline[command] = max(baseline.get(command, 0), steps)
                        else:
                            # A new plan may do extra index probes, but never scan all
                            # sibling versions or all revisions of the selected fact.
                            self.assertLess(steps, baseline[command] + 1500)
