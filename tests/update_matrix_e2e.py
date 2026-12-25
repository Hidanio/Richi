"""Release gate: every published release updates to this candidate in place.

Sources are the stable vX.Y.Z git tags from v1.0.1 below the candidate's version
(v1.0.0 failed validation and was never published). Each is built from its tag
with that tag's own release scripts and installed into a synthetic home with its
own installer. Then the user's real commands run: the source's own update check,
apply and automatic run go through the offline runner from test_update_e2e (only
GitHub transport and scheduler registration are replaced); rollback goes through
the original environment's `richi` console, which lets the previous release's
manager perform it.

Every source gets two homes with realistic state: workspaces with projects,
entries and graph records, a bound chat, a running map, Codex and, where the
source supports them, Claude Code and Cursor. One updates manually, rolls back with either
manager, updates again and covers the rollback edges; the other updates with
`update auto enable --install` and `update auto run`. Without --from, one more
home updates the oldest source through every intermediate release to the
candidate. After each step the version, every connected agent's `setup --status`,
the chat binding and the store schema are checked; recall/search/read/get results
must equal the source's first answers after checking the recall format of each
release and excluding generation timestamps; and the
map started on the source keeps its URL and serves whatever each update to the
candidate and each rollback activates, without manual steps. Managers up to 1.1.0
cannot hand maps off, so the candidate must: its maps follow by themselves, and a
person's next terminal command replaces older ones, while commands of agents and
scripts leave them alone.

Usage: python tests/update_matrix_e2e.py DIST [--from vX.Y.Z]... [--jobs N] [--list]
--part direct runs manual updates and skill collisions. --part automatic runs
automatic updates, runtime installation and the chain. The default runs both.
--jobs runs up to four independent builds or homes at once (default one).
All transitions inside each home stay sequential, including the full chain.
DIST holds the candidate's wheel and its richi-release.json; install that wheel in
the running Python first. The newest selected source also runs a second automatic
update with the pinned Python archive (downloaded once or supplied locally by
--python-archive). Needs the git tags (a full clone) and the `build`
package; building a tag fetches its build backend.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import closing
from functools import partial
import io
import json
import os
from pathlib import Path
import pty
import re
import shlex
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from urllib.parse import urlsplit
import zipfile

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "tests") not in sys.path:
    sys.path.insert(0, str(ROOT / "tests"))
from cli_environment import cli_environment, free_port  # noqa: E402
import test_update_e2e  # noqa: E402
from richi_launcher import managed_runtime, maps  # noqa: E402

# v1.0.0 was tagged from code reporting 0.1.0; its validation failed, nothing was published.
FIRST_PUBLISHED = (1, 0, 1)
# From 1.1.0 the original console refuses a rollback to a release lacking a database
# schema the current one supports; 1.0.1 rolls back without that check.
ROLLBACK_SCHEMA_CHECK = (1, 1, 0)
# Releases with this module find maps after an activation: theirs follow the
# installation, and a terminal command replaces older ones. 1.1.0 and earlier have none.
MAP_HANDOFF_MODULE = "richi_launcher/maps/reconcile.py"
# A map following a frozen manager's activation waits maps.HANDOFF_GRACE first.
MAP_TIMEOUT = 60
BASE = "https://github.com/Hidanio/Richi/releases/"
API = "https://api.github.com/repos/Hidanio/Richi/releases/"
CHAT = "matrix-chat"
FOREIGN_HOOK = {"hooks": [{"type": "command", "command": "/usr/bin/true"}], "matcher": ""}
SCHEMAS = ("import json, sys; sys.path.insert(0, sys.argv[1]); from richi import memory; "
           "print(json.dumps(sorted(getattr(memory, 'SUPPORTED_VERSIONS', {1, memory.VERSION}))))")


def run(command, env=None, ok=True, stdin=None, cwd=None, terminal=False):
    """Run a command; only `terminal` ones get a terminal, as a person typing them would.

    The others stand for agents, scripts and schedulers even when this script
    runs in a terminal: such commands must never start replacement maps.
    """
    controller = device = None
    if terminal:
        controller, device = pty.openpty()
    try:
        result = subprocess.run([str(item) for item in command], env=env, cwd=cwd, input=stdin,
                                stdin=device if terminal else None if stdin is not None else subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=600)
    finally:
        for descriptor in (controller, device):
            if descriptor is not None:
                os.close(descriptor)
    if ok is not None and (result.returncode == 0) != ok:
        raise AssertionError("{} -> {}\n{}\n{}".format(command, result.returncode, result.stdout, result.stderr))
    return result


def version_key(version):
    match = re.fullmatch(r"v?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", version)
    return tuple(int(part) for part in match.groups()) if match else None


class Release:
    def __init__(self, dist, work, tag=None):
        self.manifest = dist / "richi-release.json"
        data = json.loads(self.manifest.read_text())
        self.version, self.wheel = data["version"], dist / data["wheel"]["filename"]
        self.key, self.tag = version_key(self.version), tag or "v" + data["version"]
        self.installer = dist / "richi-installer.pyz"
        # What the release's own code reports, read without installing it.
        unpacked = work / ("unpacked-" + self.version)
        with zipfile.ZipFile(self.wheel) as archive:
            archive.extractall(unpacked)
            self.hands_off_maps = MAP_HANDOFF_MODULE in archive.namelist()
            self.stemmed_recall = "richi/stemming.py" in archive.namelist()
            self.freshness_recall = "richi/freshness.py" in archive.namelist()
            self.skill = archive.read("richi_launcher/agent_skill/SKILL.md")
        self.schemas = json.loads(run([sys.executable, "-I", "-B", "-c", SCHEMAS, unpacked]).stdout)
        self.feed = self._feed(work)

    def _feed(self, work):
        """Offline GitHub responses that make this release the latest."""
        manifest_url = BASE + "download/v" + self.version + "/richi-release.json"
        wheel_url = BASE + "download/v" + self.version + "/" + self.wheel.name
        release = {"draft": False, "prerelease": False, "tag_name": "v" + self.version,
                   "html_url": BASE + "tag/v" + self.version,
                   "assets": [{"name": "richi-release.json", "state": "uploaded",
                               "size": self.manifest.stat().st_size, "browser_download_url": manifest_url},
                              {"name": self.wheel.name, "state": "uploaded", "size": self.wheel.stat().st_size,
                               "browser_download_url": wheel_url}]}
        release_path = work / (self.version + "-release.json")
        release_path.write_text(json.dumps(release))
        responses = {API + "tags/v" + self.version: str(release_path), API + "latest": str(release_path),
                     manifest_url: str(self.manifest), wheel_url: str(self.wheel)}
        path = work / (self.version + "-responses.json")
        path.write_text(json.dumps(responses))
        return path


def discover(candidate):
    """Every published stable tag below the candidate, oldest first."""
    tags = run(["git", "-C", ROOT, "tag", "--list", "v*"]).stdout.split()
    keyed = sorted((version_key(tag), tag) for tag in tags if version_key(tag) is not None)
    return [tag for key, tag in keyed if FIRST_PUBLISHED <= key < candidate.key]


def build(tag, work):
    """Build a published release's artifacts with that tag's own scripts."""
    source, dist = work / ("source-" + tag), work / ("dist-" + tag)
    archive = subprocess.run(["git", "-C", str(ROOT), "archive", "--format=tar", tag],
                             capture_output=True, check=True).stdout
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        # The "data" filter, the 3.14 default, where it exists; Python 3.9.6 predates filters.
        tar.extractall(source, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
    run([sys.executable, "-m", "build", "--wheel", "--outdir", dist, source])
    (wheel,) = dist.glob("richi-" + tag[1:] + "-py3-none-any.whl")
    # Explicit outputs and cwd: the scripts' defaults are relative to the caller.
    run([sys.executable, source / "scripts/release_manifest.py", wheel, "--tag", tag,
         "--output", dist / "richi-release.json"], cwd=source)
    run([sys.executable, source / "scripts/build_installer.py", wheel,
         "--output", dist / "richi-installer.pyz"], cwd=source)
    return Release(dist, work, tag)


def store_schema(store):
    with closing(sqlite3.connect("file:" + str(store) + "?mode=ro", uri=True)) as conn:
        return conn.execute("PRAGMA user_version").fetchone()[0]


def store_files(store):
    """Updates never open a store: every SQLite file keeps its bytes."""
    return {path.name: path.read_bytes() for path in
            (store, store.with_name(store.name + "-wal"), store.with_name(store.name + "-shm")) if path.exists()}


SOURCES = [{"reference": "https://example.invalid/relay/pull/7", "type": "pull_request", "observed_at": "2026-09-14"}]
PROJECTS = [{"id": "relay", "name": "Relay", "description": "Synthetic receipt delivery service"},
            {"id": "ledger", "name": "Ledger", "description": "Synthetic booking ledger"}]
RELATION = {"id": "relation:relay-ledger", "from_project": "relay", "to_project": "ledger", "kind": "calls_api",
            "description": "Relay posts receipts to the Ledger API.", "source": SOURCES[0]["reference"],
            "knowledge_state": "confirmed", "verified_at": "2026-09-14"}
ENTRIES = [
    {"id": "task:DEMO-7", "kind": "task", "jira_key": "DEMO-7", "title": "DEMO-7: retry receipts idempotently",
     "summary": "Relay retries receipt delivery with an idempotency key, so Ledger books each receipt once.",
     "project_ids": ["relay", "ledger"], "knowledge_state": "confirmed", "work_state": "implemented",
     "verified_at": "2026-09-14", "sources": SOURCES, "tags": ["receipts"], "aliases": ["receipt retry"]},
    {"id": "decision:receipt-key", "kind": "decision", "jira_key": "DEMO-7",
     "title": "Receipt idempotency key is the delivery ID",
     "summary": "The delivery ID is stable across retries; payload hashes changed with formatting.",
     "project_ids": ["relay"], "knowledge_state": "confirmed", "verified_at": "2026-09-12",
     "sources": [{"reference": "https://example.invalid/relay/spec/receipts", "type": "specification"}],
     "tags": ["receipts"]},
    {"id": "investigation:double-booking", "kind": "investigation", "jira_key": "DEMO-7",
     "title": "Double booking after receipt timeouts",
     "summary": "Hypothesis: a timeout retry raced the first delivery; the idempotency key prevents it.",
     "project_ids": ["relay", "ledger"], "knowledge_state": "hypothesis",
     "sources": [{"reference": "https://example.invalid/relay/traces/race", "type": "investigation"}]},
]
ENTITIES = [
    {"id": "pr:relay-7", "kind": "pull_request", "title": "PR 7: receipt idempotency key",
     "summary": "Adds the delivery-ID idempotency key; merged, not yet released.", "sources": SOURCES,
     "knowledge_state": "confirmed", "verified_at": "2026-09-14", "tags": ["receipts"], "aliases": ["receipt key"]},
    {"id": "concept:idempotency-key", "kind": "concept", "title": "Idempotency key",
     "summary": "A client-chosen identifier that lets Ledger ignore a repeated receipt.",
     "sources": [{"reference": "https://example.invalid/relay/spec/receipts"}],
     "knowledge_state": "confirmed", "verified_at": "2026-09-12", "aliases": ["dedup key"]},
]
EDGES = [
    {"id": "pr7-implements-demo7", "from_ref": "entity:pr:relay-7", "to_ref": "entry:task:DEMO-7",
     "kind": "implements", "description": "The PR implements the task; release state is checked separately.",
     "sources": SOURCES, "knowledge_state": "confirmed", "verified_at": "2026-09-14"},
    {"id": "idempotency-key-used-in-relay", "from_ref": "entity:concept:idempotency-key",
     "to_ref": "project:relay", "kind": "used_in", "description": "Relay sends the key with every receipt.",
     "sources": SOURCES, "knowledge_state": "confirmed", "verified_at": "2026-09-14"},
    {"id": "decision-part-of-demo7", "from_ref": "entry:decision:receipt-key", "to_ref": "entry:task:DEMO-7",
     "kind": "part_of", "description": "The decision selected the key used by the task.",
     "sources": SOURCES, "knowledge_state": "confirmed", "verified_at": "2026-09-14"},
]
# The default workspace holds a same-ID record; reads through the chat must not see it.
DECOY = {"id": "task:DEMO-7", "kind": "task", "title": "DEMO-7 in another workspace",
         "summary": "Receipt idempotency notes owned by the default workspace.", "project_ids": ["relay"],
         "knowledge_state": "confirmed", "sources": [{"reference": "https://example.invalid/default"}]}
QUERIES = {
    "recall": ["recall", "receipt idempotency key"],
    "recall_hypotheses": ["recall", "double booking timeout", "--include-hypotheses"],
    "search": ["search", "receipts"],
    "read": ["entry", "read", "task:DEMO-7"],
    "context": ["context", "--project", "relay"],
    "neighbors": ["graph", "neighbors", "entry:task:DEMO-7"],
    "graph": ["graph", "export"],
    "projects": ["project", "list"],
    **{"entry " + item["id"]: ["entry", "get", item["id"], "--history"] for item in ENTRIES},
    **{"entity " + item["id"]: ["entity", "get", item["id"], "--history"] for item in ENTITIES},
    **{"edge " + item["id"]: ["edge", "get", item["id"], "--history"] for item in EDGES},
}


def knowledge(value):
    """Results without the time each answer was generated."""
    if isinstance(value, dict):
        return {key: knowledge(item) for key, item in value.items() if key != "generated_at"}
    if isinstance(value, list):
        return [knowledge(item) for item in value]
    return value


def check_recall_format(name, answer, stdout_chars, stemmed, has_freshness=False):
    """Check this release's recall diagnostics, then compare the same fixture evidence across releases."""
    budget = answer["budget"]
    assert budget.pop("output_chars") == stdout_chars <= budget["max_chars"], (name, budget, stdout_chars)
    if has_freshness:
        for card in answer["results"]:
            fresh = card.pop("freshness")
            assert isinstance(fresh, dict) and fresh.get("policy_source") == "builtin", (name, card["ref"], fresh)
            assert fresh.get("mode") == "calendar" and fresh.get("status") in {"fresh", "stale", "quarantine_expired"}, (name, card["ref"], fresh)
            if fresh["status"] in {"stale", "quarantine_expired"}:
                reasons = [r for r in card["recheck_reasons"] if "TTL expired" not in r and "quarantine expired" not in r]
                assert len(reasons) < len(card["recheck_reasons"]) and card["needs_recheck"] is True, (name, card)
                card["recheck_reasons"] = reasons
                card["needs_recheck"] = bool(reasons)
    if stemmed:
        selection = answer["selection"]
        assert selection.pop("stemming") == "1", (name, selection)
        gate = selection.pop("coverage_gate")
        assert gate == {"min_matched_terms": 2, "below_threshold": int(name == "recall_hypotheses")}, (name, gate)
        for card in answer["results"]:
            card["match_reasons"].remove("coverage:1.00")
            if name == "recall" and card["ref"] == "entry:task:DEMO-7":
                # "idempotency" now also matches "idempotently" in this title (12 points × 0.75).
                card["retrieval_score"] = round(card["retrieval_score"] - 9, 3)


