"""Regression cases for publication preconditions and seekable artifact pages."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch
from uuid import UUID

import test_artifact_storage
from richi import artifact_commands, artifact_objects, artifact_workspace, artifacts, git_evidence, memory


class CatalogPaginationTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        # Reproduce the workspace and version identities used to issue the saved cursors.
        with patch.object(artifact_workspace, "uuid") as identity:
            identity.uuid4.side_effect = [UUID(int=1, version=4), UUID(int=2, version=4)]
            self.store.setUp()
        with patch.object(artifacts, "uuid") as version:
            version.uuid4.return_value = UUID(int=3, version=4)
            self.alpha = self.create("alpha")
        self.beta = self.create("beta")

    def create(self, name):
        return self.store.art("put", self.store.metrics, "--id", name, "--title", name, "--type", "report",
                              "--base", "0", "--project", "search", "--request-id", name)

    def test_list_resumes_cursors_issued_before_catalog_filters(self):
        # Captured from main 5f303e2 with 'list --project search --limit 1', with and without --all-versions.
        checksums = (
            ([], "559db639aff43e4579e237b6c1961380f681efaae98455d2456b16116fdd0a64"),
            (["--all-versions"], "ef05f82f705822684ab1c5ee43e75274f32ad48eaa505a598d8fd247ed47d80a"),
        )
        for flags, checksum in checksums:
            with self.subTest(flags=flags):
                token = self.alpha["version_uid"] + "." + checksum
                args = ["list", "--project", "search", *flags, "--after", token]
                last = self.store.art(*args)
                self.assertEqual([row["matched_version_uri"] for row in last["rows"]], [self.beta["version_uri"]])
                self.assertIsNone(last["next_after"])
                self.store.assertCode("invalid_cursor", self.store.art, *args, "--general")

    def test_general_history_resumes_at_first_version_of_following_card(self):
        second = self.store.art("put", self.store.metrics, "--id", "alpha", "--base", self.alpha["version_uid"],
                                "--project", "search", "--request-id", "second")
        args = ["list", "--project", "search", "--general", "--all-versions", "--limit", 2]
        first = self.store.art(*args)
        self.assertEqual([row["matched_version_uri"] for row in first["rows"]],
                         [self.alpha["version_uri"], second["version_uri"]])
        self.assertTrue(first["has_more"])
        last = self.store.art(*args, "--after", first["next_after"])
        self.assertEqual([row["matched_version_uri"] for row in last["rows"]], [self.beta["version_uri"]])
        self.assertFalse(last["has_more"])
        self.assertIsNone(last["next_after"])


class CatalogRegressionTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def create_args(self, identity, path=None):
        return ["put", path or self.store.metrics, "--id", identity, "--base", "0",
                "--title", identity, "--type", "report", "--project", "search",
                "--request-id", identity]

    def test_checkout_is_rechecked_in_the_publishing_transaction(self):
        store = self.store
        install = artifact_objects.Staging.install

        def reassign(staging, root):
            install(staging, root)
            store.sqlwrite("project", {"id": "search", "name": "Search"})
            store.sqlwrite("project", {"id": "other", "name": "Other", "repo_path": str(store.root / "repo")})

        with patch.object(artifact_objects.Staging, "install", reassign):
            store.assertCode("project_mismatch", store.run_cli, "--project-path", store.root / "repo",
                             "artifact", *self.create_args("wrong"))
        store.assertCode("not_found", store.art, "receipt", "wrong")
        self.assertEqual(store.art("list")["rows"], [])

    def test_explicit_empty_arguments_reject_writes_before_staging(self):
        store = self.store
        first = store.publish()
        with patch.object(artifact_objects.Staging, "visit", side_effect=AssertionError("read input")):
            for flags in (("--task", ""), ("--project", ""), ("--repo-project", ""), ("--commit", ""),
                          ("--repo-project", "", "--commit", ""), ("--repo-project", "search", "--commit", "")):
                with self.subTest(flags=flags):
                    store.assertCode("invalid_reference", store.art, *self.create_args("rejected"), *flags)
            store.assertCode("invalid_reference", store.art, "link", "bench", "--project", "other", "--task", "")
            store.assertCode("invalid_reference", store.run_cli, "--project-path", store.root / "repo",
                             "artifact", *self.create_args("rejected"), "--project", "")
            store.assertCode("invalid_reference", store.art, "link", first["version_uri"],
                             "--project", "search", "--task", "", "--role", "used")
        store.assertCode("not_found", store.art, "receipt", "rejected")
        self.assertEqual(store.art("list", "--project", "other")["rows"], [])
        self.assertEqual(store.art("list", "--task", "task:compare", "--role", "used")["rows"], [])
        self.assertEqual([r["latest_version_uri"] for r in store.art("list")["rows"]], [first["version_uri"]])

    def test_inferred_project_remains_unique_until_publication(self):
        store = self.store
        first = store.publish()
        task = dict(id="task:compare", kind="task", project_ids=["search", "other"],
                    title="Compare", summary="Index trials", knowledge_state="confirmed")
        install = artifact_objects.Staging.install
        for source in ("card", "task"):
            with self.subTest(source=source):
                args = ["put", store.metrics, "--id", "bench", "--base", first["version_uid"], "--request-id", source]
                if source == "task":
                    args.extend(["--task", task["id"]])

                def add_membership(staging, root):
                    install(staging, root)
                    if source == "card":
                        store.art("link", "bench", "--project", "other")
                    else:
                        store.sqlwrite("entry", task)

                with patch.object(artifact_objects.Staging, "install", add_membership):
                    store.assertCode("project_mismatch", store.art, *args)
                store.assertCode("not_found", store.art, "receipt", source)
        history = store.art("show", first["version_uri"], "--section", "versions")["versions"]
        self.assertEqual([row["version_uid"] for row in history], [first["version_uid"]])
        self.assertEqual(store.publish()["status"], "replayed")
        self.assertEqual(store.run_cli("--project-path", store.root / "other", "artifact", *args)["project_id"], "other")

    def test_concurrent_receipt_owns_its_original_inferred_project(self):
        store = self.store
        task = dict(id="movable", kind="task", project_ids=["search"], title="Measure", summary="Trial")
        store.sqlwrite("entry", task)
        args = ["put", store.metrics, "--id", "trial", "--base", "0", "--type", "report",
                "--title", "Trial", "--task", "movable", "--request-id", "raced"]
        install = artifact_objects.Staging.install

        def finish_other_publication(staging, root):
            install(staging, root)
            store.sqlwrite("entry", dict(task, project_ids=["other"]))
            with patch.object(artifact_objects.Staging, "install", install):
                self.assertEqual(store.art(*args)["status"], "created")

        with patch.object(artifact_objects.Staging, "install", finish_other_publication):
            receipt = store.art(*args)
        self.assertEqual((receipt["status"], receipt["project_id"], receipt["version"]), ("replayed", "other", 1))

    def test_measured_project_reassignment_checks_repository_and_commit(self):
        store = self.store
        repo = store.root / "repo"
        separate = store.root / "other"
        clone = store.root / "clone"
        linked = store.root / "linked"

        def git(path, *args):
            return subprocess.check_output(["git", "-C", str(path), "-c", "user.name=Fixture",
                                            "-c", "user.email=fixture@example.test", *map(str, args)], text=True).strip()

        git(repo, "init", "-q")
        git(repo, "commit", "--allow-empty", "-qm", "measured")
        oid = git(repo, "rev-parse", "HEAD")
        git(repo, "worktree", "add", "-q", "--detach", linked, oid)
        git(repo, "clone", "--quiet", "--local", repo, clone)
        git(separate, "init", "-q")
        git(separate, "commit", "--allow-empty", "-qm", "other")
        install = artifact_objects.Staging.install

        def register(path):
            store.sqlwrite("project", dict(id="measured", name="Measured", repo_path=str(path)))

        for target in (separate, clone, linked):
            with self.subTest(target=target.name):
                register(repo)
                args = [*self.create_args(target.name), "--repo-project", "measured", "--commit", oid]

                def reassign(staging, root):
                    install(staging, root)
                    register(target)

                with patch.object(artifact_objects.Staging, "install", reassign):
                    if target == linked:
                        self.assertEqual(store.art(*args)["status"], "created")
                    else:
                        store.assertCode("invalid_reference", store.art, *args)
                        store.assertCode("not_found", store.art, "receipt", target.name)

        linked.rename(store.root / "offline")
        with patch.object(artifacts, "measured_repository", side_effect=AssertionError("rechecked Git on replay")):
            self.assertEqual(store.art(*args)["status"], "replayed")

    def test_measured_commit_recheck_bounds_git_startups_inside_writer(self):
        repo = self.store.root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-qm", "baseline"],
                       check=True)
        oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        subdirectory = repo / "work"
        subdirectory.mkdir()
        identity = artifacts.measured_repository(repo, oid)
        with patch.object(git_evidence, "_git", wraps=git_evidence._git) as calls:
            artifacts.recheck_measured_repository(subdirectory, identity, oid)
        # macOS can spend hundreds of milliseconds starting each system Git.
        # Only the object store, its local availability and the commit are needed.
        self.assertLessEqual(calls.call_count, 3)
        args = [*self.create_args("timed"), "--repo-project", "search", "--commit", oid]
        with patch.object(git_evidence, "TIMEOUT", 0):
            self.store.assertCode("busy", self.store.art, *args)
        self.store.assertCode("not_found", self.store.art, "receipt", "timed")
        self.assertEqual(self.store.art(*args)["status"], "created")

    def test_measured_publication_accepts_home_relative_registered_checkout(self):
        repo = Path.home() / "src" / "example"
        repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Fixture",
                        "-c", "user.email=fixture@example.test", "commit", "--allow-empty", "-qm", "measured"],
                       check=True)
        oid = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        self.store.sqlwrite("project", dict(id="measured", name="Measured", repo_path="~/src/example"))
        self.assertEqual(self.store.run_cli("project", "check", repo, "--id", "measured")["status"], "matched")
        result = self.store.art(*self.create_args("report"), "--repo-project", "measured", "--commit", oid)
        version = self.store.art("show", result["version_uri"])
        self.assertEqual((result["status"], version["repo_project"], version["commit_oid"]), ("created", "measured", oid))

    def test_measured_checkout_replaced_at_unchanged_path(self):
        store = self.store
        repo = store.root / "repo"
        replacement = store.root / "other"

        def git(*args):
            return subprocess.check_output(
                ["git", "-C", str(repo), "-c", "user.name=Fixture",
                 "-c", "user.email=fixture@example.test", *map(str, args)], text=True
            ).strip()

        git("init", "-q")
        git("commit", "--allow-empty", "-qm", "measured")
        oid = git("rev-parse", "HEAD")
        # Even a clone containing the identical OID is a separate registered repository.
        git("clone", "--quiet", "--local", repo, replacement)
        install = artifact_objects.Staging.install

        def replace_checkout(stage, root):
            install(stage, root)
            repo.rename(store.root / "old-checkout")
            replacement.rename(repo)

        args = [*self.create_args("replaced"), "--repo-project", "search", "--commit", oid]
        with patch.object(artifact_objects.Staging, "install", replace_checkout):
            store.assertCode("invalid_reference", store.art, *args)
        store.assertCode("not_found", store.art, "receipt", "replaced")

    def test_scoped_read_and_link_resolve_checkout_in_their_own_transaction(self):
        from richi import projects

        store = self.store
        original = store.publish()["files"][0]["uri"]
        match = projects.ensure_project_context
        observed = []

        def check(connection, *args, **kwargs):
            observed.append(connection.in_transaction)
            return match(connection, *args, **kwargs)

        with patch.object(projects, "ensure_project_context", check):
            scope = ("--project-path", store.root / "repo", "artifact")
            self.assertEqual(store.run_cli(*scope, "cat", original)["text"], '{"p95_ms":8.4}')
            self.assertEqual(store.run_cli(*scope, "link", "bench", "--project", "search")["status"],
                             "existing")
        self.assertEqual(observed, [True, True])

    def test_artifact_draft_migration_preserves_publication_and_adds_tracker(self):
        store = self.store
        first = store.publish()
        uri = first["files"][0]["uri"]
        second = store.art("put", store.metrics, "--id", "bench", "--base", first["version_uid"],
                           "--project", "search", "--request-id", "second")
        # Schema 4 on the artifact branch had the published catalog and neither tracker generation.
        with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
            for table in ("tracker_board", "tracker_receipts", "tracker_links", "tracker_items"):
                conn.execute("DROP TABLE " + table)
            conn.execute("PRAGMA user_version=4")
            self.assertTrue(memory.graph.is_artifact_draft(conn))
            before = list(map(tuple, conn.execute("SELECT * FROM metadata ORDER BY key")))
        stats = store.run_cli("storage", "stats")
        self.assertIn("artifact_objects", stats)
        self.assertNotIn("tracker_items", stats["counts"])
        store.assertCode("migration_required", store.run_cli, "tracker", "list", "--project", "search")

        result = store.run_cli("migrate")
        self.assertEqual((result["from_version"], result["schema_version"]), (4, memory.SCHEMA))
        with closing(memory.connect(Path(result["backup"]), readonly=True)) as old:
            self.assertTrue(memory.graph.is_artifact_draft(old))
        with closing(memory.connect(store.db, readonly=True)) as now:
            self.assertFalse(memory.graph.is_artifact_draft(now))
            self.assertEqual(list(map(tuple, now.execute("SELECT * FROM metadata ORDER BY key"))), before)
            self.assertEqual(now.execute("SELECT count(*) FROM tracker_board").fetchone()[0], 0)
        self.assertEqual(store.run_cli("tracker", "list", "--project", "search")["items"], [])
        self.assertEqual(store.art("cat", uri)["text"], '{"p95_ms":8.4}')
        self.assertEqual(store.art("receipt", "second")["version_uri"], second["version_uri"])
        self.assertEqual(store.run_cli("migrate")["status"], "existing")

    def test_public_tracker_stores_register_artifacts_only_on_explicit_migrate(self):
        store = self.store
        from richi import tracker

        for version in (4, 5):
            with self.subTest(version=version):
                db = store.root / ("tracker-%s.sqlite3" % version)
                with closing(memory.connect(db, create=True)) as conn, memory.transaction(conn):
                    for schema in ("schema.sql", "graph_schema.sql", "tracker_schema.sql"):
                        ddl = (memory.BASE / schema).read_text().replace(", 'artifact'", "")
                        memory.execute_script(conn, ddl)
                    if version == 5:
                        memory.execute_script(conn, (memory.BASE / "board_schema.sql").read_text())
                        memory.graph.index_tracker_sources(conn)
                    conn.execute("INSERT INTO metadata VALUES ('search_backend','scan')")
                    conn.execute("PRAGMA user_version=" + str(version))
                    memory.project_put(conn, {"id": "search", "name": "Search"})
                    add = dict(project="search", text="Measured task", outcome="Record it", request_id="task1")
                    task = tracker.command(conn, "add", add)
                stats = store.run_cli("storage", "stats", "--files", db=db)
                self.assertIn("tracker_items", stats["counts"])
                self.assertNotIn("artifact_objects", stats)
                store.assertCode("migration_required", lambda: store.run_cli("artifact", "list", db=db))
                migrated = store.run_cli("migrate", db=db)
                self.assertEqual((migrated["from_version"], migrated["schema_version"]), (version, 6))
                with closing(memory.connect(db)) as conn, memory.transaction(conn):
                    self.assertEqual(tracker.command(conn, "add", add), task)
                receipt = store.run_cli("artifact", *self.create_args("first"), "--task", task["task_id"], db=db)
                scoped = store.run_cli("artifact", "list", "--task", task["task_id"], "--role", "produced", db=db)
                self.assertEqual([r["matched_version_uri"] for r in scoped["rows"]], [receipt["version_uri"]])

    def test_existing_graph_entity_refuses_input_before_installation(self):
        store = self.store
        store.sqlwrite("entity", dict(id="artifact:occupied", kind="concept", title="Existing", summary="Kept"))
        before = store.art("verify")
        with patch.object(artifact_objects.Staging, "install", side_effect=AssertionError("bytes installed")):
            store.assertCode("version_conflict", store.art, *self.create_args("occupied"))
        self.assertEqual(store.art("verify"), before)
        store.assertCode("not_found", store.art, "receipt", "occupied")

    def test_title_limit_counts_stored_whitespace(self):
        store = self.store
        for length in (512, 513):
            args = self.create_args(str(length))
            title = " " + "A" * (length - 2) + " "
            args[args.index("--title") + 1] = title
            if length == 512:
                store.art(*args)
                self.assertEqual(store.art("list")["rows"][0]["title"], title)
            else:
                store.assertCode("invalid_reference", store.art, *args)
                store.assertCode("not_found", store.art, "receipt", str(length))
        self.assertFalse(store.art("list", "--id", "")["rows"])

    def test_oversized_historical_title_preserves_the_original_and_catalog_continuation(self):
        store = self.store
        with patch.object(artifacts, "validate_title"):
            args = self.create_args("aaa")
            args[args.index("--title") + 1] = "A" * 100001
            store.art(*args)
        store.art(*self.create_args("bbb"))
        first = store.art("list", "--limit", 1, "--max-chars", 2000)
        row = first["rows"][0]
        self.assertTrue(row["title_truncated"])
        self.assertEqual(row["title"], "A" * 512)
        self.assertEqual(store.run_cli(*row["read_more"]["args"])["title"], "A" * 100001)
        self.assertEqual(store.art("list", "--after", first["next_after"])["rows"][0]["artifact_id"], "bbb")

    def test_exact_replay_of_a_draft_title_with_trailing_space(self):
        store = self.store
        args = self.create_args("padded")
        title_arg = args.index("--title") + 1
        args[title_arg] = "A" * 512 + " "
        # The draft validated the trimmed length and included the literal title in the digest.
        with patch.object(artifacts, "validate_title", lambda title: self.assertLessEqual(len(title.strip()), 512)):
            original = store.art(*args)
        replay = store.art(*args)
        self.assertEqual((replay["status"], replay["version_uid"]), ("replayed", original["version_uid"]))
        args[title_arg] = "B" * 512 + " "
        store.assertCode("request_conflict", store.art, *args)
        args[args.index("--request-id") + 1] = "new-padded"
        store.assertCode("invalid_reference", store.art, *args)

    def test_file_pages_seek_without_rebuilding_prior_descriptors(self):
        store = self.store
        for i in range(128):
            (store.source / ("sample-%03d" % i)).touch()
        publication = store.publish()
        uri = publication["version_uri"]
        expected = sorted(p.name for p in store.source.iterdir())
        count = 0
        rows = artifacts.Catalog.file_rows

        def counted(catalog, version, after=None):
            nonlocal count
            for item in rows(catalog, version, after):
                count += 1
                yield item

        with patch.object(artifacts.Catalog, "file_rows", counted):
            paths = []
            flags = []
            while True:
                page = store.art("show", uri, "--limit", 1, *flags)
                paths.extend(f["path"] for f in page["files"])
                if not page["has_more"]:
                    break
                flags = ["--after", page["next_after"]]
            self.assertEqual(paths, expected)
            self.assertLessEqual(count, 2 * len(paths))

        with closing(memory.connect(store.db, readonly=True)) as db:
            queries = []
            db.set_trace_callback(queries.append)
            catalog = artifacts.Catalog(db, {"uuid": uri.split("/")[3], "data_dir": str(store.root)}, None, memory)
            version, _ = catalog.lookup(uri)
            old_scope = artifacts.digest([catalog.uid, catalog.generation, None, [uri, "files"]])
            old_cursor = old_scope + "." + artifacts.digest(catalog.uri(version, expected[2]))
            next(catalog.file_rows(version, {"path": expected[60]}))
            statement = next(q for q in queries if "AS file_id" in q)
            plan = " ".join(r[3] for r in db.execute("EXPLAIN QUERY PLAN " + statement)).upper()
            self.assertIn("PATH>?", plan)
            self.assertNotIn("USE TEMP B-TREE FOR ORDER BY", plan)

        legacy_page = store.art("show", uri, "--after", old_cursor, "--limit", 1)
        self.assertEqual(legacy_page["files"][0]["path"], expected[3])
        self.assertFalse(legacy_page["next_after"].startswith(old_scope + "."))
        continuation = store.art("show", uri, "--after", publication["next_after"], "--limit", 1)
        self.assertEqual(continuation["files"][0]["path"], expected[len(publication["files"])])

    def test_histories_lists_and_file_links_resume_in_sorted_order(self):
        store = self.store
        first = store.publish()
        other = store.art(*self.create_args("zzz"))
        second = store.art("put", store.source, "--id", "bench", "--base", first["version_uid"],
                           "--project", "search", "--request-id", "second")
        targets = [f["uri"] for f in first["files"]]
        args = self.create_args("report", store.source)
        for path in ("metrics.json", "run.log"):
            for target in targets:
                args.extend(["--uses", path, target])
        report = store.art(*args)

        def collect(command, section, field):
            flags = []
            result = []
            while True:
                page = store.art(*command, "--limit", "1", *flags)
                result.extend(row[field] for row in page[section])
                if not page["has_more"]:
                    return result
                flags = ["--after", page["next_after"]]

        self.assertEqual(collect(["list"], "rows", "artifact_id"), ["bench", "report", "zzz"])
        self.assertEqual(collect(["list", "--all-versions"], "rows", "matched_version_uri"),
                         [first["version_uri"], second["version_uri"], report["version_uri"], other["version_uri"]])
        self.assertEqual(collect(["show", first["version_uri"], "--section", "versions"], "versions", "version"),
                         [1, 2])
        self.assertEqual(collect(["show", report["files"][0]["uri"], "--section", "outgoing"],
                                 "outgoing", "target_uri"), targets)
        self.assertEqual(collect(["show", targets[0], "--section", "incoming"], "incoming", "source_uri"),
                         [f["uri"] for f in report["files"]])

        start = store.art("list", "--limit", 1)["next_after"]
        store.art("put", store.source, "--id", "bench", "--base", second["version_uid"],
                  "--project", "search", "--request-id", "third")
        self.assertEqual(store.art("list", "--after", start, "--limit", 1)["rows"][0]["artifact_id"], "report")
        store.assertCode("invalid_cursor", store.art, "list", "--all-versions", "--after", start)

    def test_file_evidence_with_legacy_artifact_type_can_be_edited(self):
        store = self.store
        legacy = store.root / "old.sqlite3"
        with closing(memory.connect(legacy, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
            memory.execute_script(conn, (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", ""))
            conn.execute("INSERT INTO metadata VALUES('search_backend','scan')")
            conn.execute("PRAGMA user_version=3")
            memory.project_put(conn, dict(id="p", name="P"))
        note = dict(id="files", kind="note", title="Reports", summary="Local evidence", project_ids=["p"])
        specs = [("first", False), ("second", False), ("third", True), ("fourth", False)]
        for name, migrate in specs:
            if migrate:
                store.run_cli("migrate", db=legacy)
            source = dict(type="artifact", reference="reports/" + name + ".md")
            payload = store.root / "input.json"
            payload.write_text(json.dumps(dict(note, sources=[source])))
            store.run_cli("entry", "put", "--json", payload, db=legacy)
            self.assertEqual(store.run_cli("entry", "get", "files", db=legacy)["sources"], [source])

    def test_measured_git_anchor_after_restore_and_structured_rejection(self):
        store = self.store
        repo = store.root / "repo"

        def git(*args):
            return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Fixture",
                                            "-c", "user.email=fixture@example.test", *args], text=True).strip()

        git("init", "-q")
        measured = []
        for index in range(2):
            git("commit", "--allow-empty", "-qm", str(index))
            oid = git("rev-parse", "HEAD")
            args = (self.create_args("trial") if not measured else
                    ["put", store.metrics, "--id", "trial", "--base", measured[-1][0]["version_uid"],
                     "--request-id", "next", "--project", "search"])
            receipt = store.art(*args, "--repo-project", "search", "--commit", oid)
            measured.append((receipt, oid))
        unknown = store.art(*self.create_args("unmeasured"))
        bundle = store.root / "bundle"
        store.art("backup", "--output", bundle)
        store.lose_db()
        store.art("restore", bundle)
        for receipt, oid in measured:
            show = store.art("show", receipt["version_uri"])
            self.assertEqual((show["repo_project"], show["commit_oid"]), ("search", oid))
        history = store.art("show", measured[1][0]["version_uri"], "--section", "versions")["versions"]
        self.assertEqual([(v["repo_project"], v["commit_oid"]) for v in history],
                         [("search", oid) for _, oid in measured])
        show = store.art("show", unknown["version_uri"])
        self.assertEqual((show["repo_project"], show["commit_oid"]), (None, None))

        stderr = io.StringIO()
        stdout = io.StringIO()
        args = ["--db", store.db, "artifact", *self.create_args("unknown"),
                "--repo-project", "search", "--commit", "0" * 40]
        with redirect_stderr(stderr), redirect_stdout(stdout):
            self.assertEqual(memory.main(list(map(str, args))), 1)
        self.assertEqual(json.loads(stderr.getvalue())["code"], "invalid_reference")
        self.assertEqual(stdout.getvalue(), "")
        store.assertCode("not_found", store.art, "receipt", "unknown")

    def test_concurrent_writes_can_checkpoint_during_cat_and_export(self):
        store = self.store
        receipt = store.publish()
        uri = receipt["files"][0]["uri"]
        read_published = artifact_commands.read_published
        with closing(memory.connect(store.db)) as writer:
            writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            checkpoints = []

            def read_after_write(catalog, file, **options):
                with memory.transaction(writer):
                    memory.project_put(writer, dict(id="checkpoint-" + str(len(checkpoints)), name="Trial"))
                busy, pages, copied = writer.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
                self.assertGreater(pages, 0)
                self.assertEqual((busy, copied), (0, pages))
                checkpoints.append(file["path"])
                return read_published(catalog, file, **options)

            with patch.object(artifact_commands, "read_published", read_after_write):
                self.assertEqual(store.art("cat", uri)["text"], store.metrics.read_text())
                store.art("export", uri, store.root / "file")
                store.art("export", receipt["version_uri"], store.root / "tree")
        self.assertEqual(checkpoints, ["metrics.json", "metrics.json", "metrics.json", "run.log"])
        self.assertEqual((store.root / "file").read_bytes(), store.metrics.read_bytes())
        self.assertEqual((store.root / "tree" / "run.log").read_bytes(), (store.source / "run.log").read_bytes())
