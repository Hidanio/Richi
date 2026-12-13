"""Package 3 acceptance & mutation-killing tests (`B-02`, `B-05`, `B-06`, `OQ-1`, `OQ-4`, `F-10`, `F-18`, `T-05`, `T-07..10`)."""
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from cli_environment import cli_environment
from richi import (
    artifacts,
    git_evidence,
    memory,
    punisher,
    recall,
    rules,
    scenario_eval,
    scenario_findings,
    scenario_format,
    scenario_review,
    scenario_runs,
    scenarios,
    semantic_index,
    task_brief,
)


def _git(cwd, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    res = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True, check=True)
    return res.stdout.strip()


class _FakeEmbeddingServer:
    """Deterministic local /v1/embeddings server for testing preflight HTTP memoization."""

    def __init__(self):
        self.requests = []

        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                inputs = body.get("input") or []
                if isinstance(inputs, str):
                    inputs = [inputs]
                outer.requests.append(list(inputs))
                data = []
                for idx, text in enumerate(inputs):
                    low = text.lower()
                    if "semwinner" in low or "critical semantic target" in low:
                        vec = [1.0, 0.0, 0.0, 0.0]
                    elif "midfiller" in low:
                        vec = [0.5, 0.5, 0.0, 0.0]
                    elif "lexonly" in low:
                        vec = [0.0, 1.0, 0.0, 0.0]
                    else:
                        # Query about token cache aligns strongly with semwinner ([1, 0, 0, 0])
                        vec = [0.98, 0.02, 0.0, 0.0]
                    data.append({"index": idx, "embedding": vec})
                payload = json.dumps({"data": data, "model": body.get("model", "test-embed")}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.httpd.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/v1/embeddings"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2)


class ScenarioPackage3Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        env = cli_environment(self.root)
        self.env_patch = mock.patch.dict(os.environ, env, clear=True)
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)
        self.db = self.root / "memory.sqlite3"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "auth.py").write_text(
            "def login(user):\n    return bool(user)\n# line3\n# line4\n# line5\n",
            encoding="utf-8",
        )
        (self.repo / "src" / "other.py").write_text("x = 1\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "initial")
        self.c1 = _git(self.repo, "rev-parse", "HEAD")

        self.cli("init", chat=None)
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Service A", chat=None)
        self.other_repo = self.root / "other_repo"
        self.other_repo.mkdir()
        _git(self.other_repo, "init", "-b", "main")
        (self.other_repo / "README.md").write_text("other\n", encoding="utf-8")
        _git(self.other_repo, "add", ".")
        _git(self.other_repo, "commit", "-m", "init other")
        self.cli("project", "add", str(self.other_repo), "--id", "other", "--name", "Other Service", chat=None)

    def run_cli_raw(self, *args, stdin_text=None, chat="claude:pkg3-chat", extra_env=None):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        patch_env = {}
        if extra_env:
            patch_env.update(extra_env)
        if chat is not None:
            patch_env["RICHI_CHAT_ID"] = chat
        argv = ["--compact-json", "--db", str(self.db), *map(str, args)]
        out, err = io.StringIO(), io.StringIO()
        stdin_stream = io.StringIO(stdin_text or "")
        with mock.patch.dict(os.environ, patch_env), \
                mock.patch("sys.stdin", stdin_stream), \
                redirect_stdout(out), \
                redirect_stderr(err):
            try:
                code = memory.main(argv)
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 2
        return SimpleNamespace(returncode=code, stdout=out.getvalue(), stderr=err.getvalue())

    def cli(self, *args, stdin_text=None, chat="claude:pkg3-chat", extra_env=None):
        proc = self.run_cli_raw(*args, stdin_text=stdin_text, chat=chat, extra_env=extra_env)
        if proc.returncode != 0:
            raise AssertionError(f"CLI failed ({proc.returncode}): {args}\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}")
        return json.loads(proc.stdout)

    def cli_in_process(self, argv, *, stdin_text=""):
        proc = self.run_cli_raw(*argv, stdin_text=stdin_text)
        return proc.returncode, proc.stdout, proc.stderr

    # ------------------------------------------------------------------
    # 1. B-02: Zero HTTP/Git I/O inside BEGIN IMMEDIATE + evidence_order + MAX_EVIDENCE_ITEMS
    # ------------------------------------------------------------------
    def test_b02_zero_http_and_git_io_inside_write_tx_with_semantic_rerank_and_evidence_overflow(self):
        srv = _FakeEmbeddingServer()
        self.addCleanup(srv.close)

        # Put 3 entries with identical lexical overlap ("token cache policy") so lexical order is alphabetical
        # (`note:a-lexonly` #1, `note:b-semwinner` #2, `note:c-midfiller` #3), while RRF semantic fusion
        # (`1/62 + 1/61 > 1/61 + 1/63`) strictly lifts `note:b-semwinner` to #1!
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "note:a-lexonly",
                "kind": "note",
                "title": "Token cache policy alpha",
                "summary": "lexonly details about token cache policy in gateway",
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": now_iso,
                "sources": [{"reference": "docs/a.md"}],
            },
            {
                "id": "note:b-semwinner",
                "kind": "note",
                "title": "Token cache policy bravo",
                "summary": "semwinner target for token cache policy in gateway",
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": now_iso,
                "sources": [{"reference": "docs/b.md"}],
            },
            {
                "id": "note:c-midfiller",
                "kind": "note",
                "title": "Token cache policy charlie",
                "summary": "midfiller background on token cache policy in gateway",
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": now_iso,
                "sources": [{"reference": "docs/c.md"}],
            },
        ]))
        self.cli("semantic-index", "build", "--endpoint", srv.url, "--model", "test-embed")
        srv.requests.clear()

        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "sem-preflight",
            "title": "Semantic preflight test",
            "steps": [
                {
                    "id": "rec_init",
                    "type": "memory.recall",
                    "params": {"query": "token cache policy gateway", "limit": 3},
                },
                {
                    "id": "investigate",
                    "type": "instruction",
                    "needs": ["rec_init"],
                    "params": {"text": "Check {{steps.rec_init.summary}}"},
                    "outputs": {"data": {"needs_deep_brief": {"type": "boolean", "required": True}}},
                    "checks": [{"kind": "evidence_git"}],
                },
                {
                    "id": "cond",
                    "type": "condition",
                    "needs": ["investigate"],
                    "params": {"expr": "steps.investigate.data.needs_deep_brief == true"},
                },
                {
                    "id": "dyn_brief",
                    "type": "memory.brief",
                    "needs": ["cond"],
                    "if": "steps.cond.data.value == true",
                    "params": {"question": "{{steps.investigate.summary}}", "limit": 3, "include_learnings": True},
                },
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
            "action": "add", "scope": "project", "project": "svc", "definition": defn,
        }))

        write_depth = 0
        embed_in_write = []
        git_in_write = []
        embed_outside_write = []
        orig_tx = memory.transaction
        orig_embed = semantic_index.embed
        orig_git = git_evidence._git

        @contextmanager
        def tracked_tx(conn, write=True):
            nonlocal write_depth
            if write:
                write_depth += 1
            try:
                with orig_tx(conn, write=write):
                    yield
            finally:
                if write:
                    write_depth -= 1

        def tracked_embed(*a, **kw):
            if write_depth > 0:
                embed_in_write.append(a)
            else:
                embed_outside_write.append(a)
            return orig_embed(*a, **kw)

        def tracked_git(repo_arg, args_list, *a, **kw):
            # Ignore `projects.ensure_project_match` worktree discovery probes from `memory._run_store`
            if write_depth > 0 and list(args_list) not in (
                ["rev-parse", "--show-toplevel"],
                ["rev-parse", "--git-common-dir"],
            ):
                git_in_write.append((repo_arg, list(args_list)))
            return orig_git(repo_arg, args_list, *a, **kw)

        with mock.patch.object(memory, "transaction", side_effect=tracked_tx), \
                mock.patch.object(semantic_index, "embed", side_effect=tracked_embed), \
                mock.patch.object(git_evidence, "_git", side_effect=tracked_git):
            # 1) Start run -> executes rec_init (memory.recall)
            rc, out, err = self.cli_in_process([
                "--project-path", str(self.repo), "scenario", "run", "sem-preflight", "--project", "svc"
            ])
            self.assertEqual(rc, 0, err)
            run_data = json.loads(out)
            rid = run_data["run_id"]
            self.assertEqual(embed_in_write, [])
            self.assertEqual(git_in_write, [])
            self.assertGreaterEqual(len(embed_outside_write), 1)

            # Verify semantic reranking (`evidence_order`) placed `entry:note:b-semwinner` FIRST!
            with closing(sqlite3.connect(self.db)) as conn:
                r_json = json.loads(conn.execute(
                    "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'rec_init'", (rid,)
                ).fetchone()[0])
            self.assertEqual(r_json["data"]["refs"][0], "entry:note:b-semwinner")

            # 2) Claim `investigate`
            rc, out, err = self.cli_in_process([
                "--project-path", str(self.repo), "scenario", "next", rid, "--claim"
            ])
            self.assertEqual(rc, 0, err)
            self.assertEqual(embed_in_write, [])
            self.assertEqual(git_in_write, [])

            # 3) Overflow `MAX_EVIDENCE_ITEMS` (1 git item + MAX_EVIDENCE_ITEMS note items -> <= MAX_GIT_EVIDENCE!)
            #    MUST reject WITHOUT calling git inside write tx (kills M04)!
            too_many_ev = [{"type": "git", "revision": self.c1}] + [
                {"type": "note", "text": "overflow item"} for _ in range(scenario_runs.MAX_EVIDENCE_ITEMS)
            ]
            rc, out, err = self.cli_in_process(
                ["--project-path", str(self.repo), "scenario", "report", rid, "investigate", "--json", "-"],
                stdin_text=json.dumps({
                    "status": "done",
                    "summary": "token cache policy gateway follow-up",
                    "data": {"needs_deep_brief": True},
                    "evidence": too_many_ev,
                }),
            )
            self.assertEqual(rc, 0, err)
            rej = json.loads(out)
            self.assertEqual(rej["status"], "rejected")
            self.assertTrue(any("at most" in r for r in rej["reasons"]))
            self.assertEqual(git_in_write, [])

            # 4) Valid report unlocks `cond` -> `dyn_brief` (whose question renders `steps.investigate.summary`!)
            embed_outside_write.clear()
            rc, out, err = self.cli_in_process(
                ["--project-path", str(self.repo), "scenario", "report", rid, "investigate", "--json", "-"],
                stdin_text=json.dumps({
                    "status": "done",
                    "summary": "token cache policy gateway",
                    "data": {"needs_deep_brief": True},
                    "evidence": [{"type": "git", "revision": self.c1}],
                }),
            )
            self.assertEqual(rc, 0, err)
            acc = json.loads(out)
            self.assertEqual(acc["status"], "accepted")
            self.assertEqual(acc["run_status"], "done")
            self.assertEqual(embed_in_write, [])
            self.assertEqual(git_in_write, [])
            self.assertGreaterEqual(len(embed_outside_write), 1)

            with closing(sqlite3.connect(self.db)) as conn:
                b_json = json.loads(conn.execute(
                    "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'dyn_brief'", (rid,)
                ).fetchone()[0])
            self.assertEqual(b_json["data"]["refs"][0], "entry:note:b-semwinner")

            # 5) P3-ARCH-01 + M03a: direct Python `start_run` inside `write=True` with `runtime_io=None`
            #    AND with `brief_git_io["diff"] is None` MUST NEVER invoke HTTP or git subprocesses!
            direct_def = {
                "format": "richi-scenario", "format_version": 1, "id": "direct-io-guard", "title": "Direct Guard",
                "steps": [{"id": "br", "type": "memory.brief", "params": {"question": "token cache policy gateway", "include_learnings": True}}],
            }
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": direct_def}))
            with closing(memory.connect(self.db)) as conn:
                with memory.transaction(conn, write=True):
                    scenario_runs.start_run(conn, memory, self.db, "direct-io-guard", project_id="svc", project_path=self.repo)
                    scenario_runs.start_run(
                        conn, memory, self.db, "direct-io-guard", project_id="svc", project_path=self.repo,
                        runtime_io={
                            "preflighted": True, "query_vectors_cache": {},
                            "brief_git_io": {"base": self.c1, "target": self.c1, "worktree": False, "repo": str(self.repo), "diff": None},
                        },
                    )
            self.assertEqual(embed_in_write, [])
            self.assertEqual(git_in_write, [])

            # 6) P3-ARCH-02 + P3-CRIT-03 + M29: chained Richi steps (`memory.recall` -> conditional `memory.brief`
            #    with a DISTINCT query string!) preserve exact semantic reranking via iterative read-only preflight!
            chained_def = {
                "format": "richi-scenario", "format_version": 1, "id": "chained-richi", "title": "Chained Richi",
                "steps": [
                    {"id": "r1", "type": "memory.recall", "params": {"query": "token cache"}},
                    {
                        "id": "b2", "type": "memory.brief", "needs": ["r1"],
                        "if": "steps.r1.data.count > 0",
                        "params": {"question": "gateway token cache policy", "include_learnings": True},
                    },
                ],
            }
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": chained_def}))
            rc, out, err = self.cli_in_process(["--project-path", str(self.repo), "scenario", "run", "chained-richi", "--project", "svc"])
            self.assertEqual(rc, 0, err)
            ch_rid = json.loads(out)["run_id"]
            self.assertEqual(embed_in_write, [])
            self.assertEqual(git_in_write, [])
            with closing(sqlite3.connect(self.db)) as conn:
                ch_b2 = json.loads(conn.execute(
                    "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'b2'", (ch_rid,)
                ).fetchone()[0])
            self.assertEqual(ch_b2["data"]["refs"][0], "entry:note:b-semwinner")

            # A brief chained to memory.record queries this run's text, even when appending to an entry.
            record_brief = {
                "format": "richi-scenario", "format_version": 1, "id": "record-brief", "title": "Record and search",
                "inputs": {"subject": {"type": "string", "required": True}},
                "steps": [
                    {"id": "save", "type": "memory.record", "params": {
                        "kind": "note", "entry_id": "note:search", "title": "Search", "summary": "{{inputs.subject}}",
                    }},
                    {"id": "search", "type": "memory.brief", "needs": ["save"],
                     "params": {"question": "{{steps.save.data.recorded_summary}}", "limit": 3}},
                ],
            }
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
                "action": "add", "scope": "project", "project": "svc", "definition": record_brief,
            }))
            for subject, status in (("token cache policy gateway", "created"), ("gateway token cache policy", "updated")):
                srv.requests.clear()
                run = self.cli("--project-path", str(self.repo), "scenario", "run", "record-brief",
                               "--input", "subject=" + subject)
                self.assertEqual(srv.requests, [[subject]])
                self.assertEqual(embed_in_write, [])
                self.assertEqual(git_in_write, [])
                with closing(sqlite3.connect(self.db)) as conn:
                    results = {key: json.loads(raw)["data"] for key, raw in conn.execute(
                        "SELECT step_key, result_json FROM scenario_steps WHERE run_id = ?", (run["run_id"],))}
                self.assertEqual(results["save"]["status"], status)
                self.assertEqual(results["save"]["recorded_summary"], subject)
                self.assertEqual(results["search"]["refs"][0], "entry:note:b-semwinner")

            # 7) Kills M39: answering a matrix `checklist` by rendered `{{matrix.area}}` item text preflights downstream `memory.recall`!
            mchk_def = {
                "format": "richi-scenario", "format_version": 1, "id": "matrix-chk-preflight", "title": "Matrix Chk",
                "steps": [
                    {
                        "id": "mchk", "type": "checklist", "matrix": {"area": ["gateway"]},
                        "params": {"items": [{"text": "Verify {{matrix.area}}"}]},
                    },
                    {
                        "id": "mrec", "type": "memory.recall", "needs": ["mchk"],
                        "params": {"query": "policy cache token gateway", "limit": 3},
                    },
                ],
            }
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": mchk_def}))
            rc, out, err = self.cli_in_process(["--project-path", str(self.repo), "scenario", "run", "matrix-chk-preflight", "--project", "svc"])
            self.assertEqual(rc, 0, err)
            mk_rid = json.loads(out)["run_id"]
            rc, out, err = self.cli_in_process([
                "--project-path", str(self.repo), "scenario", "answer", mk_rid, "mchk.0", "Verify gateway",
            ])
            self.assertEqual(rc, 0, err)
            self.assertEqual(embed_in_write, [])
            with closing(sqlite3.connect(self.db)) as conn:
                mk_res = json.loads(conn.execute(
                    "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'mrec'", (mk_rid,)
                ).fetchone()[0])
            self.assertEqual(mk_res["data"]["refs"][0], "entry:note:b-semwinner")

    # ------------------------------------------------------------------
    # 2. B-05 + T-10: Sub-second & TZ-aware as_of_commit across entity kinds, annotations & git_impact
    # ------------------------------------------------------------------
    def test_b05_and_t10_subsecond_entity_project_boosts_and_brief_diff_filtering(self):
        import time
        from datetime import timedelta

        t_hist = "2026-01-01T00:00:00.000000Z"
        # 1) Create concept, tool, and measurement-annotated component entity BEFORE t_cutoff
        #    so `component:gateway-rl` keeps its exact `updated_at` recorded in `measurements` metadata!
        self.cli("entity", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "concept:token-bucket",
                "kind": "concept",
                "title": "Token bucket",
                "summary": "Rate limiter algorithm",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/rl.md"}],
            },
            {
                "id": "tool:redis-limiter",
                "kind": "tool",
                "title": "Redis limiter",
                "summary": "Token bucket tool",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/tool.md"}],
            },
            {
                "id": "tool:kafka-limiter",
                "kind": "tool",
                "title": "Kafka limiter",
                "summary": "Token bucket broker tool",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/kafka.md"}],
            },
            {
                "id": "component:gateway-rl",
                "kind": "component",
                "title": "Gateway rate limiter",
                "summary": "Token bucket gateway",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [
                    {
                        "reference": "bench/rl.json",
                        "measurements": [{"metric": "p99_latency", "value": "5", "unit": "ms", "sample": "token bucket n=100"}],
                    }
                ],
            },
        ]))
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "note:hist-neighbor",
                "kind": "note",
                "title": "Historical neighbor",
                "summary": "Plain historical context without probe keyword",
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/hist.md"}],
            },
            {
                "id": "note:seed-edited-future",
                "kind": "note",
                "title": "Seed edited after cutoff",
                "summary": "QuantumSubsecProbe post-cutoff edit",
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/seed.md"}],
            },
        ]))
        self.cli("edge", "put", "--json", "-", stdin_text=json.dumps({
            "id": "e-hist-seed-neighbor",
            "from_ref": "entry:note:seed-edited-future",
            "to_ref": "entry:note:hist-neighbor",
            "kind": "related_to",
            "knowledge_state": "confirmed",
            "verified_at": t_hist,
            "sources": [{"reference": "docs/link.md"}],
        }))
        with closing(sqlite3.connect(self.db)) as conn:
            ent_dt_str = conn.execute(
                "SELECT updated_at FROM entities WHERE id = 'component:gateway-rl'"
            ).fetchone()[0]
        ent_dt = recall._parse_utc_ts(ent_dt_str)

        # Wait 60ms, record sub-second `t_cutoff`, wait 60ms, then publish artifact version (+60ms after cutoff, inside +1s SQL pad!)
        time.sleep(0.06)
        t_cutoff = datetime.now(timezone.utc)
        time.sleep(0.06)

        art_src = self.root / "spec.txt"
        art_src.write_text("Token bucket artifact spec\n", encoding="utf-8")
        self.cli("artifact", "put", str(art_src), "--id", "rl-spec", "--title", "Token bucket spec",
                 "--type", "report", "--base", "0", "--project", "svc", "--request-id", "req-rl-spec-1")
        art_eid = "artifact:rl-spec"
        with closing(sqlite3.connect(self.db)) as conn:
            art_created_str, art_v1_uid = conn.execute(
                "SELECT created_at, version_uid FROM artifact_versions WHERE entity_id = ?", (art_eid,)
            ).fetchone()
            # Insert an unsealed (closed=0) row in `artifact_versions` BEFORE `t_cutoff` (kills M08b!)
            conn.execute(
                "INSERT INTO artifact_versions(entity_id, version, version_uid, parent_uid, request_id, digest, project_id, created_at, closed) "
                "VALUES (?, 2, '00000000-0000-4000-8000-000000000099', ?, 'req-unsealed-2', ?, 'svc', ?, 0)",
                (art_eid, art_v1_uid, "0" * 64, ent_dt_str),
            )
            conn.commit()
        art_dt = recall._parse_utc_ts(art_created_str)
        self.assertGreater(t_cutoff, ent_dt)
        self.assertGreater(art_dt, t_cutoff)
        self.assertLess((art_dt - t_cutoff).total_seconds(), 0.9)

        t_before_cut = ent_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        t_subsec_future = art_dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        t_tz_future = art_dt.astimezone(timezone(timedelta(hours=3))).isoformat()
        t_after_all = art_dt + timedelta(milliseconds=200)
        where_cut = "updated_at <= '" + (t_cutoff + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ") + "'"
        where_after = "updated_at <= '" + (t_after_all + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ") + "'"

        # Entry using `tool:kafka-limiter` via `uses_tool` created AFTER t_cutoff (kills M07!)
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "note:kafka-user",
            "kind": "note",
            "title": "Kafka user",
            "summary": "Uses kafka limiter in svc",
            "project_ids": ["svc"],
            "knowledge_state": "confirmed",
            "verified_at": t_hist,
            "sources": [{"reference": "docs/kuser.md"}],
        }))

        # Add project edges for concept, tools, and component, then stamp sub-second future timestamps!
        self.cli("edge", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "e-concept-svc",
                "from_ref": "entity:concept:token-bucket",
                "to_ref": "project:svc",
                "kind": "used_in",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/rl.md"}],
            },
            {
                "id": "e-tool-svc",
                "from_ref": "entity:tool:redis-limiter",
                "to_ref": "project:svc",
                "kind": "used_in",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/tool.md"}],
            },
            {
                "id": "e-entry-uses-kafka",
                "from_ref": "entry:note:kafka-user",
                "to_ref": "entity:tool:kafka-limiter",
                "kind": "uses_tool",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/kuser.md"}],
            },
            {
                "id": "e-svc-link",
                "from_ref": "entity:component:gateway-rl",
                "to_ref": "project:svc",
                "kind": "related_to",
                "knowledge_state": "confirmed",
                "verified_at": t_hist,
                "sources": [{"reference": "docs/gw.md"}],
            },
        ]))

        # Also create a git-anchored entry on src/auth.py at t_subsec_future (inside +1s SQL pad!)
        _git(self.repo, "checkout", "-b", "subsec_branch")
        (self.repo / "src" / "auth.py").write_text(
            "def login(user):\n    return bool(user and user.strip())\n# line3\n# line4\n# line5\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "src/auth.py")
        _git(self.repo, "commit", "-m", "tighten login")
        import hashlib
        c2 = _git(self.repo, "rev-parse", "HEAD")
        c2_blob = _git(self.repo, "rev-parse", f"{c2}:src/auth.py")
        c2_sha256 = hashlib.sha256((self.repo / "src" / "auth.py").read_bytes()).hexdigest()

        self.cli("--project-path", str(self.repo), "entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "decision:future-auth",
            "kind": "decision",
            "title": "Future auth note",
            "summary": "Unrelated words xyzzy",
            "project_ids": ["svc"],
            "knowledge_state": "confirmed",
            "verified_at": t_hist,
            "sources": [{
                "reference": "src/auth.py",
                "type": "code",
                "revision": "git:" + c2,
                "sha256": c2_sha256,
                "observed_at": t_hist,
                "git": {
                    "version": 1, "repo_id": "svc", "commit": c2, "blob": c2_blob,
                    "path": "src/auth.py", "mode": "commit", "dirty": False,
                },
            }],
        }))

        # Backdate ONLY `artifact:rl-spec` entity row (never touch `component:gateway-rl`!),
        # and stamp sub-second future timestamps on project links & future entries
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute(
                "UPDATE entities SET created_at = ?, updated_at = ? WHERE id = ?",
                (t_before_cut, t_before_cut, art_eid),
            )
            conn.execute(
                "UPDATE graph_edges SET created_at = ?, updated_at = ? WHERE id IN ('e-concept-svc', 'e-tool-svc', 'e-entry-uses-kafka')",
                (t_subsec_future, t_subsec_future),
            )
            conn.execute(
                "UPDATE graph_edges SET created_at = ?, updated_at = ? WHERE id = 'e-svc-link'",
                (t_tz_future, t_tz_future),
            )
            conn.execute(
                "UPDATE entries SET created_at = ?, updated_at = ? WHERE id IN ('decision:future-auth', 'note:kafka-user')",
                (t_subsec_future, t_subsec_future),
            )
            conn.execute(
                "UPDATE entries SET updated_at = ? WHERE id = 'note:seed-edited-future'",
                (t_subsec_future,),
            )
            conn.commit()

        from richi import git_impact
        with closing(memory.connect(self.db)) as conn:
            # 1) At t_cutoff: NONE of the future project links or unsealed artifact may award +18 boost!
            r_cut = recall.recall(conn, SimpleNamespace(
                query="Token bucket", project="svc", where=where_cut,
                limit=10, max_chars=16000, include_hypotheses=False, include_superseded=False,
                explain=False, expect=None, max_edge_updated_at=t_cutoff,
            ), memory)
            by_ref_cut = {item["ref"]: item for item in r_cut["results"]}
            for ref in ("entity:concept:token-bucket", "entity:tool:redis-limiter", "entity:tool:kafka-limiter",
                        "entity:component:gateway-rl", "entity:artifact:rl-spec"):
                self.assertIn(ref, by_ref_cut)
                self.assertEqual(by_ref_cut[ref]["project_ids"], [])
                for boost_reason in ("confirmed_concept_scope", "confirmed_tool_usage", "artifact_project", "explicit_project_link"):
                    self.assertNotIn(boost_reason, by_ref_cut[ref]["match_reasons"])

            # 1b) P3-CRIT-02 + P3-ARCH-03: sub-second post-cutoff edited seed MUST NOT leak itself OR its 1-hop neighbor!
            r_probe = recall.recall(conn, SimpleNamespace(
                query="QuantumSubsecProbe", project="svc", where=where_cut,
                limit=10, max_chars=16000, include_hypotheses=False, include_superseded=False,
                explain=False, expect=None, max_edge_updated_at=t_cutoff,
            ), memory)
            self.assertEqual(r_probe["results"], [])

            # 1c) Kills M10: `semantic_index.view(..., max_edge_dt=t_cutoff)` respects `max_edge_dt` on entity leads!
            concept_row = conn.execute("SELECT * FROM entities WHERE id = 'concept:token-bucket'").fetchone()
            concept_rec = recall.decode(concept_row)
            v_cut = semantic_index.view(
                conn, "entity:concept:token-bucket", concept_rec, ["semantic"], ["confirmed"], max_edge_dt=t_cutoff,
            )
            self.assertEqual(v_cut["project_ids"], [])
            v_after = semantic_index.view(
                conn, "entity:concept:token-bucket", concept_rec, ["semantic"], ["confirmed"], max_edge_dt=t_after_all,
            )
            self.assertEqual(v_after["project_ids"], ["svc"])

            # 2a) Kills M11b individually: `git_impact.impact` directly filters `decision:future-auth` at `t_cutoff`!
            imp_cut = git_impact.impact(conn, SimpleNamespace(
                project="svc", base=self.c1, target=c2, worktree=False, repo=str(self.repo),
                limit=20, max_chars=100000, where=where_cut, max_edge_updated_at=t_cutoff,
            ), memory, self.db, bounded=False, states=["confirmed"])
            self.assertNotIn("entry:decision:future-auth", {it["ref"] for it in imp_cut["results"]})

            # 2b) Kills M11a individually: `task_brief.brief` with unfiltered `precomputed_diff` enforces `max_edge_dt`!
            imp_unfiltered = git_impact.impact(conn, SimpleNamespace(
                project="svc", base=self.c1, target=c2, worktree=False, repo=str(self.repo),
                limit=20, max_chars=100000,
            ), memory, self.db, bounded=False, states=["confirmed"])
            self.assertIn("entry:decision:future-auth", {it["ref"] for it in imp_unfiltered["results"]})
            b_pre = task_brief.brief(conn, SimpleNamespace(
                query="token bucket 5ms", project="svc", limit=10, max_chars=16000,
                include_hypotheses=False, include_superseded=False,
                base=self.c1, target=c2, worktree=False, repo=str(self.repo), check_sources=False,
                precomputed_diff=imp_unfiltered,
                where=where_cut, explain=False, expect=None, max_edge_updated_at=t_cutoff,
            ), memory, self.db)
            b_refs_cut = {item["ref"]: item for item in b_pre["results"]}
            self.assertNotIn("entry:decision:future-auth", b_refs_cut)
            self.assertNotIn("explicit_project_link", b_refs_cut["entity:component:gateway-rl"].get("query_match_reasons", []))

            # 3) At t_after_all (+200ms after links): ALL entity project boosts ARE active!
            r_after = recall.recall(conn, SimpleNamespace(
                query="Token bucket", project="svc", where=where_after,
                limit=10, max_chars=16000, include_hypotheses=False, include_superseded=False,
                explain=False, expect=None, max_edge_updated_at=t_after_all,
            ), memory)
            by_ref_after = {item["ref"]: item for item in r_after["results"]}
            self.assertIn("confirmed_concept_scope", by_ref_after["entity:concept:token-bucket"]["match_reasons"])
            self.assertIn("confirmed_tool_usage", by_ref_after["entity:tool:redis-limiter"]["match_reasons"])
            self.assertIn("confirmed_tool_usage", by_ref_after["entity:tool:kafka-limiter"]["match_reasons"])
            self.assertIn("explicit_project_link", by_ref_after["entity:component:gateway-rl"]["match_reasons"])
            self.assertIn("artifact_project", by_ref_after["entity:artifact:rl-spec"]["match_reasons"])

    # ------------------------------------------------------------------
    # 3. B-05 (F-07) + OQ-4 (--current-fp & created_rev ancestry) + T-07 (Cross-project FP isolation)
    # ------------------------------------------------------------------
    def test_as_of_memory_cards_apply_git_ancestry_before_selection(self):
        _git(self.repo, "checkout", "-b", "sibling")
        _git(self.repo, "commit", "--allow-empty", "-m", "sibling")
        sibling = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", "main")
        _git(self.repo, "commit", "--allow-empty", "-m", "reviewed head")
        head = _git(self.repo, "rev-parse", "HEAD")
        case = {"id": "citrine", "project_id": "svc", "base_rev": self.c1, "head_rev": head,
                "commit_time": "2025-01-01T12:00:00Z",
                "expected_bugs": [{"id": "example", "file": "src/auth.py", "line_range": [1, 1]}]}
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(case))
        for key, rev in (("sibling", sibling), ("ancestor", self.c1), ("late", head), ("ordinary", None),
                         ("historical", None), ("neighbor", None)):
            title = "Independent reference" if key == "neighbor" else "Citrine " + key
            self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
                "id": "fact:" + key, "kind": "fact", "title": title, "project_ids": ["svc"],
                "summary": ("Created rev: " + rev) if rev else "Ordinary observation",
                "knowledge_state": "confirmed", "tags": ["false-positive"] if rev else [],
                "sources": [{"reference": "synthetic:" + key}]}))
        self.cli("edge", "put", "--json", "-", stdin_text=json.dumps({
            "id": "sibling-neighbor", "from_ref": "entry:fact:sibling", "to_ref": "entry:fact:neighbor",
            "kind": "related_to", "description": "Historical relation", "knowledge_state": "confirmed",
            "sources": [{"reference": "synthetic:relation"}]}))
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE entries SET created_at='2024-01-01T00:00:00Z', updated_at='2024-01-01T00:00:00Z' "
                         "WHERE id IN ('fact:sibling','fact:ancestor','fact:historical','fact:neighbor')")
            conn.execute("UPDATE entries SET updated_at='2025-03-01T00:00:00Z' WHERE id IN ('fact:late','fact:ordinary')")
            conn.execute("UPDATE graph_edges SET created_at='2024-01-01T00:00:00Z', updated_at='2024-01-01T00:00:00Z' "
                         "WHERE id='sibling-neighbor'")
            conn.commit()
        for kind, field in (("memory.recall", "query"), ("memory.brief", "question")):
            scenario_id = "citrine-" + kind.split(".")[1]
            definition = {"format": "richi-scenario", "format_version": 1, "id": scenario_id, "title": kind,
                          "steps": [{"id": "read", "type": kind, "params": {field: "Citrine"}}]}
            if kind == "memory.brief":
                definition["steps"][0]["params"]["include_learnings"] = False
            self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({
                "action": "add", "scope": "project", "project": "svc", "definition": definition}))
            for flags in ([], ["--current-fp"]):
                run = self.cli("--project-path", str(self.repo), "scenario", "eval", scenario_id,
                               "--case", "citrine", "--memory-mode", "as_of_commit", *flags)
                with closing(sqlite3.connect(self.db)) as conn:
                    report, = conn.execute("SELECT result_json FROM scenario_steps WHERE run_id=? AND step_key='read'",
                                           (run["run_id"],)).fetchone()
                expected = {"entry:fact:ancestor", "entry:fact:historical"}
                data = json.loads(report)["data"]
                self.assertEqual(set(data["refs"]), expected, (kind, flags, report))
                self.assertEqual(data["count"], len(expected))
                self.assertIn("Citrine ancestor", json.loads(report)["summary"])
                self.assertNotIn("sibling", report)
                self.assertNotIn("ordinary", report)
                if kind == "memory.brief":
                    eligible = {"fact:ancestor", "fact:late"} if flags else set()
                    self.assertEqual({fp["entry_id"] for fp in data["learnings"]}, eligible)

    def test_historical_pattern_requires_a_resolvable_ancestor_after_branch_rename(self):
        _git(self.repo, "branch", "review-anchor", self.c1)
        patterns = []
        for key, ref in (("named", "review-anchor"), ("head", "HEAD"), ("short", self.c1[:10]),
                         ("pinned", self.c1), ("undated", None)):
            summary = "Safety condition: example convention"
            if ref:
                summary += "\nCreated rev: " + ref
            patterns.append({"id": "fact:" + key, "kind": "fact", "title": "Review convention", "summary": summary,
                             "project_ids": ["svc"], "knowledge_state": "confirmed", "tags": ["false-positive"],
                             "sources": [{"reference": "synthetic:" + key}]})
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(patterns))
        self.cli("scenario", "golden", "add", "--json", "-", stdin_text=json.dumps({
            "id": "anchor-case", "project_id": "svc", "base_rev": self.c1, "head_rev": self.c1,
            "commit_time": "2099-12-01T12:00:00Z",
            "expected_bugs": [{"id": "example", "file": "src/auth.py", "line_range": [1, 1]}]}))

        def pattern_data(*args):
            run = self.cli("--project-path", str(self.repo), "scenario", *args, "--input", "focus=Review convention")
            with closing(sqlite3.connect(self.db)) as conn:
                report, = conn.execute("SELECT result_json FROM scenario_steps WHERE run_id=? AND step_key='context'",
                                       (run["run_id"],)).fetchone()
            return json.loads(report)["data"]

        ordinary = pattern_data("run", "review", "--input", "depth=fast")
        self.assertEqual({item["entry_id"] for item in ordinary["learnings"]}, {item["id"] for item in patterns})
        def verify_historical():
            for mode, flags in (("as_of_commit", ()), ("with_fp_only", ("--current-fp",))):
                data = pattern_data("eval", "review", "--input", "depth=fast", "--case", "anchor-case", "--memory-mode", mode, *flags)
                self.assertEqual({item["entry_id"] for item in data["learnings"]}, {"fact:pinned", "fact:undated"})
                if mode == "as_of_commit":
                    self.assertEqual(set(data["refs"]), {"entry:fact:pinned", "entry:fact:undated"})

        verify_historical()
        _git(self.repo, "branch", "-m", "review-anchor", "renamed-anchor")
        verify_historical()

    def test_f07_oq4_and_t07_brief_git_diff_fp_boost_ancestry_current_fp_and_project_isolation(self):
        # Create feature_login branch modifying src/auth.py (branch name has NO path token!)
        _git(self.repo, "checkout", "-b", "feature_login")
        (self.repo / "src" / "auth.py").write_text(
            "def login(user):\n    if not user:\n        return False\n    return True\n# line5\n",
            encoding="utf-8",
        )
        _git(self.repo, "add", "src/auth.py")
        _git(self.repo, "commit", "-m", "login check")
        c_login = _git(self.repo, "rev-parse", "HEAD")

        # Future commit C3 on top of c_login
        (self.repo / "src" / "other.py").write_text("x = 2\n", encoding="utf-8")
        _git(self.repo, "add", "src/other.py")
        _git(self.repo, "commit", "-m", "future c3")
        c_future = _git(self.repo, "rev-parse", "HEAD")
        _git(self.repo, "checkout", c_login)
        _git(self.repo, "checkout", "-B", "feature_login", c_login)

        import hashlib
        now_iso = "2026-06-10T12:00:00Z"
        c1_blob = _git(self.repo, "rev-parse", f"{self.c1}:src/auth.py")
        c1_bytes = subprocess.run(
            ["git", "cat-file", "blob", c1_blob], cwd=str(self.repo), capture_output=True, check=True
        ).stdout
        c1_sha256 = hashlib.sha256(c1_bytes).hexdigest()
        # Card anchored to src/auth.py with NO word "feature_login" in title/summary
        self.cli("--project-path", str(self.repo), "entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "decision:auth-invariant",
            "kind": "decision",
            "title": "Session cookie invariant",
            "summary": "Always rotate session ID after authentication",
            "project_ids": ["svc"],
            "knowledge_state": "confirmed",
            "verified_at": now_iso,
            "sources": [{
                "reference": "src/auth.py",
                "type": "code",
                "revision": "git:" + self.c1,
                "sha256": c1_sha256,
                "observed_at": now_iso,
                "git": {
                    "version": 1, "repo_id": "svc", "commit": self.c1, "blob": c1_blob,
                    "path": "src/auth.py", "mode": "commit", "dirty": False,
                },
            }],
        }))

        # Seed: 1 older FP on src/auth.py in `svc`, 5 newer FPs on src/ui_widget_1..5.js in `svc`,
        # and 1 FP on src/auth.py in `other` project (T-07!).
        fp_entries = [
            {
                "id": "fact:fp-svc-auth",
                "kind": "fact",
                "title": "FP pattern (src/auth.py): safe boolean cast",
                "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: user is validated upstream\nCreated rev: ' + self.c1,
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": "2026-06-05T10:00:00Z",
                "tags": ["false-positive", "review-learning"],
                "sources": [{"reference": "finding:1"}],
            },
            {
                "id": "fact:fp-other-auth",
                "kind": "fact",
                "title": "FP pattern (src/auth.py): OTHER PROJECT SECRET",
                "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: other project secret condition',
                "project_ids": ["other"],
                "knowledge_state": "confirmed",
                "verified_at": "2026-06-09T10:00:00Z",
                "tags": ["false-positive", "review-learning"],
                "sources": [{"reference": "finding:other"}],
            },
            {
                "id": "fact:fp-future-rev",
                "kind": "fact",
                "title": "FP pattern (src/auth.py): future C3 guard",
                "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: guard added only in future commit c3\nCreated rev: ' + c_future,
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": "2026-06-01T10:00:00Z",
                "tags": ["false-positive", "review-learning"],
                "sources": [{"reference": "finding:fut"}],
            },
        ]
        for i in range(1, 6):
            fp_entries.append({
                "id": f"fact:fp-svc-ui-{i}",
                "kind": "fact",
                "title": f"FP pattern (src/ui_widget_{i}.js): safe escape {i}",
                "summary": f'Scope paths: ["src/ui_widget_{i}.js"]\nSafety condition: widget {i} escapes html',
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": f"2026-06-08T10:0{i}:00Z",
                "tags": ["false-positive", "review-learning"],
                "sources": [{"reference": f"finding:ui{i}"}],
            })
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps(fp_entries))
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE entries SET updated_at = '2026-06-05T10:00:00Z' WHERE id = 'fact:fp-svc-auth'")
            conn.execute("UPDATE entries SET updated_at = '2026-06-01T10:00:00Z' WHERE id = 'fact:fp-future-rev'")
            for i in range(1, 6):
                conn.execute(f"UPDATE entries SET updated_at = '2026-06-08T10:0{i}:00Z' WHERE id = 'fact:fp-svc-ui-{i}'")
            conn.commit()

        # Run built-in `review` on `target=feature_login`!
        run_rev = self.cli(
            "--project-path", str(self.repo), "scenario", "run", "review", "--project", "svc",
            "--input", "target=feature_login",
        )
        with closing(sqlite3.connect(self.db)) as conn:
            ctx_res = json.loads(conn.execute(
                "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'context'",
                (run_rev["run_id"],),
            ).fetchone()[0])
        # 1) F-07: git_impact code_change found `entry:decision:auth-invariant` despite question="feature_login"!
        self.assertIn("entry:decision:auth-invariant", ctx_res["data"]["refs"])
        # 2) F-07: `fact:fp-svc-auth` got +50 boost from git changed_files (`src/auth.py`) and beat the 5 newer UI FPs!
        learning_ids = [it["entry_id"] for it in ctx_res["data"]["learnings"]]
        self.assertEqual(learning_ids[0], "fact:fp-svc-auth")
        # 3) T-07: `fact:fp-other-auth` from project `other` NEVER leaked into `svc`!
        self.assertNotIn("fact:fp-other-auth", learning_ids)
        # 4) B-05: `fact:fp-future-rev` (`created_rev == c_future`, not ancestor of `c_login`) was excluded!
        self.assertNotIn("fact:fp-future-rev", learning_ids)

        # Now test OQ-4: golden case at c_login with commit_time = 2026-06-03T00:00:00Z (BEFORE fact:fp-svc-auth's 2026-06-05!)
        self.cli("--project-path", str(self.repo), "scenario", "golden", "add", "--project", "svc", "--json", "-", stdin_text=json.dumps({
            "id": "login-case",
            "title": "Login case",
            "project_id": "svc",
            "base_rev": self.c1,
            "head_rev": c_login,
            "commit_time": "2026-06-03T00:00:00Z",
            "expected_bugs": [{"id": "b1", "file": "src/auth.py", "line_range": [1, 4], "description": "bug"}],
        }))

        # Reject --current-fp with --memory-mode clean and with --score
        bad_clean = self.run_cli_raw(
            "--project-path", str(self.repo), "scenario", "eval", "review",
            "--case", "login-case", "--memory-mode", "clean", "--current-fp",
        )
        self.assertNotEqual(bad_clean.returncode, 0)
        self.assertEqual(json.loads(bad_clean.stderr)["code"], "usage_error")

        # Default with_fp_only (without --current-fp): excludes 2026-06-05 FP AND excludes backdated c_future FP via ancestry!
        ev_strict = self.cli(
            "--project-path", str(self.repo), "scenario", "eval", "review", "--input", "depth=fast",
            "--case", "login-case", "--memory-mode", "with_fp_only",
        )
        self.assertFalse(ev_strict["current_fp"])
        with closing(sqlite3.connect(self.db)) as conn:
            strict_ctx = json.loads(conn.execute(
                "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'context'",
                (ev_strict["run_id"],),
            ).fetchone()[0])
        self.assertEqual(strict_ctx["data"]["learnings"], [])

        # Reject --current-fp with --score
        bad_score = self.run_cli_raw(
            "--project-path", str(self.repo), "scenario", "eval", "review",
            "--case", "login-case", "--score", ev_strict["run_id"], "--current-fp",
        )
        self.assertNotEqual(bad_score.returncode, 0)
        self.assertEqual(json.loads(bad_score.stderr)["code"], "usage_error")

        # With --current-fp: includes 2026-06-05 `fact:fp-svc-auth` ranked #1 via base_rev..head_rev diff,
        # while STILL excluding `fact:fp-future-rev` (c_future not ancestor of c_login) and `fact:fp-other-auth`!
        ev_cur = self.cli(
            "--project-path", str(self.repo), "scenario", "eval", "review", "--input", "depth=fast",
            "--case", "login-case", "--memory-mode", "with_fp_only", "--current-fp",
        )
        self.assertTrue(ev_cur["current_fp"])
        with closing(sqlite3.connect(self.db)) as conn:
            cur_ctx = json.loads(conn.execute(
                "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'context'",
                (ev_cur["run_id"],),
            ).fetchone()[0])
        cur_ids = [it["entry_id"] for it in cur_ctx["data"]["learnings"]]
        self.assertEqual(cur_ids[0], "fact:fp-svc-auth")
        self.assertNotIn("fact:fp-future-rev", cur_ids)
        self.assertNotIn("fact:fp-other-auth", cur_ids)

        # Kills M15: complete `ev_cur` and `ev_strict` and verify `eval --score` reports accurate `current_fp`!
        for ev_run, exp_cur_fp in ((ev_strict, False), (ev_cur, True)):
            self.cli("--project-path", str(self.repo), "scenario", "next", ev_run["run_id"], "--claim")
            self.cli("--project-path", str(self.repo), "scenario", "report", ev_run["run_id"], "fast_check", "--json", "-",
                     stdin_text=json.dumps({"status": "done", "summary": "done", "data": {"findings": []}}))
            sc = self.cli("--project-path", str(self.repo), "scenario", "eval", "review",
                          "--case", "login-case", "--score", ev_run["run_id"])
            self.assertEqual(sc["result"]["current_fp"], exp_cur_fp)

        # P3-ARCH-06 + P3-CRIT-06: `--memory-mode as_of_commit --current-fp` (even without `include_learnings: true`!)
        # keeps strict `commit_time` on ordinary memory cards while injecting current ancestor FPs!
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "note:post-commit-ordinary",
            "kind": "note",
            "title": "Post commit login note",
            "summary": "auth login session check",
            "project_ids": ["svc"],
            "knowledge_state": "confirmed",
            "verified_at": "2026-06-09T10:00:00Z",
            "sources": [{"reference": "docs/post.md"}],
        }))
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("UPDATE entries SET created_at = '2026-06-09T10:00:00Z', updated_at = '2026-06-09T10:00:00Z' WHERE id = 'note:post-commit-ordinary'")
            conn.commit()
        asof_cur_def = {
            "format": "richi-scenario", "format_version": 1, "id": "asof-cur-fp", "title": "AsOf Cur FP",
            "inputs": {"focus": {"type": "string", "default": "auth login"}},
            "steps": [
                {"id": "ctx", "type": "memory.brief", "params": {"question": "{{inputs.focus}}"}},
                {"id": "chk", "type": "instruction", "needs": ["ctx"], "params": {"text": "review"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": asof_cur_def}))
        ev_asof_cur = self.cli(
            "--project-path", str(self.repo), "scenario", "eval", "asof-cur-fp",
            "--case", "login-case", "--memory-mode", "as_of_commit", "--current-fp",
        )
        with closing(sqlite3.connect(self.db)) as conn:
            asof_ctx = json.loads(conn.execute(
                "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'ctx'",
                (ev_asof_cur["run_id"],),
            ).fetchone()[0])
        self.assertNotIn("entry:note:post-commit-ordinary", asof_ctx["data"]["refs"])
        self.assertIn("fact:fp-svc-auth", [it["entry_id"] for it in asof_ctx["data"]["learnings"]])

        # P3-CRIT-01: when checked-out HEAD is on diverged `main` (`c_main_div`), `review --input branch=feature_login`
        # checks FP ancestry against `feature_login` (`c_login`), NOT `"HEAD"` (`c_main_div`)!
        _git(self.repo, "checkout", "-B", "main", self.c1)
        (self.repo / "src" / "main_only.py").write_text("m = 1\n", encoding="utf-8")
        _git(self.repo, "add", "src/main_only.py")
        _git(self.repo, "commit", "-m", "diverged main commit")
        c_main_div = _git(self.repo, "rev-parse", "HEAD")
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "fact:fp-main-diverged",
                "kind": "fact",
                "title": "FP pattern (src/auth.py): main-only guard",
                "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: main only guard condition\nCreated rev: ' + c_main_div,
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": "2026-06-09T12:00:00Z",
                "tags": ["false-positive", "review-learning"],
                "sources": [{"reference": "finding:maindiv"}],
            },
            {
                "id": "fact:fp-feat-login-rev",
                "kind": "fact",
                "title": "FP pattern (src/auth.py): feature_login guard",
                "summary": 'Scope paths: ["src/auth.py"]\nSafety condition: feature_login verified guard\nCreated rev: ' + c_login,
                "project_ids": ["svc"],
                "knowledge_state": "confirmed",
                "verified_at": "2026-06-09T12:00:00Z",
                "tags": ["false-positive", "review-learning"],
                "sources": [{"reference": "finding:featrev"}],
            },
        ]))
        run_branch_anc = self.cli(
            "--project-path", str(self.repo), "scenario", "run", "review", "--project", "svc",
            "--input", "target=feature_login",
        )
        with closing(sqlite3.connect(self.db)) as conn:
            br_ctx = json.loads(conn.execute(
                "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'context'",
                (run_branch_anc["run_id"],),
            ).fetchone()[0])
        br_fp_ids = [it["entry_id"] for it in br_ctx["data"]["learnings"]]
        self.assertIn("fact:fp-feat-login-rev", br_fp_ids)
        self.assertNotIn("fact:fp-main-diverged", br_fp_ids)
        _git(self.repo, "checkout", "feature_login")
        # Kills M38: fail-closed `check_git_ancestry` returns `False` on unresolvable `target_rev` or missing repo!
        self.assertEqual(
            scenario_findings.check_git_ancestry(self.repo, [c_future], target_rev="nonexistent-target-rev"),
            {c_future: False},
        )
        self.assertEqual(
            scenario_findings.check_git_ancestry(self.root / "missing-repo-dir", [c_future]),
            {c_future: False},
        )

    # ------------------------------------------------------------------
    # 4. B-06 + OQ-1 + T-09: verified_by, hypothesis default, 0 punisher findings, --task edges, known_fids
    # ------------------------------------------------------------------
    def test_b06_oq1_and_t09_verified_by_punisher_clean_task_edges_and_known_fids(self):
        # 4a) Static format validation of `verified_by`
        def _base_def(rec_step):
            return {
                "format": "richi-scenario", "format_version": 1, "id": "vb-test", "title": "VB",
                "steps": [
                    {"id": "draft", "type": "instruction", "params": {"text": "draft"}},
                    {"id": "approve", "type": "gate", "needs": ["draft"], "params": {"question": "ok?", "options": ["yes", "no"]}},
                    {"id": "post_ai", "type": "instruction", "needs": ["approve"], "params": {"text": "code"}},
                    rec_step,
                ],
            }

        # Reject verified_by pointing to non-gate/checklist (`draft`)
        with self.assertRaises(scenario_format.FormatError):
            scenario_format.normalize(_base_def({
                "id": "rec", "type": "memory.record", "needs": ["post_ai"],
                "params": {"kind": "decision", "title": "T", "summary": "{{steps.draft.summary}}", "knowledge_state": "confirmed", "verified_by": "draft"},
            }))
        # Reject verified_by not in ancestors
        with self.assertRaises(scenario_format.FormatError):
            scenario_format.normalize({
                "format": "richi-scenario", "format_version": 1, "id": "vb-noanc", "title": "VB",
                "steps": [
                    {"id": "approve", "type": "gate", "needs": [], "params": {"question": "ok?"}},
                    {"id": "rec", "type": "memory.record", "needs": [], "params": {"kind": "note", "title": "T", "summary": "S", "verified_by": "approve"}},
                ],
            })
        # Reject unverified `{{steps.post_ai.summary}}` in params.summary / params.title / params.entry_id,
        # AND reject template expressions inside static `params.tags` (P3-CRIT-08)!
        for bad_field in ("summary", "title", "entry_id"):
            params = {"kind": "decision", "title": "T", "summary": "{{steps.draft.summary}}", "knowledge_state": "confirmed", "verified_by": "approve"}
            params[bad_field] = "{{steps.post_ai.summary}}"
            with self.assertRaises(scenario_format.FormatError):
                scenario_format.normalize(_base_def({
                    "id": "rec", "type": "memory.record", "needs": ["post_ai"], "params": params,
                }))
        with self.assertRaises(scenario_format.FormatError):
            scenario_format.normalize(_base_def({
                "id": "rec", "type": "memory.record", "needs": ["post_ai"],
                "params": {
                    "kind": "decision", "title": "T", "summary": "{{steps.draft.summary}}",
                    "tags": ["{{steps.post_ai.summary}}"], "knowledge_state": "confirmed", "verified_by": "approve",
                },
            }))
        # Allow `steps.post_ai.status == 'done'` in `step["if"]` while `params` only reads `draft` + `approve`!
        valid_norm = scenario_format.normalize(_base_def({
            "id": "rec", "type": "memory.record", "needs": ["post_ai"],
            "if": "steps.post_ai.status == 'done'",
            "params": {"kind": "decision", "title": "T", "summary": "{{steps.draft.summary}} / {{steps.approve.comment}}", "knowledge_state": "confirmed", "verified_by": "approve"},
        }))
        sec = scenario_eval.security_summary(valid_norm)
        self.assertEqual(sec["memory_records"][0]["verified_by"], "approve")

        # Default omitted knowledge_state is "hypothesis" in both security_summary and runtime!
        omitted_def = {
            "format": "richi-scenario", "format_version": 1, "id": "default-hyp", "title": "Default Hyp",
            "steps": [{"id": "rec", "type": "memory.record", "params": {"kind": "note", "title": "Auto note", "summary": "Default hypothesis body"}}],
        }
        self.assertEqual(scenario_eval.security_summary(scenario_format.normalize(omitted_def))["memory_records"][0]["knowledge_state"], "hypothesis")
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": omitted_def}))
        r_def = self.cli("--project-path", str(self.repo), "scenario", "run", "default-hyp", "--project", "svc")
        def_eid = f"note:scenario-{r_def['run_id']}-rec"
        self.assertEqual(self.cli("entry", "get", def_eid)["knowledge_state"], "hypothesis")

        # Runtime verified_by downgrade when gate is skipped + preserving existing verified_at on append
        skip_vb_def = {
            "format": "richi-scenario", "format_version": 1, "id": "skip-vb", "title": "Skip VB",
            "steps": [
                {"id": "g", "type": "gate", "params": {"question": "Approve?"}},
                {"id": "rec", "type": "memory.record", "needs": ["g"],
                 "params": {"kind": "note", "title": "Gated note", "summary": "Skipped gate downgraded body", "knowledge_state": "confirmed", "verified_by": "g"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": skip_vb_def}))
        r_svb = self.cli("--project-path", str(self.repo), "scenario", "run", "skip-vb", "--project", "svc")
        self.cli("--project-path", str(self.repo), "scenario", "skip", r_svb["run_id"], "g", "--reason", "bypassed")
        svb_entry = self.cli("entry", "get", f"note:scenario-{r_svb['run_id']}-rec")
        self.assertEqual(svb_entry["knowledge_state"], "hypothesis")
        self.assertIsNone(svb_entry["verified_at"])

        from datetime import timedelta
        human_vdate = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%dT09:00:00Z")
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps({
            "id": "note:keep-vdate", "kind": "note", "title": "Human verified", "summary": "Initial",
            "project_ids": ["svc"], "knowledge_state": "confirmed", "verified_at": human_vdate,
            "sources": [{"reference": "docs/init.md"}],
        }))
        append_def = {
            "format": "richi-scenario", "format_version": 1, "id": "append-vb", "title": "Append VB",
            "steps": [{"id": "rec", "type": "memory.record", "params": {
                "kind": "note", "entry_id": "note:keep-vdate", "title": "Updated", "summary": "Appended", "knowledge_state": "confirmed",
            }}],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": append_def}))
        self.cli("--project-path", str(self.repo), "scenario", "run", "append-vb", "--project", "svc")
        kept = self.cli("entry", "get", "note:keep-vdate")
        self.assertEqual(kept["verified_at"], human_vdate)

        # T-09: global (project_id=None) run attempting to modify project-scoped entry `note:keep-vdate` -> blocked!
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": append_def}))
        r_glob = self.cli("scenario", "run", "append-vb")
        self.assertEqual(r_glob["steps"][0]["status"], "blocked")
        self.assertIn("project-scoped", r_glob["steps"][0]["reason"])

        # 4b) --task project guard + `scn-utask-*` confirmed edge + S2 verified_by guard + built-in templates (`release-notes`, `feature-development`, `incident-triage`)!
        today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([
            {
                "id": "task:svc-confirmed", "kind": "task", "title": "Confirmed svc task", "summary": "Ship v1.5",
                "project_ids": ["svc"], "work_state": "in_progress", "knowledge_state": "confirmed",
                "verified_at": today_iso, "sources": [{"reference": "jira:SVC-1"}],
            },
            {
                "id": "task:other-only", "kind": "task", "title": "Other task", "summary": "Other",
                "project_ids": ["other"], "work_state": "planned", "knowledge_state": "confirmed",
                "verified_at": today_iso, "sources": [{"reference": "jira:OTH-1"}],
            },
        ]))
        # Cross-project --task rejected!
        bad_task = self.run_cli_raw("--project-path", str(self.repo), "scenario", "run", "release-notes",
                                   "--project", "svc", "--input", "version=v1.5.0", "--task", "task:other-only")
        self.assertNotEqual(bad_task.returncode, 0)
        self.assertEqual(json.loads(bad_task.stderr)["code"], "project_mismatch")

        # P3-CRIT-07 + M30a + M30b: 40-char scenario_id + two step_ids sharing a 38-char prefix (`10 + 58 + 1 + 38 = 107 > 100`)
        # MUST NOT collide on `entry_id` OR `scn-utask-` edges!
        long_id = "architecture-governance-review-v12345678"
        long_def = {
            "format": "richi-scenario", "format_version": 1, "id": long_id, "title": "Long IDs",
            "steps": [
                {"id": "record_architecture_decision_section_alpha", "type": "memory.record",
                 "params": {"kind": "investigation", "title": "Alpha", "summary": "Alpha body"}},
                {"id": "record_architecture_decision_section_bravo", "type": "memory.record",
                 "needs": ["record_architecture_decision_section_alpha"],
                 "params": {"kind": "investigation", "title": "Bravo", "summary": "Bravo body"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": long_def}))
        r_long = self.cli("--project-path", str(self.repo), "scenario", "run", long_id, "--project", "svc", "--task", "task:svc-confirmed")
        self.assertEqual(r_long["status"], "done")
        e_alpha = self.cli("entry", "get", f"investigation:scenario-{r_long['run_id']}-record_architecture_decision_section_alpha")
        e_bravo = self.cli("entry", "get", f"investigation:scenario-{r_long['run_id']}-record_architecture_decision_section_bravo")
        self.assertEqual(e_alpha["summary"], "Alpha body")
        self.assertEqual(e_bravo["summary"], "Bravo body")
        with closing(sqlite3.connect(self.db)) as conn:
            utask_edges = conn.execute(
                "SELECT id FROM graph_edges WHERE id LIKE ?", (f"scn-utask-{r_long['run_id']}-%",)
            ).fetchall()
        self.assertEqual(len(utask_edges), 2)

        # Complete `release-notes` with `--task task:svc-confirmed`
        rn = self.cli("--project-path", str(self.repo), "scenario", "run", "release-notes",
                      "--project", "svc", "--input", "version=v1.5.0", "--task", "task:svc-confirmed")
        self.assertEqual(rn["user_task_id"], "task:svc-confirmed")
        self.cli("--project-path", str(self.repo), "scenario", "next", rn["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", rn["run_id"], "release_risk_audit",
                 "--json", "-", stdin_text=json.dumps({
                     "status": "done", "summary": "Audited diff against base.",
                     "data": {"resolved_base": "HEAD~1", "breaking_changes": [], "migration_notes": []},
                 }))
        self.cli("--project-path", str(self.repo), "scenario", "next", rn["run_id"], "--claim")
        digest = "Adds verified_by. Existing flows stay compatible."
        for text in ("Adds verified_by.\nExisting flows stay compatible.", "x" * 801, digest):
            report = self.cli("--project-path", str(self.repo), "scenario", "report", rn["run_id"], "draft_notes",
                              "--json", "-", stdin_text=json.dumps({"status": "done", "summary": "Drafted notes.",
                                                                   "data": {"release_digest": text}}))
            self.assertEqual(report["status"], "accepted" if text == digest else "rejected", report)
        checklist = self.cli("--project-path", str(self.repo), "scenario", "next", rn["run_id"])["step"]
        self.assertTrue(any(item["required"] and digest in item["text"] for item in checklist["items"]))
        self.cli("--project-path", str(self.repo), "scenario", "answer", rn["run_id"], "release_checklist", "all")
        rn_st = self.cli("--project-path", str(self.repo), "scenario", "status", rn["run_id"])
        self.assertEqual(rn_st["status"], "done")
        release_entry = self.cli("entry", "get", f"note:scenario-{rn['run_id']}-save_release")
        self.assertEqual(release_entry["summary"], digest)

        # Complete S2 verified_by ancestor isolation guard (`s2-spec-guard`) + built-in `feature-development`!
        s2_spec_def = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "s2-spec-guard",
            "title": "S2 verified_by guard",
            "inputs": {"feature": {"type": "string", "required": True}},
            "steps": [
                {"id": "spec", "type": "instruction", "title": "Spec", "needs": [], "params": {"text": "Draft {{inputs.feature}}"}},
                {"id": "approve_spec", "type": "gate", "title": "Approve", "needs": ["spec"],
                 "params": {"question": "Approve {{steps.spec.summary}}?", "options": ["approve", "revise"], "allow_comment": True}},
                {"id": "implement", "type": "instruction", "title": "Implement", "needs": ["approve_spec"],
                 "if": "steps.approve_spec.answer == 'approve'", "params": {"text": "Implement {{steps.spec.summary}}"}},
                {"id": "record_decision", "type": "memory.record", "title": "Record", "needs": ["approve_spec", "implement"],
                 "if": "steps.approve_spec.answer == 'approve' and steps.implement.status == 'done'",
                 "params": {
                     "kind": "decision",
                     "title": "Spec: {{inputs.feature}}",
                     "summary": "Spec: {{steps.spec.summary}}\nNotes: {{steps.approve_spec.comment | default('none')}}",
                     "knowledge_state": "confirmed",
                     "verified_by": "approve_spec",
                 }},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": s2_spec_def}))
        plan = self.cli("scenario", "plan", "s2-spec-guard", "--project", "svc", "--input", "feature=Tokens")
        self.assertTrue(plan["ready_to_run"])
        self.assertTrue(any("steps.spec.summary" in message for message in plan["warnings"]))
        sf = self.cli("--project-path", str(self.repo), "scenario", "run", "s2-spec-guard",
                      "--project", "svc", "--input", "feature=token-rotation")
        self.cli("--project-path", str(self.repo), "scenario", "next", sf["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", sf["run_id"], "spec", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Rotate tokens every 15m with grace window."}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", sf["run_id"], "approve_spec", "approve",
                 "--comment", "Keep 60s clock-skew tolerance.")
        self.cli("--project-path", str(self.repo), "scenario", "next", sf["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", sf["run_id"], "implement", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "UNVERIFIED_AI_LOG_TOKEN_XYZ implemented in auth.py."}))
        sf_entry = self.cli("entry", "get", f"decision:scenario-{sf['run_id']}-record_decision")
        self.assertEqual(sf_entry["knowledge_state"], "confirmed")
        self.assertIsNotNone(sf_entry["verified_at"])
        self.assertIn("Rotate tokens every 15m", sf_entry["summary"])
        self.assertIn("Keep 60s clock-skew tolerance.", sf_entry["summary"])
        self.assertNotIn("UNVERIFIED_AI_LOG_TOKEN_XYZ", sf_entry["summary"])
        # Searchable in default `richi recall`!
        recalled_sf = self.cli("recall", "Rotate tokens grace window", "--project", "svc")
        self.assertTrue(any(r["id"] == sf_entry["id"] for r in recalled_sf["results"]))

        # Complete built-in `feature-development` (including embedded `block-grounded-review`) -> records `confirmed` decision!
        fd = self.cli("--project-path", str(self.repo), "scenario", "run", "feature-development",
                      "--project", "svc", "--input", "feature=webhook-idempotency")
        self.cli("--project-path", str(self.repo), "scenario", "claim", fd["run_id"], "design_plan")
        self.cli("--project-path", str(self.repo), "scenario", "report", fd["run_id"], "design_plan", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Idempotency key table with 24h TTL.",
                                        "data": {"affected_files": ["src/auth.py"], "invariants": ["atomic upsert"]}}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", fd["run_id"], "approve_design", "implement")
        self.cli("--project-path", str(self.repo), "scenario", "claim", fd["run_id"], "implement")
        self.cli("--project-path", str(self.repo), "scenario", "report", fd["run_id"], "implement", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Implemented upsert.", "data": {"changed_files": ["src/auth.py"]}}))
        self.cli("--project-path", str(self.repo), "scenario", "claim", fd["run_id"], "verify_tests")
        self.cli("--project-path", str(self.repo), "scenario", "report", fd["run_id"], "verify_tests", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "All unit tests pass.", "data": {"tests_passed": True}}))
        self.cli("--project-path", str(self.repo), "scenario", "claim", fd["run_id"], "independent_review__audit")
        self.cli("--project-path", str(self.repo), "scenario", "report", fd["run_id"], "independent_review__audit", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Clean diff.", "data": {"findings": [], "has_issues": False}}))
        self.cli("--project-path", str(self.repo), "scenario", "claim", fd["run_id"], "prepare_outcome")
        self.cli("--project-path", str(self.repo), "scenario", "report", fd["run_id"], "prepare_outcome", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Summarized checks.",
                                        "data": {"conclusion": "Repeated deliveries use one atomic upsert per key for 24h."}}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", fd["run_id"], "signoff", "confirm",
                 "--comment", "Approved for production.")
        fd_entry = self.cli("entry", "get", f"decision:scenario-{fd['run_id']}-record_outcome")
        self.assertEqual(fd_entry["knowledge_state"], "confirmed")
        self.assertIsNotNone(fd_entry["verified_at"])
        self.assertTrue(fd_entry["summary"].startswith("Repeated deliveries use one atomic upsert per key for 24h."))

        # Complete `incident-triage` (`rollback` -> records `hypothesis`)
        it = self.cli("--project-path", str(self.repo), "scenario", "run", "incident-triage",
                      "--project", "svc", "--input", "symptom=502 spike")
        self.cli("--project-path", str(self.repo), "scenario", "next", it["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", it["run_id"], "rca", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Suspected pool exhaustion",
                                        "data": {"root_cause": "pool max=5", "reproduced": False}}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", it["run_id"], "mitigate_gate", "rollback",
                 "--comment", "Night rollback")
        self.cli("--project-path", str(self.repo), "scenario", "next", it["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", it["run_id"], "apply_fix", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Finished rollback",
                                        "data": {"mitigation_result": "Rollback completed. Impact on 502s still unknown.", "fix_verified": False}}))
        it_entry = self.cli("entry", "get", f"investigation:scenario-{it['run_id']}-record_rca")
        self.assertEqual(it_entry["knowledge_state"], "hypothesis")
        self.assertIn("Impact on 502s still unknown.", it_entry["summary"])
        self.assertNotIn("Finished rollback", it_entry["summary"])

        # Complete `review` (depth=fast) with 1 grounded finding -> test `known_fids` guard + `--remember-pattern`!
        pc = self.cli("--project-path", str(self.repo), "scenario", "run", "review", "--project", "svc", "--input", "depth=fast")
        self.cli("--project-path", str(self.repo), "scenario", "next", pc["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", pc["run_id"], "fast_check", "--json", "-",
                 stdin_text=json.dumps({
                     "status": "done", "summary": "1 candidate finding",
                     "data": {"findings": [{
                         "file": "src/auth.py", "line": 2, "severity": "P2",
                         "title": "Boolean return check", "evidence": "return bool(user) on line 2",
                     }]},
                 }))
        pc_st = self.cli("--project-path", str(self.repo), "scenario", "status", pc["run_id"], "--findings")
        real_fid = pc_st["findings"][0]["finding_id"]

        # Typo in finding_id WITH `--remember-pattern` MUST fail with `not_found` (`exit != 0`) and write ZERO entries/feedback!
        bad_fp = self.run_cli_raw(
            "--project-path", str(self.repo), "scenario", "feedback", pc["run_id"],
            "--finding", "f-typo-nonexistent", "--verdict", "false_positive",
            "--remember-pattern", "--scope-path", "src/auth.py",
            "--safety-condition", "Validated upstream before calling login",
        )
        self.assertNotEqual(bad_fp.returncode, 0)
        self.assertEqual(json.loads(bad_fp.stderr)["code"], "not_found")
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM entries WHERE summary LIKE '%Validated upstream before calling login%'").fetchone()[0],
                0,
            )
            self.assertEqual(
                conn.execute("SELECT feedback_json FROM scenario_runs WHERE id = ?", (pc["run_id"],)).fetchone()[0],
                "{}",
            )

        # P3-CRIT-06: malformed `--rev` with `--remember-pattern` MUST fail with `invalid_input`!
        bad_rev_fp = self.run_cli_raw(
            "--project-path", str(self.repo), "scenario", "feedback", pc["run_id"],
            "--finding", real_fid, "--verdict", "false_positive",
            "--remember-pattern", "--scope-path", "src/auth.py",
            "--safety-condition", "Validated upstream before calling login",
            "--rev", "--not-a-valid-rev with spaces",
        )
        self.assertNotEqual(bad_rev_fp.returncode, 0)
        self.assertEqual(json.loads(bad_rev_fp.stderr)["code"], "invalid_input")

        # Real finding_id WITH `--remember-pattern` succeeds and stamps `verified_at`!
        good_fp = self.cli(
            "--project-path", str(self.repo), "scenario", "feedback", pc["run_id"],
            "--finding", real_fid, "--verdict", "false_positive",
            "--remember-pattern", "--scope-path", "src/auth.py",
            "--safety-condition", "Validated upstream before calling login",
        )
        pat_eid = good_fp["recorded_patterns"][0]["entry_id"]
        self.assertIsNotNone(self.cli("entry", "get", pat_eid)["verified_at"])

        # Verify BOTH `scn-...` (hypothesis) and `scn-utask-...` (confirmed + verified_at) edges exist on release-notes!
        with closing(sqlite3.connect(self.db)) as conn:
            e_run = conn.execute(
                "SELECT knowledge_state, verified_at FROM graph_edges WHERE id = ?",
                (f"scn-{rn['run_id']}-save_release",),
            ).fetchone()
            e_utask = conn.execute(
                "SELECT knowledge_state, verified_at FROM graph_edges WHERE id = ?",
                (f"scn-utask-{rn['run_id']}-save_release",),
            ).fetchone()
        self.assertEqual(e_run[0], "hypothesis")
        self.assertIsNone(e_run[1])
        self.assertEqual(e_utask[0], "confirmed")
        self.assertIsNotNone(e_utask[1])

        # Run `richi punisher` across the entire database after ALL 3 templates + `--remember-pattern`!
        pun = self.cli("punisher", "--project", "svc")
        bad_findings = [f for f in pun["findings"] if f["level"] in ("error", "review")]
        self.assertEqual(bad_findings, [], f"Expected 0 error/review punisher findings, got: {bad_findings}")

    # ------------------------------------------------------------------
    # 5. F-10, F-18, T-05, T-08: incident-triage skips, _past_runs_summary tail, end_line bounds, compare-run guards
    # ------------------------------------------------------------------
    def test_f10_f18_t05_and_t08_skips_past_runs_tail_end_line_and_compare_run(self):
        # F-10a: skip `rca` on incident-triage -> run finishes `done` with 0 `blocked` steps!
        it1 = self.cli("--project-path", str(self.repo), "scenario", "run", "incident-triage",
                       "--project", "svc", "--input", "symptom=false alarm 1")
        s1 = self.cli("--project-path", str(self.repo), "scenario", "skip", it1["run_id"], "rca", "--reason", "false alarm")
        self.assertEqual(s1["run_status"], "done")
        st1 = self.cli("--project-path", str(self.repo), "scenario", "status", it1["run_id"])
        self.assertTrue(all(st["status"] != "blocked" for st in st1["steps"]))

        # F-10b: complete `rca`, skip `mitigate_gate` -> run finishes `done` with 0 `blocked` steps!
        it2 = self.cli("--project-path", str(self.repo), "scenario", "run", "incident-triage",
                       "--project", "svc", "--input", "symptom=false alarm 2")
        self.cli("--project-path", str(self.repo), "scenario", "next", it2["run_id"], "--claim")
        self.cli("--project-path", str(self.repo), "scenario", "report", it2["run_id"], "rca", "--json", "-",
                 stdin_text=json.dumps({"status": "done", "summary": "Minor glitch", "data": {"root_cause": "glitch", "reproduced": False}}))
        s2 = self.cli("--project-path", str(self.repo), "scenario", "skip", it2["run_id"], "mitigate_gate", "--reason", "resolved itself")
        self.assertEqual(s2["run_status"], "done")
        st2 = self.cli("--project-path", str(self.repo), "scenario", "status", it2["run_id"])
        self.assertTrue(all(st["status"] != "blocked" for st in st2["steps"]))

        # F-18 + P3-CRIT-05 + M23b: `_past_runs_summary` excludes recall/brief/condition/record/compare
        # and slices `highlights` to `[-2:]` in BOTH `data.past_runs` AND `summary`!
        tail_def = {
            "format": "richi-scenario", "format_version": 1, "id": "tail-summary", "title": "Tail Summary",
            "steps": [
                {"id": "ctx", "type": "memory.brief", "params": {"question": "nonexistent_token_qqq", "include_past_runs": True}},
                {"id": "s1", "type": "instruction", "needs": ["ctx"], "params": {"text": "step 1"}},
                {"id": "s2", "type": "instruction", "needs": ["s1"], "params": {"text": "step 2"}},
                {"id": "s3", "type": "instruction", "needs": ["s2"], "params": {"text": "step 3"}},
                {"id": "cmp", "type": "compare", "needs": ["s3"], "params": {"step": "s3"}},
                {"id": "final_gate", "type": "gate", "needs": ["cmp"], "params": {"question": "Ship?", "options": ["ship", "hold"]}},
                {"id": "rec", "type": "memory.record", "needs": ["final_gate"], "params": {"kind": "note", "title": "N", "summary": "B"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": tail_def}))
        tr1 = self.cli("--project-path", str(self.repo), "scenario", "run", "tail-summary", "--project", "svc")
        for sk, sm in (("s1", "EARLY_NOISE_ONE"), ("s2", "MIDDLE_TWO"), ("s3", "FINAL_SYNTHESIS_THREE")):
            self.cli("--project-path", str(self.repo), "scenario", "next", tr1["run_id"], "--claim")
            self.cli("--project-path", str(self.repo), "scenario", "report", tr1["run_id"], sk, "--json", "-",
                     stdin_text=json.dumps({"status": "done", "summary": sm}))
        self.cli("--project-path", str(self.repo), "scenario", "answer", tr1["run_id"], "final_gate", "ship", "--comment", "FINAL_GATE_DECISION")
        task = self.cli("entry", "get", tr1["task_entry_id"])
        self.assertIn("entry:note:scenario-%s-rec" % tr1["run_id"], task["summary"])
        self.assertNotIn("EARLY_NOISE_ONE", task["summary"])

        tr2 = self.cli("--project-path", str(self.repo), "scenario", "run", "tail-summary", "--project", "svc")
        tr2_st = self.cli("--project-path", str(self.repo), "scenario", "status", tr2["run_id"])
        ctx_summary = tr2_st["steps"][0]["summary"]
        with closing(sqlite3.connect(self.db)) as conn:
            ctx_data = json.loads(conn.execute(
                "SELECT result_json FROM scenario_steps WHERE run_id = ? AND step_key = 'ctx'",
                (tr2["run_id"],),
            ).fetchone()[0])["data"]
        self.assertEqual(ctx_data["past_runs"][0]["highlights"], [
            "s3=FINAL_SYNTHESIS_THREE", "final_gate=ship: FINAL_GATE_DECISION",
        ])
        self.assertNotIn("No prior records found", ctx_summary)
        self.assertNotIn("ctx=", ctx_summary)
        self.assertNotIn("cmp=", ctx_summary)
        self.assertNotIn("rec=", ctx_summary)
        self.assertNotIn("EARLY_NOISE_ONE", ctx_summary)
        self.assertIn("s3=FINAL_SYNTHESIS_THREE", ctx_summary)
        self.assertIn("final_gate=ship: FINAL_GATE_DECISION", ctx_summary)

        # T-05: `verify_findings_grounded_io` rejects `end_line < line` and `end_line > line_count` (5 lines in src/auth.py)
        err_lt = scenario_findings.verify_findings_grounded_io(
            [{"file": "src/auth.py", "line": 4, "end_line": 2, "severity": "P1", "title": "Bad range", "evidence": "line 4 to 2 invalid"}],
            self.repo,
        )
        self.assertTrue(any("end_line must be an integer >= line" in e for e in err_lt))
        err_gt = scenario_findings.verify_findings_grounded_io(
            [{"file": "src/auth.py", "line": 3, "end_line": 6, "severity": "P1", "title": "Past EOF", "evidence": "line 3 to 6 past 5 lines"}],
            self.repo,
        )
        self.assertTrue(any("exceeds" in e or "line" in e for e in err_gt))
        err_gt_rev = scenario_findings.verify_findings_grounded_io(
            [{"file": "src/auth.py", "line": 3, "end_line": 6, "severity": "P1", "title": "Past EOF rev", "evidence": "line 3 to 6 past 5 lines"}],
            self.repo, rev=self.c1,
        )
        self.assertTrue(len(err_gt_rev) >= 1)
        ok_exact = scenario_findings.verify_findings_grounded_io(
            [{"file": "src/auth.py", "line": 3, "end_line": 5, "severity": "P1", "title": "Exact EOF", "evidence": "line 3 to 5 valid"}],
            self.repo, rev=self.c1,
        )
        self.assertEqual(ok_exact, [])

        # T-08: `--compare-run` negative validation in `eval_score`
        self.cli("--project-path", str(self.repo), "scenario", "golden", "add", "--project", "svc", "--json", "-", stdin_text=json.dumps({
            "id": "case-a", "title": "Case A", "project_id": "svc", "base_rev": self.c1, "head_rev": self.c1,
            "expected_bugs": [{"id": "b1", "file": "src/auth.py", "line_range": [1, 2], "description": "d"}],
        }))
        self.cli("--project-path", str(self.repo), "scenario", "golden", "add", "--project", "svc", "--json", "-", stdin_text=json.dumps({
            "id": "case-b", "title": "Case B", "project_id": "svc", "base_rev": self.c1, "head_rev": self.c1,
            "expected_bugs": [{"id": "b1", "file": "src/auth.py", "line_range": [1, 2], "description": "d"}],
        }))
        eva = self.cli("--project-path", str(self.repo), "scenario", "eval", "review", "--case", "case-a")
        evb = self.cli("--project-path", str(self.repo), "scenario", "eval", "review", "--case", "case-b")
        ev_cancel = self.cli("--project-path", str(self.repo), "scenario", "eval", "review", "--case", "case-a")
        self.cli("--project-path", str(self.repo), "scenario", "cancel", ev_cancel["run_id"])

        for bad_prev, expected_code in ((evb["run_id"], "invalid_input"), (ev_cancel["run_id"], "invalid_state")):
            proc = self.run_cli_raw(
                "--project-path", str(self.repo), "scenario", "eval", "review",
                "--case", "case-a", "--score", eva["run_id"], "--compare-run", bad_prev,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stderr)["code"], expected_code)


if __name__ == "__main__":
    unittest.main()
