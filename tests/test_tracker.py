"""Exercise the tracker through real transactions against synthetic workspaces."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from richi import graph, memory, tracker


class TrackerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "workspace.db"
        self.conn = memory.connect(self.path, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.path)
        with memory.transaction(self.conn):
            for project in ("a", "b"):
                memory.project_put(self.conn, {"id": project, "name": project.upper()})

    def write(self, action, request_id, project="a", **params):
        with memory.transaction(self.conn):
            return tracker.command(self.conn, action, dict(params, project=project, request_id=request_id))

    def entry(self, entry_id, project_ids, state=None, kind="task"):
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, {"id": entry_id, "kind": kind,
                "title": "Проверить поиск", "summary": "Historical result", "project_ids": project_ids,
                "work_state": state, "knowledge_state": "confirmed",
                "sources": [{"reference": "https://example.test/old"}]})

    def page(self, view, **kwargs):
        return tracker.list_items(self.conn, view=view, **kwargs)["items"]

    def test_capture_and_add_replay_after_reopen(self):
        args = {"text": "Измерить память", "source": "https://example.test/report"}
        first = self.write("capture", "capture-once", **args)
        with closing(memory.connect(self.path)) as reopened, memory.transaction(reopened):
            replay = tracker.command(reopened, "capture", dict(args, project="a", request_id="capture-once"))
        self.assertEqual(first, replay)
        idea = self.page("todos")[0]
        self.assertEqual((idea["id"], idea["title"], idea["source_ref"]), (first["todo_id"], args["text"], args["source"]))
        self.assertEqual(self.page("backlog"), [])
        self.assertEqual(memory.entry_record(self.conn, idea["id"])["sources"], [{"reference": args["source"]}])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM graph_edges").fetchone()[0], 0)
        with self.assertRaises(tracker.TrackerConflict):
            self.write("capture", "capture-once", project="b", **args)
        with self.assertRaises(tracker.TrackerConflict):
            self.write("capture", "capture-once", text="Change")
        direct = self.write("add", "direct", text="Storage", outcome="Open a report by ID")
        self.assertEqual(self.write("add", "direct", text="Storage", outcome="Open a report by ID"), direct)
        card = self.page("backlog", project="a")[0]
        self.assertEqual((card["id"], card["summary"], card["work_state"]), (direct["task_id"], "Open a report by ID", None))

    def test_concurrent_promotion_has_one_card_and_one_edge(self):
        self.entry("legacy-source", ["a"], kind="experiment")
        idea = self.write("capture", "idea", text="Follow up", source="entry:legacy-source")["todo_id"]
        gate = threading.Barrier(2)

        def promote(request_id):
            with closing(memory.connect(self.path)) as conn:
                gate.wait(timeout=10)
                with memory.transaction(conn):
                    return tracker.command(conn, "promote", {"project": "a", "todo_id": idea,
                                           "request_id": request_id, "outcome": "Compare the evidence"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(promote, ["p1", "p2"]))
        task = results[0]["task_id"]
        self.assertEqual({result["task_id"] for result in results}, {task})
        self.assertEqual({result["status"] for result in results}, {"promoted", "already_promoted"})
        self.assertEqual(self.page("todos"), [])
        self.assertEqual([row["id"] for row in self.page("backlog")], [task])
        self.assertEqual(self.page("promoted")[0]["task_id"], task)
        edges = {tuple(row) for row in self.conn.execute("SELECT from_ref, to_ref, kind FROM graph_edges")}
        self.assertEqual(edges, {("entry:" + task, "entry:" + idea, "originated_from"),
                                 ("entry:" + idea, "entry:legacy-source", "originated_from")})
        self.assertEqual(self.conn.execute("SELECT count(*) FROM entry_history WHERE entry_id=?", (task,)).fetchone()[0], 1)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tracker_receipts").fetchone()[0], 3)

    def test_multiple_origins_for_existing_task_preserve_its_payload_history_and_memberships(self):
        self.entry("legacy", ["a", "b"], "in_progress")
        before = memory.entry_record(self.conn, "legacy")
        first = self.write("capture", "one", text="Investigate latency", source="entry:legacy")["id"]
        second = self.write("capture", "two", project="b", text="Investigate memory")["id"]
        third = self.write("capture", "three", text="Document a sample")["id"]
        for request_id, todo, project in (("p1", first, "a"), ("p2", second, "b"), ("p3", third, "a")):
            self.write("promote", request_id, project=project, todo_id=todo, task_id="legacy")
        self.assertEqual(memory.entry_record(self.conn, "legacy"), before)
        # A later note can be attached to the task that prompted it.
        # Attaching the note must not claim it was the cause of that existing task.
        edges = {tuple(row) for row in self.conn.execute("SELECT from_ref, to_ref, kind FROM graph_edges")}
        self.assertIn(("entry:" + first, "entry:legacy", "originated_from"), edges)
        self.assertIn(("entry:" + first, "entry:legacy", "linked_to_task"), edges)
        self.assertNotIn(("entry:legacy", "entry:" + first, "originated_from"), edges)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM entry_history WHERE entry_id='legacy'").fetchone()[0], 1)
        self.assertEqual([r["id"] for r in self.page("tasks")], ["legacy"])
        self.assertEqual(self.page("backlog"), [])
        linked = self.page("promoted", query="legacy", project="a")
        self.assertEqual({r["id"] for r in linked}, {first, third})
        self.assertEqual(self.page("promoted", query="legacy", project="b")[0]["id"], second)
        self.entry("another", ["a"])
        with self.assertRaises(tracker.TrackerConflict):
            self.write("promote", "different-target", todo_id=first, task_id="another")
        self.assertEqual(len(self.page("promoted")), 3)

    def test_defer_restore_and_strict_project_selection(self):
        idea = self.write("capture", "idea", text="Замер поиска")["id"]
        self.write("capture", "other", project="b", text="Замер поиска")
        self.write("defer", "later", todo_id=idea)
        self.assertEqual(self.page("todos", project="a"), [])
        self.assertEqual(self.page("all", project="a", query="ЗАМЕР")[0]["id"], idea)
        self.assertEqual(self.page("deferred", project="a")[0]["id"], idea)
        with self.assertRaises(memory.NotFoundError):
            self.write("restore", "wrong-project", project="b", todo_id=idea)
        self.write("restore", "restore", todo_id=idea)
        self.assertEqual(self.page("todos", project="a")[0]["state"], "open")
        self.entry("b-only", ["b"])
        with self.assertRaises(memory.NotFoundError):
            self.write("promote", "foreign", todo_id=idea, task_id="b-only")
        self.assertEqual(self.page("tasks", project="a"), [])
        self.assertEqual(len(self.page("todos", query="ПОИСКА")), 2)

    def test_exact_origins_use_the_selected_project_or_the_whole_workspace(self):
        self.entry("ABC-1", ["a", "b"])
        self.entry("ABC-10", ["a"])
        for project, task_id, title in (("a", "ABC-1", "First"), ("b", "ABC-1", "Second"),
                                        ("a", "ABC-10", "Mentions ABC-1")):
            todo = self.write("capture", title, project=project, text=title)["id"]
            self.write("promote", "link-" + title, project=project, todo_id=todo, task_id=task_id)
        self.assertEqual({r["title"] for r in self.page("promoted", task_id="ABC-1")}, {"First", "Second"})
        self.assertEqual([r["title"] for r in self.page("promoted", task_id="ABC-1", project="b")], ["Second"])
        self.assertEqual(self.page("promoted", task_id="ABC-10", project="b"), [])
        with self.assertRaises(memory.MemoryError):
            self.page("all", task_id="ABC-1")

    def test_rollback_includes_graph_entry_registry_and_receipt(self):
        todo = self.write("capture", "capture", text="Brief experiment")["id"]
        tables = ("entries", "entry_projects", "entry_history", "graph_nodes", "graph_edges",
                  "edge_history", "tracker_items", "tracker_links", "tracker_receipts")

        def counts():
            return [self.conn.execute("SELECT count(*) FROM " + table).fetchone()[0] for table in tables]

        before = counts()
        self.conn.execute("""CREATE TEMP TRIGGER fail_receipt BEFORE INSERT ON tracker_receipts
                             BEGIN SELECT RAISE(ABORT, 'simulated failure'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "simulated failure"):
            self.write("promote", "retry", todo_id=todo, outcome="Deliver report")
        self.assertEqual(counts(), before)
        self.assertEqual(self.page("todos")[0]["id"], todo)
        self.conn.execute("DROP TRIGGER fail_receipt")
        result = self.write("promote", "retry", todo_id=todo, outcome="Deliver report")
        self.assertEqual(self.write("promote", "retry", todo_id=todo, outcome="Deliver report"), result)

    def test_generic_edge_updates_cannot_rewrite_a_managed_link(self):
        self.entry("original", ["a"])
        self.entry("alternative", ["a"])
        todo = self.write("capture", "capture", text="Follow up", source="entry:original")["id"]
        edge_id = self.conn.execute("SELECT edge_id FROM tracker_links").fetchone()[0]
        edge = graph.get(self.conn, "edge", edge_id, memory, history=False)
        edge["expected_updated_at"] = edge.pop("updated_at")
        del edge["created_at"]
        with memory.transaction(self.conn):
            self.assertEqual(graph.put(self.conn, edge, "edge", memory)["status"], "unchanged")
        for patch in ({"kind": "blocks"}, {"to_ref": "entry:alternative"}):
            with self.subTest(patch=patch), self.assertRaises(memory.MemoryError), memory.transaction(self.conn):
                graph.put(self.conn, dict(edge, **patch), "edge", memory)
        saved = graph.get(self.conn, "edge", edge_id, memory, history=False)
        self.assertEqual((saved["from_ref"], saved["to_ref"], saved["kind"]),
                         ("entry:" + todo, "entry:original", "originated_from"))
        manual = dict(edge, id="manual-link", expected_updated_at=None)
        with memory.transaction(self.conn):
            graph.put(self.conn, manual, "edge", memory)
            manual["expected_updated_at"] = graph.get(self.conn, "edge", "manual-link", memory)["updated_at"]
            manual["kind"] = "informs"
            self.assertEqual(graph.put(self.conn, manual, "edge", memory)["status"], "updated")

    def test_validate_before_writing_and_bound_page_size(self):
        for source in ("entry:missing", "file:///tmp/file", "javascript:alert(1)", "https://[broken",
                       "https://example.test:bad", "https://example.test/has space"):
            with self.subTest(source=source), self.assertRaises(memory.MemoryError):
                self.write("capture", "bad-source", text="Idea", source=source)
        with self.assertRaises(memory.MemoryError):
            self.write("add", "bad-task", text="Title")
        with self.assertRaises(memory.MemoryError):
            self.write("promote", "ambiguous", todo_id="id", task_id="task", outcome="result")
        self.assertEqual(self.page("all"), [])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tracker_receipts").fetchone()[0], 0)
        for i in range(3):
            self.write("capture", "idea-" + str(i), text="Query %_" + str(i))
        first = tracker.list_items(self.conn, query="%_", limit=2)
        second = tracker.list_items(self.conn, query="%_", limit=2, offset=first["next_offset"])
        self.assertTrue(first["has_more"])
        self.assertFalse(second["has_more"])
        self.assertEqual(len({row["id"] for row in first["items"] + second["items"]}), 3)
        for params in ({"limit": 201}, {"offset": -1}, {"limit": True}):
            with self.subTest(params=params), self.assertRaises(memory.MemoryError):
                tracker.list_items(self.conn, **params)

    def test_older_store_refuses_tracker_without_migrating(self):
        self.conn.execute("PRAGMA user_version = 3")
        with self.assertRaises(tracker.MigrationRequired):
            self.page("todos")
        with self.assertRaises(tracker.MigrationRequired):
            self.write("capture", "old", text="Old database")
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 3)

    def test_history_dates_replays_and_sequence_from_task_and_origin(self):
        stamp = "2026-01-01T00:00:00.000000Z"
        with mock.patch.object(memory, "now", return_value=stamp):
            capture = self.write("capture", "capture", text="Profile storage")
            todo = capture["todo_id"]
            deferred = self.write("defer", "defer", todo_id=todo)
            self.assertEqual(self.write("defer", "defer-again", todo_id=todo)["status"], "unchanged")
            restored = self.write("restore", "restore", todo_id=todo)
            promoted = self.write("promote", "promote", todo_id=todo, outcome="Record profile")
        self.assertEqual(self.write("capture", "capture", text="Profile storage"), capture)
        self.assertEqual(self.write("promote", "promote", todo_id=todo, outcome="Record profile"), promoted)
        self.assertEqual(self.write("promote", "other", todo_id=todo, outcome="Record profile")["status"],
                         "already_promoted")
        for entry_id in (todo, promoted["task_id"]):
            with self.subTest(entry_id=entry_id):
                first = tracker.history(self.conn, entry_id, limit=2)
                second = tracker.history(self.conn, entry_id, limit=2, offset=first["next_offset"])
                self.assertTrue(first["has_more"])
                self.assertFalse(second["has_more"])
                self.assertEqual(first["items"] + second["items"], [promoted, restored, deferred, capture])
                self.assertTrue(all(event["recorded_at"] == stamp for event in first["items"] + second["items"]))
        counts = dict(self.conn.execute("SELECT changed, count(*) FROM tracker_receipts GROUP BY changed"))
        self.assertEqual(counts, {0: 2, 1: 4})

    def test_history_for_shared_task_never_returns_another_projects_receipts(self):
        self.entry("shared", ["a", "b"], state="in_progress")
        self.assertEqual(tracker.history(self.conn, "shared", project="a")["items"], [])
        for project in ("a", "b"):
            todo = self.write("capture", "idea-" + project, project=project, text="Check usage")["id"]
            self.write("promote", "link-" + project, project=project, todo_id=todo, task_id="shared")
        self.assertEqual(len(tracker.history(self.conn, "shared")["items"]), 4)
        events = tracker.history(self.conn, "shared", project="a")["items"]
        self.assertEqual([(e["project"], e["action"]) for e in events], [("a", "promote"), ("a", "capture")])
        with self.assertRaises(memory.NotFoundError):
            tracker.history(self.conn, todo, project="a")
        with self.assertRaises(memory.NotFoundError):
            tracker.history(self.conn, "missing")
        added = self.write("add", "new", text="Standalone task", outcome="Publish a result")
        self.assertEqual(tracker.history(self.conn, added["task_id"])["items"], [added])
