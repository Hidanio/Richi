"""Regressions for reading artifact memberships through the ordinary graph and recall APIs."""

from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

from artifact_legacy_fixture import previous_artifact_layout
import test_artifact_storage
from richi import graph, memory, serve, source_watch


class ArtifactGraphRegressions(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def test_title_bound_applies_to_ordinary_entity_rename(self):
        store = self.store
        store.publish()

        def rename(title):
            record = store.run_cli("entity", "get", "artifact:bench")
            record["expected_updated_at"] = record.pop("updated_at")
            del record["created_at"]
            record["title"] = title
            return store.sqlwrite("entity", record)

        longest = "Ж" + " " * 511
        self.assertEqual(rename(longest)["results"][0]["status"], "updated")
        with self.assertRaises(memory.MemoryError):
            rename(longest + " ")
        self.assertEqual(store.art("list")["rows"][0]["title"], longest)

    def test_artifact_project_boost_follows_membership(self):
        store = self.store
        for identity, project_id in (("aaa", "search"), ("zzz", "other")):
            store.art("put", store.metrics, "--id", identity, "--title", "Latencytrend",
                      "--base", "0", "--type", "report", "--project", project_id,
                      "--request-id", identity)
        store.sqlwrite("edge", dict(id="mentions", kind="mentions",
                                    from_ref="entity:artifact:aaa", to_ref="project:other",
                                    description="Comparison only", sources=[dict(reference="runbook")],
                                    knowledge_state="confirmed"))
        result = store.run_cli("recall", "Latencytrend", "--project", "other")
        self.assertEqual(result["results"][0]["ref"], "entity:artifact:zzz")
        by_ref = {r["ref"]: r for r in result["results"]}
        self.assertIn("artifact_project", by_ref["entity:artifact:zzz"]["match_reasons"])
        self.assertNotIn("explicit_project_link", by_ref["entity:artifact:aaa"]["match_reasons"])

    def test_project_filter_follows_catalog_links_and_ignores_manual_usage(self):
        store = self.store
        store.publish()
        store.sqlwrite("edge", dict(id="manual-usage", kind="used_in", from_ref="entity:artifact:bench",
                                    to_ref="project:other", knowledge_state="confirmed",
                                    sources=[dict(reference="test report")]))

        def artifact_refs(project):
            page = store.run_cli("query", "select", "--family", "entity", "--where",
                                 "kind = 'artifact' AND project = '" + project + "'")
            return [row[0] for row in page["rows"]]

        self.assertEqual(artifact_refs("search"), ["entity:artifact:bench"])
        self.assertEqual(artifact_refs("other"), [])
        store.art("link", "bench", "--project", "other")
        self.assertEqual(artifact_refs("other"), ["entity:artifact:bench"])

    def test_graph_read_more_replays_identifiers_starting_with_dash(self):
        store = self.store
        store.sqlwrite("project", dict(id="-project", name="Project"))
        store.sqlwrite("entry", dict(id="-task", kind="task", title="Compare",
                                     summary="Compare results", project_ids=["-project"],
                                     knowledge_state="confirmed"))
        version = store.art("put", store.metrics, "--id=-bench", "--title", "Bench", "--base", "0",
                            "--type", "report", "--task=-task", "--project=-project", "--request-id", "new")
        neighbors = store.run_cli("graph", "neighbors", "entry:-task", "--depth", "3",
                                  "--view", "compact", "--max-chars", "100000")
        actions = {e["origin"]: e["read_more"]["args"] for e in neighbors["edges"]
                   if e["origin"].startswith("artifact_")}
        self.assertEqual(set(actions), {"artifact_project", "artifact_task"})
        for argv in actions.values():
            self.assertEqual(store.run_cli(*argv)["rows"][0]["matched_version_uri"], version["version_uri"])

    def test_projection_and_scoped_map_edges_follow_all_versions_of_a_task_use(self):
        store = self.store
        first = store.publish()
        second = store.art("put", store.metrics, "--id", "bench", "--project", "search",
                           "--base", first["version_uid"], "--request-id", "second")
        store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                     title="Compare", summary="Compare runs", knowledge_state="confirmed"))
        store.art("link", "bench", "--project", "other")
        used = ("--task", "task:compare", "--role", "used")
        for version, project in ((first, "search"), (second, "search"), (first, "other")):
            store.art("link", version["version_uri"], "--project", project, *used)
        tasks = store.art("show", first["version_uri"], "--project", "search", "--section", "tasks")
        observed = ("--expected-generation", tasks["generation"])

        def check(search_used):
            expected = ["other", "search"] if search_used else ["other"]
            with closing(memory.connect(store.db, readonly=True)) as conn:
                rows = conn.execute("""SELECT project_id FROM artifact_projected_links
                                       WHERE kind='used_artifact' ORDER BY project_id""")
                self.assertEqual([r[0] for r in rows], expected)
            for view in ("compact", "full"):
                result = store.run_cli("--project-path", store.root / "repo", "graph", "neighbors",
                                       "entry:task:compare", "--view", view)
                edges = [e for e in result["edges"] if e["origin"] == "artifact_task"]
                kinds = ["produced_artifact"] + (["used_artifact"] if search_used else [])
                self.assertEqual(sorted(e["kind"] for e in edges), kinds)
                self.assertTrue(all(e["project_id"] == "search" for e in edges))
                self.assertTrue(all(e["provenance"]["table"] == "artifact_active_tasks" for e in edges))
            for project in ("search", "other"):
                status, raw = serve._run_graph_request(store.db, ["--project", project], serve.current_runtime())
                self.assertEqual(status, 200, raw)
                edges = [e for e in json.loads(raw)["edges"] if e["kind"] == "used_artifact"]
                self.assertEqual([e["project_id"] for e in edges], [project] if project in expected else [])

        check(True)
        for version, remaining in ((first, True), (second, False)):
            store.art("unlink", version["version_uri"], "--project", "search", *used, *observed,
                      "--expected-revision", 0, "--reason", "Unrelated run")
            check(remaining)
        store.art("reinstate", first["version_uri"], "--project", "search", *used, *observed,
                  "--expected-revision", 1, "--reason", "Verified use")
        check(True)

    def test_live_template_supports_an_already_loaded_schema_six_renderer(self):
        store = self.store
        uri = store.publish()["version_uri"]
        flags = ("--project", "search", "--task", "task:compare", "--role", "used")
        store.art("link", uri, *flags)
        generation = store.art("show", uri, "--project", "search", "--section", "tasks")["generation"]
        store.art("unlink", uri, *flags, "--expected-generation", generation,
                  "--expected-revision", 0, "--reason", "Unrelated run")

        task = "f.task_id='task:compare'"
        # A dev process retains the old Python method but reads the updated file.
        template = (memory.BASE / "artifact_projection.sql").read_text(encoding="utf-8")
        old_renderer = template.format(memberships="0", tasks=task)
        with closing(memory.connect(store.db, readonly=True)) as conn:
            def edges(sql):
                return sorted((dict(row) for row in conn.execute(sql)), key=lambda row: row["kind"])

            original = edges(old_renderer)
            self.assertEqual([edge["kind"] for edge in original], ["produced_artifact", "used_artifact"])
            self.assertEqual(edges(graph.artifact_projection_sql("0", task, active=False)), original)
            self.assertEqual(edges(graph.artifact_projection_sql("0", task)), original[:1])

    def test_pre_migration_graph_and_map_use_the_original_project_scoped_roles(self):
        store = self.store
        receipt = store.publish()
        store.sqlwrite("entry", dict(id="task:reader", kind="task", project_ids=["other"],
                                     title="Review", summary="Review runs", knowledge_state="confirmed"))
        store.art("link", "bench", "--project", "other")
        store.art("link", receipt["version_uri"], "--project", "other", "--task", "task:reader", "--role", "used")
        store.art("put", store.metrics, "--id", "foreign", "--project", "other",
                  "--type", "note", "--title", "Foreign", "--base", 0, "--request-id", "foreign")
        for version in (4, 6):
            with self.subTest(version=version):
                database = store.root / ("pre-corrections-" + str(version) + ".sqlite3")
                with closing(memory.connect(store.db, readonly=True)) as source, \
                        closing(memory.connect(database, create=True)) as conn:
                    source.backup(conn)
                    previous_artifact_layout(conn, version)
                guarded = store.run_cli("--project-path", store.root / "repo", "graph", "export", db=database)
                self.assertNotIn("entity:artifact:foreign", {n["id"] for n in guarded["nodes"]})
                for project, kind in (("search", "produced_artifact"), ("other", "used_artifact")):
                    view = store.run_cli("--project-path", store.root / ("repo" if project == "search" else "other"),
                                         "graph", "neighbors", "entity:artifact:bench", db=database)
                    status, raw = serve._run_graph_request(database, ["--project", project], serve.current_runtime())
                    self.assertEqual(status, 200, raw)
                    for result in (view, json.loads(raw)):
                        roles = [e for e in result["edges"] if e["origin"] == "artifact_task"]
                        self.assertEqual([(e["project_id"], e["kind"], e["provenance"]["table"]) for e in roles],
                                         [(project, kind, "artifact_tasks")])
                with closing(memory.connect(database, readonly=True)) as conn:
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], version)

    def test_legacy_reads_preserve_a_user_table_named_artifact_catalog(self):
        store = self.store
        for schema in (2, 3, 4, 5):
            with self.subTest(schema=schema):
                database = store.root / ("legacy-" + str(schema) + ".sqlite3")
                with closing(memory.connect(database, create=True)) as conn:
                    memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
                    graph_ddl = (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", "")
                    if schema == 2:
                        graph_ddl = graph_ddl.replace(", 'tool'", "")
                    memory.execute_script(conn, graph_ddl)
                    if schema >= 4:
                        memory.execute_script(conn, (memory.BASE / "tracker_schema.sql").read_text())
                    if schema >= 5:
                        memory.execute_script(conn, (memory.BASE / "board_schema.sql").read_text())
                        graph.index_tracker_sources(conn)
                    conn.execute("CREATE TABLE artifact_catalog (id INTEGER PRIMARY KEY, title TEXT)")
                    conn.execute("INSERT INTO artifact_catalog VALUES (11,'Private inventory')")
                    conn.execute("INSERT INTO metadata VALUES ('search_backend','scan')")
                    conn.execute("PRAGMA user_version=" + str(schema))
                    memory.project_put(conn, dict(id="legacy", name="Legacy", repo_path=str(store.root / "repo")))
                    memory.project_put(conn, dict(id="isolated", name="Isolated"))
                    memory.entry_put(conn, dict(id="trial", kind="task", title="Trial", summary="Trial",
                                                project_ids=["legacy"], knowledge_state="confirmed"))
                count = store.run_cli("query", "count", "--family", "all", "--project", "legacy", db=database)
                self.assertEqual(count["count"], 1)
                stats = store.run_cli("storage", "stats", "--files", db=database)
                self.assertNotIn("artifact_objects", stats)
                guarded = store.run_cli("--project-path", store.root / "repo", "graph", "export", db=database)
                self.assertEqual(guarded["scope"]["selection"], "all")
                self.assertIn("project:isolated", {n["id"] for n in guarded["nodes"]})
                manifest = store.root / ("watch-" + str(schema))
                store.run_cli("sources", "snapshot", "--project", "legacy", "--output", manifest, db=database)
                self.assertEqual(store.run_cli("sources", "check", "--manifest", manifest, db=database)["status"],
                                 "unchanged")
                for view in ("compact", "full"):
                    result = store.run_cli("graph", "neighbors", "project:legacy", "--view", view, db=database)
                    self.assertEqual({n["id"] for n in result["nodes"]}, {"project:legacy", "entry:trial"})
                    self.assertEqual([e["origin"] for e in result["edges"]], ["entry_project"])
                    self.assertNotIn("project_id", result["edges"][0])
                with closing(memory.connect(database, readonly=True)) as conn:
                    self.assertEqual([tuple(row) for row in conn.execute("SELECT id,title FROM artifact_catalog")],
                                     [(11, "Private inventory")])
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], schema)

    def test_incomplete_current_catalog_does_not_fall_back_to_legacy_reporting(self):
        store = self.store
        with closing(memory.connect(store.db)) as conn:
            conn.execute("DROP TABLE artifact_catalog")
            conn.execute("DROP TABLE artifact_blobs")
        with self.assertRaisesRegex(sqlite3.OperationalError, "no such table: artifact_blobs"):
            store.run_cli("storage", "stats")
        store.assertCode("io_error", store.art, "list")

    def test_checked_export_preserves_ordinary_nodes_and_filters_artifacts_before_limit(self):
        store = self.store
        for identity, project in (("aaa", "other"), ("zzz", "search")):
            store.art("put", store.metrics, "--id", identity, "--title", identity, "--type", "report",
                      "--project", project, "--request-id", identity, "--base", "0")
        store.sqlwrite("entity", dict(id="isolated", title="Isolated", kind="document", summary="Outside",
                                      knowledge_state="confirmed", sources=[dict(reference="index")]))
        store.art("link", "zzz", "--project", "other")
        context = ["--project-path", store.root / "repo"]
        with patch.object(graph, "MAX_NODES", 5):
            result = store.run_cli(*context, "graph", "export")
        self.assertEqual(result["scope"]["selection"], "all")
        self.assertFalse(result["truncated"])
        self.assertEqual({n["id"] for n in result["nodes"]},
                         {"entity:artifact:zzz", "entity:isolated", "project:other", "project:search",
                          "entry:task:compare"})
        self.assertEqual([edge["project_id"] for edge in result["edges"] if edge["origin"] == "artifact_project"],
                         ["search"])
        component = store.run_cli(*context, "graph", "export", "--project", "search")
        self.assertEqual(component["scope"]["selection"], "connected_component")
        self.assertNotIn("entity:isolated", {n["id"] for n in component["nodes"]})
        with self.assertRaises(memory.MemoryError):
            store.run_cli(*context, "graph", "export", "--project", "other")
        with self.assertRaises(memory.MemoryError):
            store.run_cli("--project-path", store.root / "data", "graph", "export")

    def test_source_watch_tracks_canonical_artifact_membership_and_bounds_scope(self):
        store = self.store
        store.publish()
        store.sqlwrite("edge", dict(id="comparison", kind="used_in", from_ref="entity:artifact:bench",
                                    to_ref="project:other", knowledge_state="confirmed",
                                    sources=[dict(reference="comparison")]))

        def snapshot(project):
            manifest = store.root / ("watch-" + project)
            store.run_cli("sources", "snapshot", "--project", project, "--output", manifest)
            return manifest

        other = snapshot("other")
        self.assertEqual([row["ref"] for row in json.loads(other.read_text())["records"]], ["project:other"])
        search = snapshot("search")
        store.art("link", "bench", "--project", "other")
        store.art("put", store.metrics, "--id", "fresh", "--base", "0", "--project", "other",
                  "--type", "report", "--title", "New", "--request-id", "fresh")
        changes = store.run_cli("sources", "check", "--manifest", other)
        self.assertEqual(changes["records"]["added"], ["entity:artifact:bench", "entity:artifact:fresh"])
        self.assertTrue(changes["coverage"]["database_selection_complete"])
        self.assertEqual(store.run_cli("sources", "check", "--manifest", search)["records"]["changed"],
                         ["entity:artifact:bench"])
        with patch.object(source_watch, "MAX_REFS", 2), self.assertRaisesRegex(ValueError, "record limit"):
            store.run_cli("sources", "check", "--manifest", other)

    def test_edge_put_uses_endpoint_lookups_independent_of_artifact_count(self):
        store = self.store
        store.sqlwrite("entity", dict(id="manual", title="Manual", kind="document", summary="Guide"))
        with closing(memory.connect(store.db)) as conn:
            def write_steps(identity, kind):
                payload = dict(id=identity, from_ref="entry:task:compare", to_ref="entity:manual", kind=kind)
                count = [0]

                def step():
                    count[0] += 1
                    return 0

                conn.set_progress_handler(step, 10)
                try:
                    with memory.transaction(conn):
                        graph.put(conn, payload, "edge", memory)
                finally:
                    conn.set_progress_handler(None, 0)
                return count[0]

            kinds = ("mentions", "used_artifact")
            before = [write_steps("before-" + kind, kind) for kind in kinds]
            for i in range(100):
                identity = "row-" + str(i)
                store.art("put", store.metrics, "--id", identity, "--title", identity, "--base", "0",
                          "--type", "report", "--project", "search", "--request-id", identity)
            for kind, baseline in zip(kinds, before):
                self.assertLess(write_steps("after-" + kind, kind), baseline + 30)
            for kind in ("produced_artifact", "used_artifact", "belongs_to_project"):
                with self.assertRaisesRegex(memory.MemoryError, "derived"):
                    graph.put(conn, dict(id="fake", from_ref="entry:task:compare",
                                         to_ref="entity:artifact:row-99", kind=kind), "edge", memory)
            store.sqlwrite("relation", dict(id="pair", from_project="search", to_project="other", kind="depends_on"))
            with self.assertRaisesRegex(memory.MemoryError, "relation:pair"):
                graph.put(conn, dict(id="copy", from_ref="project:search", to_ref="project:other",
                                     kind="depends_on"), "edge", memory)

    def test_scoped_graph_queries_match_the_view_and_skip_unrelated_memberships(self):
        store = self.store
        store.publish()
        store.art("put", store.metrics, "--id", "other", "--title", "Other", "--base", "0",
                  "--type", "report", "--project", "other", "--request-id", "other")
        with closing(memory.connect(store.db)) as conn:
            for ref in ("entity:artifact:bench", "project:search", "entry:task:compare"):
                expected = conn.execute("""SELECT g.*, p.project_id FROM graph_links g
                    LEFT JOIN artifact_projected_links p ON g.id=p.id
                    WHERE g.from_ref=? OR g.to_ref=? ORDER BY g.id""",
                                        (ref, ref))
                actual = graph.links_at(conn, graph.artifact_task_source(conn), ref, None)
                self.assertEqual(list(map(dict, actual)), list(map(dict, expected)))

            def query_steps():
                count = [0]

                def count_step():
                    count[0] += 1
                    return 0

                conn.set_progress_handler(count_step, 10)
                try:
                    rows = list(graph.links_at(conn, graph.artifact_task_source(conn), "entity:artifact:bench", None,
                                               "artifact_project"))
                finally:
                    conn.set_progress_handler(None, 0)
                self.assertEqual(len(rows), 1)
                return count[0]

            before = query_steps()
            with memory.transaction(conn):
                for i in range(250):
                    project_id = "background-" + str(i)
                    memory.project_put(conn, dict(id=project_id, name="Background"))
                    conn.execute("INSERT INTO artifact_projects VALUES ('artifact:other', ?)", (project_id,))
            # A point lookup may descend an extra B-tree level; it must not visit all 250 other memberships.
            self.assertLess(query_steps(), before + 30)
