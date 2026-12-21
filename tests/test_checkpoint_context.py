"""Check ordinary chat reminders against the actual board and checkpoint journal."""

import json
from pathlib import Path
import sqlite3
import unittest

from richi import checkpoints, memory, tracker
from richi.checkpoint_data import context


class CheckpointContextTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA temp_store = MEMORY")
        memory.initialize(self.conn, Path(":memory:"))
        with memory.transaction(self.conn):
            for project in ("a", "b"):
                memory.project_put(self.conn, {"id": project, "name": project.upper()})
        self.serial = 0

    def write(self, action, project="a", **fields):
        self.serial += 1
        with memory.transaction(self.conn):
            return tracker.command(self.conn, action, dict(fields, request_id=str(self.serial), project=project))

    def claim(self, task=None, project="a", chat="alice"):
        if task is None:
            task = self.write("add", project, text="Private title", outcome="Private output")["task_id"]
        plan = self.write("plan", project, task_id=task)
        return self.write("claim", project, task_id=task, actor="chat:" + chat, revision=plan["revision"])

    def current(self, project="a", chat="alice"):
        with memory.transaction(self.conn, write=False):
            return context.inspect(self.conn, project, chat)

    def test_quiet_without_project_binding_or_board_schema(self):
        for project, chat in ((None, "alice"), ("other", "alice"), ("a", ""), ("a", None)):
            self.assertIsNone(self.current(project, chat))
        self.assertEqual(context.hint(None, "a"), "")
        self.conn.execute("PRAGMA user_version=4")
        self.assertIsNone(self.current())
        self.conn.execute("PRAGMA user_version=5")
        self.conn.execute("DROP TABLE scenario_steps")
        self.conn.execute("DROP TABLE scenario_runs")
        self.assertIsNone(self.current()["task_id"])
        self.assertEqual(self.claim()["task_id"], self.current()["task_id"])

    def test_taskless_chat_does_not_inherit_someone_elses_assignment(self):
        before = self.current()
        self.assertIsNone(before["task_id"])
        self.assertFalse(before["has_points"])
        self.assertIn("Do not guess or create", context.hint(before, "a"))
        self.claim(chat="other")
        self.assertEqual(self.current(), before)
        self.assertNotEqual(before["assignment"], self.current("b")["assignment"])
        self.assertNotEqual(before["assignment"], self.current(chat="bob")["assignment"])

    def test_restore_changes_the_reminder_scope_even_at_the_same_database_path(self):
        self.claim()
        original = self.current()
        self.conn.execute("UPDATE metadata SET value = '00000000-0000-4000-8000-000000000001' "
                          "WHERE key = 'artifact_generation'")
        self.assertNotEqual(self.current()["assignment"], original["assignment"])

    def test_assignment_lifetime_and_ambiguity(self):
        first = self.claim()
        original = self.current()
        task = first["task_id"]
        self.assertEqual(original["task_id"], task)
        self.assertIn(task, context.hint(original, "a"))
        self.write("release", task_id=task, actor="chat:alice", revision=2, claim_id=first["claim_id"])
        self.assertIsNone(self.current()["task_id"])
        second = self.write("claim", task_id=task, actor="chat:alice", revision=3)
        latest = self.current()
        self.assertNotEqual(original["assignment"], latest["assignment"])
        other = self.claim()
        self.assertIsNone(self.current())
        self.write("requeue", task_id=other["task_id"], actor="human:local", revision=2)
        self.assertEqual(self.current(), latest)
        self.write("finish", task_id=task, actor="chat:alice", revision=4, claim_id=second["claim_id"], result="Done")
        self.assertIsNone(self.current()["task_id"])

    def shared(self, task):
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, dict(id=task, kind="task", title="Private title", summary="Private output",
                                            project_ids=["a", "b"], knowledge_state="confirmed"))
        for project in ("a", "b"):
            note = self.write("capture", project, text="Review")
            self.write("promote", project, todo_id=note["todo_id"], task_id=task)
        return self.claim(task)

    def test_shared_board_cannot_lend_a_claim_to_another_project(self):
        first = self.shared("shared")
        initial = self.current()
        self.assertEqual(initial["task_id"], "shared")
        self.assertIsNone(self.current("b"))
        with memory.transaction(self.conn):
            checkpoints.put(self.conn, "shared", "b", dict(
                id="other", base=None, topic="Private", by="author", stage="trial", status="done",
                summary="Private", why="Private explanation", sources=[dict(reference="Private report")]), memory)
        self.assertEqual(self.current(), initial)
        self.write("release", task_id="shared", actor="chat:alice", revision=2, claim_id=first["claim_id"])
        self.write("claim", "b", task_id="shared", actor="chat:alice", revision=3)
        self.assertEqual(self.current("b")["task_id"], "shared")
        self.assertTrue(self.current("b")["has_points"])
        self.assertIsNone(self.current())

    def test_hint_never_embeds_untrusted_commands(self):
        for task in ("task:$(secret)", "task:bad name", "task:\x60secret\x60"):
            with self.subTest(task=task):
                hint = context.hint(dict(task_id=task, has_points=True), "a")
                self.assertNotIn(task, hint)
                self.assertIn("checkpoint resume", hint)
                self.assertIn("checkpoint put", hint)
        self.assertNotIn("$", context.hint(dict(task_id="task:demo", has_points=False), "a$(secret)"))

    def test_checkpoint_append_changes_only_the_revision(self):
        claim = self.claim()
        task = claim["task_id"]
        before = self.current()
        point = dict(id="secret-1", base=None, topic="Private topic", by="author", stage="trial", status="rejected",
                     summary="Private summary", why="Private explanation", sources=[dict(reference="Private report")])

        def put():
            with memory.transaction(self.conn):
                checkpoints.put(self.conn, task, "a", point, memory)
            return self.current()

        first = put()
        self.assertTrue(first["has_points"])
        self.assertEqual(first["assignment"], before["assignment"])
        self.assertNotEqual(first["revision"], before["revision"])
        self.assertEqual(put(), first)
        point.update(id="secret-2", base=point["id"], status="done")
        second = put()
        self.assertNotEqual(second["revision"], first["revision"])
        self.conn.execute("PRAGMA query_only=ON")
        queries = []
        self.conn.set_trace_callback(queries.append)
        try:
            self.assertEqual(self.current(), second)
        finally:
            self.conn.set_trace_callback(None)
        index_read, = (sql for sql in queries if "checkpoint:v1:index:" in sql)
        self.assertIn("LIMIT 1", index_read)
        self.assertNotIn("checkpoint:v1:point:", "\n".join(queries))
        message = context.hint(second, "a")
        self.assertIn("checkpoint resume", message)
        for word in ("Private", "secret-", claim["claim_id"], "alice"):
            self.assertNotIn(word, message + json.dumps(second))
        self.assertLess(len(message), 750)

    def test_invalid_claim_receipt_suppresses_the_hint(self):
        self.claim()
        for value in ("{}", "{", "null"):
            self.conn.execute("UPDATE tracker_receipts SET result_json = ?", (value,))
            self.assertIsNone(self.current())

    def test_only_a_live_scenario_in_this_chat_and_scope_takes_precedence(self):
        self.claim()
        before = self.current()
        self.conn.execute("""
            INSERT INTO scenario_runs(id, scenario_id, scope, project_id, scenario_version, scenario_sha256,
                definition_json, inputs_json, status, created_by_chat, created_at, updated_at)
            VALUES('demo', 'research', 'project', 'a', 1, 'hash', '{}', '{}', 'running', 'other', 'now', 'now')
        """)
        self.assertEqual(self.current(), before)
        self.conn.execute("""
            INSERT INTO scenario_steps(run_id, step_key, step_id, position, type, status, executor_role,
                claimed_by_chat, lease_until)
            VALUES ('demo', 'run', 'run', 1, 'agent', 'claimed', 'agent', 'alice', '2099-01-01T00:00:00Z')
        """)
        self.assertIsNone(self.current())
        self.conn.execute("UPDATE scenario_steps SET lease_until = '2000-01-01T00:00:00Z'")
        self.assertEqual(self.current(), before)
        self.conn.execute("UPDATE scenario_runs SET created_by_chat = 'alice', status = 'waiting', project_id = NULL")
        self.assertIsNone(self.current())
        self.conn.execute("UPDATE scenario_runs SET project_id = 'b'")
        self.assertEqual(self.current(), before)
        self.conn.execute("UPDATE scenario_runs SET project_id = 'a', status = 'paused'")
        self.assertEqual(self.current(), before)
