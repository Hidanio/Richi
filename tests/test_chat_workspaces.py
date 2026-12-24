"""Chat binding isolation and transactions against synthetic registries/stores."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import venv
from unittest import mock

from cli_environment import cli_environment
from richi_launcher import chats, config, workspaces


ROOT = Path(__file__).resolve().parents[1]
BOOTSTRAP = ("import sys; sys.path.insert(0,sys.argv[1]); "
             "from richi_launcher.cli import main; sys.exit(main(sys.argv[2:]))")
CAPTURE = ("import sys,json,os; sys.path.insert(0,sys.argv[1]); "
           "from richi_launcher.cli import main; "
           "os.execve=lambda executable,argv,env:print(json.dumps({'argv':argv,'env':{k:v for k,v in env.items() if k.startswith('RICHI_')}})); "
           "sys.exit(main(sys.argv[2:]))")


class ChatBindingTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-chat-binding-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        for patch in (mock.patch.dict(os.environ, {}, clear=True),
                      mock.patch.object(Path, "home", return_value=self.home),
                      mock.patch.object(config.sys, "platform", "linux")):
            patch.start()
            self.addCleanup(patch.stop)

    def test_absent_chat_and_binding_only_read_metadata(self):
        self.assertIsNone(chats.detect_chat())
        self.assertFalse(chats.current_chat(None)["detected"])
        state = chats.current_chat("new-chat")
        self.assertFalse(state["bound"])
        self.assertEqual(state["cli_current"], "default")
        self.assertEqual(state["cli_default"], "default")
        self.assertFalse(self.home.exists())
        with self.assertRaises(chats.ChatError) as raised:
            chats.pin_chat("new-chat", {"workspace": "default"})
        self.assertEqual(raised.exception.details["code"], "chat_workspace_required")
        self.assertFalse(self.home.exists())

    def test_chat_id_precedence_validation_and_no_session_fallback(self):
        os.environ["CODEX_SESSION_ID"] = "generic-session"
        self.assertIsNone(chats.detect_chat())
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "agy-conv-1"
        self.assertEqual(chats.detect_chat(), "antigravity:agy-conv-1")
        os.environ["RICHI_CHAT_ID"] = "antigravity:agy-conv-1"
        self.assertEqual(chats.detect_chat(), "antigravity:agy-conv-1")
        for extra in ({"RICHI_CHAT_ID": "claude:parent"},
                      {"CODEX_THREAD_ID": "codex-thread"},
                      {"CLAUDECODE": "1"}):
            with self.subTest(extra=extra), mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "agy-conv-1", **extra}, clear=True):
                with self.assertRaises(chats.ChatError) as conflict:
                    chats.detect_chat()
                self.assertEqual(conflict.exception.details["code"], "chat_id_required")
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "", "RICHI_CHAT_ID": "claude:parent"}, clear=True):
            with self.assertRaises(chats.ChatError) as bad_parent:
                chats.detect_chat()
            self.assertEqual(bad_parent.exception.details["code"], "chat_id_required")
        del os.environ["ANTIGRAVITY_CONVERSATION_ID"]
        del os.environ["RICHI_CHAT_ID"]
        os.environ["CODEX_THREAD_ID"] = "codex-thread"
        self.assertEqual(chats.detect_chat(), "codex-thread")
        for extra in ({"ANTIGRAVITY_AGENT": "1"}, {"ANTIGRAVITY_AGENT": "1", "RICHI_CHAT_ID": "claude:parent"},
                      {"CLAUDECODE": "1"}, {"RICHI_CHAT_ID": "claude:parent"},
                      {"RICHI_CHAT_ID": "cursor:parent"}, {"RICHI_CHAT_ID": "antigravity:parent"}):
            with self.subTest(extra=extra), mock.patch.dict(os.environ, extra):
                with self.assertRaises(chats.ChatError) as missing_agy:
                    chats.detect_chat()
                self.assertEqual(missing_agy.exception.details["code"], "chat_id_required")
                self.assertIn("Multiple agent chat environments", missing_agy.exception.details["error"])
        with mock.patch.dict(os.environ, {"CURSOR_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "agy-conv-1"}, clear=True):
            with self.assertRaises(chats.ChatError) as cursor_multi:
                chats.detect_chat()
            self.assertIn("Multiple agent chat environments", cursor_multi.exception.details["error"])
        for cursor_only in ({"CURSOR_AGENT": "1"}, {"CURSOR_AGENT": "1", "RICHI_CHAT_ID": "cursor:hook"},
                            {"CURSOR_AGENT": "1", "RICHI_CHAT_ID": ""}):
            with self.subTest(cursor_only=cursor_only), mock.patch.dict(os.environ, cursor_only, clear=True):
                with self.assertRaises(chats.ChatError) as cursor_err:
                    chats.detect_chat()
                self.assertIn("Cursor Agent shell", cursor_err.exception.details["error"])
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}, clear=True):
            self.assertIsNone(chats.detect_chat())
        os.environ["RICHI_CHAT_ID"] = "client-thread"
        self.assertEqual(chats.detect_chat(), "client-thread")
        self.assertEqual(chats.detect_chat("explicit"), "explicit")
        for value in ("", "../escape", "with space", "a\n", "☃", "a" * 201):
            with self.subTest(value=value), self.assertRaises(chats.ChatError):
                chats.detect_chat(value)
        for key, bad in (("RICHI_CHAT_ID", ""), ("ANTIGRAVITY_CONVERSATION_ID", ""),
                         ("ANTIGRAVITY_CONVERSATION_ID", "bad id"), ("ANTIGRAVITY_CONVERSATION_ID", "a" * 190)):
            with self.subTest(key=key, bad=bad), mock.patch.dict(os.environ, {key: bad}, clear=True):
                with self.assertRaises(chats.ChatError) as invalid:
                    chats.detect_chat()
                self.assertEqual(invalid.exception.details["code"], "invalid_chat_id")

    def test_current_choice_is_saved_once_and_global_selection_cannot_redirect(self):
        workspaces.create_workspace("alpha")
        workspaces.create_workspace("beta")
        workspaces.use_workspace("alpha")
        bound = chats.bind_chat("first", current=True)
        self.assertEqual(bound["workspace"], "alpha")
        workspaces.use_workspace("beta")
        self.assertEqual(chats.pin_chat("first", {})["workspace"], "alpha")
        self.assertEqual(chats.current_chat("first")["cli_current"], "beta")
        self.assertEqual(chats.bind_chat("second", current=True)["workspace"], "beta")
        with mock.patch.dict(os.environ, {"RICHI_WORKSPACE": "alpha"}):
            self.assertEqual(chats.bind_chat("third", current=True)["workspace"], "alpha")
        self.assertEqual(workspaces.list_workspaces()["current"], "beta")
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_idempotent_bind_requires_deliberate_replacement_and_private_modes(self):
        workspaces.create_workspace("alpha")
        first = chats.bind_chat("chat", "default")
        self.assertTrue(first["changed"])
        registry = chats._registry_path()
        before = registry.stat().st_mtime_ns
        self.assertFalse(chats.bind_chat("chat", "default")["changed"])
        self.assertEqual(registry.stat().st_mtime_ns, before)
        with self.assertRaises(chats.ChatError) as raised:
            chats.bind_chat("chat", "alpha")
        self.assertEqual(raised.exception.details["code"], "chat_rebind_required")
        self.assertTrue(chats.bind_chat("chat", "alpha", replace=True)["replaced"])
        self.assertEqual(chats.current_chat("chat")["workspace"], "alpha")
        for path, mode in ((registry, 0o600), (registry.parent, 0o700),
                           (registry.with_name(registry.name + ".lock"), 0o600)):
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), mode)

    def test_concurrent_bindings_preserve_all_records_and_conflicting_choice_has_one_winner(self):
        workspaces.create_workspace("alpha")
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda number: chats.bind_chat("chat-%d" % number, "default"), range(24)))
        self.assertEqual(len(chats._read_registry()["chats"]), 24)
        def attempt(name):
            try:
                chats.bind_chat("conflict", name)
                return True
            except chats.ChatError:
                return False
        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sum(pool.map(attempt, ["default", "alpha"])), 1)
        self.assertEqual(len(chats._read_registry()["chats"]), 25)

    def test_failed_atomic_update_preserves_registry(self):
        chats.bind_chat("first", "default")
        before = chats._registry_path().read_bytes()
        with mock.patch.object(workspaces.os, "replace", side_effect=OSError("full disk")):
            with self.assertRaisesRegex(chats.ChatError, "full disk"):
                chats.bind_chat("second", "default")
        self.assertEqual(chats._registry_path().read_bytes(), before)
        self.assertEqual(list(chats._registry_path().parent.glob(".chat-workspaces.json.*")), [])

    def test_corrupt_bounded_registry_unknown_workspace_and_missing_config_never_fall_back(self):
        alpha = workspaces.create_workspace("alpha")
        chats.bind_chat("chat", "alpha")
        registry = chats._registry_path()
        good = registry.read_bytes()
        for raw in (b"{}", b"[]", b'{"version":1,"version":1,"chats":{}}',
                    b'{"version":true,"chats":{}}',
                    b'{"version":1,"chats":{"bad/id":{"workspace":"default"}}}',
                    b'{"version":1,"chats":{"chat":{"workspace":"default","extra":1}}}',
                    b" " * (chats._MAX_BYTES + 1)):
            registry.write_bytes(raw)
            with self.subTest(raw=raw[:80]), self.assertRaises(chats.ChatError):
                chats.pin_chat("chat", {})
        registry.write_bytes(good)
        with self.assertRaisesRegex(config.ConfigError, "Unknown workspace"):
            chats.bind_chat("unknown", "missing")
        self.assertNotIn("unknown", chats._read_registry()["chats"])
        Path(alpha["config_file"]).unlink()
        with self.assertRaisesRegex(config.ConfigError, "does not exist"):
            config.resolve_settings(**chats.pin_chat("chat", {}))
        workspace_registry = workspaces._read_registry()
        del workspace_registry["workspaces"]["alpha"]
        workspaces._registry_path().write_text(json.dumps(workspace_registry))
        with self.assertRaises(chats.ChatError) as raised:
            chats.current_chat("chat")
        self.assertEqual(raised.exception.details["code"], "chat_workspace_missing")

    def test_chat_storage_overrides_conflicts_and_invalid_bind_do_not_create_database(self):
        chats.bind_chat("chat", "default")
        for selectors in ({"config_file": "/tmp/other.json"}, {"db": "/tmp/other.sqlite3"},
                          {"workspace": "other"}):
            with self.subTest(selectors=selectors), self.assertRaises(chats.ChatError):
                chats.pin_chat("chat", selectors)
        for key in ("RICHI_CONFIG", "RICHI_DB", "RICHI_DATA_DIR", "RICHI_WORKSPACE"):
            with mock.patch.dict(os.environ, {key: "other"}):
                with self.subTest(key=key), self.assertRaises(chats.ChatError):
                    chats.pin_chat("chat", {})
                if key != "RICHI_WORKSPACE":
                    with self.assertRaises(chats.ChatError):
                        chats.bind_chat("new", current=True)
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_pin_survives_rebinding_later_in_same_invocation(self):
        workspaces.create_workspace("alpha")
        chats.bind_chat("chat", "default")
        selectors = chats.pin_chat("chat", {})
        chats.bind_chat("chat", "alpha", replace=True)
        self.assertEqual(config.resolve_settings(**selectors).workspace, "default")
        self.assertEqual(chats.pin_chat("chat", {})["workspace"], "alpha")


class ChatCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-chat-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.installed = self.root / "fixed-package"
        ignored = shutil.ignore_patterns("__pycache__", "*.pyc")
        for source, target in ((ROOT / "launcher/richi_launcher", "richi_launcher"), (ROOT / "src/richi", "richi")):
            shutil.copytree(source, self.installed / target, ignore=ignored)
        self.environment = cli_environment(self.root, HOME=str(self.root / "home"),
                                           XDG_CONFIG_HOME=str(self.root / "config"), XDG_DATA_HOME=str(self.root / "data"))
        self.environment.pop("CODEX_SESSION_ID", None)

    def command(self, *args, chat=None, env=None, ok=True, payload=None, runner=BOOTSTRAP):
        environment = dict(self.environment, **(env or {}))
        if chat is not None:
            environment["CODEX_THREAD_ID"] = chat
        result = subprocess.run([sys.executable, "-I", "-B", "-c", runner, str(self.installed), *map(str, args)],
                                cwd=self.root, env=environment, capture_output=True, text=True, timeout=20,
                                input=json.dumps(payload) if payload is not None else None)
        self.assertEqual(result.returncode == 0, ok, result.stdout + result.stderr)
        return json.loads(result.stdout if ok else result.stderr)

    def test_promoted_branch_rule_reaches_new_and_restored_agent_sessions(self):
        from richi_launcher import claude_setup, cursor_setup
        repo = self.root / "service"
        repo.mkdir()
        self.command("init")
        self.command("project", "add", repo, "--id", "service")
        self.command("entry", "put", "--json", "-", payload={
            "id": "preference:branch-names", "kind": "note", "title": "Branch naming",
            "summary": "Name branches EX-<number>_<description>.", "project_ids": ["service"],
            "sources": [{"reference": "test://user-request"}]})
        self.assertNotIn("rules_context", self.command("chat", "current", "--with-rules", repo, chat="codex-new"))
        candidate, = self.command("rules", "review-preferences")["candidates"]
        self.command("rules", "promote", candidate["entry_id"], "--project", "service",
                     "--expected-updated-at", candidate["updated_at"], "--branch-format", "EX-{number}_{description}")
        self.command("rules", "add", "workspace-rule", "--global", "--text", "Keep global release notes.")
        for args in (("bind", "default"), ("current",)):
            shown = self.command("chat", *args, "--with-rules", repo, chat="codex-new")["rules_context"]
            self.assertEqual((shown["workspace"], shown["agent"], shown["project"]), ("default", "codex", "service"))
            self.assertEqual({item["id"] for item in shown["rules"]}, {"branch-names", "workspace-rule"})
            rejected = self.command("--project-path", repo, "rules", "check", "branch-name", "codex/EX-42",
                                    chat="codex-new", ok=False)
            self.assertEqual(rejected["code"], "rule_violation")
            self.assertIn("EX-{number}_{description}", rejected["violations"][0]["message"])
        agy_nested = {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "agy-new", "CLAUDECODE": "1"}
        self.assertEqual(self.command("chat", "current", env=agy_nested, ok=False)["code"], "chat_id_required")
        for chat_name, agent_name in (("antigravity:agy-new", "antigravity"), ("claude:nested-1", "claude")):
            for args in (("bind", "default"), ("current",)):
                res = self.command("--chat", chat_name, "chat", *args, "--with-rules", repo, env=agy_nested)
                shown = res["rules_context"]
                self.assertEqual((shown["workspace"], shown["agent"], shown["project"]), ("default", agent_name, "service"))
                self.assertEqual({item["id"] for item in shown["rules"]}, {"branch-names", "workspace-rule"})
                self.assertEqual(res["next_commands"][0],
                                 "richi --chat " + chat_name + " rules show --agent " + agent_name)
        self.assertEqual(self.command("--chat", "claude:no-env-file", "chat", "current")["next_commands"][0],
                         "richi --chat claude:no-env-file chat bind --current")
        (self.root / "home/.config/opencode/skills/custom-skill").mkdir(parents=True)
        self.command("skill-sources", "add", "opencode", "--name", "OpenCode",
                     "--skills", "~/.config/opencode/skills", "--variable", "OPENCODE=1")
        agy_custom = {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "agy-custom-var", "OPENCODE": "1"}
        for args in (("bind", "default"), ("current",)):
            shown = self.command("chat", *args, "--with-rules", repo, env=agy_custom)["rules_context"]
            self.assertEqual((shown["workspace"], shown["agent"], shown["project"]), ("default", "antigravity", "service"))
        global_rules = self.command("chat", "current", "--with-rules", chat="codex-new")["rules_context"]
        self.assertEqual([item["id"] for item in global_rules["rules"]], ["workspace-rule"])
        self.assertNotIn("rules_context", self.command("chat", "current", chat="codex-new"))
        # Native hooks invoke the installation's Python in isolated mode. Use a
        # disposable interpreter with only the fixture's package on its import path.
        prefix = self.root / "hook-venv"
        venv.EnvBuilder(with_pip=False, symlinks=True).create(prefix)
        python = prefix / "bin/python"
        site = subprocess.check_output([python, "-I", "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                                       text=True).strip()
        (Path(site) / "fixture.pth").write_text(str(self.installed) + "\n")
        (self.installed / "richi_bootstrap.py").write_text("from richi_launcher.cli import main\n")
        cases = ((claude_setup.HOOK, "claude", {"hook_event_name": "SessionStart", "source": "resume", "cwd": str(repo)}),
                 (claude_setup.HOOK, "claude", {"hook_event_name": "SessionStart", "source": "compact", "cwd": str(repo)}),
                 (cursor_setup.HOOK, "cursor", {"hook_event_name": "sessionStart", "workspace_roots": [str(repo)]}))
        for hook, agent, payload in cases:
            for session, bound in (("unbound", False), ("bound", True)):
                if bound:
                    self.command("--chat", agent + ":" + session, "chat", "bind", "default")
                result = subprocess.run([python, "-I", "-c", hook], input=json.dumps(dict(payload, session_id=session)),
                                        text=True, capture_output=True, cwd=self.root, env=self.environment, check=True)
                event = json.loads(result.stdout)
                context = event.get("additional_context") or event["hookSpecificOutput"]["additionalContext"]
                self.assertEqual("Name branches EX-<number>_<description>." in context, bound, context)
                self.assertEqual("Keep global release notes." in context, bound, context)
        unscoped = subprocess.run(
            [python, "-I", "-c", cursor_setup.HOOK],
            input=json.dumps({"hook_event_name": "sessionStart", "session_id": "bound",
                              "workspace_roots": [str(repo), str(self.root)]}),
            text=True, capture_output=True, cwd=self.root, env=self.environment, check=True,
        )
        unscoped_ctx = json.loads(unscoped.stdout)["additional_context"]
        self.assertIn("Keep global release notes.", unscoped_ctx)
        self.assertNotIn("Name branches EX-<number>_<description>.", unscoped_ctx)
        self.assertIn("global scope only", unscoped_ctx)
        # Unregistered parent cwd in Claude (project == null) and unwritable CLAUDE_ENV_FILE both degrade cleanly.
        bad_env = dict(self.environment, CLAUDE_ENV_FILE=str(self.root / "no-such-dir/claude.env"))
        unreg = subprocess.run(
            [python, "-I", "-c", claude_setup.HOOK],
            input=json.dumps({"hook_event_name": "SessionStart", "session_id": "bound", "cwd": str(self.root)}),
            text=True, capture_output=True, cwd=self.root, env=bad_env, check=True,
        )
        unreg_ctx = json.loads(unreg.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("Keep global release notes.", unreg_ctx)
        self.assertIn("global scope only", unreg_ctx)
        # Bound chat on an uninitialized workspace degrades cleanly to the fallback branch.
        self.command("workspace", "create", "uninit")
        self.command("--chat", "claude:bound-uninit", "chat", "bind", "uninit")
        uninit_hook = subprocess.run(
            [python, "-I", "-c", claude_setup.HOOK],
            input=json.dumps({"hook_event_name": "SessionStart", "source": "compact",
                              "session_id": "bound-uninit", "cwd": str(repo)}),
            text=True, capture_output=True, cwd=self.root, env=self.environment, check=True,
        )
        uninit_ctx = json.loads(uninit_hook.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("compacted", uninit_ctx)
        self.assertIn("chat current --with-rules PATH", uninit_ctx)

    def test_unbound_cannot_read_write_or_select_around_choice_but_metadata_and_help_work(self):
        self.command("workspace", "create", "alpha", chat="new")
        for args in (("init",), ("-w", "alpha", "init"), ("project", "list"),
                     ("recall", "--", "--help"), ("config", "set", "dev", "false")):
            with self.subTest(args=args):
                failure = self.command(*args, chat="new", ok=False)
                self.assertEqual(failure["code"], "chat_workspace_required")
        for args in (("use", "alpha"), ("workspace", "use", "alpha")):
            failure = self.command(*args, chat="new", ok=False)
            self.assertEqual(failure["code"], "chat_global_use_forbidden")
        self.assertEqual(self.command("chat", "current", chat="new")["cli_default"], "default")
        self.assertEqual(self.command("config", "show", chat="new")["workspace"], "default")
        self.assertEqual(self.command("workspace", "current", chat="new")["workspace"], "default")
        state = self.command("chat", "current", chat="new")
        self.assertFalse(state["bound"])
        for args in (("--help",), ("recall", "--help"), ("map", "--help")):
            captured = self.command(*args, chat="new", runner=CAPTURE)
            self.assertIn("--help", captured["argv"])
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_two_chats_in_same_directory_remain_isolated_after_cli_default_changes(self):
        for name in ("alpha", "beta"):
            self.command("workspace", "create", name)
            self.command("chat", "bind", name, chat=name)
            self.command("init", chat=name)
            self.command("entry", "put", "--json", "-", chat=name, payload={
                "id": "note:shared", "kind": "note", "title": "Same record ID", "summary": name,
                "knowledge_state": "confirmed", "work_state": "done",
                "sources": [{"reference": "test://" + name}]})
        self.command("use", "beta")
        for name in ("alpha", "beta"):
            self.assertEqual(self.command("entry", "get", "note:shared", chat=name)["summary"], name)
            self.assertEqual(self.command("config", "show", chat=name)["workspace"], name)
        denied = self.command("-w", "beta", "entry", "get", "note:shared", chat="alpha", ok=False)
        self.assertEqual(denied["code"], "chat_workspace_conflict")
        self.assertEqual(self.command("use", "beta", chat="alpha", ok=False)["code"], "chat_global_use_forbidden")
        self.assertEqual(self.command("workspace", "use", "beta", chat="alpha", ok=False)["code"], "chat_global_use_forbidden")

    def test_map_global_local_and_environment_overrides_cannot_escape_default_chat(self):
        shown = self.command("chat", "bind", "default", chat="chat")
        for args in (("--db", self.root / "other.db", "init"),
                     ("--config", shown["config_file"], "init"),
                     ("map", "--db", self.root / "other.db"),
                     ("map", "--config=" + shown["config_file"]),
                     ("--db", self.root / "other.db", "map", "--db=" + shown["database"])):
            with self.subTest(args=args):
                self.assertEqual(self.command(*args, chat="chat", ok=False)["code"], "chat_storage_override")
        for key in ("RICHI_DB", "RICHI_DATA_DIR", "RICHI_CONFIG"):
            with self.subTest(key=key):
                self.assertEqual(self.command("map", chat="chat", env={key: "other"}, ok=False)["code"], "chat_storage_override")
        captured = self.command("map", "--port", "8768", "--no-open", chat="chat", runner=CAPTURE)
        args = captured["argv"]
        self.assertEqual(args[args.index("--db") + 1], shown["database"])
        self.assertEqual(captured["env"]["RICHI_CHAT_ID"], "chat")
        self.assertEqual(captured["env"]["RICHI_ACTIVE_WORKSPACE"], "default")
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_broken_development_still_allows_bind_current_inspect_and_recover(self):
        self.command("workspace", "create", "alpha")
        self.command("-w", "alpha", "config", "set", "development.source", self.root / "missing")
        self.command("-w", "alpha", "config", "set", "dev", "true")
        self.command("use", "alpha")
        self.assertEqual(self.command("chat", "bind", "--current", chat="chat")["workspace"], "alpha")
        self.command("use", "default")
        self.assertEqual(self.command("chat", "current", chat="chat")["workspace"], "alpha")
        self.assertFalse(self.command("config", "show", chat="chat")["runtime"]["available"])
        self.assertTrue(self.command("config", "set", "dev", "false", chat="chat")["runtime"]["available"])
        self.assertEqual(list(self.root.rglob("*.sqlite3")), [])

    def test_explicit_chat_and_project_path_are_forwarded_without_becoming_storage_selectors(self):
        self.command("workspace", "create", "alpha")
        cursor = {"CURSOR_AGENT": "1", "RICHI_CHAT_ID": "parent-chat"}
        self.command("chat", "bind", "default", chat="parent-chat")
        for inherited in ({"CURSOR_AGENT": "1"}, cursor, dict(cursor, CODEX_THREAD_ID="automatic")):
            with self.subTest(inherited=inherited):
                self.assertEqual(self.command("init", env=inherited, ok=False)["code"], "chat_id_required")
        self.assertFalse(list(self.root.rglob("*.sqlite3")))
        suggested = self.command("--chat", "cursor:active", "chat", "current", env=cursor)["next_commands"][0]
        bound = self.command(*suggested.split()[1:], env=cursor)
        self.assertEqual(bound["chat_id"], "cursor:active")
        self.assertEqual(bound["next_commands"], [
            "richi --chat cursor:active rules show --agent cursor",
            "richi --chat cursor:active --project-path PATH rules show --agent cursor"])
        agy_env = {"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "conv-42"}
        self.assertEqual(self.command("chat", "current", env=agy_env)["chat_id"], "antigravity:conv-42")
        self.assertEqual(self.command("chat", "bind", "alpha", env=agy_env)["next_commands"],
                         ["richi rules show", "richi --project-path PATH rules show"])
        self.assertEqual(self.command("init", env={"ANTIGRAVITY_AGENT": "1"}, ok=False)["code"], "chat_id_required")
        self.assertEqual(self.command("--chat", "antigravity:manual", "chat", "current",
                                      env={"ANTIGRAVITY_AGENT": "1", "RICHI_CHAT_ID": "parent-chat"})["next_commands"][0],
                         "richi --chat antigravity:manual chat bind --current")
        self.assertEqual(self.command("--chat", "antigravity:manual", "chat", "current")["next_commands"][0],
                         "richi --chat antigravity:manual chat bind --current")
        self.assertEqual(self.command("--chat", "antigravity:conv-42", "chat", "current",
                                      env={"ANTIGRAVITY_AGENT": "1", "ANTIGRAVITY_CONVERSATION_ID": "subagent-99"})["next_commands"][0],
                         "richi --chat antigravity:conv-42 rules show --agent antigravity")
        self.assertEqual(self.command("--chat", "antigravity:conv-42", "chat", "current",
                                      env={"ANTIGRAVITY_CONVERSATION_ID": "conv-42", "CODEX_THREAD_ID": "t-1"})["next_commands"][0],
                         "richi --chat antigravity:conv-42 rules show --agent antigravity")
        self.command("--chat", "generic", "chat", "bind", "alpha", chat="automatic", env=cursor)
        self.assertFalse(self.command("chat", "current", chat="automatic")["bound"])
        path = self.root / "shared repo"
        captured = self.command("--project-path=" + str(path), "--chat=generic", "-walpha", "project", "list",
                                chat="automatic", env=cursor, runner=CAPTURE)
        args = captured["argv"]
        self.assertEqual(args[args.index("--project-path") + 1], str(path))
        self.assertEqual(captured["env"]["RICHI_CHAT_ID"], "generic")
        self.assertNotIn("--chat", args)
        self.assertIn("--project-path applies", self.command("--chat=generic", "--project-path", path,
                                                             "map", ok=False)["error"])


class ChatMapTests(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "Map launch targets macOS and Linux")
    def test_public_map_workers_and_dev_reload_keep_original_chat_storage(self):
        # Reuse the existing real-map fixture without importing its TestCase into
        # module globals (which would make unittest discover its tests twice).
        from test_workspace_map import WorkspaceMapTests
        from cli_environment import stop_test_map
        from urllib.parse import urlsplit
        fixture = WorkspaceMapTests("test_maps_workers_and_dev_reload_remain_in_original_workspace")
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        alpha = fixture.create_workspace("alpha")
        fixture.create_workspace("beta")
        repository = fixture.root / "shared-repository"
        repository.mkdir()
        fixture.git(repository, "init", "-q")
        fixture.git(repository, "config", "user.name", "Fixture")
        fixture.git(repository, "config", "user.email", "fixture@example.invalid")
        (repository / "code.txt").write_text("Baseline\n")
        fixture.git(repository, "add", "code.txt")
        fixture.git(repository, "commit", "-qm", "Baseline")
        record = fixture.seed(alpha, "Alpha", repository)
        fixture.environment["CODEX_THREAD_ID"] = "map-chat"
        fixture.cli("chat", "bind", "alpha")
        port = fixture.free_port()
        with mock.patch.dict(fixture.environment, {"CURSOR_AGENT": "1"}):
            started = fixture.cli("--chat", "map-chat", "map", "--no-open", "--port", str(port))
        port = urlsplit(started["url"]).port
        self.addCleanup(stop_test_map, started, alpha["database"])
        initial = fixture.health(port)
        self.assertEqual(initial["workspace"], "alpha")
        self.assertEqual(initial["database"], alpha["database"])
        fixture.assert_knowledge(port, "Alpha", record)
        fixture.cli("config", "set", "development.source", str(fixture.checkout))
        fixture.cli("config", "set", "dev", "true")
        development = fixture.health(port, "dev")
        self.assertEqual(development["workspace"], "alpha")
        self.assertEqual(development["database"], alpha["database"])
        fixture.assert_knowledge(port, "Alpha", record)
        # Rebinding changes future chat commands. Both changing the terminal's
        # default and editing dev source must leave the existing map pinned.
        fixture.cli("chat", "bind", "beta", "--replace")
        fixture.environment.pop("CODEX_THREAD_ID")
        fixture.cli("use", "beta")
        fixture.environment["CODEX_THREAD_ID"] = "map-chat"
        source = fixture.package / "serve.py"
        source.write_text(source.read_text().replace('server_version = "ProjectMemoryMap/4"',
                                                     'server_version = "ProjectMemoryMap/5"'))
        self.assertEqual(fixture.health(port, "dev", "ProjectMemoryMap/5"), development)
        fixture.assert_knowledge(port, "Alpha", record)
        # A separate terminal can also restore alpha's installed runtime; the
        # map reload still follows alpha even though the chat now uses beta.
        fixture.environment.pop("CODEX_THREAD_ID")
        fixture.cli("-w", "alpha", "config", "set", "dev", "false")
        fixture.environment["CODEX_THREAD_ID"] = "map-chat"
        self.assertEqual(fixture.health(port), initial)
        fixture.assert_knowledge(port, "Alpha", record)


if __name__ == "__main__":
    unittest.main()