class Home:
    """One synthetic user with a release installed by its own installer."""

    def __init__(self, work, name, release, port, read_lock):
        self.name, self.root = name, work / name
        self.root.mkdir()
        # Every map command addresses this unused port range, never a real map.
        self.port, self.read_lock = port, read_lock
        self.env = cli_environment(self.root, SHELL="/bin/zsh", RICHI_PORT=str(self.port))
        for key in [key for key in self.env if key.startswith("CLAUDE") or key in {"PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"}]:
            self.env.pop(key)
        self.profile = Path(self.env["HOME"]) / ".claude"
        self.profile.mkdir(parents=True)
        (self.profile / "settings.json").write_text(json.dumps({"hooks": {"SessionStart": [FOREIGN_HOOK]}}))
        installed = json.loads(run([sys.executable, "-I", release.installer, "--yes", "--no-path",
                                    "--wheel", release.wheel, "--manifest", release.manifest], self.env).stdout)
        seed = Path(installed["prefix"])
        self.python, self.console = seed / "bin/python", seed / "bin/richi"
        self.runner = work / "offline.py"
        self.agents = ["codex"]  # The installer connects Codex.
        self.store = self.schema = self.baseline = self.map = None

    def cli(self, *args, ok=True, stdin=None, terminal=False):
        return run([self.console, *args], self.env, ok=ok, stdin=stdin, terminal=terminal)

    def json(self, *args, **kwargs):
        return json.loads(self.cli(*args, **kwargs).stdout)

    def update(self, release, *args, ok=True):
        """The active release's own updater, offline."""
        return run([self.python, "-I", "-B", self.runner, release.feed, "update", *args], self.env, ok=ok)

    def put(self, workspace, command, payload):
        return self.json("--workspace", workspace, *command, "--json", "-", stdin=json.dumps(payload))

    def version(self):
        return self.cli("--version").stdout.strip()

    def offered_agents(self):
        """Agents the active release can connect; releases before 1.1.0 support Codex only."""
        match = re.search(r"--agent \{([^}]+)\}", self.cli("setup", "--help").stdout)
        return [name.strip() for name in match.group(1).split(",")] if match else ["codex"]

    def connect_agents(self):
        """Connect additional agents once the active release supports them."""
        new = [agent for agent in self.offered_agents() if agent not in self.agents]
        for agent in new:
            if agent == "claude":
                # Only a fresh connection made by a hook-aware launcher enables reminders.
                self.claude_reminders = "--checkpoint-hooks" in self.cli("setup", "--help").stdout
            self.cli("setup", "--agent", agent, "--yes", "--no-path")
            self.agents.append(agent)
        return bool(new)

    def setup_status(self, agent, release):
        data = self.json("setup", *(["--agent", agent] if agent != "codex" else []), "--status")
        skill = Path(data["skill"]) / "SKILL.md"
        assert skill.read_bytes() == release.skill, (self.name, agent, release.version, skill)
        return data["status"], data.get("changes", [])

    def create_state(self):
        self.cli("init")
        self.store = Path(self.json("workspace", "create", "alpha")["database"])
        self.cli("--workspace", "alpha", "init")
        self.put("alpha", ("project", "upsert"), PROJECTS)
        self.put("alpha", ("relation", "put"), RELATION)
        self.put("alpha", ("entry", "put"), ENTRIES)
        self.put("alpha", ("entity", "put"), ENTITIES)
        self.put("alpha", ("edge", "put"), EDGES)
        self.put("default", ("project", "upsert"), PROJECTS[:1])
        self.put("default", ("entry", "put"), DECOY)
        self.cli("--chat", CHAT, "chat", "bind", "alpha")
        self.schema = store_schema(self.store)

    def observe(self, release):
        """Every query through the chat; they only read, so they run side by side."""
        def answer(item):
            name, query = item
            raw = self.cli("--chat", CHAT, *query).stdout
            value = json.loads(raw)
            if name in {"recall", "recall_hypotheses"}:
                check_recall_format(name, value, len(raw), release.stemmed_recall, release.freshness_recall)
            return name, knowledge(value)

        # Exercise the same store with all eight readers. Join the batch before
        # another home starts reading, even if one query failed.
        with self.read_lock, ThreadPoolExecutor(max_workers=8) as pool:
            return dict(pool.map(answer, QUERIES.items()))

    def verify(self, release):
        """The active release, its agents, the chat binding and unchanged knowledge."""
        active = self.version()
        assert active == "Richi " + release.version, (self.name, active, release.version)
        for agent in self.agents:
            status = self.setup_status(agent, release)
            assert status == ("configured", []), (self.name, agent, status)
        if "claude" in self.agents:
            self.verify_claude_hook()
        current = self.json("--chat", CHAT, "chat", "current")
        assert current["workspace"] == "alpha", (self.name, current)
        assert store_schema(self.store) == self.schema, (self.name, store_schema(self.store), self.schema)
        observed = self.observe(release)
        if self.baseline is None:
            self.baseline = observed
        elif observed != self.baseline:
            changed = sorted(name for name in QUERIES if observed[name] != self.baseline[name])
            raise AssertionError("{} on {}: results changed for {}\nbefore: {}\nafter:  {}".format(
                self.name, release.version, ", ".join(changed),
                json.dumps({name: self.baseline[name] for name in changed}, sort_keys=True)[:6000],
                json.dumps({name: observed[name] for name in changed}, sort_keys=True)[:6000]))

    def verify_claude_hook(self):
        starts = json.loads((self.profile / "settings.json").read_text())["hooks"]["SessionStart"]
        assert starts.count(FOREIGN_HOOK) == 1, starts
        commands = [shlex.split(item["hooks"][0]["command"]) for item in starts if item != FOREIGN_HOOK]
        if self.claude_reminders:
            bridge = [str(self.python), "-I", str(self.profile / "richi/claude/checkpoint_bridge.py"),
                      "--agent", "claude", "--mode", "remind"]
            assert bridge in commands, starts
            commands.remove(bridge)
        command, = commands
        env_file = self.root / "claude-env"
        if env_file.exists():
            env_file.unlink()
        run(command, dict(self.env, CLAUDE_ENV_FILE=str(env_file)),
            stdin=json.dumps({"hook_event_name": "SessionStart", "session_id": "matrix-session"}))
        assert env_file.read_text() == "export RICHI_CHAT_ID=claude:matrix-session\n", env_file.read_text()

    def health(self):
        return maps.read_health(self.port, timeout=2)

    def map_log(self):
        return "\n".join(path.read_text(errors="replace")[-3000:] for path in sorted(self.root.rglob("map-server.log")))

    def wait_for_map(self, version, generation=None):
        deadline = time.monotonic() + MAP_TIMEOUT
        while True:
            current = self.health()
            if (maps.is_map(current) and current["runtime"]["version"] == version
                    and (generation is None or current.get("installation_generation") == generation)):
                return current
            if time.monotonic() > deadline:
                raise AssertionError("{}: the map did not reach {}: {}\n{}".format(
                    self.name, version, current, self.map_log()))
            time.sleep(0.1)

    def assert_map(self, expected):
        """The same map process still serves the same release."""
        current = self.health()
        assert maps.is_map(current) and (current["pid"], current["runtime"]["version"]) == (
            expected["pid"], expected["runtime"]["version"]), (self.name, expected, current, self.map_log())
        return current

    def start_map(self, release):
        started = self.json("map", "--no-open")
        expected = maps.url(self.port)
        # If the launcher fell back to the next port, clean up there on failure.
        self.port = urlsplit(started["url"]).port or self.port
        assert started["url"] == expected, started
        self.map = self.wait_for_map(release.version)
        assert self.map["pid"] == started["pid"], (started, self.map)

    def follow_map(self, release):
        """After `release` became current, the map serves it on the same URL without manual steps."""
        before = self.map
        if maps.HANDOFF_CAPABILITY in before["capabilities"]:
            # It follows the installation itself, whether its updater asks or not,
            # and keeps its process and URL.
            after = self.wait_for_map(release.version)
            assert after["pid"] == before["pid"], (self.name, before, after)
        else:
            # It cannot follow. Agents may run sandboxed and scripts unattended:
            # their commands leave it alone.
            self.cli("--chat", CHAT, "project", "list")
            self.cli("project", "list")
            self.assert_map(before)
            # A person's next command replaces it in the background on the same URL,
            # when the active release knows how; 1.1.0 and earlier do not.
            self.cli("--version", terminal=True)
            if not release.hands_off_maps:
                self.map = self.assert_map(before)
                return
            after = self.wait_for_map(release.version)
            assert after["pid"] != before["pid"], (before, after)
            # The replaced process may still be exiting after its port closed.
            deadline = time.monotonic() + MAP_TIMEOUT
            while maps.process_arguments(before["pid"]) is not None:
                assert time.monotonic() < deadline, (self.name, "the replaced map did not exit", before)
                time.sleep(0.1)
        if release.hands_off_maps:
            assert self.json("map", "--no-open")["status"] == "existing"
        self.map = after

    def owns_map(self, health):
        # Maps serve the default workspace. self.store belongs to alpha.
        database = health.get("database")
        if not isinstance(database, str) or not Path(database).resolve().is_relative_to(self.root):
            return False
        # During handoff the PID in the health response may already be gone.
        arguments = maps.process_arguments(health["pid"])
        return None if not arguments else database in arguments

    def stop_map(self):
        current = self.health()
        assert maps.is_map(current) and current["pid"] == self.map["pid"] and self.owns_map(current), current
        stopped = self.json("map", "stop")
        assert (stopped["status"], stopped["pid"], stopped["exited"]) == ("stopped", self.map["pid"], True), stopped
        assert maps.port_free(self.port) and self.json("map", "stop")["status"] == "not_running"
        self.map = None

    def close(self):
        """Stop any map a failed scenario left on this port, even one still restarting.

        The synthetic home is removed next; a map must not outlive it.
        """
        deadline = time.monotonic() + MAP_TIMEOUT
        while time.monotonic() < deadline:
            current = self.health()
            if maps.is_map(current):
                owned = self.owns_map(current)
                if owned is False:
                    return
                if owned:
                    try:
                        maps.stop(self.port, current)
                    except maps.Refused as exc:
                        if not exc.retryable:
                            return
            elif maps.port_free(self.port):
                return
            time.sleep(0.2)
        print("{}: port {} is still busy after cleanup: {}".format(self.name, self.port, self.health()), flush=True)

    def activated(self, release, before):
        """Checks after `release` became current; `before` holds the store's files."""
        assert store_files(self.store) == before, self.name + ": the activation changed the store"
        self.follow_map(release)
        self.verify(release)

    def apply(self, release):
        """The active release's updater installs `release`."""
        before = store_files(self.store)
        checked = json.loads(self.update(release, "check").stdout)
        assert checked["status"] == "update_available" and checked["release"]["version"] == release.version, checked
        applied = json.loads(self.update(release, "apply").stdout)
        assert applied["status"] == "updated", applied
        self.activated(release, before)

    def rollback(self, release):
        """The user's rollback through the original console; `release` is the previous one."""
        before = store_files(self.store)
        self.cli("update", "rollback")
        self.activated(release, before)


