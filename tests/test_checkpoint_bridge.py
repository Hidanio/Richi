"""Synthetic native hooks. Never invoke a local Richi installation or read transcripts."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from richi_launcher import checkpoint_bridge as bridge


def payload(agent, event, **fields):
    if agent == "cursor":
        data = {"hook_event_name": event, "conversation_id": "c1", "generation_id": "g1",
                "workspace_roots": ["/repo"]}
    elif agent == "antigravity":
        data = {"hookEventName": event, "conversationId": "c1", "rootConversationId": "c1",
                "workspacePaths": ["/repo"], "cwd": "/repo"}
    else:
        data = {"hook_event_name": event, "session_id": "c1", "cwd": "/repo"}
    data.update(fields)
    return data


def bash(command, **fields):
    return payload("codex", "PostToolUse", tool_name="Bash", tool_input={"command": command},
                   tool_use_id="tc1", **fields)


class CheckpointBridgeTests(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        binding = patch.object(bridge, "_bound_workspace", return_value="demo")
        self.binding = binding.start()
        self.addCleanup(binding.stop)
        process = patch.object(bridge.subprocess, "run")
        self.cli = process.start()
        self.addCleanup(process.stop)

    def test_release_site_and_lease_cover_both_binding_checks(self):
        original = sys.path[:]
        record = {"site": "/selected/release"}
        with patch("richi_bootstrap.context", return_value={}), \
                patch("richi_bootstrap.select", return_value=(record, "active", 123)), \
                patch.object(bridge.os, "close") as close:
            def binding(chat):
                self.assertEqual(sys.path[0], record["site"])
                close.assert_not_called()
                return "demo"

            self.binding.side_effect = binding
            self.assertTrue(self.invoke("codex", bash("pytest", tool_response={"exit_code": 0})))
            self.assertEqual(self.binding.call_count, 2)
            close.assert_called_once_with(123)
        self.assertEqual(sys.path, original)

    def test_rebinding_cannot_forward_a_reply_from_the_old_workspace(self):
        self.binding.side_effect = ["first", "second"]
        self.assertEqual(self.invoke("codex", bash("pytest", tool_response={"exit_code": 0})), {})
        self.assertEqual(self.cli.call_args.kwargs["env"]["RICHI_WORKSPACE"], "first")
        self.binding.side_effect = [None]
        self.assertEqual(self.invoke("codex", bash("pytest", tool_response={"exit_code": 0})), {})
        self.cli.assert_not_called()

    def invoke(self, agent, data, *, mode="remind", action="remind", in_rules=False):
        self.cli.reset_mock()
        self.cli.return_value = subprocess.CompletedProcess([], 0, json.dumps(
            {"action": action, "message": "Hint", "in_project_rules": in_rules}).encode())
        raw = data if isinstance(data, bytes) else json.dumps(data).encode()
        return bridge.run(["--agent", agent, "--mode", mode], io.BytesIO(raw))

    def signal(self, event):
        self.cli.assert_called_once()
        data = json.loads(self.cli.call_args.kwargs["input"])
        self.assertEqual(data["event"], event)
        self.assertLessEqual(set(data), {"event", "turn", "id", "continuing", "silent", "child"})
        for key in ("turn", "id", "child"):
            if key in data:
                self.assertRegex(data[key], r"^[0-9a-f]{64}$")
        return data

    def ignored(self, agent, data):
        self.assertEqual(self.invoke(agent, data), {})
        self.cli.assert_not_called()

    def test_isolated_standalone_entrypoint(self):
        # This payload cannot invoke Richi, even without the opt-out variable.
        process = subprocess.Popen([sys.executable, "-I", "-B", bridge.__file__, "--agent", "codex",
                                    "--mode", "once"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env={"RICHI_CHECKPOINT_HOOKS": "off"})
        self.assertEqual(process.communicate(b"{", timeout=5), (b"{}\n", b""))
        self.assertEqual(process.returncode, 0)

    def test_chat_and_project_are_from_hook_not_shell(self):
        for agent, name in (("codex", "SessionStart"), ("claude", "UserPromptSubmit"),
                            ("cursor", "postToolUse"), ("antigravity", "PreInvocation")):
            with self.subTest(agent=agent):
                data = payload(agent, name, cwd="/repo/sub dir", invocationNum=1, tool_name="Read")
                self.invoke(agent, data)
                chat = "c1" if agent == "codex" else agent + ":c1"
                self.assertEqual(self.cli.call_args.args[0], [
                    sys.executable, "-I", "-m", "richi", "--chat", chat,
                    "--project-path", "/repo/sub dir", "--compact-json",
                    "checkpoint", "hook", "--agent", agent, "--mode", "remind"])
                self.assertEqual(self.cli.call_args.kwargs["stderr"], subprocess.DEVNULL)
                self.assertLessEqual(self.cli.call_args.kwargs["timeout"], 3.5)
                self.assertGreater(self.cli.call_args.kwargs["timeout"], 2)

    def test_ambiguous_envelopes_and_subagents(self):
        for agent, data in (
            ("cursor", payload("cursor", "stop", session_id="other")),
            ("cursor", payload("cursor", "stop", workspace_roots=["/repo", "/other"])),
            ("cursor", payload("cursor", "stop", cwd="/repo/../other")),
            ("cursor", payload("cursor", "stop", is_background_agent=True)),
            ("antigravity", payload("antigravity", "SessionStart", rootConversationId="parent")),
            ("codex", payload("codex", "SessionStart", conversation_id="c1")),
            ("codex", payload("codex", "Stop", session_id="claude:c1")),
            ("codex", payload("codex", "SessionStart", session_id="-malformed")),
            ("codex", payload("codex", "SessionStart", cwd="relative")),
            ("codex", payload("codex", "SessionStart", cwd=None)),
            ("claude", payload("claude", "SessionStart", agent_id="child")),
            ("claude", payload("claude", "UserPromptSubmit", permission_mode="plan")),
            ("claude", payload("claude", "PostToolUse", read_only=True)),
            ("claude", payload("claude", "SessionStart", hookEventName="SessionStart")),
            ("claude", payload("claude", "Unknown")),
        ):
            with self.subTest(data=data):
                self.ignored(agent, data)

    def test_inherited_identity_must_agree(self):
        for key, value in (("RICHI_CHAT_ID", "other"), ("CODEX_THREAD_ID", "other"),
                           ("CLAUDECODE", "1"), ("ANTIGRAVITY_CONVERSATION_ID", "c1"),
                           ("CURSOR_AGENT", "1"), ("RICHI_CHECKPOINT_HOOKS", "off")):
            with self.subTest(key=key), patch.dict(os.environ, {key: value}):
                self.ignored("codex", payload("codex", "SessionStart"))
        with patch.dict(os.environ, RICHI_CHAT_ID="cursor:c1"):
            self.invoke("cursor", payload("cursor", "preCompact"))
            self.signal("compact")

    def test_codex_and_claude_restore_and_interrupt(self):
        for agent in ("codex", "claude"):
            for name, event in (("SessionStart", "compact"), ("UserPromptSubmit", "prompt")):
                data = payload(agent, name, source="compact", prompt="test_secret", turn_id="turn1", prompt_id="p1")
                expected = {"hookSpecificOutput": {"hookEventName": name, "additionalContext": "Hint"}}
                answer = self.invoke(agent, data, in_rules=True)
                self.assertEqual(answer, {} if (agent, name) == ("claude", "SessionStart") else expected)
                self.assertIn("turn", self.signal(event))
            answer = self.invoke(agent, payload(agent, "SessionStart", source="resume"))
            self.assertIn("hookSpecificOutput", answer)
            self.signal("resume")
            self.assertEqual(self.invoke(agent, payload(agent, "Interrupt"), mode="once", action="continue"), {})
            self.signal("cancel")
            self.assertLess(self.cli.call_args.kwargs["timeout"], 3)

    def test_only_technical_ids_cross_process_boundary(self):
        data = bash("python -m unittest test_secret_test", tool_response={"exit_code": 0, "stdout": "test_secret"},
                    transcript_path="/test_secret/secret", turn_id="t1", prompt="test_secret")
        self.invoke("codex", data)
        first = self.signal("result")
        self.assertEqual(set(first), {"event", "id", "turn"})
        self.assertNotIn("test_secret", str(self.cli.call_args))
        data.update(prompt="other", tool_input={"command": ["/bin/zsh", "-lc", "go test ./..."]},
                    tool_response="Chunk ID: a9c\nWall time: 0.1 seconds\nProcess exited with code 0\n")
        self.invoke("codex", data)
        self.assertEqual(self.signal("result"), first)
        data["tool_response"] = {"metadata": {"exit_code": 1}}
        self.invoke("codex", data)
        self.assertEqual(self.signal("failure")["turn"], first["turn"])

    def test_codex_plain_check_output_is_a_result_without_a_verdict(self):
        data = bash("/usr/bin/python3 -I -B -m unittest discover", turn_id="turn1")
        for output in ("", '{"exit_code":1}', "Process exited with code 1\n",
                       ".\nRan 1 test in 0.001s\n\nOK\n", "E\nERROR: test_secret\nFAILED (errors=1)\n"):
            reply = self.invoke("codex", dict(data, tool_response=output))
            self.assertEqual(reply["hookSpecificOutput"]["additionalContext"], "Hint")
            signal = self.signal("result")
            self.assertEqual(set(signal), {"event", "id", "turn"})
            self.assertNotIn("test_secret", str(self.cli.call_args))

    def test_only_completed_codex_checks_can_use_plain_output(self):
        data = bash("pytest", turn_id="turn1", tool_response="1 passed")
        for invalid in (
            {"tool_response": None}, {"tool_response": {"interrupted": True, "exit_code": 0}},
            {"tool_response": {"backgroundTaskId": "job", "exitCode": 0}},
            {"turn_id": None}, {"tool_use_id": None}, {"backgroundTaskId": "job"}, {"interrupted": True},
            {"tool_input": {"command": "git status"}}, {"tool_input": {"command": "pytest --collect-only"}},
            {"tool_input": {"command": "richi checkpoint put TASK --json file"}},
            {"tool_input": {"command": "pytest && echo done"}}, {"readOnly": True},
        ):
            with self.subTest(invalid=invalid):
                self.ignored("codex", dict(data, **invalid))
        self.ignored("claude", data)
        with patch.dict(os.environ, CODEX_THREAD_ID="parent"):
            self.ignored("codex", data)

    def test_classify_checks_conservatively(self):
        for cmd in ("pytest", "env TEST=1 python3 -m pytest", "python experiments/a/run.py", "cargo test",
                    "npm run test:unit", "uv run python -m unittest discover", "go test -race ./...",
                    "pytest -c pytest.ini", "npx vitest run", "jest -t example"):
            with self.subTest(cmd=cmd):
                self.invoke("claude", bash(cmd, tool_response={"stdout": "", "interrupted": False}))
                self.signal("result")
        for cmd in ("echo pytest", "cat tests/a.py", "go testx", "git diff && pytest", "echo 'x';pytest",
                    "npm install", "pytest --collect-only", "pytest | tee log", "pytest $(cmd)", "python app.py",
                    "python3 -m pytest --co -q", "py.test --fixtures", "pytest --setup-plan", "go test -c",
                    "go test -list .", "go test -list=.", "jest --listTests", "npm test --dry-run",
                    "npx vitest list", "vitest list", "ctest --show-only=json-v1", "make test -n",
                    "dotnet test --list-tests", "cargo test -- --list", "tox -l",
                    "richi checkpoint put TASK --help", "richi --chat other checkpoint put TASK"):
            with self.subTest(cmd=cmd):
                self.ignored("codex", bash(cmd, tool_response={"exit_code": 0}))
        for invalid in ({"exit_code": True}, {"exitCode": 0, "exit_code": 1}, {"interrupted": True},
                        {"backgroundTaskId": "job", "exitCode": 0}, "STDOUT\nProcess exited with code 0"):
            self.ignored("codex", bash("pytest", tool_response=invalid))
        self.ignored("codex", dict(bash("pytest", tool_response={"exit_code": 0}), tool_name="MyBash"))

    def test_checkpoint_put_ack_only_for_known_success(self):
        cmd = "richi --chat c1 --project-path /repo --compact-json checkpoint put TASK --input -"
        self.assertEqual(self.invoke("codex", bash(cmd, tool_response={"exit_code": 0})), {})
        self.signal("ack")
        self.ignored("codex", bash(cmd, tool_response={"exit_code": 2}))
        self.ignored("codex", bash(cmd, tool_response={}))
        for raw in ('{"exit_code":0}', "Process exited with code 0\n", "created"):
            self.ignored("codex", bash(cmd, turn_id="turn1", tool_response=raw))

    def test_claude_failure_and_child_report_are_delivered_once(self):
        data = dict(bash("npm test"), hook_event_name="PostToolUseFailure")
        self.invoke("claude", data)
        self.signal("failure")
        self.ignored("claude", dict(data, is_interrupt=True))
        child = payload("claude", "SubagentStop", agent_id="a1", agent_type="reviewer", stop_hook_active=False)
        for internal in ("", None):
            self.ignored("claude", dict(child, agent_type=internal))
        self.assertEqual(self.invoke("claude", child), {})
        event = self.signal("result")
        self.assertTrue(event["silent"])
        report = payload("claude", "PostToolUse", tool_name="Agent",
                         tool_response={"status": "completed", "agentId": "a1"})
        self.assertIn("hookSpecificOutput", self.invoke("claude", report))
        self.assertEqual(self.signal("result"), {"event": "result", "id": event["id"]})
        self.ignored("claude", dict(report, tool_response={"status": "async_launched"}))

    def test_codex_subagent_stop_reports_to_parent_only(self):
        spawned = payload("codex", "PostToolUse", tool_name="spawn_agent", tool_use_id="tc1", turn_id="parent",
                          tool_response=json.dumps({"agent_id": "a1", "nickname": "secret"}))
        self.assertEqual(self.invoke("codex", spawned, mode="once"), {})
        receipt = self.signal("spawn")
        self.assertTrue(receipt["silent"])
        self.assertNotIn("secret", str(self.cli.call_args.kwargs))
        for invalid in ({"turn_id": None}, {"tool_use_id": None}, {"tool_response": "failed"},
                        {"tool_response": '{"agent_id":"x","agent_id":"y"}'}, {"tool_name": "Bash"},
                        {"tool_response": {"agent_id": "a1", "error": "failed"}}):
            self.ignored("codex", dict(spawned, **invalid))
        stop = payload("codex", "SubagentStop", agent_id="a1", turn_id="t1", agent_type="reviewer",
                       stop_hook_active=False, agent_transcript_path="/repo/secret", last_assistant_message="secret")
        self.assertEqual(self.invoke("codex", stop, mode="once", action="continue"), {})
        child = self.signal("result")
        self.assertTrue(child["silent"])
        self.assertEqual(child["child"], receipt["child"])
        self.assertNotIn("turn", child)
        self.assertNotIn("secret", str(self.cli.call_args.kwargs))
        self.invoke("codex", dict(stop, turn_id="t2"), mode="once")
        self.assertNotEqual(child["id"], self.signal("result")["id"])
        self.ignored("codex", dict(stop, stop_hook_active=True))
        self.ignored("codex", dict(stop, agent_id=None))

    def test_cursor_prompt_never_blocks_on_bad_input_or_imported_claude_hook(self):
        for raw in (b"{", b" " * (bridge.MAX_INPUT + 1)):
            self.assertEqual(self.invoke("cursor", raw), {"continue": True})
            self.cli.assert_not_called()
        prompt = payload("cursor", "beforeSubmitPrompt", cursor_version="1.0")
        self.assertEqual(self.invoke("claude", prompt), {"continue": True})
        self.cli.assert_not_called()

    def test_cursor_prompt_and_compaction_are_deferred(self):
        prompt = payload("cursor", "beforeSubmitPrompt", prompt="test_secret")
        self.assertEqual(self.invoke("cursor", prompt), {"continue": True})
        self.assertTrue(self.signal("prompt")["silent"])
        self.assertEqual(self.invoke("cursor", payload("cursor", "preCompact")), {})
        self.assertTrue(self.signal("compact")["silent"])
        self.assertEqual(self.invoke("cursor", payload("cursor", "postToolUse", tool_name="Read")),
                         {"additional_context": "Hint"})
        self.signal("tick")
        self.cli.side_effect = subprocess.TimeoutExpired("test_secret", 2)
        self.assertEqual(self.invoke("cursor", prompt), {"continue": True})

    def test_cursor_shell_failure_and_child(self):
        data = payload("cursor", "postToolUse", tool_name="Shell", tool_input={"command": "npm test"},
                       tool_output='{"exitCode":0,"stdout":"test_secret"}', tool_use_id="tool1")
        self.invoke("cursor", data)
        self.signal("result")
        failed = dict(data, hook_event_name="postToolUseFailure", failure_type="timeout")
        self.invoke("cursor", failed)
        self.signal("failure")
        self.ignored("cursor", dict(failed, failure_type="permission_denied"))
        self.ignored("cursor", dict(failed, is_interrupt=True))
        child = payload("cursor", "subagentStop", status="completed", loop_count=0)
        self.assertEqual(self.invoke("cursor", child), {})
        self.assertTrue(self.signal("result")["silent"])
        self.ignored("cursor", dict(child, status="aborted"))
        self.ignored("cursor", dict(child, loop_count=False))

    def test_antigravity_post_never_replaces_output(self):
        data = payload("antigravity", "PostToolUse", toolCall={
            "id": "i1", "name": "run_command", "args": {"CommandLine": "pytest"}},
            result="Command exited with code 1.\n\nCommand output:\ntest_secret")
        self.assertEqual(self.invoke("antigravity", data), {})
        self.assertTrue(self.signal("failure")["silent"])
        self.ignored("antigravity", dict(data, result="Command running in background"))
        for index, event in ((0, "prompt"), (1, "tick")):
            pre = payload("antigravity", "PreInvocation", invocationNum=index)
            self.assertEqual(self.invoke("antigravity", pre), {
                "injectSteps": [{"systemMessage": {"systemMessage": "Hint"}}]})
            self.assertEqual(self.signal(event), {"event": event})

    def test_only_once_on_confirmed_normal_stop_can_extend(self):
        for agent in ("claude", "codex", "cursor", "antigravity"):
            with self.subTest(agent=agent):
                stop = payload(agent, "stop" if agent == "cursor" else "Stop")
                self.assertEqual(self.invoke(agent, stop, mode="once", action="continue"), {})
                self.assertTrue(self.signal("stop")["continuing"])
                if agent == "cursor":
                    stop.update(status="completed", loop_count=0)
                    repeated = dict(stop, loop_count=1)
                    expected = {"followup_message": "Hint"}
                elif agent == "antigravity":
                    stop.update(terminationReason="NO_TOOL_CALL", executionNum=0,
                                continuationActive=False, fullyIdle=True)
                    repeated = dict(stop, executionNum=1)
                    expected = {"decision": "continue", "reason": "Hint"}
                else:
                    stop.update(stop_hook_active=False)
                    repeated = dict(stop, stop_hook_active=True)
                    expected = {"decision": "block", "reason": "Hint"}
                self.assertEqual(self.invoke(agent, stop, action="continue"), {})
                self.assertEqual(self.invoke(agent, stop, mode="once", action="continue"), expected)
                self.assertNotIn("continuing", self.signal("stop"))
                self.assertEqual(self.invoke(agent, repeated, mode="once", action="continue"), {})
                self.assertTrue(self.signal("stop")["continuing"])
                for key in ("background_tasks", "session_crons"):
                    self.assertEqual(self.invoke(agent, {**stop, key: ["job"]}, mode="once", action="continue"), {})

    def test_cancellation_and_errors_can_never_continue(self):
        for agent, data in (
            ("cursor", payload("cursor", "stop", status="aborted", loop_count=0)),
            ("antigravity", payload("antigravity", "Stop", terminationReason="USER_CANCELED")),
        ):
            self.assertEqual(self.invoke(agent, data, mode="once", action="continue"), {})
            self.signal("cancel")
        self.assertEqual(self.invoke("codex", payload("codex", "UserPromptSubmit"),
                                     mode="once", action="continue"), {})

    def test_bad_input_and_unavailable_runtime_are_quiet(self):
        for raw in (b"{}" + b" " * bridge.MAX_INPUT, b"\xff", b"{", b'{"a":1,"a":2}', b'{"a":NaN}', b"null", b"[]"):
            self.ignored("codex", raw)
        data = payload("codex", "SessionStart")
        for failure in (OSError("test_secret"), subprocess.TimeoutExpired("test_secret", 2),
                        subprocess.CompletedProcess([], 1, b'{"action":"remind","message":"secret"}'),
                        subprocess.CompletedProcess([], 0, b"not-json"),
                        subprocess.CompletedProcess([], 0, b"a" * (bridge.MAX_REPLY + 1)),
                        subprocess.CompletedProcess([], 0, b'{"action":"remind","message":42}')):
            self.cli.side_effect = [failure]
            self.assertEqual(self.invoke("codex", data), {})
