"""Exercise board ownership through the domain commands on a disposable store."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
import uuid
from unittest.mock import patch

from richi import checkpoints, graph, memory, project_page, task_rules, tracker


class TrackerBoardTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "tracker.db"
        self.conn = memory.connect(self.path, create=True)
        self.addCleanup(self.conn.close)
        memory.initialize(self.conn, self.path)
        with memory.transaction(self.conn):
            for project in ("a", "b", "c"):
                memory.project_put(self.conn, {"id": project, "name": project.upper()})

    def write(self, action, request_id, project="a", **fields):
        with memory.transaction(self.conn):
            return tracker.command(self.conn, action, dict(fields, request_id=request_id, project=project))

    def direct(self):
        return self.write("add", "add", text="Review latency", outcome="Attach an observed p95")["task_id"]

    def shared(self, work_state=None):
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, {"id": "shared", "kind": "task", "title": "Review latency",
                                         "summary": "An existing task", "work_state": work_state,
                                         "project_ids": ["a", "b", "c"], "knowledge_state": "confirmed"})
        for project in ("a", "b"):
            todo = self.write("capture", "capture-" + project, project=project, text="Review " + project)
            self.write("promote", "link-" + project, project=project, todo_id=todo["todo_id"], task_id="shared")
        return "shared"

    def items(self, view, project=None):
        return tracker.list_items(self.conn, view=view, project=project)["items"]

    def test_sticker_counts_seek_task_sources_for_both_project_and_workspace(self):
        task = self.direct()
        for project in ("a", "b"):
            self.write("capture", "note-" + project, project=project, text="Follow up", source="entry:" + task)
        for scope, expected in (("a", 1), ("c", 0), (None, 2)):
            with self.subTest(scope=scope):
                [card] = self.items("tasks", "a")
                queries = []
                self.conn.set_trace_callback(queries.append)
                try:
                    project_page.annotate(self.conn, [card], scope)
                finally:
                    self.conn.set_trace_callback(None)
                self.assertEqual(card["thought_count"], expected)
                self.assertEqual(len(queries), 2, queries)
                [stickers] = [query for query in queries if "FROM tracker_items" in query]
                [measurements] = [query for query in queries if "FROM entries" in query]
                sticker_plan = [row["detail"] for row in self.conn.execute("EXPLAIN QUERY PLAN " + stickers)]
                self.assertTrue(any("SEARCH" in step and graph.TRACKER_SOURCE_INDEX in step
                                    for step in sticker_plan), sticker_plan)
                measurement_plan = [row["detail"] for row in self.conn.execute("EXPLAIN QUERY PLAN " + measurements)]
                for table in ("t", "metadata"):
                    self.assertTrue(any(step.startswith("SEARCH " + table + " ") for step in measurement_plan),
                                    measurement_plan)

    def test_finishing_a_shared_task_checks_only_the_selected_project(self):
        task = self.shared()
        with memory.transaction(self.conn):
            checkpoints.put(self.conn, task, "b", dict(
                id="child", topic="private topic", base=None, stage="test", status="in_progress",
                by="agent", summary="Hidden experiment", why="Measure", sources=[{"reference": "trial.log"}]), memory)
        self.write("plan", "plan", task_id=task)
        claim = self.write("claim", "claim", task_id=task, actor="chat:a", revision=1)
        fields = dict(task_id=task, actor="chat:a", revision=2, claim_id=claim["claim_id"], result="Done")
        receipt = self.write("finish", "finish", **fields)
        self.assertEqual(receipt["board_stage"], "done")
        self.assertEqual(receipt["checkpoint_scope_warning"], "other_projects_not_checked")
        self.assertNotIn("checkpoint_readiness", receipt)
        self.assertNotIn("private topic", str(receipt))
        self.assertEqual(self.write("finish", "finish", **fields), receipt)

    def test_experiment_finish_checks_the_current_outcome_inside_the_assignment(self):
        task = self.shared()
        other = self.direct()
        experiment = "a" * 32
        self.write("plan", "plan", task_id=task)
        claim = self.write("claim", "claim", task_id=task, actor="chat:owner", revision=1)
        fields = dict(task_id=task, project="a", request_id="finish", actor="chat:owner", revision=2,
                      claim_id=claim["claim_id"], result="Measured")

        def point(identity, status="done", project="a", target=task, topic="test", base=None, **extra):
            data = dict(id=identity, topic=topic, base=base, stage="trial", status=status,
                        by="agent", summary="Trial finished", why="Measured", sources=[{"reference": "trace.csv"}])
            data.update(extra)
            with memory.transaction(self.conn), patch("richi.cleanup.verify_experiment"):
                checkpoints.put(self.conn, target, project, data, memory)

        def finish(**overrides):
            return tracker.command(self.conn, "finish", dict(fields, **overrides), experiment=experiment)

        def blocked():
            with memory.transaction(self.conn):
                with self.assertRaises(memory.MemoryError) as error:
                    finish()
                self.assertEqual(error.exception.code, "checkpoint_required")
                self.assertEqual(error.exception.details["checkpoint_hint"], claim["checkpoint_hint"])
                self.assertEqual(tracker.board_card(self.conn, task)["board_stage"], "in_progress")

        with memory.transaction(self.conn):
            for bad in (dict(revision=1), dict(actor="chat:other"), dict(claim_id="expired")):
                with self.assertRaises(tracker.TrackerConflict):
                    finish(**bad)
        blocked()
        point("other-project", project="b", cleanup_experiment=experiment)
        point("other-task", target=other, cleanup_experiment=experiment)
        point("other-run", cleanup_experiment="b" * 32)
        blocked()
        point("old", base="other-run", cleanup_experiment=experiment)
        point("retry", "in_progress", base="old", cleanup_experiment=experiment)
        point("plan", "proposed", topic="alternative", cleanup_experiment=experiment)
        blocked()
        point("source", topic="evidence")
        point("stale", base="retry", depends_on=["source"], cleanup_experiment=experiment)
        point("changed", topic="evidence", base="source")
        blocked()
        point("rejected", "rejected", base="stale", depends_on=["changed"], cleanup_experiment=experiment)
        with memory.transaction(self.conn):
            receipt = finish()
        self.assertEqual(receipt["checkpoint_id"], "rejected")
        self.assertEqual(receipt["board_stage"], "done")
        point("updated", "in_progress", base="rejected", cleanup_experiment=experiment)
        with memory.transaction(self.conn):
            self.assertEqual(finish(), receipt)
        event = tracker.history(self.conn, task, project="b")["items"][0]
        self.assertFalse({"checkpoint_id", "checkpoint_guidance", "checkpoint_hint"}.intersection(event))

    def test_plan_preserves_the_entry_and_legacy_status(self):
        task = self.shared(work_state="planned")
        original = memory.entry_get(self.conn, task, history=True)
        self.assertEqual(self.items("planned"), [])
        first = self.write("plan", "plan", task_id=task)
        self.assertEqual((first["board_stage"], first["revision"], first["owner"]), ("planned", 1, None))
        self.assertEqual(self.write("plan", "plan", task_id=task), first)
        self.assertEqual(self.write("plan", "again", task_id=task)["status"], "unchanged")
        self.assertEqual(memory.entry_get(self.conn, task, history=True), original)
        for view in ("backlog", "planned"):
            self.assertEqual([row["id"] for row in self.items(view)], [task])
            self.assertEqual([row["id"] for row in self.items(view, "b")], [task])
            self.assertEqual(self.items(view, "c"), [])
        self.assertIsNone(tracker.board_card(self.conn, task, "c"))
        with self.assertRaises(memory.NotFoundError):
            self.write("claim", "wrong-project", project="c", task_id=task, actor="chat:t", revision=1)
        self.assertEqual(self.items("tasks", "c")[0]["board_stage"], "planned")

    def test_public_assignment_follows_shared_task_but_work_queues_require_enrollment(self):
        task = self.shared()
        def check_public(stage, owner, revision, result):
            for scope in (None, "a", "b", "c"):
                for view in ("tasks", "all"):
                    with self.subTest(stage=stage, scope=scope, view=view):
                        [row] = [r for r in self.items(view, scope) if r["id"] == task]
                        self.assertEqual((row["board_stage"], row["owner"], row["revision"], row["result"]),
                                         (stage, owner, revision, result))
                        self.assertEqual(row["state"], None if scope == "c" else "backlog")
                        self.assertNotIn("claim_id", row)
            if stage:
                self.assertEqual(self.items(stage, "c"), [])
                for scope in ("a", "b", None):
                    self.assertEqual([r["id"] for r in self.items(stage, scope)], [task])

        check_public(None, None, None, None)
        self.write("plan", "plan-shared", task_id=task)
        claim = self.write("claim", "claim-shared", task_id=task, actor="chat:a", revision=1)
        check_public("in_progress", "chat:a", 2, None)
        [origin] = self.items("promoted", "a")
        self.assertEqual((origin["task_id"], origin["board_stage"], origin["owner"]), (task, None, None))
        with self.assertRaises(memory.NotFoundError):
            self.write("finish", "finish-c", project="c", task_id=task, actor="chat:a", revision=2,
                       claim_id=claim["claim_id"], result="Done")
        self.write("finish", "finish-a", task_id=task, actor="chat:a", revision=2,
                   claim_id=claim["claim_id"], result="Done")
        check_public("done", "chat:a", 3, "Done")

    def test_task_rule_review_is_bound_to_the_exact_project_task_store_and_set(self):
        task = self.shared()
        other = self.direct()
        operator = "human:local"

        def rules(action, task=task, project="a", workspace="test", actor=operator, **options):
            with memory.transaction(self.conn):
                return tracker.board_rules(self.conn, workspace, project, task, actor, action, **options)

        with self.assertRaises(memory.NotFoundError):
            rules("task-review")
        for item in (task, other):
            self.write("plan", "plan-" + item, task_id=item)
        with self.assertRaises(memory.NotFoundError):
            rules("task-review", project="c")
        for item, project in ((task, "a"), (task, "b"), (other, "a")):
            rules("task-add", item, project, revision=1, expected_version=0, text="Rule for " + project)
            self.assertNotIn("review_token", rules("task-review", item, project))
            with self.assertRaises(memory.MemoryError):
                rules("task-delete", item, project, revision=1, expected_version=1, review_token="early")
        for item in (task, other):
            claim = self.write("claim", "claim-" + item, task_id=item, revision=1, actor="chat:a")
            active = dict(actor="chat:a", revision=2, claim_id=claim["claim_id"])
            if item == task:
                for project in ("a", "b"):
                    response = rules("show", project=project, **active)
                    self.assertEqual([r["text"] for r in response["rules"]], ["Rule for " + project])
                with self.assertRaises(task_rules.Conflict):
                    rules("show", revision=2, actor=operator, claim_id=claim["claim_id"])
            token = rules("show", item, **active)["finish_token"]
            finished = self.write("finish", "finish-" + item, task_id=item, result="OK",
                                  task_rules_token=token, **active)
            self.assertTrue(finished["task_rules_disabled"])
            self.assertEqual(finished.get("other_task_rules_disabled", False), item == task)
            with self.assertRaises(memory.MemoryError):
                rules("show", item, revision=3, actor="chat:a", claim_id=claim["claim_id"])
        view = rules("task-review")
        self.assertEqual((view["version"], view["revision"], view["applies"]), (1, 3, False))
        params = dict(revision=3, expected_version=1, review_token=view["review_token"])
        with closing(memory.connect(self.path.with_name("copy.db"), create=True)) as copy:
            self.conn.backup(copy)
            with self.assertRaises(task_rules.Conflict), memory.transaction(copy):
                tracker.board_rules(copy, "test", "a", task, operator, "task-delete", **params)
            self.assertTrue(task_rules.retained(copy, "a", task))
        with self.assertRaises(task_rules.Conflict), memory.transaction(self.conn):
            self.conn.execute("UPDATE metadata SET value=? WHERE key='artifact_generation'", (str(uuid.uuid4()),))
            tracker.board_rules(self.conn, "test", "a", task, operator, "task-delete", **params)
        with self.assertRaises(task_rules.Conflict), memory.transaction(self.conn):
            key = task_rules._key("a", task)
            record = json.loads(self.conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()[0])
            record["uid"] = "0" * 32
            self.conn.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps(record), key))
            tracker.board_rules(self.conn, "test", "a", task, operator, "task-delete", **params)
        for changed in (dict(task=other), dict(project="b"), dict(workspace="another"),
                        dict(revision=2), dict(expected_version=2), dict(review_token=None),
                        dict(review_token="wrong"), dict(expected_version=True)):
            with self.subTest(changed=changed), self.assertRaises(memory.MemoryError):
                rules("task-delete", **{**params, **changed})
        with self.assertRaises(memory.MemoryError):
            rules("task-add", revision=3, expected_version=1, text="Late")
        self.assertEqual(rules("task-review"), view)
        self.assertEqual(rules("task-delete", **params)["rules"], [])
        self.assertNotIn("review_token", rules("task-review"))
        with self.assertRaises(memory.MemoryError):
            rules("task-delete", **params)
        self.assertEqual(rules("task-review", project="b")["rules"][0]["text"], "Rule for b")
        self.assertEqual(rules("task-review", other)["rules"][0]["text"], "Rule for a")
        self.assertNotIn("Rule for ", json.dumps(tracker.history(self.conn, task)))

    def test_chat_finish_requires_the_exact_rules_read_for_this_project_and_claim(self):
        task = self.shared()
        self.write("plan", "plan", task_id=task)
        actor = "chat:owner"
        claim = self.write("claim", "first", task_id=task, actor=actor, revision=1)
        assignment = dict(revision=2, claim_id=claim["claim_id"])

        def show(project="a"):
            with memory.transaction(self.conn, write=False):
                return tracker.board_rules(self.conn, "sandbox", project, task, actor, "show", **assignment)

        def add(project, version, text):
            with memory.transaction(self.conn):
                response = tracker.board_rules(self.conn, "sandbox", project, task, "human:local", "task-add",
                                               revision=2, expected_version=version, text=text)
                self.assertNotIn("finish_token", response)

        def finish(**params):
            return self.write("finish", "finish", task_id=task, actor=actor, result="Checked", **assignment, **params)

        def blocked(**params):
            with self.assertRaises(memory.MemoryError) as caught:
                finish(**params)
            self.assertEqual(caught.exception.code, "task_rules_changed")
            self.assertNotIn("private", str(caught.exception))
            self.assertEqual(tracker.board_card(self.conn, task)["board_stage"], "in_progress")

        self.assertNotIn("finish_token", show())
        add("a", 0, "private instruction")
        blocked()
        first = show()["finish_token"]
        add("b", 0, "private instruction")
        self.assertEqual(show()["finish_token"], first)
        blocked(task_rules_token=show("b")["finish_token"])
        add("a", 1, "Recheck the result")
        blocked(task_rules_token=first)
        second = show()["finish_token"]
        self.write("release", "release", task_id=task, actor=actor, **assignment)
        claim = self.write("claim", "second", task_id=task, actor=actor, revision=3)
        assignment.update(revision=4, claim_id=claim["claim_id"])
        blocked(task_rules_token=second)
        current = show()["finish_token"]
        receipt = finish(task_rules_token=current)
        self.assertEqual(receipt["board_stage"], "done")
        self.assertNotIn(current, json.dumps(receipt))
        self.assertNotIn("private", json.dumps(receipt))
        self.assertEqual(finish(task_rules_token=current), receipt)
        with self.assertRaises(tracker.TrackerConflict):
            finish(task_rules_token=second)

    def test_only_one_concurrent_deletion_can_consume_the_same_confirmation(self):
        task = self.direct()
        args = ("test", "a", task, "human:local")
        self.write("plan", "plan", task_id=task)
        with memory.transaction(self.conn):
            tracker.board_rules(self.conn, *args, "task-add", text="Keep private", revision=1, expected_version=0)
        claim = self.write("claim", "claim", task_id=task, actor="human:local", revision=1)
        self.write("finish", "finish", task_id=task, actor="human:local", revision=2,
                   claim_id=claim["claim_id"], result="Done")
        with memory.transaction(self.conn):
            token = tracker.board_rules(self.conn, *args, "task-review")["review_token"]
        gate = threading.Barrier(2)

        def delete():
            with closing(memory.connect(self.path)) as conn:
                gate.wait(timeout=10)
                try:
                    with memory.transaction(conn):
                        deleted = tracker.board_rules(conn, *args, "task-delete", revision=3, expected_version=1,
                                                      review_token=token)
                    return deleted["deleted_version"]
                except task_rules.Conflict:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            requests = [pool.submit(delete) for _ in range(2)]
            self.assertCountEqual([request.result() for request in requests], [1, "conflict"])
        self.assertFalse(task_rules.retained(self.conn, "a", task))

    def test_task_rule_count_and_character_limits_apply_per_project(self):
        task = self.shared()
        self.write("plan", "plan", task_id=task)
        with memory.transaction(self.conn):
            for project, count, text in (("a", 100, "Short"), ("b", 10, "🧭" * 2000)):
                args = (self.conn, "test", project, task, "human:local")
                for version in range(count):
                    saved = tracker.board_rules(*args, "task-add", text=text, revision=1, expected_version=version)
                self.assertEqual(saved["version"], count)
                with self.assertRaisesRegex(memory.MemoryError, "at most 100 rules and 20000 characters"):
                    tracker.board_rules(*args, "task-add", text="x", revision=1, expected_version=count)
                self.assertEqual(tracker.board_rules(*args, "task-review"), saved)

    def test_blob_keys_block_shadow_sets_without_hiding_retained_rules(self):
        for encoding in ("UTF-8", "UTF-16le", "UTF-16be"):
            for as_utf8 in (False, True):
                with self.subTest(encoding=encoding, as_utf8=as_utf8), closing(sqlite3.connect(":memory:")) as conn:
                    conn.execute("PRAGMA encoding = '%s'" % encoding)
                    conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                    board = {"stage": "planned", "revision": 1, "task_id": "sample", "title": "Review"}
                    params = (conn, memory, "test", "a", board, "human:local", False)
                    with memory.transaction(conn):
                        task_rules.run(*params, "task-add", revision=1, expected_version=0, text="Keep")
                        board.update(stage="done", revision=3)
                        review = task_rules.run(*params, "task-review")
                        key, value = conn.execute("SELECT key, value FROM metadata").fetchone()
                        if as_utf8:
                            conn.execute("INSERT INTO metadata VALUES (?, ?)", (key.encode(), value))
                        else:
                            conn.execute("INSERT INTO metadata SELECT CAST(key AS BLOB), value FROM metadata")
                        for version in (1, 0):
                            if version == 0:
                                conn.execute("DELETE FROM metadata WHERE key=?", (key,))
                            self.assertTrue(task_rules.retained(conn, "a", "sample"))
                            self.assertFalse(task_rules.retained(conn, "b", "sample"))
                            with self.assertRaisesRegex(memory.MemoryError, "complete task rule set"):
                                task_rules.run(*params, "task-review")
                            with self.assertRaisesRegex(memory.MemoryError, "complete task rule set"):
                                task_rules.run(*params, "task-delete", revision=3, expected_version=1,
                                               review_token=review["review_token"])
                            board.update(stage="planned", revision=1)
                            with self.assertRaisesRegex(memory.MemoryError, "complete task rule set"):
                                task_rules.run(*params, "task-add", revision=1, expected_version=version, text="New")
                            board.update(stage="done", revision=3)
                        self.assertEqual(conn.execute("SELECT value FROM metadata").fetchall(), [(value,)])

    def test_task_rule_text_round_trips_in_the_database_encoding(self):
        for encoding in ("UTF-16le", "UTF-16be"):
            with self.subTest(encoding=encoding), closing(sqlite3.connect(":memory:")) as conn:
                conn.execute("PRAGMA encoding = '%s'" % encoding)
                conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                board = {"stage": "planned", "revision": 1, "task_id": "sample", "title": "Review"}
                params = (conn, memory, "test", "a", board, "human:local", False)
                with memory.transaction(conn):
                    saved = task_rules.run(*params, "task-add", revision=1, expected_version=0, text="Проверка 😀")
                    self.assertEqual(task_rules.run(*params, "task-review"), saved)
                    board.update(stage="done", revision=3)
                    conn.execute("PRAGMA user_version=5")
                    legacy = task_rules.run(*params, "task-review")["review_token"]
                    for schema in (6, 7):
                        conn.execute("PRAGMA user_version=%d" % schema)
                        with self.assertRaisesRegex(memory.MemoryError, "store identity"):
                            task_rules.run(*params, "task-review")
                    conn.executemany("INSERT INTO metadata VALUES (?, ?)",
                                     [("artifact_store_uuid", str(uuid.uuid4())), ("artifact_generation", str(uuid.uuid4()))])
                    token = task_rules.run(*params, "task-review")["review_token"]
                    self.assertNotEqual(token, legacy)
                    conn.execute("UPDATE metadata SET key=CAST(key AS BLOB) WHERE key='artifact_generation'")
                    with self.assertRaisesRegex(memory.MemoryError, "store identity"):
                        task_rules.run(*params, "task-delete", revision=3, expected_version=1, review_token=token)
                    self.assertTrue(task_rules.retained(conn, "a", "sample"))

    def test_restoring_the_same_path_invalidates_rule_deletion_since_schema_6(self):
        task = self.direct()
        self.write("plan", "plan", task_id=task)
        params = (self.conn, "test", "a", task, "human:local")
        with memory.transaction(self.conn):
            tracker.board_rules(*params, "task-add", text="Keep", revision=1, expected_version=0)
        claim = self.write("claim", "claim", task_id=task, revision=1, actor="human:local")
        self.write("finish", "finish", task_id=task, revision=2, actor="human:local",
                   claim_id=claim["claim_id"], result="Done")
        for schema in (6, 7):
            with self.subTest(schema=schema), memory.transaction(self.conn):
                self.conn.execute("PRAGMA user_version=%d" % schema)
                previous = tracker.board_rules(*params, "task-review")["review_token"]
                consent = dict(revision=3, expected_version=1, review_token=previous)
                for key in ("artifact_generation", "artifact_store_uuid"):
                    for invalid in ("not-a-uuid", str(uuid.UUID(int=0, version=1))):
                        self.conn.execute("UPDATE metadata SET value=? WHERE key=?", (invalid, key))
                        for action, args in (("task-review", {}), ("task-delete", consent)):
                            with self.assertRaisesRegex(memory.MemoryError, "store identity"):
                                tracker.board_rules(*params, action, **args)
                    self.conn.execute("UPDATE metadata SET value=? WHERE key=?", (str(uuid.uuid4()), key))
                    with self.assertRaises(task_rules.Conflict):
                        tracker.board_rules(*params, "task-delete", **consent)
                    self.assertTrue(task_rules.retained(self.conn, "a", task))
                    consent["review_token"] = tracker.board_rules(*params, "task-review")["review_token"]

    def test_finish_signals_other_projects_without_disclosing_their_rules(self):
        task = self.shared()
        self.write("plan", "plan", task_id=task)
        actor = "chat:a"
        with memory.transaction(self.conn):
            tracker.board_rules(self.conn, "test", "b", task, "human:local", "task-add",
                                revision=1, expected_version=0, text="Only for the second project")
        for action, rev in (("release", 1), ("finish", 3)):
            claim = self.write("claim", "claim-" + action, task_id=task, actor=actor, revision=rev)
            params = dict(task_id=task, actor=actor, revision=rev + 1, claim_id=claim["claim_id"])
            if action == "finish":
                params["result"] = "Checked"
            receipt = self.write(action, action, **params)
            self.assertNotIn("task_rules_disabled", receipt)
            self.assertEqual(receipt.get("other_task_rules_disabled", False), action == "finish")
            self.assertNotIn("Only for the second project", json.dumps(receipt))
            self.assertNotIn("review_token", receipt)
            self.assertNotIn('"b"', json.dumps(receipt))
        with memory.transaction(self.conn):
            local = tracker.board_rules(self.conn, "test", "a", task, actor, "task-review")
            other = tracker.board_rules(self.conn, "test", "b", task, actor, "task-review")
            self.assertEqual(local["rules"], [])
            self.assertFalse(other["applies"])
            self.assertEqual(other["rules"][0]["text"], "Only for the second project")
            tracker.board_rules(self.conn, "test", "b", task, actor, "task-delete", revision=5,
                                expected_version=1, review_token=other["review_token"])
        self.assertEqual(self.write("finish", "finish", **params), receipt)

    def test_changed_task_rule_text_at_the_same_version_invalidates_consent(self):
        task = self.direct()
        self.write("plan", "plan", task_id=task)

        def rules(action, **options):
            with memory.transaction(self.conn):
                return tracker.board_rules(self.conn, "test", "a", task, "human:local", action, **options)

        for value in ("", " ", "a" * 2001, None):
            with self.assertRaises(memory.MemoryError):
                rules("task-add", revision=1, expected_version=0, text=value)
        rules("task-add", revision=1, expected_version=0, text="One")
        rules("task-add", revision=1, expected_version=1, text="Two")
        claim = self.write("claim", "claim", task_id=task, revision=1, actor="human:local")
        self.write("finish", "finish", task_id=task, result="Checked", revision=2, actor="human:local",
                   claim_id=claim["claim_id"])
        view = rules("task-review")
        self.assertEqual([r["text"] for r in view["rules"]], ["One", "Two"])
        with memory.transaction(self.conn):
            self.conn.execute("UPDATE metadata SET value=replace(value,'Two','New') WHERE key LIKE 'task-rules:%'")
        with self.assertRaises(memory.MemoryError):
            rules("task-delete", revision=3, expected_version=2, review_token=view["review_token"])
        self.assertEqual(rules("task-review")["rules"][1]["text"], "New")
        with memory.transaction(self.conn):
            self.conn.execute("UPDATE metadata SET value='{}' WHERE key LIKE 'task-rules:%'")
        with self.assertRaisesRegex(memory.MemoryError, "complete task rule set"):
            rules("task-review")

    def test_global_projection_prefers_an_enrolled_project(self):
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, {"id": "shared", "kind": "task", "title": "Shared", "summary": "Goal",
                                         "project_ids": ["a", "b"]})
        todo = self.write("capture", "idea", project="b", text="Idea")["id"]
        self.write("promote", "link", project="b", todo_id=todo, task_id="shared")
        for view in ("all", "tasks", "backlog"):
            card = next(row for row in self.items(view) if row["id"] == "shared")
            self.assertEqual((card["project"], card["state"]), ("b", "backlog"))
        self.assertEqual(self.items("backlog", "a"), [])

    def test_task_outside_backlog_cannot_be_planned(self):
        task = self.shared(work_state="released")
        with self.assertRaises(tracker.TrackerConflict):
            self.write("plan", "plan", task_id=task)
        self.assertEqual(self.items("planned"), [])

    def race(self, task, projects):
        gate = threading.Barrier(len(projects))

        def claim(args):
            index, project = args
            values = {"project": project, "task_id": task, "actor": "chat:" + str(index), "revision": 1,
                      "request_id": "claim-" + str(index)}
            with closing(memory.connect(self.path)) as conn:
                gate.wait(timeout=10)
                try:
                    with memory.transaction(conn):
                        return "winner", tracker.command(conn, "claim", values), values
                except tracker.TrackerConflict as exc:
                    return "conflict", exc.details, values

        with ThreadPoolExecutor(max_workers=len(projects)) as pool:
            attempts = list(pool.map(claim, enumerate(projects)))
        [(winner, claimed)] = [(result, params) for status, result, params in attempts if status == "winner"]
        [loser] = [result for status, result, _ in attempts if status == "conflict"]
        self.assertEqual((loser["task_id"], loser["owner"], loser["revision"], loser["board_stage"]),
                         (task, claimed["actor"], 2, "in_progress"))
        self.assertNotIn("claim_id", loser)
        with closing(memory.connect(self.path)) as conn, memory.transaction(conn):
            self.assertEqual(tracker.command(conn, "claim", claimed), winner)
        for page in (self.items("in_progress"), self.items("all"), self.items("tasks")):
            card = next(row for row in page if row["id"] == task)
            self.assertEqual(card["owner"], claimed["actor"])
            self.assertNotIn("claim_id", card)
        self.assertNotIn("claim_id", tracker.board_card(self.conn, task))
        self.assertEqual(self.items("backlog"), [])
        return winner

    def test_two_runs_claiming_in_the_same_project(self):
        task = self.direct()
        self.write("plan", "plan", task_id=task)
        self.race(task, ["a", "a"])

    def test_two_projects_share_one_claim_and_board_history(self):
        task = self.shared()
        self.write("plan", "plan", task_id=task)
        winner = self.race(task, ["a", "b"])
        for project in ("a", "b"):
            events = tracker.history(self.conn, task, project=project)["items"]
            self.assertEqual([e["action"] for e in events], ["claim", "plan", "promote", "capture"])
            self.assertEqual({e["project"] for e in events[2:]}, {project})
            self.assertEqual(events[0]["owner"], winner["owner"])
            for event in events:
                self.assertFalse({"claim_id", "request_id"}.intersection(event))
        self.assertEqual(tracker.history(self.conn, task, project="c")["items"], [])

    def test_same_actor_reclaims_and_only_current_assignment_can_finish(self):
        task = self.direct()
        self.write("plan", "plan", task_id=task)
        owner = {"actor": "chat:shared", "task_id": task}
        first = self.write("claim", "claim1", revision=1, **owner)
        with self.assertRaises(tracker.TrackerConflict):
            self.write("requeue", "agent-override", revision=2, **owner)
        with self.assertRaises(tracker.TrackerConflict):
            self.write("release", "other-run", actor="chat:other", revision=2,
                       task_id=task, claim_id=first["claim_id"])
        self.write("requeue", "human-reset", actor="human:local", task_id=task, revision=2)
        second = self.write("claim", "claim2", revision=3, **owner)
        self.assertNotEqual(first["claim_id"], second["claim_id"])
        self.assertEqual(self.write("claim", "claim1", revision=1, **owner), first)
        with self.assertRaises(tracker.TrackerConflict) as collision:
            self.write("claim", "claim1", task_id=task, actor="chat:other", revision=1)
        self.assertEqual((collision.exception.details["owner"], collision.exception.details["revision"]),
                         (owner["actor"], second["revision"]))
        self.assertNotIn("claim_id", collision.exception.details)
        with self.assertRaises(tracker.TrackerConflict) as other_scope:
            self.write("claim", "claim1", project="c", task_id=task, actor="chat:other", revision=1)
        self.assertIsNone(other_scope.exception.details)
        other = self.write("add", "other-task", text="Another task", outcome="Another result")["task_id"]
        self.write("plan", "other-plan", task_id=other)
        with self.assertRaises(tracker.TrackerConflict) as other_task:
            self.write("claim", "claim1", task_id=other, actor="chat:other", revision=1)
        self.assertEqual(other_task.exception.details, tracker.board_card(self.conn, other, "a"))
        for revision in (2, 4):
            with self.subTest(revision=revision), self.assertRaises(tracker.TrackerConflict) as refused:
                self.write("finish", "stale", revision=revision, claim_id=first["claim_id"], result="Obsolete", **owner)
            self.assertEqual(refused.exception.details["revision"], 4)
            self.assertNotIn("claim_id", refused.exception.details)
        closed = self.write("finish", "finish", revision=4, claim_id=second["claim_id"], result="Report saved", **owner)
        self.assertEqual((closed["revision"], closed["board_stage"], closed["owner"], closed["result"]),
                         (5, "done", "chat:shared", "Report saved"))
        self.assertEqual(self.items("done")[0]["result"], "Report saved")
        self.assertEqual(self.items("in_progress"), [])
        self.assertIsNone(memory.entry_record(self.conn, task)["work_state"])
        self.assertIsNone(self.conn.execute("SELECT claim_id FROM tracker_board").fetchone()[0])
        with self.assertRaises(tracker.TrackerConflict):
            self.write("plan", "reopen", task_id=task)

    def test_failed_receipt_rolls_back_claim_and_release_is_replayable(self):
        task = self.direct()
        self.write("plan", "plan", task_id=task)
        self.conn.execute("""CREATE TEMP TRIGGER broken_receipt BEFORE INSERT ON tracker_receipts
                             BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
        fields = {"task_id": task, "actor": "chat:worker", "revision": 1}
        with self.assertRaises(sqlite3.IntegrityError):
            self.write("claim", "claim", **fields)
        self.assertEqual(tracker.board_card(self.conn, task)["revision"], 1)
        self.conn.execute("DROP TRIGGER broken_receipt")
        claimed = self.write("claim", "claim", **fields)
        fields.update(revision=2, claim_id=claimed["claim_id"])
        released = self.write("release", "release", **fields)
        self.assertEqual(self.write("release", "release", **fields), released)
        self.assertEqual((released["revision"], released["board_stage"], released["owner"]), (3, "planned", None))

    def test_schema_four_retains_backlog_and_requires_explicit_board_migration(self):
        self.conn.execute("DROP TABLE tracker_board")
        self.conn.execute("PRAGMA user_version = 4")
        task = self.direct()
        self.assertEqual(self.items("backlog")[0]["id"], task)
        for view in ("tasks", "all"):
            [row] = self.items(view, "a")
            self.assertEqual((row["board_stage"], row["owner"], row["revision"], row["result"]), (None,) * 4)
        self.assertEqual(tracker.history(self.conn, task, project="a")["items"][0]["action"], "add")
        with self.assertRaises(tracker.MigrationRequired):
            self.items("planned")
        with self.assertRaises(tracker.MigrationRequired):
            self.write("plan", "plan", task_id=task)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_foreign_version_four_is_diagnosed_at_each_domain_boundary(self):
        self.conn.execute("DROP TABLE tracker_links")
        self.conn.execute("PRAGMA user_version = 4")
        for action in (lambda: self.items("backlog"), lambda: self.items("planned"),
                       lambda: tracker.board_card(self.conn, "task"), lambda: tracker.history(self.conn, "task"),
                       lambda: self.write("plan", "try-plan", task_id="task")):
            with self.assertRaisesRegex(memory.MemoryError, "Unrecognized schema 4"):
                action()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tracker_receipts").fetchone()[0], 0)