def rollback_allowed(source, candidate):
    return not set(candidate.schemas) - set(source.schemas) or source.key < ROLLBACK_SCHEMA_CHECK


def assert_schema_rollback_refused(source, candidate, home):
    refused = home.cli("update", "rollback", ok=False)
    missing = ", ".join(str(schema) for schema in sorted(set(candidate.schemas) - set(source.schemas)))
    assert "drops database schema support for " + missing + "." in refused.stdout + refused.stderr, refused.stderr
    assert home.version() == "Richi " + candidate.version


def prepare(home, source):
    home.connect_agents()
    home.create_state()
    home.start_map(source)
    home.verify(source)


def direct(source, candidate, home):
    prepare(home, source)
    home.apply(candidate)
    if rollback_allowed(source, candidate):
        # The original console lets the previous release's manager roll back:
        # first the source's, then the candidate's, rolling forward.
        home.rollback(source)
        home.rollback(candidate)
        home.rollback(source)
        home.apply(candidate)
        migrated_store(source, candidate, home)
    else:
        assert_schema_rollback_refused(source, candidate, home)
        home.assert_map(home.map)
        home.verify(candidate)
    if set(home.offered_agents()) - set(home.agents):
        rollback_with_new_agents(source, candidate, home)
    home.stop_map()


