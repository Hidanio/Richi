"""Agent-facing tracker commands through the runtime CLI on a disposable workspace."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from cli_environment import cli_environment


class TrackerCliTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="richi-tracker-cli-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.environment = cli_environment(self.root)
        self.invoke("init")
        for name in ("a", "b"):
            path = self.root / name
            path.mkdir()
            self.invoke("project", "upsert", "--json", "-",
                        payload={"id": name, "name": name, "repo_path": str(path)})

    def invoke(self, *args, ok=True, payload=None):
        result = subprocess.run([sys.executable, "-B", "-m", "richi", *args],
                                input=json.dumps(payload) if payload else None,
                                capture_output=True, text=True, timeout=20, env=self.environment)
        success = result.returncode == 0
        if ok is not None:
            self.assertEqual(success, ok, result.stderr + result.stdout)
        return json.loads(result.stdout if success else result.stderr)

    def test_board_contended_claim_recovery_and_results_across_bound_chats(self):
        # Both are legal chat IDs, including the longest ID and one spelled like the operator.
        chats = ("a" * 200, "human:local")
        for chat in chats:
            self.invoke("--chat", chat, "chat", "bind", "--current")
        project = ("--project", "a")
        task = self.invoke("tracker", "add", "Compare runs", *project, "--outcome", "Attach reports",
                           "--request-id", "create")["task_id"]
        planned = self.invoke("tracker", "plan", task, *project, "--request-id", "plan")
        plan_revision = str(planned["revision"])
        claim = ("tracker", "claim", task, *project, "--revision", plan_revision)
        requests = [("--chat", chat, *claim, "--request-id", "claim-" + str(i)) for i, chat in enumerate(chats)]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda args: self.invoke(*args, ok=None), requests))
        winners = [i for i, receipt in enumerate(results) if "claim_id" in receipt]
        self.assertEqual(len(winners), 1, results)
        winner = winners[0]
        receipt, conflict = results[winner], results[1 - winner]
        self.assertEqual(conflict["code"], "conflict")
        self.assertEqual(conflict["owner"], "chat:" + chats[winner])
        self.assertEqual(conflict["revision"], receipt["revision"])
        self.assertNotIn(receipt["claim_id"], json.dumps(conflict))
        active = self.invoke("tracker", "list", *project, "--view", "in_progress")["items"]
        self.assertEqual([(row["id"], row["owner"]) for row in active], [(task, receipt["owner"])])
        self.assertNotIn(receipt["claim_id"], json.dumps(active))
        revision = str(receipt["revision"])
        recover = ("tracker", "requeue", task, *project, "--revision", revision)
        self.assertIn("error", self.invoke("--chat", "human:local", *recover, "--request-id", "invalid", ok=False))
        self.assertEqual(self.invoke(*claim, "--owner", "other", "--request-id", "spoof",
                                     ok=False)["code"], "usage_error")
        reset = self.invoke(*recover, "--request-id", "operator-requeue")
        self.assertEqual(reset["board_stage"], "planned")
        self.assertEqual(self.invoke(*requests[winner]), receipt)
        self.assertEqual(self.invoke("tracker", "list", *project, "--view", "in_progress")["items"], [])

        next_chat = ("--chat", chats[1 - winner])
        reclaimed = self.invoke(*next_chat, "tracker", "claim", task, *project, "--revision",
                                str(reset["revision"]), "--request-id", "next-claim")
        released = self.invoke(*next_chat, "tracker", "release", task, *project, "--revision",
                               str(reclaimed["revision"]), "--claim-id", reclaimed["claim_id"],
                               "--request-id", "voluntary-release")
        for row in (reclaimed, released):
            self.assertIn("checkpoint put", row["checkpoint_guidance"])
            self.assertEqual(row["checkpoint_hint"], f"richi checkpoint list {task} --project a")
        earlier_claim = reclaimed["claim_id"]
        reclaimed = self.invoke(*next_chat, "tracker", "claim", task, *project, "--revision",
                                str(released["revision"]), "--request-id", "renewed-claim")
        finish = ("tracker", "finish", task, *project, "--revision", str(reclaimed["revision"]))
        expired = self.invoke(*next_chat, *finish, "--claim-id", earlier_claim, "--result", "Late",
                              "--request-id", "expired-assignment", ok=False)
        self.assertEqual(expired["code"], "conflict")
        stale = self.invoke("--chat", chats[winner], *finish, "--claim-id", receipt["claim_id"],
                            "--result", "Stale", "--request-id", "stale-finish", ok=False)
        self.assertEqual(stale["code"], "conflict")
        completed = self.invoke(*next_chat, *finish, "--claim-id", reclaimed["claim_id"],
                                "--result", "Reports attached", "--request-id", "finish")
        self.assertEqual(completed["checkpoint_hint"], reclaimed["checkpoint_hint"])
        done = self.invoke("tracker", "list", "--view", "done", "--query", "Compare")["items"]
        self.assertEqual([(row["id"], row["result"]) for row in done], [(task, "Reports attached")])
        history = self.invoke("tracker", "history", task, *project)
        self.assertNotIn(receipt["claim_id"], json.dumps(history))
        self.assertNotIn(reclaimed["claim_id"], json.dumps(history))

    def test_task_rules_follow_only_the_selected_chat_claim_and_expire_on_finish(self):
        project = ("--project-path", str(self.root / "a"))
        first, other = ("--chat", "first", *project), ("--chat", "other", *project)
        for chat in ("first", "other"):
            self.invoke("--chat", chat, "chat", "bind", "--current")

        def claim(task, chat, revision, request):
            return self.invoke(*chat, "tracker", "claim", task, "--project", "a", "--revision", str(revision),
                               "--request-id", request)["claim_id"]

        def select(task, token, revision=2, chat=first, ok=True):
            answer = self.invoke(*chat, "rules", "show", "--task", task, "--revision", str(revision),
                                 "--claim-id", token, ok=ok)
            self.assertNotIn(token, json.dumps(answer))
            if not ok:
                self.assertNotIn("synthetic instruction", json.dumps(answer))
                return
            self.assertTrue(answer["task_rules"]["applies"])
            return [item["text"] for item in answer["task_rules"]["rules"]]

        tasks = []
        for name in ("red", "blue"):
            task = self.invoke("tracker", "add", name, "--project", "a", "--outcome", name,
                               "--request-id", "add-" + name)["id"]
            self.invoke("tracker", "plan", task, "--project", "a", "--request-id", "plan-" + name)
            token = claim(task, first, 1, "claim-" + name)
            tasks.append((task, token))
            self.assertEqual(select(task, token), [])
            add = ("rules", "task-add", task, "--revision", "2", "--claim-id", token, "--expected-version", "0",
                   "--text", "synthetic instruction " + name)
            self.invoke(*other, *add, ok=False)
            self.assertEqual(self.invoke(*first, *add)["version"], 1)
            self.assertEqual(self.invoke(*first, *add, ok=False)["code"], "conflict")

        (a, old), (b, blue) = tasks
        self.assertEqual(select(a, old), ["synthetic instruction red"])
        self.assertEqual(select(b, blue), ["synthetic instruction blue"])
        select(a, blue, ok=False)
        select(a, old, chat=other, ok=False)
        self.invoke(*first, "rules", "task-review", a, ok=False)
        self.invoke(*first, "rules", "show", "--task", a, ok=False)
        self.invoke(*first, "rules", "show", "--revision", "2", "--claim-id", old, ok=False)
        self.invoke(*first, "rules", "show", "--project", "b", "--task", a, "--revision", "2",
                    "--claim-id", old, ok=False)
        for args in (("rules", "show"), ("rules", "list"), ("rules", "log"),
                     ("tracker", "history", a), ("entry", "get", a)):
            self.assertNotIn("synthetic instruction", json.dumps(self.invoke(*first, *args)))

        released = self.invoke(*first, "tracker", "release", a, "--project", "a", "--revision", "2",
                               "--claim-id", old, "--request-id", "release")
        self.assertTrue(released["task_rules_disabled"])
        self.assertEqual(released["board_stage"], "planned")
        self.assertEqual(self.invoke(*first, "rules", "task-review", a, ok=False)["code"], "conflict")
        select(a, old, ok=False)
        second = claim(a, first, 3, "again")
        self.assertEqual(claim(a, first, 1, "claim-red"), old)
        select(a, old, 4, ok=False)
        select(a, second, 2, ok=False)
        self.assertEqual(select(a, second, 4), ["synthetic instruction red"])
        reset = self.invoke("tracker", "requeue", a, "--project", "a", "--revision", "4", "--request-id", "reset")
        self.assertTrue(reset["task_rules_disabled"])
        self.assertNotIn("review_token", self.invoke("rules", "task-review", a, "--project", "a"))
        self.assertEqual(self.invoke(*first, "rules", "task-review", a, ok=False)["code"], "conflict")
        third = claim(a, other, 5, "handoff")
        select(a, third, 6, ok=False)
        self.assertEqual(select(a, third, 6, other), ["synthetic instruction red"])
        finish = (*other, "tracker", "finish", a, "--project", "a", "--revision", "6",
                  "--claim-id", third, "--request-id", "finish", "--result", "Checked")
        self.assertEqual(self.invoke(*finish, ok=False)["code"], "task_rules_changed")
        active = self.invoke(*other, "rules", "show", "--task", a, "--revision", "6", "--claim-id", third)
        finish_token = active["task_rules"]["finish_token"]
        finished = self.invoke(*finish, "--task-rules-token", finish_token)
        self.assertNotIn(finish_token, json.dumps(finished))
        self.assertTrue(finished["task_rules_disabled"])
        self.assertNotIn("synthetic instruction", json.dumps(finished))
        select(a, third, 7, other, ok=False)
        self.invoke(*first, "rules", "task-review", a, ok=False)
        review = self.invoke(*other, "rules", "task-review", a)
        self.assertFalse(review["applies"])
        self.assertEqual(review["rules"][0]["text"], "synthetic instruction red")
        delete = ("rules", "task-delete", a, "--revision", "7", "--expected-version", "1",
                  "--review-token", review["review_token"])
        self.invoke(*other, *delete, ok=False)
        self.invoke(*first, *delete, "--confirm", ok=False)
        self.assertEqual(self.invoke(*other, *delete, "--confirm")["deleted_version"], 1)
        self.invoke(*other, *delete, "--confirm", ok=False)
        self.assertEqual(self.invoke(*other, "rules", "task-review", a)["rules"], [])
        self.assertEqual(select(b, blue), ["synthetic instruction blue"])

    def test_chat_finish_requires_an_experiment_outcome_or_an_explained_skip(self):
        self.environment["TMPDIR"] = str(self.root)
        chat = ("--chat", "owner")
        self.invoke(*chat, "chat", "bind", "--current")
        project = ("--project", "a")
        task = self.invoke("tracker", "add", "Prepare fixture", *project, "--outcome", "Test",
                           "--request-id", "create")["task_id"]
        self.invoke("tracker", "plan", task, *project, "--request-id", "plan")
        claim = self.invoke(*chat, "tracker", "claim", task, *project, "--revision", "1", "--request-id", "claim")
        local = (*chat, "--project-path", str(self.root / "a"), "rules")
        assignment = ("--revision", str(claim["revision"]), "--claim-id", claim["claim_id"])
        self.invoke(*local, "task-add", task, *assignment, "--expected-version", "0", "--text", "Use a fixture")
        finish = (*chat, "tracker", "finish", task, *project, "--revision", str(claim["revision"]),
                  "--claim-id", claim["claim_id"], "--result", "Prepared fixture", "--request-id", "finish")
        self.invoke(*finish, "--checkpoint-skip", "No outcome", ok=False)
        exp = self.invoke(*chat, "--project-path", str(self.root / "a"), "cleanup", "start")["experiment"]
        finish = (*finish, "--experiment", exp)
        skip = ("--checkpoint-skip", "No outcome")
        self.assertEqual(self.invoke(*finish, *skip, ok=False)["code"], "task_rules_changed")
        current = self.invoke(*local, "show", "--task", task, *assignment)["task_rules"]
        finish = (*finish, "--task-rules-token", current["finish_token"])
        blocked = self.invoke(*finish, ok=False)
        self.assertEqual(blocked["code"], "checkpoint_required")
        self.assertTrue(current["applies"])
        self.assertEqual(current["rules"][0]["text"], "Use a fixture")
        self.assertEqual(blocked["cleanup_experiment"], exp)
        self.assertEqual(blocked["checkpoint_hint"], claim["checkpoint_hint"])
        for invalid in ("   ", "a" * 301, "two\nlines"):
            self.invoke(*finish, "--checkpoint-skip", invalid, ok=False)
        reason = "Fixture generation only"
        receipt = self.invoke(*finish, "--checkpoint-skip", reason)
        self.assertEqual(receipt["checkpoint_skip"], reason)
        self.assertTrue(receipt["task_rules_disabled"])
        self.assertNotIn("Use a fixture", json.dumps(receipt))
        self.assertEqual(receipt["cleanup_report"]["experiment"], exp)
        self.assertEqual(self.invoke(*finish, "--checkpoint-skip", reason), receipt)
        for args in ((), ("--checkpoint-skip", "Different reason")):
            self.assertEqual(self.invoke(*finish, *args, ok=False)["code"], "conflict")
        history = self.invoke(*chat, "tracker", "history", task, *project)
        self.assertNotIn(reason, json.dumps(history))

    def test_finish_with_experiment_reports_files_before_marking_done(self):
        self.environment["TMPDIR"] = str(self.root)
        project = ("--project", "a")
        task = self.invoke("tracker", "add", "Compare runs", *project, "--outcome", "Report",
                           "--request-id", "create")["task_id"]
        planned = self.invoke("tracker", "plan", task, *project, "--request-id", "plan")
        claim = self.invoke("tracker", "claim", task, *project, "--revision", str(planned["revision"]),
                            "--request-id", "claim")
        finish = ("tracker", "finish", task, *project, "--revision", str(claim["revision"]),
                  "--claim-id", claim["claim_id"], "--result", "Saved the report", "--request-id", "finish")

        foreign = self.invoke("--project-path", str(self.root / "b"), "cleanup", "start")
        self.invoke(*finish, "--experiment", foreign["experiment"], ok=False)
        active = self.invoke("tracker", "list", *project, "--view", "in_progress")["items"]
        self.assertEqual([row["id"] for row in active], [task])

        started = self.invoke("--project-path", str(self.root / "a"), "cleanup", "start")
        sample = Path(started["scratch_dir"]) / "benchmark.txt"
        sample.write_text("result")
        result = self.invoke(*finish, "--experiment", started["experiment"])
        self.assertEqual(result["experiment"], started["experiment"])
        self.assertNotIn("checkpoint_hint", result)
        self.assertEqual(self.invoke(*finish, "--experiment", started["experiment"]), result)
        self.invoke(*finish, ok=False)  # A retry cannot silently drop the experiment.
        report = result["cleanup_report"]
        self.assertEqual(report["experiment"], started["experiment"])
        self.assertEqual([Path(row["path"]) for row in report["items"]], [sample])
        self.assertEqual(sample.read_text(), "result")
        done = self.invoke("tracker", "list", *project, "--view", "done")["items"]
        self.assertEqual([row["id"] for row in done], [task])

    def test_capture_promote_and_find_the_original_task_after_a_retry(self):
        project = ("--project", "a")
        capture = ("tracker", "capture", "Keep a report", *project, "--source",
                   "https://example.test/results", "--request-id", "capture-1")
        thought = self.invoke(*capture)
        self.assertEqual(self.invoke(*capture), thought)
        todo = thought["todo_id"]
        source = capture[capture.index("--source") + 1]
        exact = self.invoke("tracker", "list", *project, "--source", source)["items"]
        self.assertEqual([item["id"] for item in exact], [todo])
        self.assertEqual(self.invoke("tracker", "list", *project, "--source", source + "-other")["items"], [])
        defer = self.invoke("tracker", "defer", todo, *project, "--request-id", "defer-1")
        self.assertEqual(defer["id"], todo)
        self.assertEqual(self.invoke("tracker", "list", *project)["items"], [])
        deferred = self.invoke("tracker", "list", "--view", "deferred", *project)["items"]
        self.assertEqual([row["id"] for row in deferred], [todo])
        self.invoke("tracker", "restore", todo, *project, "--request-id", "restore-1")
        promote = ("tracker", "promote", todo, *project, "--outcome",
                   "Open the saved report", "--request-id", "promote-1")
        promoted = self.invoke(*promote)
        self.assertEqual(self.invoke(*promote), promoted)
        self.assertEqual(promoted["todo_id"], todo)
        task = promoted["task_id"]
        origin = self.invoke("tracker", "list", "--view", "promoted", *project)["items"]
        self.assertEqual([(row["id"], row["task_id"]) for row in origin], [(todo, task)])
        self.assertEqual(self.invoke("entry", "get", task)["summary"], "Open the saved report")
        lookup = ("tracker", "list", "--view", "promoted", "--task-id")
        self.assertEqual(self.invoke(*lookup, task, *project)["items"], origin)
        self.assertEqual(self.invoke(*lookup, task[:-1], *project)["items"], [])
        self.assertEqual(self.invoke(*lookup, task, "--project", "b")["items"], [])
        self.assertIn("error", self.invoke("tracker", "list", "--view", "tasks", "--task-id", task, ok=False))

    def test_history_recovers_linked_to_do_actions_in_order_within_the_checked_project(self):
        project = ("--project", "a")
        capture = ("tracker", "capture", "Compare reports", *project, "--request-id", "capture-history")
        captured = self.invoke(*capture)
        todo = captured["todo_id"]
        self.assertEqual(self.invoke(*capture), captured)
        self.invoke("tracker", "defer", todo, *project, "--request-id", "defer-history")
        self.invoke("tracker", "restore", todo, *project, "--request-id", "restore-history")
        task = self.invoke("tracker", "promote", todo, *project, "--outcome", "Attach comparison",
                           "--request-id", "promote-history")["task_id"]

        history = ("--project-path", str(self.root / "a"), "tracker", "history", task, "--limit", "2")
        newest = self.invoke(*history)
        older = self.invoke(*history, "--offset", str(newest["next_offset"]))
        self.assertTrue(newest["has_more"])
        self.assertFalse(older["has_more"])
        events = newest["items"] + older["items"]
        self.assertEqual([e["action"] for e in events], ["promote", "restore", "defer", "capture"])
        self.assertEqual([e["todo_id"] for e in events], [todo] * 4)
        self.assertEqual(events[-1]["recorded_at"], captured["recorded_at"])
        self.assertEqual(self.invoke("tracker", "history", todo, *project)["items"], events)
        self.assertEqual(self.invoke("--project-path", str(self.root / "b"), "tracker", "history", task,
                                     ok=False)["code"], "not_found")

    def test_project_scope_paging_and_usage_errors(self):
        for project in ("a", "b"):
            self.invoke("tracker", "add", "ЗАМЕР", "--project", project, "--outcome",
                        "Память в байтах", "--request-id", "add-" + project)
        listing = ("tracker", "list", "--view", "backlog", "--query", "замер")
        page = self.invoke(*listing, "--limit", "1")
        self.assertTrue(page["has_more"])
        next_page = self.invoke(*listing, "--limit", "1", "--offset", str(page["next_offset"]))
        self.assertFalse(next_page["has_more"])
        self.assertNotEqual(page["items"][0]["id"], next_page["items"][0]["id"])
        scoped = self.invoke("--project-path", str(self.root / "a"), *listing)
        self.assertEqual([item["project"] for item in scoped["items"]], ["a"])
        mismatched = self.invoke("--project-path", str(self.root / "a"), "tracker", "capture",
                                 "Wrong project", "--project", "b", "--request-id", "mismatch", ok=False)
        self.assertIn("error", mismatched)
        self.assertEqual(self.invoke("tracker", "list", "--project", "b")["items"], [])
        for action in (("capture", "No key", "--project", "a"),
                       ("promote", "todo:example", "--project", "a", "--request-id", "no-result"),
                       ("promote", "todo:example", "--project", "a", "--request-id", "ambiguous",
                        "--outcome", "Open the report", "--task-id", "task:example")):
            self.assertEqual(self.invoke("tracker", *action, ok=False)["code"], "usage_error")
