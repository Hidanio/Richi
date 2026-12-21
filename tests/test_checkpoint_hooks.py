"""Ordinary chat reminders, exercised on synthetic stores and native event fixtures."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi.checkpoint_data import hooks
from richi import memory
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


class RecoveryTests(unittest.TestCase):
    """Use a real private delivery cache and a simulated CLI deadline."""

    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        env = patch.dict(os.environ, {"HOME": home.name, "RICHI_CHAT_ID": "sample"}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.context = dict(task_id="task:demo", assignment="one", revision="v1", has_points=True)
        self.args = SimpleNamespace(agent="codex", mode="once", project_path=Path("/repo"), skip=None, covered=None)
        self.workspace = "demo"
        for stub in (patch("richi_launcher.chats.pin_chat", return_value={"workspace": self.workspace}),
                     patch.object(hooks.checkpoint_context, "inspect", side_effect=lambda *a: self.context)):
            stub.start()
            self.addCleanup(stub.stop)

    def deliver(self, kind, **fields):
        return hooks.run(None, "demo", self.args, dict(event=kind, **fields), self.workspace,
                         open_journal=None, skip_reason=lambda _: None)["action"]

    def expire(self, kind, **fields):
        checkpoint_bridge._remember_timeout("codex", os.environ["RICHI_CHAT_ID"], "/repo", self.args.mode,
                                             dict(event=kind, **fields), "a" * 64, hooks.time.time_ns(), self.workspace)

    def test_native_timeout_never_persists_payload_and_recovers_once(self):
        self.assertEqual(self.deliver("prompt"), "remind")
        payload = dict(hook_event_name="PostToolUse", tool_name="Bash", session_id="sample",
                       cwd="/repo", tool_input={"command": "pytest private_name"}, tool_use_id="tc1",
                       tool_response="private_output", turn_id="t1", transcript_path="/private_path")
        with patch.object(checkpoint_bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired("test", 3.5)):
            self.assertEqual(checkpoint_bridge.run(["--agent", "codex", "--mode", "once"],
                                                   io.BytesIO(json.dumps(payload).encode())), {})
        cache, = Path.home().rglob("events.sqlite3")
        self.assertNotIn(b"private_", cache.read_bytes())
        self.assertNotIn(b"/repo", cache.read_bytes())
        turn = checkpoint_bridge._digest("turn", "t1")
        self.assertEqual(self.deliver("stop", turn=turn), "continue")
        self.assertEqual(self.deliver("stop", turn=turn), "none")

    def test_no_matching_scope_or_old_assignment_can_continue(self):
        for change in ("unbound", "claim", "revision", "scenario", "mode", "path", "expiry", "stale", "other_chat"):
            with self.subTest(change=change):
                self.args.mode = "once"
                self.args.project_path = Path("/repo")
                self.context = dict(task_id=None, assignment=change, revision="v1")
                self.deliver("prompt", turn=change)
                if change == "unbound":
                    with patch("richi_launcher.chats.pin_chat", return_value={"workspace": "elsewhere"}):
                        self.expire("result", turn=change)
                else:
                    self.expire("result", turn="old" if change == "stale" else change)
                if change == "claim":
                    self.context["assignment"] = "new"
                if change == "revision":
                    self.context["revision"] = "v2"
                if change == "scenario":
                    self.context = None
                if change == "path":
                    self.args.project_path = Path("/other")
                if change == "mode":
                    self.args.mode = "remind"
                with patch.dict(os.environ, RICHI_CHAT_ID="other" if change == "other_chat" else "sample"), \
                        patch("time.time", return_value=hooks.time.time() + (601 if change == "expiry" else 0)):
                    self.assertEqual(self.deliver("tick", turn=change), "none")
                    self.assertEqual(self.deliver("stop", turn=change), "none")

    def test_remind_defers_through_silent_callbacks_and_never_charges(self):
        self.args.mode = "remind"
        self.deliver("prompt", turn="t")
        self.expire("failure", turn="t", id="a" * 64)
        self.assertEqual(self.deliver("stop", turn="t"), "none")
        self.assertEqual(self.deliver("prompt", silent=True, turn="next"), "none")
        self.assertEqual(self.deliver("tick", turn="next"), "remind")
        self.assertEqual(self.deliver("tick", turn="next"), "none")
        self.assertEqual(self.deliver("stop", turn="next"), "none")

    def test_timed_out_prompt_then_result_and_stop_do_not_extend_next_turn(self):
        self.deliver("prompt", turn="old")
        self.deliver("stop", turn="old")
        self.expire("prompt", turn="t")
        self.expire("result", turn="t")
        self.expire("stop", turn="t")
        self.assertEqual(self.deliver("stop", turn="t"), "none")
        self.assertEqual(self.deliver("prompt", turn="next"), "remind")
        self.assertEqual(self.deliver("stop", turn="next"), "none")

    def test_committed_reply_lost_in_transit_never_replays_continuation(self):
        self.deliver("prompt")
        self.deliver("result")
        with patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.assertEqual(self.deliver("stop"), "continue")
        self.expire("stop")
        self.assertEqual(self.deliver("stop"), "none")
        self.assertEqual(self.deliver("prompt"), "remind")
        self.assertEqual(self.deliver("stop"), "none")

    def test_explicit_skip_and_newer_ack_win_over_a_late_result(self):
        self.deliver("prompt")
        started = hooks.time.time_ns()
        self.expire("result")
        self.args.skip = "already reviewed"
        self.deliver("ack", explicit=True)
        checkpoint_bridge._remember_timeout("codex", "sample", "/repo", "once",
                                             {"event": "result"}, "a" * 64, started, self.workspace)
        self.assertEqual(self.deliver("stop"), "none")

    def test_workspace_rebound_while_cli_stalled_cannot_receive_another_outcome(self):
        self.deliver("prompt", turn=checkpoint_bridge._digest("turn", "t1"))
        payload = dict(hook_event_name="PostToolUse", tool_name="Bash", session_id="sample",
                       cwd="/repo", tool_input={"command": "pytest"}, tool_response="ok", tool_use_id="tc1", turn_id="t1")
        for first, last in (("other", "demo"), ("demo", "other")):
            bindings = [{"workspace": first}, {"workspace": last}]
            with patch("richi_launcher.chats.pin_chat", side_effect=bindings) as pin, \
                    patch.object(checkpoint_bridge.subprocess, "run", side_effect=subprocess.TimeoutExpired("test", 3.5)) as cli:
                checkpoint_bridge.run(["--agent", "codex", "--mode", "once"], io.BytesIO(json.dumps(payload).encode()))
                cli.assert_called_once()
                self.assertEqual(pin.call_count, 2)
        self.assertEqual(self.deliver("stop"), "none")

    def test_live_subdirectory_outcome_can_reach_project_root_without_mode_escalation(self):
        for mode, expected in (("remind", "none"), ("once", "continue")):
            self.args.mode = mode
            self.deliver("prompt", turn=mode)
            self.args.project_path = Path("/repo/sub")
            self.deliver("result", silent=True)
            self.args.project_path = Path("/repo")
            self.assertEqual(self.deliver("tick"), "remind")
            self.args.mode = "once"
            self.assertEqual(self.deliver("stop"), expected)

    def test_old_stop_and_concurrent_tick_do_not_consume_a_result(self):
        self.deliver("prompt", turn="t")
        started = hooks.time.time_ns()
        self.deliver("tick", turn="t")
        for before in (True, False):
            self.args.project_path = Path("/elsewhere")
            self.deliver("stop", turn="older")
            self.args.project_path = Path("/repo")
            if before:
                checkpoint_bridge._remember_timeout("codex", "sample", "/repo", "once",
                                                     {"event": "result", "turn": "t"}, "a" * 64, started, "demo")
        self.assertEqual(self.deliver("stop", turn="t"), "continue")

    def test_committed_reply_survives_noop_but_successful_stop_consumes_it(self):
        self.deliver("prompt")
        with patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.assertEqual(self.deliver("result", id="x"), "remind")
        self.deliver("tick")
        self.deliver("result", id="x")
        self.expire("result", id="x")
        self.assertEqual(self.deliver("stop"), "continue")
        self.assertEqual(self.deliver("prompt"), "none")

    def test_silent_stop_does_not_discard_an_inflight_reminder(self):
        self.args.mode = "remind"
        self.deliver("prompt")
        with patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.deliver("result")
        self.assertEqual(self.deliver("stop"), "none")
        self.expire("result")
        self.assertEqual(self.deliver("prompt"), "remind")
        self.assertEqual(self.deliver("stop"), "none")

    def test_committed_reminder_and_restore_retain_their_distinct_meaning(self):
        with patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.deliver("prompt")
        self.expire("prompt")
        key = hooks._identity("demo", "codex", "sample")
        route = hooks._identity("checkpoint-path-v1", "/repo", "once")
        self.assertEqual(hooks._advance(key, {"event": "tick"}, self.context, "once", route=route), "restore")
        with patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.deliver("result", id="x")
        self.deliver("tick")
        self.expire("result", id="x")
        self.assertEqual(self.deliver("tick"), "remind")
        self.assertEqual(self.deliver("tick"), "none")

    def test_recovered_signal_stays_scoped_even_after_intermediate_silent_callback(self):
        for change in ("mode", "path", "expiry"):
            with self.subTest(change=change):
                self.args.project_path = Path("/repo")
                self.args.mode = "remind" if change == "mode" else "once"
                self.deliver("prompt", turn=change)
                self.expire("result", turn=change)
                self.deliver("tick", silent=True)
                self.args.mode = "once"
                if change == "path":
                    self.args.project_path = Path("/new")
                with patch("time.time", return_value=hooks.time.time() + (601 if change == "expiry" else 0)):
                    self.assertEqual(self.deliver("stop", turn=change), "none")
                    self.assertEqual(self.deliver("prompt", turn="next"), "none")

    def test_cache_can_wait_out_a_short_burst_of_writes(self):
        self.deliver("prompt")
        with ThreadPoolExecutor(1) as pool, closing(hooks._cache()) as db:
            db.execute("BEGIN IMMEDIATE")
            result = pool.submit(self.deliver, "result")
            hooks.time.sleep(0.25)
            db.commit()
        self.assertEqual(result.result(timeout=2), "remind")

    def test_dismissed_or_superseded_delayed_result_cannot_be_revived_by_replay(self):
        self.context["task_id"] = None
        for change in ("skip", "revision", "assignment"):
            with self.subTest(change=change):
                self.deliver("prompt", turn=change)
                self.expire("result", id=change, turn=change)
                if change == "skip":
                    self.args.skip = "no change"
                    self.deliver("ack", explicit=True)
                    self.args.skip = None
                else:
                    self.context[change] = "next"
                    self.deliver("tick")
                self.assertEqual(self.deliver("result", id=change, turn=change), "none")
                self.assertEqual(self.deliver("stop", turn=change), "none")

    def test_manual_skip_does_not_change_the_installed_mode_for_later_checks(self):
        self.deliver("prompt")
        self.deliver("result", id="old")
        self.args.mode, self.args.skip = "remind", "already considered"
        self.deliver("ack", explicit=True)
        self.args.mode, self.args.skip = "once", None
        self.expire("result", id="new")
        self.assertEqual(self.deliver("stop"), "continue")

    def test_compaction_and_replay_cannot_extend_the_recovery_window(self):
        self.context["task_id"] = None
        self.deliver("prompt")
        start = hooks.time.time()
        self.expire("result", id="x")
        self.assertEqual(self.deliver("tick"), "remind")
        with patch("time.time", return_value=start + 590):
            self.expire("compact")
            self.expire("result", id="x")
            self.deliver("tick")
        with patch("time.time", return_value=start + 700):
            self.assertEqual(self.deliver("stop"), "none")

    def test_expired_duplicate_and_compact_do_not_limit_a_live_result(self):
        self.deliver("prompt")
        self.deliver("result", id="x")
        self.expire("result", id="x")
        self.expire("compact")
        self.deliver("tick")
        self.args.project_path = Path("/repo/sub")
        with patch("time.time", return_value=hooks.time.time() + 700):
            self.assertEqual(self.deliver("stop"), "continue")

    def test_second_delayed_outcome_does_not_expire_an_earlier_live_review(self):
        self.deliver("prompt")
        self.assertEqual(self.deliver("result", id="first"), "remind")
        self.expire("result", id="second")
        self.deliver("compact")
        with patch("time.time", return_value=hooks.time.time() + 700):
            self.assertEqual(self.deliver("stop"), "continue")

    def test_timeout_during_recovery_cannot_restart_the_clock(self):
        self.deliver("prompt")
        self.expire("result", id="x")
        start = hooks.time.time()
        with patch("time.time", return_value=start + 590), patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.assertEqual(self.deliver("tick"), "remind")
            self.expire("tick")
        with patch("time.time", return_value=start + 700):
            self.assertEqual(self.deliver("stop"), "none")

    def test_new_prompt_inside_a_scenario_invalidates_old_pending_turn(self):
        self.deliver("prompt", turn="first")
        self.expire("result", turn="first")
        old_context, self.context = self.context, None
        self.deliver("prompt", turn="second")
        self.context = old_context
        self.assertEqual(self.deliver("stop", turn="first"), "none")

    def test_timed_out_terminal_event_cannot_charge_after_expiry_or_path_change(self):
        for kind in ("stop", "cancel"):
            self.args.project_path = Path("/repo")
            self.deliver("prompt", turn=kind)
            self.deliver("result", turn=kind)
            self.expire(kind, turn=kind, id=kind)
            if kind == "cancel":
                self.args.project_path = Path("/repo/sub")
            with patch("time.time", return_value=hooks.time.time() + (610 if kind == "stop" else 0)):
                self.deliver("result", turn=kind, id=kind + "-late-child", silent=True)
                self.assertEqual(self.deliver("stop", turn=kind), "none")

    def test_lost_context_refresh_cannot_expire_a_live_outcome(self):
        self.deliver("prompt")
        self.assertEqual(self.deliver("result"), "remind")
        with patch.dict(os.environ, RICHI_CHECKPOINT_ATTEMPT="a" * 64):
            self.assertEqual(self.deliver("compact"), "remind")
        self.expire("compact")
        self.args.project_path = Path("/repo/sub")
        with patch("time.time", return_value=hooks.time.time() + 700):
            self.assertEqual(self.deliver("stop"), "continue")

    def test_child_completion_requires_the_registered_parent_and_is_order_independent(self):
        for order in ("normal", "reversed", "timeout_launch", "timeout_child"):
            with self.subTest(order=order), patch.dict(os.environ, RICHI_CHAT_ID=order):
                self.deliver("prompt", turn="parent")
                spawn = dict(child="a", turn="parent", silent=True, id="launched")
                child = dict(child="a", silent=True, id="finished")
                if order == "reversed":
                    self.assertEqual(self.deliver("result", **child), "none")
                    self.assertEqual(self.deliver("tick"), "none")
                    self.deliver("spawn", **spawn)
                else:
                    launch = self.expire if order == "timeout_launch" else self.deliver
                    finish = self.expire if order == "timeout_child" else self.deliver
                    launch("spawn", **spawn)
                    finish("result", **child)
                self.assertEqual(self.deliver("stop", turn="parent"), "continue")
                self.assertEqual(self.deliver("stop", turn="parent"), "none")

    def test_child_cannot_follow_a_parent_across_turns_claims_or_dismissals(self):
        for change in ("turn", "assignment", "revision", "skip", "cancel", "different_child", "no_spawn"):
            with self.subTest(change=change), patch.dict(os.environ, RICHI_CHAT_ID=change):
                self.deliver("prompt", turn="parent")
                if change != "no_spawn":
                    self.deliver("spawn", turn="parent", child="a", silent=True, id="launched")
                if change in ("assignment", "revision"):
                    self.context[change] = change
                elif change == "skip":
                    self.args.skip = "already reviewed"
                    self.deliver("ack", explicit=True)
                    self.args.skip = None
                elif change == "cancel":
                    self.deliver("cancel")
                elif change == "turn":
                    self.deliver("prompt", turn="next")
                self.assertEqual(self.deliver("result", child="b" if change == "different_child" else "a",
                                              silent=True, id="finished"), "none")
                self.assertEqual(self.deliver("stop"), "none")

    def test_child_receipt_can_supply_first_parent_turn_after_binding(self):
        for reverse in (False, True):
            with patch.dict(os.environ, RICHI_CHAT_ID=str(reverse)):
                pair = [dict(kind="spawn", turn="parent", id="receipt"), dict(kind="result", id="done")]
                for event in reversed(pair) if reverse else pair:
                    self.deliver(**event, child="a", silent=True)
                self.assertEqual(self.deliver("stop", turn="parent"), "continue")

    def test_child_uses_its_own_deadline_in_either_order(self):
        for late in ("neither", "spawn", "result"):
            for reverse in (False, True):
                with self.subTest(late=late, reverse=reverse), patch.dict(os.environ, RICHI_CHAT_ID=late+str(reverse)):
                    self.deliver("prompt", turn="parent")
                    self.expire("result", id="other")
                    pair = [dict(kind="spawn", turn="parent", id="receipt"), dict(kind="result", id="done")]
                    for event in reversed(pair) if reverse else pair:
                        send = self.expire if event["kind"] == late else self.deliver
                        send(**event, child="a", silent=True)
                    self.deliver("tick")
                    with patch("time.time", return_value=hooks.time.time() + 700):
                        self.assertEqual(self.deliver("stop"), "continue" if late == "neither" else "none")

    def test_late_child_from_another_assignment_cannot_erase_the_current_review(self):
        self.deliver("prompt", turn="first")
        self.deliver("spawn", child="a", silent=True, id="receipt", turn="first")
        old = self.context
        self.context = dict(old, assignment="another", revision="v2")
        self.deliver("prompt", turn="next")
        self.deliver("result", id="new")
        active, self.context = self.context, old
        self.deliver("result", child="a", silent=True, id="finished")
        self.context = active
        self.assertEqual(self.deliver("stop", turn="next"), "continue")

    def test_acknowledged_timed_out_launch_cannot_reopen_on_replay(self):
        self.deliver("prompt", turn="parent")
        spawn = dict(turn="parent", child="a", id="receipt", silent=True)
        self.expire("spawn", **spawn)
        self.args.skip = "already reviewed"
        self.deliver("ack", explicit=True)
        self.args.skip = None
        self.deliver("spawn", **spawn)
        self.deliver("result", child="a", id="done", silent=True)
        self.assertEqual(self.deliver("stop"), "none")

    def test_busy_or_unverified_cache_does_not_invent_a_reminder(self):
        self.expire("result")
        self.assertFalse(list(Path.home().rglob("events.sqlite3")))
        self.deliver("prompt")
        with closing(hooks._cache()) as db:
            db.execute("BEGIN IMMEDIATE")
            self.expire("result")
        self.assertEqual(self.deliver("stop"), "none")

    def test_bridge_parser_keeps_global_checks_and_leaves_other_cli_unchanged(self):
        tail = ["--project-path", "/repo", "--compact-json", "checkpoint", "hook",
                "--agent", "codex", "--mode", "once"]
        for prefix in (["--db", "/db"], ["--db", "/db", "--config", "/config"]):
            args = prefix + tail
            self.assertTrue(memory._bridge_invocation(args))
            self.assertEqual(vars(memory.parser().parse_args(args)),
                             vars(memory.parser(checkpoint_only=True).parse_args(args)))
            for other in (args + ["--help"], args[:-1], args[:-1] + ["--help"], ["--chat", "sample"] + args):
                self.assertFalse(memory._bridge_invocation(other))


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

    def test_hook_rejects_an_unsupported_schema_before_routing_an_outcome(self):
        self.cli("--chat", "sample", "chat", "bind", "--current")
        with closing(sqlite3.connect(self.cli("config", "show")["database"])) as conn:
            conn.execute("PRAGMA user_version = %d" % (memory.SCHEMA + 1))
        self.assertIn("Unsupported schema", self.hook("--event", "result", ok=False)["error"])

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

    def test_dismissals_detect_the_agent_that_requested_review(self):
        project = ("--project", "a")
        for agent, chat, markers in (
            ("claude", "claude:sample", dict(CLAUDECODE="1", RICHI_CHAT_ID="claude:sample")),
            ("cursor", "cursor:sample", dict(CURSOR_AGENT="1")),
            ("antigravity", "antigravity:sample", dict(ANTIGRAVITY_AGENT="1", ANTIGRAVITY_CONVERSATION_ID="sample")),
            ("codex", "sample", dict(CODEX_THREAD_ID="sample")),
        ):
            with self.subTest(agent=agent), patch.dict(self.env, markers):
                identity = ("--chat", chat) if agent == "cursor" else ()
                self.cli(*identity, "chat", "bind", "--current")
                task = self.cli(*identity, "tracker", "add", "Trial " + agent, *project, "--outcome", "Report",
                                "--request-id", "add-" + agent)["task_id"]
                plan = self.cli(*identity, "tracker", "plan", task, *project, "--request-id", "plan-" + agent)
                self.cli(*identity, "tracker", "claim", task, *project, "--revision", str(plan["revision"]),
                         "--request-id", "claim-" + agent)
                self.cli(*identity, "checkpoint", "put", task, *project, "--json", "-", payload=point())
                # The bridge names its agent. The user-facing commands rely on the current chat.
                for flag, value in (("--skip", "Routine repeat"), ("--covered", "c1")):
                    result = self.hook("--event", "result", chat=chat, agent=agent)
                    self.assertEqual(result["action"], "remind")
                    reply = self.cli(*identity, "--project-path", self.cwd, "checkpoint", "hook", flag, value)
                    self.assertEqual(reply["action"], "none")
                self.assertEqual(self.hook("--event", "stop", chat=chat, agent=agent)["action"], "none")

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

    def test_codex_child_turn_is_linked_by_the_parent_spawn_receipt(self):
        self.cli("--chat", "sample", "chat", "bind", "--current")
        self.native("codex", "UserPromptSubmit", turn_id="parent")
        spawn = dict(turn_id="parent", tool_name="spawn_agent", tool_use_id="tc1",
                     tool_response=json.dumps({"agent_id": "child123", "nickname": "private_name"}))
        child = dict(turn_id="another", agent_id="child123", agent_type="reviewer", stop_hook_active=False)
        self.assertEqual(self.native("codex", "PostToolUse", **spawn), {})
        self.assertEqual(self.native("codex", "UserPromptSubmit", turn_id="another", agent_id="child123"), {})
        self.assertEqual(self.native("codex", "SubagentStop", **child), {})
        reply = self.native("codex", "Stop", turn_id="parent", stop_hook_active=False)
        self.assertEqual(reply["decision"], "block")
        self.assertNotIn("child123", reply["reason"])
        self.assertEqual(self.native("codex", "Stop", turn_id="parent", stop_hook_active=True), {})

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