def migrated_store(source, candidate, home):
    """A store migrated by the candidate, then a rollback by the source's manager."""
    newest = max(candidate.schemas)
    if home.schema >= newest:
        return
    home.cli("--workspace", "alpha", "backup")
    assert home.json("--workspace", "alpha", "migrate")["schema_version"] == newest
    home.cli("update", "rollback")
    assert home.version() == "Richi " + source.version
    # The map serves the default workspace, which the source still reads.
    home.follow_map(source)
    if newest in source.schemas:
        assert home.json("--workspace", "alpha", "check")["status"] == "ok"
    else:
        # A source without the check reaches this; it refuses to open the store.
        refused = home.cli("--workspace", "alpha", "check", ok=False)
        assert "Unsupported schema version %d" % newest in refused.stdout + refused.stderr, refused.stderr
        assert store_schema(home.store) == newest
    assert json.loads(home.update(candidate, "apply").stdout)["status"] == "updated"
    home.follow_map(candidate)
    assert home.version() == "Richi " + candidate.version
    assert home.json("--workspace", "alpha", "check")["status"] == "ok"


def rollback_with_new_agents(source, candidate, home):
    """Keep integrations intact when rollback is rejected by the schema or agent check."""
    home.connect_agents()
    settings = (home.profile / "settings.json").read_bytes()
    if rollback_allowed(source, candidate):
        refused = home.cli("update", "rollback", ok=False)
        error = refused.stdout + refused.stderr
        assert "Invalid agent setup metadata" in error and "unsupported" in error, error
        assert home.version() == "Richi " + candidate.version
    else:
        assert_schema_rollback_refused(source, candidate, home)
    assert (home.profile / "settings.json").read_bytes() == settings
    for agent in home.agents:
        assert home.setup_status(agent, candidate) == ("configured", []), agent
    home.verify_claude_hook()
    home.assert_map(home.map)


