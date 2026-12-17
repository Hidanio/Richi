"""Ordinary chat reminders, exercised on synthetic stores and native event fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi.checkpoint_data import hooks
from richi_launcher import checkpoint_bridge
import test_tracker_cli
from test_checkpoints import point


class ReminderTests(unittest.TestCase):
    def setUp(self):
        self.state = {}
        self.context = dict(task_id="task:demo", assignment="bound", revision="v1", has_points=True)
        self.now = 10_000

    def send(self, kind, mode="once", **fields):
        return hooks._respond(self.state, dict(event=kind, **fields), self.context, mode, self.now)

    def test_quiet_routine_work_and_recovery(self):
        self.assertEqual(self.send("start"), "restore")
        self.assertEqual(self.send("prompt"), "none")
        self.assertEqual(self.send("tick"), "none")
        self.assertEqual(self.send("stop"), "none")
        self.assertEqual(self.send("resume"), "restore")
        self.assertEqual(self.send("compact", silent=True), "none")
        self.assertEqual(self.send("tick"), "restore")
        self.assertEqual(self.send("tick"), "none")

    def test_silent_notifications_replays_and_missing_host_loop_flags(self):
        self.send("prompt")
        self.assertEqual(self.send("failure", id="a", silent=True), "none")
        self.assertEqual(self.send("failure", id="a"), "remind")
        self.assertEqual(self.send("result", id="b"), "none")
        self.assertEqual(self.send("stop"), "continue")
        self.assertEqual(self.send("stop"), "none")
        self.send("prompt")
        self.assertEqual(self.send("result", id="b"), "none")
        self.send("result", id="c")
        self.assertEqual(self.send("stop"), "none")
        self.now += hooks.COOLDOWN
        self.send("prompt")
        self.send("result", id="d")
        self.assertEqual(self.send("stop"), "continue")

    def test_cancelled_turn_restores_without_extending_another_turn(self):
        self.send("result")
        self.send("cancel")
        self.assertEqual(self.send("stop"), "none")
        self.assertEqual(self.send("prompt"), "restore")
        self.assertEqual(self.send("stop"), "none")

    def test_cancelled_resume_and_uninterrupted_compaction(self):
        for kind in ("cancel", "resume"):
            self.send("prompt")
            self.send("result")
            self.send(kind)
            self.assertEqual(self.send("resume"), "restore")
            self.assertEqual(self.send("stop"), "none")
        self.send("prompt")
        self.send("result")
        self.assertEqual(self.send("compact"), "restore")
        self.assertEqual(self.send("stop"), "continue")

    def test_silent_child_reaches_parent_without_continuation(self):
        self.send("prompt")
        self.send("result", silent=True)
        self.assertEqual(self.send("stop", mode="remind"), "none")
        self.assertEqual(self.send("prompt", silent=True), "none")
        self.assertEqual(self.send("tick"), "remind")
        self.assertEqual(self.send("tick"), "none")
        self.assertEqual(self.send("stop"), "none")

    def test_turn_can_start_before_binding_and_replay_cannot_change_assignment(self):
        self.assertEqual(self.send("failure", id="tool", turn="t"), "remind")
        self.assertEqual(self.send("stop", turn="old"), "none")
        self.assertTrue(self.state["pending"])
        self.context.update(assignment="next", revision="next-1")
        self.assertEqual(self.send("failure", id="tool", turn="t"), "none")
        self.assertEqual(self.send("stop", turn="t"), "none")
        self.send("prompt", turn="new")
        self.send("result", turn="new")
        self.context.update(assignment="paused", revision="paused")
        self.send("cancel")
        self.context.update(assignment="next", revision="next-1")
        self.assertEqual(self.send("stop"), "none")

    def test_late_event_cannot_reset_another_projects_current_turn(self):
        previous = self.context
        self.send("prompt", turn="first", id="p1")
        current = dict(previous, assignment="another", revision="r2")
        self.context = current
        self.send("prompt", turn="second", id="p2")
        self.send("result", turn="second")
        self.context = previous
        self.send("stop", turn="first")
        self.send("prompt", turn="first", id="p1")
        self.send("ack", explicit=True)
        self.context = current
        self.assertEqual(self.send("stop", turn="second"), "continue")

    def test_taskless_put_in_another_project_cannot_dismiss_a_review(self):
        self.context["task_id"] = None
        self.send("result")
        self.send("ack")
        self.assertEqual(self.send("stop"), "continue")

    def test_continuation_can_only_follow_a_pending_result(self):
        for terminal in ("ack", "cancel", "remind", "continuing", "put", "reclaim"):
            with self.subTest(terminal=terminal):
                self.setUp()
                self.send("result")
                if terminal in ("ack", "cancel"):
                    self.send(terminal, explicit=True)
                if terminal == "put":
                    self.context["revision"] = "v2"
                if terminal == "reclaim":
                    self.context["assignment"] = "another"
                self.assertEqual(self.send("stop", mode="remind" if terminal == "remind" else "once",
                                           continuing=terminal == "continuing"), "none")
                self.assertEqual(self.send("stop"), "none")

    def test_replay_another_task_or_late_callbacks_cannot_acknowledge_this_result(self):
        self.send("prompt", turn="first")
        self.send("prompt", turn="next")
        self.assertEqual(self.send("result", turn="first"), "none")
        self.assertEqual(self.send("failure", turn="next"), "remind")
        self.send("cancel", turn="first")
        self.send("stop", turn="first")
        self.send("ack")
        self.assertEqual(self.send("stop", turn="next"), "continue")
        self.assertEqual(self.send("resume"), "restore")
        self.assertEqual(self.send("result"), "remind")

    def test_concurrent_stops_request_one_review_even_after_a_busy_cache(self):
        args = SimpleNamespace(agent="codex", mode="once")

        def deliver(event):
            return hooks.run(None, "demo", args, {"event": event}, "workspace",
                             open_journal=None, skip_reason=None)["action"]

        with tempfile.TemporaryDirectory() as root:
            env = {"HOME": root, "RICHI_CHAT_ID": "codex:example"}
            with patch.dict("os.environ", env, clear=True), patch.object(
                    hooks.checkpoint_context, "inspect", return_value=self.context):
                self.assertEqual(deliver("result"), "remind")
                # The public hook stays quiet on lock timeout. A later Stop can still deliver.
                with closing(hooks._cache()) as db:
                    db.execute("BEGIN IMMEDIATE")
                    self.assertEqual(deliver("stop"), "none")
                with ThreadPoolExecutor(max_workers=4) as pool:
                    actions = list(pool.map(deliver, ["stop"] * 8))
                self.assertCountEqual(actions, ["continue"] + ["none"] * 7)
                self.assertEqual(deliver("stop"), "none")

    def test_cache_expiry_and_isolation(self):
        with tempfile.TemporaryDirectory() as root, patch("pathlib.Path.home", return_value=Path(root)):
            def deliver(event, key="chat"):
                return hooks._advance(key, dict(event=event), self.context, "once")

            self.assertEqual(deliver("result"), "remind")
            self.assertEqual(deliver("stop", "other"), "none")
            self.assertEqual(deliver("stop"), "continue")
            deliver("result", "next")
            with patch("time.time", return_value=hooks.time.time() + hooks.MAX_AGE + 1):
                self.assertEqual(deliver("stop", "next"), "none")

    def test_no_native_text_or_unbounded_input_in_normalized_event(self):
        args = type("Args", (), dict(event=None, covered=None, skip=None))
        for obj in ({}, {"event": "result", "text": "secret"}, {"event": "result", "turn": "raw"},
                    {"event": "stop", "continuing": 1}, {"event": "prompt", "id": "a" * 2049}, [[]]):
            with patch("sys.stdin", io.StringIO(json.dumps(obj))):
                self.assertIsNone(hooks.read_event(args))


class HookIntegrationTests(unittest.TestCase):
    def setUp(self):
        fixture = test_tracker_cli.TrackerCliTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.cli, self.env = fixture.invoke, fixture.environment
        self.root, self.cwd = fixture.root, str(fixture.root / "a")

    def hook(self, *args, chat="sample", agent="codex", **options):
        return self.cli("--chat", chat, "--project-path", self.cwd, "checkpoint", "hook",
                        "--agent", agent, "--mode", "once", *args, **options)

    def test_actual_assignment_evidence_replay_and_new_claim(self):
        chat = ("--chat", "sample")
        self.cli(*chat, "chat", "bind", "--current")
        project = ("--project", "a")
        task = self.cli("tracker", "add", "secret task title", *project, "--outcome", "Attach reports",
                        "--request-id", "add")["task_id"]
        self.cli("tracker", "plan", task, *project, "--request-id", "plan")
        assignment = self.cli(*chat, "tracker", "claim", task, *project, "--revision", "1", "--request-id", "claim")
        result = self.hook("--event", "start")
        self.assertIn(task, result["message"])
        self.assertNotIn("secret", result["message"])
        self.assertNotIn(assignment["claim_id"], json.dumps(result))
        rules = self.cli(*chat, "--project-path", self.cwd, "rules", "show")
        self.assertIn(task, rules["checkpoint_reminder"])
        self.assertEqual(self.hook("--event", "result")["action"], "remind")
        self.cli(*chat, "checkpoint", "put", task, *project, "--json", "-", payload=point())
        self.assertEqual(self.hook("--event", "stop")["action"], "none")
        self.hook("--event", "prompt")
        self.hook("--event", "failure")
        self.hook("--covered", "absent", ok=False)
        self.assertEqual(self.hook("--covered", "c1")["action"], "none")
        self.assertEqual(self.hook("--event", "stop")["action"], "none")
        self.hook("--event", "prompt")
        self.hook("--event", "result")
        self.cli(*chat, "tracker", "release", task, *project, "--revision", "2",
                 "--claim-id", assignment["claim_id"], "--request-id", "release")
        self.assertEqual(self.hook("--event", "stop")["action"], "none")
        self.assertNotIn("checkpoint_reminder", self.cli(*chat, "--project-path", self.cwd, "rules", "show"))

    def test_taskless_skip_disabled_state_and_cache_failure(self):
        self.cli("--chat", "sample", "chat", "bind", "--current")
        self.assertEqual(self.hook("--event", "prompt")["action"], "none")
        message = self.hook("--event", "result")["message"]
        self.assertIn("Do not guess", message)
        self.assertNotIn("--covered", message)
        self.assertIn("--project-path", message)
        self.cli("--chat", "sample", "checkpoint", "hook", "--agent", "codex", "--skip", "routine", ok=False)
        self.hook("--skip", "No change to the result")
        self.assertEqual(self.hook("--event", "stop")["action"], "none")
        self.env["RICHI_CHECKPOINT_HOOKS"] = "off"
        self.assertEqual(self.hook("--event", "result")["action"], "none")
        del self.env["RICHI_CHECKPOINT_HOOKS"]
        self.assertEqual(self.hook("--event", "result", agent="missing")["action"], "none")
        self.assertEqual(self.cli("tracker", "list", "--project", "a", "--view", "tasks")["items"], [])
        cache, = Path(self.env["HOME"]).rglob("events.sqlite3")
        self.assertNotIn(b"No change to the result", cache.read_bytes())
        cache.parent.chmod(0o755)
        self.assertEqual(self.hook("--event", "result")["action"], "none")

    def test_registered_custom_client_and_mismatched_agent(self):
        self.cli("skill-sources", "add", "local-client", "--name", "Local client",
                 "--skills", str(self.root / "skills"))
        chat = "local-client:sample"
        self.cli("--chat", chat, "chat", "bind", "--current")
        event = dict(event="result", id="a" * 64)
        self.assertEqual(self.hook(chat=chat, payload=event)["action"], "none")
        self.assertEqual(self.hook(chat=chat, agent="local-client", payload=event)["action"], "remind")
        self.assertEqual(self.hook(chat=chat, agent="local-client", payload=event)["action"], "none")
        self.assertEqual(self.hook("--event", "stop", chat=chat, agent="local-client")["action"], "continue")

    def test_claude_restores_a_silent_child_result_without_a_task(self):
        self.cli("--chat", "claude:sample", "chat", "bind", "--current")
        self.native("claude", "UserPromptSubmit", prompt_id="first")
        self.native("claude", "SubagentStop", agent_id="a1", agent_type="reviewer", prompt_id="first",
                    stop_hook_active=False)
        self.assertEqual(self.native("claude", "Stop", stop_hook_active=False, prompt_id="first", mode="remind"), {})
        restored = self.native("claude", "SessionStart", source="resume")
        self.assertIn("handoff", restored["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.native("claude", "UserPromptSubmit", prompt_id="next"), {})
        self.assertEqual(self.native("claude", "Stop", stop_hook_active=False, prompt_id="next"), {})

    def native(self, agent, event, *, mode="once", **fields):
        payload = dict(fields)
        if agent == "antigravity":
            payload.update(hookEventName=event, conversationId="sample", cwd=self.cwd)
        elif agent == "cursor":
            payload.update(hook_event_name=event, conversation_id="sample", workspace_roots=[self.cwd])
        else:
            payload.update(hook_event_name=event, session_id="sample", cwd=self.cwd)
        result = subprocess.run([sys.executable, "-I", checkpoint_bridge.__file__, "--agent", agent, "--mode", mode],
                                env=self.env, input=json.dumps(payload), text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_codex_raw_tool_output_reaches_only_the_bound_chat_once(self):
        event = dict(turn_id="turn1", tool_use_id="tc1", tool_name="Bash",
                     tool_input={"command": "python3 -I -B -m unittest discover"},
                     tool_response="E\nERROR: test_secret\nFAILED (errors=1)\n", mode="remind")
        self.assertEqual(self.native("codex", "PostToolUse", **event), {})
        self.cli("--chat", "sample", "chat", "bind", "--current")
        self.native("codex", "UserPromptSubmit", turn_id="turn1", mode="remind")
        reply = self.native("codex", "PostToolUse", **event)["hookSpecificOutput"]
        self.assertEqual(reply["hookEventName"], "PostToolUse")
        self.assertIn("checkpoint", reply["additionalContext"])
        self.assertNotIn("test_secret", reply["additionalContext"])
        self.assertEqual(self.native("codex", "PostToolUse", **event), {})
        self.assertEqual(self.native("codex", "Stop", turn_id="turn1", stop_hook_active=False, mode="remind"), {})

    def test_four_native_bridges_through_the_installed_cli(self):
        for agent in ("codex", "claude", "antigravity", "cursor"):
            with self.subTest(agent=agent):
                chat = "sample" if agent == "codex" else agent + ":sample"
                event = "postToolUse" if agent == "cursor" else "PostToolUse"
                data = dict(tool_name="Bash", tool_input={"command": "pytest"}, tool_response={"exit_code": 0})
                stop, end = "Stop", dict(stop_hook_active=False)
                if agent == "antigravity":
                    data = dict(toolCall={"name": "run_command", "args": {"CommandLine": "pytest"}, "id": "call"},
                                result="Command exited with code 0.")
                    end = dict(terminationReason="NO_TOOL_CALL", executionNum=0, fullyIdle=True, continuationActive=False)
                if agent == "cursor":
                    data = dict(tool_name="Shell", tool_input={"command": "pytest"}, tool_output='{"exitCode":0}')
                    stop, end = "stop", dict(loop_count=0, status="completed")
                self.assertEqual(self.native(agent, event, **data), {})
                self.cli("--chat", chat, "chat", "bind", "--current")
                reply = self.native(agent, event, **data)
                if agent == "antigravity":
                    self.assertEqual(reply, {})
                    reply = self.native(agent, "PreInvocation", invocationNum=1)
                self.assertIn("checkpoint", json.dumps(reply))
                self.assertIn("checkpoint", json.dumps(self.native(agent, stop, **end)))
                self.assertEqual(self.native(agent, stop, **end), {})
