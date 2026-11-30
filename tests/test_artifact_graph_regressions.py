"""Regressions for reading artifact memberships through the ordinary graph and recall APIs."""

from contextlib import closing
import unittest

import test_artifact_storage
from richi import graph, memory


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

    def test_legacy_graph_views_still_read_membership_before_migration(self):
        store = self.store
        for schema in (2, 3):
            with self.subTest(schema=schema):
                database = store.root / ("legacy-" + str(schema) + ".sqlite3")
                with closing(memory.connect(database, create=True)) as conn:
                    memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
                    graph_ddl = (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", "")
                    if schema == 2:
                        graph_ddl = graph_ddl.replace(", 'tool'", "")
                    memory.execute_script(conn, graph_ddl)
                    conn.execute("INSERT INTO metadata VALUES ('search_backend','scan')")
                    conn.execute("PRAGMA user_version=" + str(schema))
                    memory.project_put(conn, dict(id="legacy", name="Legacy"))
                    memory.entry_put(conn, dict(id="trial", kind="task", title="Trial", summary="Trial",
                                                project_ids=["legacy"], knowledge_state="confirmed"))
                for view in ("compact", "full"):
                    result = store.run_cli("graph", "neighbors", "project:legacy", "--view", view, db=database)
                    self.assertEqual({n["id"] for n in result["nodes"]}, {"project:legacy", "entry:trial"})
                    self.assertEqual([e["origin"] for e in result["edges"]], ["entry_project"])
                    self.assertNotIn("project_id", result["edges"][0])

    def test_scoped_graph_queries_match_the_view_and_skip_unrelated_memberships(self):
        store = self.store
        store.publish()
        store.art("put", store.metrics, "--id", "other", "--title", "Other", "--base", "0",
                  "--type", "report", "--project", "other", "--request-id", "other")
        with closing(memory.connect(store.db)) as conn:
            for ref in ("entity:artifact:bench", "project:search", "entry:task:compare"):
                expected = conn.execute("SELECT * FROM graph_links WHERE from_ref=? OR to_ref=? ORDER BY id",
                                        (ref, ref))
                actual = graph.links_at(conn, graph.legacy_link_view(conn), ref, None)
                self.assertEqual(list(map(dict, actual)), list(map(dict, expected)))

            def query_steps():
                count = [0]

                def count_step():
                    count[0] += 1
                    return 0

                conn.set_progress_handler(count_step, 10)
                try:
                    rows = list(graph.links_at(conn, graph.legacy_link_view(conn), "entity:artifact:bench", None,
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