def matrix_runner():
    """Keep wheel-only tests isolated from runtime downloads, including future tags."""
    entry = "    raise SystemExit(bootstrap.main(sys.argv[2:]))"
    setup = """
    import importlib.util
    if importlib.util.find_spec("richi_launcher.managed_runtime") is not None:
        from richi_launcher import managed_runtime
        managed_runtime._transfer = transfer
        if not responses.pop("exercise_runtime", False):
            managed_runtime.target = lambda: None
"""
    runner = test_update_e2e._OFFLINE_COMMAND
    assert runner.count(entry) == 1
    return runner.replace(entry, setup + entry)


def verify_other_runtimes(work):
    """Check release assets for other platforms without executing their code."""
    native = managed_runtime.target()
    for triple, pin in managed_runtime._PINS.items():
        build = managed_runtime._PREFIX + triple
        if build == native:
            continue  # The installation tests unpack and run this one.
        with tempfile.TemporaryDirectory(dir=work) as temporary:
            archive = Path(temporary) / "python.tar.gz"
            root = Path(temporary) / "python"
            managed_runtime._download(archive, build, pin)
            managed_runtime._unpack(archive, root)
            if managed_runtime._tree_digest(root) != pin.tree:
                raise ValueError("Unexpected unpacked Python files for " + build)
            print("Verified archive and unpacked files for " + build, flush=True)


def runtime_archive(work, supplied):
    build = managed_runtime.target()
    if build is None:
        if supplied is not None:
            raise ValueError("This platform has no pinned Richi runtime")
        return None
    if supplied is None:
        supplied = work / "python.tar.gz"
        pin = managed_runtime._PINS[build[len(managed_runtime._PREFIX):]]
        managed_runtime._download(supplied, build, pin)
    return {managed_runtime.asset_url(build): str(supplied.resolve(strict=True))}


_ONLINE_INSTALL = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from richi_launcher import installer, releases, managed_runtime, update_scheduler
assert ".pyz/" in installer.__file__
responses = json.loads(Path(sys.argv[2]).read_text())
def transfer(url, limit, write, asset=False, *, timeout=None):
    data = Path(responses[url]).read_bytes()
    assert len(data) <= limit
    write(data)
    return len(data)
managed_runtime._transfer = releases._transfer = transfer

# The installed Python writes the real policy. Replace OS registration
# inside that child so it cannot start a job on the machine running CI.
scheduler = '''
from pathlib import Path
from richi_launcher import update_scheduler
def register(ctx):
    with (Path(ctx["root"]) / "synthetic-schedule").open("x") as spy:
        spy.write(ctx["original_prefix"])
    return {"status": "installed"}
update_scheduler.install = register
update_scheduler.status = lambda ctx: {"supported": True, "installed": True, "registered": True,
                                       "active": True, "enabled": True, "backend": "synthetic"}
'''
def unexpected_scheduler(*args, **kwargs):
    raise AssertionError("Unexpected scheduler command outside the isolated Python")
update_scheduler._run = unexpected_scheduler
run_command = installer._run
def isolated(command, **kwargs):
    if command[1:4] == ["-I", "-B", "-c"]:
        command = [*command[:4], scheduler + command[4], *command[5:]]
    elif ("auto" in command or "--auto-update" in command
          or ("-c" in command and "auto_update" in command[command.index("-c") + 1])):
        unexpected_scheduler()
    return run_command(command, **kwargs)
installer._run = isolated
raise SystemExit(installer.main(["--yes", "--auto-update", "--no-path"]))
"""


def fresh_runtime(work, candidate, archive):
    """Run the actual online installer against the pinned archive and candidate feed."""
    root = work / "fresh"
    root.mkdir()
    env = cli_environment(root, SHELL="/bin/sh", RICHI_PORT=str(free_port(allow_ephemeral=False)))
    installer = candidate.installer
    if not installer.exists():
        installer = root / "richi-installer.pyz"
        run([sys.executable, ROOT / "scripts/build_installer.py", candidate.wheel, "--output", installer])
    feed = root / "feed.json"
    responses = json.loads(candidate.feed.read_text())
    feed.write_text(json.dumps({**responses, **archive}))
    output = run([sys.executable, "-I", "-B", "-c", _ONLINE_INSTALL, installer, feed], env)
    result = json.loads(output.stdout)
    assert result["status"] == "configured" and result["version"] == candidate.version, result
    assert result["checkpoint_hooks"] == "remind", result
    assert result["auto_update"]["status"] == "enabled", result
    assert result["auto_update"]["interval_seconds"] == 6 * 60 * 60, result
    prefix = Path(result["prefix"])
    assert prefix.is_relative_to(root)
    console = prefix / "bin/richi"
    python = prefix / "bin/python"
    env["XDG_DATA_HOME"] = str(root / "different-data")
    assert run([console, "--version"], env).stdout.strip() == "Richi " + candidate.version
    feed.write_text(json.dumps({**responses, "exercise_runtime": True}))
    command = [python, "-I", "-B", work / "offline.py", feed, "update"]
    checked = json.loads(run([*command, "check"], env).stdout)
    assert checked["status"] == "up_to_date", checked
    local = checked["installation"]
    installation = Path(local["root"])
    assert installation.is_relative_to(root)
    assert (installation / "synthetic-schedule").read_text() == str(prefix)
    policy = json.loads((installation / "auto.json").read_text())
    assert policy["enabled"] is True and policy["auto_install"] is True, policy
    assert policy["interval_seconds"] == 6 * 60 * 60, policy
    assert json.loads((installation / "auto-state.json").read_text())["approved_generation"] == "seed"
    assert local["current"]["generation"] == "seed"
    assert local["current"]["wheel_sha256"] == json.loads(candidate.manifest.read_text())["wheel"]["sha256"]
    assert python.resolve(strict=True) == managed_runtime.expected(local) == Path(local["managed_python"])
    repeated = json.loads(run([*command, "apply"], env).stdout)
    assert repeated["status"] == "already_current", repeated
    assert repeated["current"] == local["current"]


def checkpoint_probe(home, source):
    """Keep the hook registered before migration and exercise it through the original Python."""
    # Never refresh an existing trusted profile just to make the test pass.
    if source.key < (1, 5, 2):
        home.cli("setup", "--yes", "--no-path", "--checkpoint-hooks", "remind")
    profile = Path(home.env["HOME"]) / ".codex"
    hooks = json.loads((profile / "hooks.json").read_text())["hooks"]
    command = shlex.split(hooks["PostToolUse"][0]["hooks"][0]["command"])
    assert command == [str(home.python), "-I", str(profile / "richi/codex/checkpoint_bridge.py"),
                       "--agent", "codex", "--mode", "remind"], command
    # Keep the original store untouched, even on an old schema.
    repo = home.root / "hook-project"
    repo.mkdir()
    home.cli("workspace", "create", "reminders")
    home.cli("--workspace", "reminders", "init")
    home.put("reminders", ("project", "upsert"), {"id": "demo", "name": "Demo", "repo_path": str(repo)})
    event = {"hook_event_name": "PostToolUse", "cwd": str(repo),
             "tool_name": "Bash", "tool_input": {"command": "pytest"}, "tool_response": {"exit_code": 0}}

    def verify(chat):
        home.cli("--chat", chat, "chat", "bind", "reminders")
        reply = json.loads(run(command, home.env, stdin=json.dumps(dict(event, session_id=chat))).stdout)
        assert "checkpoint" in reply["hookSpecificOutput"]["additionalContext"], reply

    return verify


def switch_runtime(source, candidate, home, installation, archive):
    """Offer the identical wheel again. The installed candidate now runs its own updater."""
    root = Path(installation["root"])
    assert root.is_relative_to(home.root) and not installation.get("managed_python")
    expected = managed_runtime.expected(installation)
    assert expected is not None and home.python.resolve(strict=True) != expected
    feed = home.root / "runtime-responses.json"
    responses = {**json.loads(source.feed.read_text()), **json.loads(candidate.feed.read_text()),
                 **archive, "exercise_runtime": True}
    feed.write_text(json.dumps(responses))

    def tick():
        # Advance only this synthetic installation's scheduler deadline.
        path = root / "auto-state.json"
        state = json.loads(path.read_text())
        assert state["in_progress"] is None
        path.write_text(json.dumps(dict(state, next_due=0)))
        command = [home.python, "-I", "-B", home.runner, feed, "update", "auto", "run"]
        return json.loads(run(command, home.env).stdout)

    def check_only():
        snapshot = (root / "state.json").read_bytes()
        feed.write_text(json.dumps({**json.loads(candidate.feed.read_text()), "exercise_runtime": True}))
        command = [home.python, "-I", "-B", home.runner, feed, "update", "check"]
        checked = json.loads(run(command, home.env).stdout)
        assert (root / "state.json").read_bytes() == snapshot
        return checked

    verify_reminder = checkpoint_probe(home, source)
    before = store_files(home.store)
    checked = check_only()
    assert checked["status"] == "update_available" and checked["can_apply"], checked
    assert not expected.exists()
    feed.write_text(json.dumps(responses))
    first = tick()
    assert first["status"] == "updated" and first["version"] == candidate.version, first
    state = json.loads((root / "state.json").read_text())
    assert state["managed_python"] == str(expected)
    assert state["current"] != installation["current"]["generation"]
    prefixes = [home.python.parent.parent]
    for key, release in (("current", candidate), ("previous", source)):
        record = state["generations"][state[key]]
        assert record["version"] == release.version
        assert record["wheel_sha256"] == json.loads(release.manifest.read_text())["wheel"]["sha256"]
        prefixes.append(Path(record["prefix"]))
    for prefix in prefixes:
        python = prefix / "bin/python"
        assert python.resolve(strict=True) == expected
        probe = "import sys, platform; print(platform.python_version(), sys.base_prefix)"
        output = run([python, "-I", "-B", "-c", probe], home.env).stdout.strip()
        assert output == managed_runtime.VERSION + " " + str(expected.parent.parent), output
    assert run([home.python, "-I", "-B", "-m", "richi", "--version"], home.env).stdout.strip() == home.version()
    verify_reminder("probe")
    active = home.wait_for_map(candidate.version, state["current"])
    assert active["pid"] == home.map["pid"]
    home.activated(candidate, before)
    # A repeat must need neither the Python archive nor another installation.
    checked = check_only()
    assert checked["status"] == "up_to_date" and not checked["can_apply"], checked
    repeated = tick()
    assert repeated["status"] == "up_to_date", repeated
    assert json.loads((root / "state.json").read_text()) == state
    # An existing 3.15 seed retains its original bootstrap. Only 1.0.1
    # allowed an unchecked rollback. A new bootstrap always checks schemas.
    probe = "import richi_bootstrap; print(richi_bootstrap.__file__)"
    anchor = run([home.python, "-I", "-B", "-c", probe], home.env).stdout.strip()
    retained = anchor == state["seed_bootstrap"]
    if set(candidate.schemas).issubset(source.schemas) or (retained and rollback_allowed(source, candidate)):
        home.rollback(source)
        if source.key >= (1, 5, 2):
            verify_reminder("rollback")
        home.rollback(candidate)
    else:
        assert_schema_rollback_refused(source, candidate, home)
    assert store_files(home.store) == before


def automatic(source, candidate, home, *, archive=None):
    prepare(home, source)
    profile = Path(home.env["HOME"]) / ".codex"
    trusted = {}
    if archive and source.key >= (1, 5, 2):
        for path in (profile / "richi/codex/checkpoint_bridge.py", profile / "hooks.json"):
            trusted[path] = path.read_bytes()
    before = store_files(home.store)
    enabled = json.loads(home.update(candidate, "auto", "enable", "--install").stdout)
    assert enabled["status"] == "enabled" and enabled["auto_install"] is True, enabled
    ran = json.loads(home.update(candidate, "auto", "run").stdout)
    assert ran["status"] == "updated" and ran["version"] == candidate.version, ran
    home.activated(candidate, before)
    # The candidate keeps the policy and schedule the source recorded.
    assert home.json("update", "auto", "run")["status"] == "not_due"
    status = json.loads(home.update(candidate, "auto", "status").stdout)
    assert status["enabled"] and status["auto_install"] and status["status"] == "enabled", status
    if archive:
        switch_runtime(source, candidate, home, status["installation"], archive)
        for path, original in trusted.items():
            assert path.read_bytes() == original, path
    home.stop_map()


def legacy_skill_collision(source, candidate, home):
    """An actual frozen updater can activate two skills named richi in Codex."""
    cursor = "cursor" in home.offered_agents()
    if cursor:
        home.cli("setup", "--agent", "cursor", "--yes", "--no-path")
    discovery = Path(home.env["HOME"]) / ".agents/skills"
    managed = discovery / "project-memory/SKILL.md"
    original_target = managed.resolve()
    assert managed.read_bytes() == source.skill
    foreign = discovery / "richi"
    foreign.mkdir()
    local_skill = b"---\nname: richi\ndescription: Independent user skill\n---\n"
    (foreign / "SKILL.md").write_bytes(local_skill)
    assert json.loads(home.update(candidate, "apply").stdout)["status"] == "updated"
    notices = {item["agent"]: item for item in home.json("--chat", CHAT, "chat", "current")["skill_conflicts"]}
    notice = notices["codex"]
    assert notice["agent"] == "codex" and notice["conflicting_paths"] == [str(foreign)], notice
    assert notice["managed_skill"] == str(managed) and managed.read_bytes() == candidate.skill
    assert (foreign / "SKILL.md").read_bytes() == local_skill
    backup = json.loads(home.cli(*shlex.split(notice["preview_command"])[1:]).stdout)["skill_backups"]
    assert len(backup) == 1 and not Path(backup[0]).exists() and foreign.is_dir()
    if cursor:
        assert notices["cursor"]["conflicting_paths"] == [str(foreign)] and "preview_command" not in notices["cursor"]
    foreign = foreign.rename(discovery / "user-tools")
    notices = home.json("--chat", CHAT, "chat", "current")["skill_conflicts"]
    assert {item["agent"] for item in notices} == ({"codex", "cursor"} if cursor else {"codex"}), notices
    assert all(item["conflicting_paths"] == [str(foreign)] and "preview_command" not in item for item in notices)
    if rollback_allowed(source, candidate):
        home.cli("update", "rollback")
        assert home.version() == "Richi " + source.version
        assert managed.resolve() == original_target and managed.read_bytes() == source.skill
    else:
        candidate_target = managed.resolve()
        assert_schema_rollback_refused(source, candidate, home)
        assert managed.resolve() == candidate_target and managed.read_bytes() == candidate.skill
    assert (foreign / "SKILL.md").read_bytes() == local_skill


def chain(sources, candidate, home):
    prepare(home, sources[0])
    for release in sources[1:] + [candidate]:
        home.apply(release)
        if home.connect_agents():
            home.verify(release)
    home.stop_map()


def run_tasks(tasks, execute, jobs):
    # Preserve serial fail-fast behavior. Report every failure in parallel.
    if jobs == 1:
        for label, item in tasks:
            try:
                execute(item)
            except SystemExit as exc:
                raise RuntimeError(f"{label} exited early") from exc
        return
    failed = []
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        futures = {pool.submit(execute, item): label for label, item in tasks}
        for future in as_completed(futures):
            try:
                future.result()
            except (Exception, SystemExit):
                failed.append(futures[future])
                print(f"Failed {futures[future]}\n{traceback.format_exc()}", flush=True)
    if failed:
        raise RuntimeError("Failed tasks: " + ", ".join(failed))


def build_sources(work, selected, jobs):
    def timed_build(tag):
        started = time.monotonic()
        source = build(tag, work)
        sources[tag] = source
        print("Built {} in {:.0f}s".format(tag, time.monotonic() - started), flush=True)

    sources = {}
    run_tasks(((tag, tag) for tag in selected), timed_build, jobs)
    return sources


def scenario_ports(count):
    """Keep handoff scans disjoint even before the maps start listening."""
    reserved = set()
    for _ in range(count):
        for attempt in range(100):
            port = free_port(allow_ephemeral=False)
            span = range(port, port + maps.PORT_RANGE)
            if reserved.isdisjoint(span):
                reserved.update(span)
                yield port
                break
        else:
            raise RuntimeError("Could not find non-overlapping map port ranges")


def run_scenarios(work, runs, jobs):
    read_lock = threading.Lock()

    ports = scenario_ports(len(runs))
    lock = threading.Lock()

    def execute(case):
        label, name, first, scenario = case
        with lock:
            port = next(ports)
        started = time.monotonic()
        with closing(Home(work, name, first, port, read_lock)) as home:
            scenario(home)
        print("Passed {} in {:.0f}s (agents: {}; store schema {})".format(
            label, time.monotonic() - started, ", ".join(home.agents), home.schema), flush=True)

    run_tasks(((case[0], case) for case in runs), execute, jobs)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("dist", type=Path, help="Directory with the candidate's wheel and richi-release.json")
    parser.add_argument("--from", dest="only", action="append", metavar="TAG",
                        help="Run only this source release (repeatable); skips the chained path")
    parser.add_argument("--jobs", type=int, choices=range(1, 5), default=1,
                        help="Concurrent tag builds or independent test homes (default 1)")
    parser.add_argument("--part", choices=("all", "direct", "automatic"), default="all",
                        help="Direct updates and skill collisions, or automatic updates, runtime and chain")
    parser.add_argument("--list", action="store_true", help="Print the source releases and exit")
    parser.add_argument("--python-archive", type=Path, help="Local copy of this platform's pinned Python archive")
    parser.add_argument("--require-runtime", action="store_true",
                        help="Fail if this host cannot exercise installation and migration to private Python")
    parser.add_argument("--verify-other-runtimes", action="store_true",
                        help="Also download, unpack and hash each non-native Python archive (case-sensitive disk)")
    args = parser.parse_args(argv)
    if args.part == "direct" and (args.require_runtime or args.python_archive or args.verify_other_runtimes):
        parser.error("Runtime checks require --part automatic or --part all")
    with tempfile.TemporaryDirectory(prefix="richi-update-matrix-") as directory:
        work = Path(directory).resolve()
        candidate = Release(args.dist.resolve(), work)
        tags = discover(candidate)
        if args.list:
            print("Candidate Richi {}; sources: {}".format(candidate.version, " ".join(tags) or "none"))
            return 0
        if not tags:
            parser.error("No published release tag below {}; fetch tags (fetch-depth: 0)".format(candidate.version))
        unknown = sorted(set(args.only or []) - set(tags))
        if unknown:
            parser.error("Not a source for {}: {} (sources: {})".format(candidate.version, " ".join(unknown), " ".join(tags)))
        (work / "offline.py").write_text(matrix_runner())
        selected = [tag for tag in tags if not args.only or tag in args.only]
        sources = build_sources(work, selected, args.jobs)
        latest = max(selected, key=version_key)
        runs = []
        if args.part != "automatic":
            runs = [("direct " + tag, "direct-" + tag, sources[tag], partial(direct, sources[tag], candidate))
                    for tag in selected]
        if args.part != "direct":
            if args.verify_other_runtimes:
                verify_other_runtimes(work)
            archive = runtime_archive(work, args.python_archive)
            if args.require_runtime and not archive:
                parser.error("This job requires a pinned Python runtime for the current platform")
            if archive:
                fresh_runtime(work, candidate, archive)
                print("Passed fresh private Python installation", flush=True)
            for tag in selected:
                fixture = archive if tag == latest else None
                label = "automatic " + tag + (" with private Python" if fixture else "")
                runs.append((label, "auto-" + tag, sources[tag],
                             partial(automatic, sources[tag], candidate, archive=fixture)))
        if args.part != "automatic":
            legacy = [sources[tag] for tag in selected if b"\nname: project-memory\n" in sources[tag].skill]
            if b"\nname: richi\n" in candidate.skill:
                # Keep the latest published source for each actual rollback outcome.
                for source in {rollback_allowed(release, candidate): release for release in legacy}.values():
                    runs.append(("user skill collision from " + source.tag, "skill-collision-" + source.tag, source,
                                 partial(legacy_skill_collision, source, candidate)))
        if args.part != "direct" and not args.only and len(tags) > 1:
            runs.append(("chain " + " -> ".join(tags + ["v" + candidate.version]), "chain", sources[tags[0]],
                         partial(chain, [sources[tag] for tag in tags], candidate)))
        if args.jobs > 1:
            # Start the longest paths early. Keep source order within each group.
            runs.sort(key=lambda case: case[1] not in ("chain", "auto-" + latest))
        run_scenarios(work, runs, args.jobs)
    print("Update matrix passed for Richi {} from {}".format(candidate.version, ", ".join(selected)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
