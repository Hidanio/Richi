"""Package 2 acceptance & mutation-killing tests:
- B-01 (A-01, F-01, F-02): Canonical artifact URI validation (`artifact_objects.parse`), prod/fork vs eval, `--task` hint, and step catalog status.
- B-08 & T-06 (A-05, F-08): Fail-fast `--project-path` on `no_dirty_git(unchanged)`, per-worktree `baseline_fingerprints_json`, linked `git worktree`, clean/dirty `release`.
- B-04 (A-04, F-04): Empty `""`/`[]` required inputs, omitted optional secret condition semantics, `--secret-env` in `plan`/`eval`, and `scenarios.js` modal opt-in checkbox + `repoPath`.
- F-09 & T-11: `--expected-revision N` CAS across all 10 mutating `scenario` CLI subcommands (including `next` without `--claim`).
"""
from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from cli_environment import cli_environment
from richi import memory, project_page, rules, scenario_registry, scenario_runs, scenario_tasks


def _git(cwd: Path, *args: str) -> str:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd.parent),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    res = subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True)
    return res.stdout.strip()


def _init_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def calc(x):\n    return x + 1\n", encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return _git(repo, "rev-parse", "HEAD")


class Package2AcceptanceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = cli_environment(self.root)
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.db = self.root / "memory.sqlite3"
        self.repo = self.root / "repo-a"
        self.sha = _init_repo(self.repo)
        self.cli("init", chat=None)
        self.cli("project", "add", str(self.repo), "--id", "svc", "--name", "Service A", chat=None)

    def cli(self, *args, chat="claude:pkg2-chat", extra_env=None, stdin_text=None, ok=True):
        patch_env = {}
        if extra_env:
            patch_env.update(extra_env)
        if chat is not None:
            patch_env["RICHI_CHAT_ID"] = chat
        argv = ["--compact-json", "--db", str(self.db), *map(str, args)]
        out, err = io.StringIO(), io.StringIO()
        stdin_stream = io.StringIO(stdin_text or "")
        with patch.dict(os.environ, patch_env), patch("sys.stdin", stdin_stream), redirect_stdout(out), redirect_stderr(err):
            try:
                code = memory.main(argv)
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else 2
        raw = out.getvalue() if code == 0 else err.getvalue()
        if ok:
            self.assertEqual(code, 0, f"CLI failed ({code}): {raw}")
            return json.loads(raw)
        self.assertNotEqual(code, 0, f"CLI unexpectedly succeeded: {raw}")
        return json.loads(raw) if raw.strip().startswith("{") else {"raw": raw, "exit_code": code}

    def test_b01_artifact_uri_contract_prod_fork_eval_and_catalog(self):
        """B-01: Canonical artifact URIs, closed=1 & project checks on prod/fork, dry-run syntax on eval, --task hint, catalog."""
        cat = self.cli("scenario", "catalog")
        self.assertEqual(
            cat["artifact_uri_contract"],
            "richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]",
        )
        self.assertTrue(cat["definition_authoring"])
        self.assertTrue(cat["execution_available"])
        by_type = {b["type"]: b for b in cat["step_blocks"]}
        self.assertEqual(by_type["artifact.fetch"]["status"], "planned")
        self.assertFalse(by_type["artifact.fetch"]["implemented"])
        self.assertFalse(by_type["artifact.fetch"]["available"])
        self.assertEqual(by_type["artifact.publish"]["status"], "planned")

        # Schema < 7 without scenario tables: execution_available=False, available=False + status=requires_migration, authorable=True
        with closing(sqlite3.connect(":memory:")) as mem_conn:
            for tbl in scenario_registry.ARTIFACT_TABLES:
                mem_conn.execute(f"CREATE TABLE {tbl} (id TEXT PRIMARY KEY)")
            cat_unmig = scenario_registry.platform_catalog(mem_conn)
            self.assertTrue(cat_unmig["definition_authoring"])
            self.assertFalse(cat_unmig["execution_available"])
            unmig_blocks = {b["type"]: b for b in cat_unmig["step_blocks"]}
            self.assertFalse(unmig_blocks["instruction"]["available"])
            self.assertTrue(unmig_blocks["instruction"]["authorable"])
            self.assertEqual(unmig_blocks["instruction"]["status"], "requires_migration")
            self.assertTrue(unmig_blocks["compare"]["authorable"])
            self.assertEqual(unmig_blocks["artifact.fetch"]["status"], "planned")

        repo_b = self.root / "repo-b"
        _init_repo(repo_b)
        self.cli("project", "add", str(repo_b), "--id", "other", chat=None)

        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "art-flow",
            "title": "Artifact Flow",
            "steps": [
                {"id": "produce", "type": "instruction", "title": "Produce", "needs": [], "params": {"text": "Produce report"}},
                {"id": "consume", "type": "instruction", "title": "Consume", "needs": ["produce"], "params": {"text": "Read {{steps.produce.artifacts}}"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "global", "definition": defn}))

        # 1. Project prod run: task:scenario-<run_id> exists BEFORE step 1 and exposes artifact_task_id / artifact_put_hint
        r_proj = self.cli("--project-path", str(self.repo), "scenario", "run", "art-flow", "--project", "svc")["run_id"]
        claimed = self.cli("--project-path", str(self.repo), "scenario", "next", r_proj, "--claim")
        task_id = claimed["step"]["artifact_task_id"]
        self.assertEqual(task_id, f"task:scenario-{r_proj}")
        self.assertIn("--task", claimed["step"]["artifact_put_hint"])

        # Publish real artifact linked to run's task_id in project svc, and a second artifact in foreign project `other`
        f1 = self.root / "audit.md"
        f1.write_text("# Audit\nPass\n", encoding="utf-8")
        command = shlex.split(claimed["step"]["artifact_put_hint"])
        self.assertEqual(command[0], "richi")
        replacements = {"PATH": str(f1), "ARTIFACT_ID": "audit-doc", "TITLE": "Audit", "REQ_ID": "req-svc-1"}
        art_svc = self.cli(*(replacements.get(arg, arg) for arg in command[1:]), chat=None)
        ver_uri = art_svc["version_uri"]
        file_uri = art_svc["files"][0]["uri"]

        art_other = self.cli(
            "artifact", "put", str(f1), "--base", "0", "--id", "other-doc",
            "--title", "Other", "--type", "report", "--request-id", "req-other-1",
            "--project", "other", chat=None,
        )
        other_uri = art_other["version_uri"]
        other_short = self.cli("artifact", "shorten", other_uri, chat=None)["short_uri"]
        svc_short = self.cli("artifact", "shorten", ver_uri, chat=None)["short_uri"]
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            for bad_ref in (other_short, {"uri": other_short}):
                report = {"status": "done", "summary": "Mixed scope", "artifacts": [svc_short, bad_ref]}
                rejected = scenario_runs.report_step(conn, memory, self.db, r_proj, "produce", report,
                                                     author=rules.Author("claude:pkg2-chat", "claude"))
                self.assertEqual(rejected["status"], "rejected")
                reasons = " ".join(rejected["reasons"])
                self.assertIn("not_found", reasons)
                self.assertNotIn("other-doc", reasons)
                self.assertEqual(report["artifacts"], [svc_short, bad_ref])
                self.assertIsNone(conn.execute("SELECT result_json FROM scenario_steps WHERE run_id=? AND step_key='produce'",
                                               (r_proj,)).fetchone()[0])

        # Reject legacy @ syntax, wrong workspace UUID, missing file inside version, and foreign project artifact
        for bad_uri, substr in (
            ("richi://artifact/audit-doc@v1/audit.md", "invalid richi://artifact/ URI"),
            ("richi://artifact/00000000-0000-4000-8000-000000000099/audit-doc/versions/47b83ce9-b808-4b31-adce-a88e299da2e2", "workspace_mismatch"),
            (ver_uri + "/missing.md", "not found"),
            (other_uri, "not visible in project 'svc'"),
        ):
            rej = self.cli(
                "--project-path", str(self.repo), "scenario", "report", r_proj, "produce", "--json", "-",
                stdin_text=json.dumps({"status": "done", "summary": "Try", "artifacts": [bad_uri]}),
            )
            self.assertEqual(rej["status"], "rejected")
            self.assertIn(substr, json.dumps(rej["reasons"]))

        # Unsealed (closed=0) version in DB is rejected
        with closing(sqlite3.connect(self.db)) as conn:
            store_uuid = conn.execute("SELECT value FROM metadata WHERE key = 'artifact_store_uuid'").fetchone()[0]
            open_uid = "47b83ce9-b808-4b31-adce-a88e299da2e2"
            conn.execute(
                "INSERT INTO artifact_versions(entity_id, version, version_uid, parent_uid, request_id, digest, project_id, created_at, closed) "
                "VALUES ('artifact:audit-doc', 2, ?, ?, 'req-open-2', '00', 'svc', '2026-12-03T00:00:00Z', 0)",
                (open_uid, art_svc["version_uid"]),
            )
            conn.commit()
        unsealed_uri = f"richi://artifact/{store_uuid}/audit-doc/versions/{open_uid}"
        rej_open = self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_proj, "produce", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Unsealed", "artifacts": [unsealed_uri]}),
        )
        self.assertEqual(rej_open["status"], "rejected")
        self.assertIn("closed=1", json.dumps(rej_open["reasons"]))

        # Linking `other-doc` into `svc` makes it visible; both string URI and object URI are accepted read-only!
        art_unlinked = self.cli(
            "artifact", "put", str(f1), "--base", "0", "--id", "unlinked-doc", "--title", "Unlinked Doc",
            "--type", "report", "--project", "other", "--request-id", "req-art-3", chat=None,
        )
        unlinked_uri = art_unlinked["version_uri"]
        self.cli("artifact", "link", "other-doc", "--project", "svc", chat=None)
        acc = self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_proj, "produce", "--json", "-",
            stdin_text=json.dumps({
                "status": "done",
                "summary": "Published",
                "artifacts": [file_uri, {"uri": other_uri, "kind": "report", "title": "Shared"}],
            }),
        )
        self.assertEqual(acc["status"], "accepted")

        # 2. Global prod run & fork run omit artifact_task_id / artifact_put_hint, while fork STILL enforces closed=1 & project visibility (M03c)!
        r_glob = self.cli("scenario", "run", "art-flow")["run_id"]
        cl_glob = self.cli("scenario", "next", r_glob, "--claim")
        self.assertNotIn("artifact_task_id", cl_glob["step"])
        self.assertNotIn("artifact_put_hint", cl_glob["step"])

        # A task card follows the current run link; each project sees its own reported artifacts.
        self.cli("entry", "put", "--json", "-", stdin_text=json.dumps([
            {"id": task, "kind": "task", "title": task, "summary": task, "project_ids": ["other", "svc"]}
            for task in ("task:first", "task:second")
        ]))
        self.cli("scenario", "link-task", r_glob, "--task", "task:first")
        self.cli("scenario", "report", r_glob, "produce", "--json", "-", stdin_text=json.dumps({
            "status": "done", "summary": "Recorded", "artifacts": [file_uri, {"uri": file_uri}, unlinked_uri],
        }))
        with closing(memory.connect(self.db)) as conn:
            for project, expected in (("svc", [file_uri]), ("other", [unlinked_uri]), (None, [file_uri, unlinked_uri])):
                [run] = scenario_tasks.runs_for_task(conn, "task:first", project_id=project)["runs"]
                self.assertEqual([(a["step_key"], a["uri"]) for a in run["reported_artifacts"]],
                                 [("produce", uri) for uri in expected])
                self.assertFalse(run["reported_artifacts_truncated"])
            facts = list(map(tuple, conn.execute("SELECT * FROM artifact_tasks ORDER BY rowid")))
            with patch.object(scenario_tasks, "PREVIEW_ARTIFACTS_LIMIT", 1):
                status, card = project_page.handle_tracker_http(
                    self.db, None, "sandbox", None, card=True, query="ref=entry:task:first", edit_key=lambda: False)
                self.assertEqual(status, 200, card)
                [preview] = card["scenario_runs"]
                self.assertEqual(len(preview["reported_artifacts"]), 1)
                self.assertTrue(preview["reported_artifacts_truncated"])
                ref = preview["reported_artifacts"][0]["entity_id"]
                status, artifact_card = project_page.handle_tracker_http(
                    self.db, None, "sandbox", None, card=True, query="ref=entity:" + ref + "&project=svc",
                    edit_key=lambda: False)
                self.assertEqual(status, 200, artifact_card)
                self.assertEqual(artifact_card["card"]["native_id"], ref)
            self.cli("scenario", "link-task", r_glob, "--task", "task:second")
            self.assertEqual(scenario_tasks.runs_for_task(conn, "task:first")["runs"], [])
            [run] = scenario_tasks.runs_for_task(conn, "task:second", project_id="svc")["runs"]
            self.assertEqual(run["reported_artifacts"], [{"step_key": "produce", "entity_id": "artifact:audit-doc", "uri": file_uri}])
            self.cli("scenario", "link-task", r_glob, "--clear")
            self.assertEqual(scenario_tasks.runs_for_task(conn, "task:second")["runs"], [])
            self.assertEqual(list(map(tuple, conn.execute("SELECT * FROM artifact_tasks ORDER BY rowid"))), facts)

        r_fork = self.cli("--project-path", str(self.repo), "scenario", "fork", r_proj, "--from", "produce")["run_id"]
        cl_fork = self.cli("--project-path", str(self.repo), "scenario", "next", r_fork, "--claim")
        self.assertNotIn("artifact_task_id", cl_fork["step"])
        rej_fork_open = self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_fork, "produce", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Fork unsealed", "artifacts": [unsealed_uri]}),
        )
        self.assertEqual(rej_fork_open["status"], "rejected")
        self.assertIn("closed=1", json.dumps(rej_fork_open["reasons"]))
        rej_fork_proj = self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_fork, "produce", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Fork wrong proj", "artifacts": [unlinked_uri]}),
        )
        self.assertEqual(rej_fork_proj["status"], "rejected")
        self.assertIn("not visible in project 'svc'", json.dumps(rej_fork_proj["reasons"]))
        acc_fork = self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_fork, "produce", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Fork sealed", "artifacts": [file_uri]}),
        )
        self.assertEqual(acc_fork["status"], "accepted")

        # 3. Eval run validates canonical URI + store_uuid WITHOUT requiring DB rows in artifact_versions (kills M03b, M-P2-01a/b)
        self.cli("scenario", "golden", "add", "--project", "svc", "--json", "-", stdin_text=json.dumps({
            "id": "art-eval-case", "title": "Art Eval", "base_rev": self.sha, "head_rev": self.sha,
            "expected_bugs": [{"id": "b1", "file": "src/app.py", "line_range": [1, 2]}],
        }))
        r_eval = self.cli("--project-path", str(self.repo), "scenario", "eval", "art-flow", "--case", "art-eval-case")["run_id"]
        cl_eval = self.cli("--project-path", str(self.repo), "scenario", "next", r_eval, "--claim")
        self.assertNotIn("artifact_task_id", cl_eval["step"])
        for bad_eval_uri, substr in (
            ("richi://artifact/audit-doc@v1/audit.md", "invalid richi://artifact/ URI"),
            (f"richi://artifact/{store_uuid}/dry-run-only/versions/11111111-2222-4333-8444-555555555555/../escape.md", "invalid richi://artifact/ URI"),
            (f"richi://artifact/{store_uuid}/dry-run-only/versions/11111111-2222-4333-8444-555555555555/a%2fb.md", "invalid richi://artifact/ URI"),
            ("richi://artifact/00000000-0000-4000-8000-000000000099/dry-run-only/versions/11111111-2222-4333-8444-555555555555/out.json", "workspace_mismatch"),
        ):
            rej_eval = self.cli(
                "--project-path", str(self.repo), "scenario", "report", r_eval, "produce", "--json", "-",
                stdin_text=json.dumps({"status": "done", "summary": "Bad eval URI", "artifacts": [bad_eval_uri]}),
            )
            self.assertEqual(rej_eval["status"], "rejected")
            self.assertIn(substr, json.dumps(rej_eval["reasons"]))

        synth_eval_uri = f"richi://artifact/{store_uuid}/dry-run-only/versions/11111111-2222-4333-8444-555555555555/out.json"
        # When artifact_store_uuid is absent, eval ALSO fails closed with "artifact store is not initialized" (P2-CRIT-01 / P2-ARCH-01)
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("DELETE FROM metadata WHERE key = 'artifact_store_uuid'")
            conn.commit()
        try:
            uninit_db = self.root / "uninit.sqlite3"
            with closing(memory.connect(uninit_db, create=True)) as uconn:
                memory.initialize(uconn, uninit_db, store_uuid=None)
                uconn.execute("DELETE FROM metadata WHERE key = 'artifact_store_uuid'")
                uconn.commit()
            from richi import scenario_steps
            with closing(sqlite3.connect(uninit_db)) as uconn2:
                reasons_uninit = scenario_steps._validate_artifact_items(
                    uconn2, [synth_eval_uri], run_row={"run_kind": "eval", "project_id": "svc"}
                )
            self.assertTrue(any("artifact store is not initialized" in r for r in reasons_uninit), reasons_uninit)
        finally:
            with closing(sqlite3.connect(self.db)) as conn:
                conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('artifact_store_uuid', ?)", (store_uuid,))
                conn.commit()

        acc_eval = self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_eval, "produce", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "Dry run URI", "artifacts": [synth_eval_uri]}),
        )
        self.assertEqual(acc_eval["status"], "accepted")

    def test_b08_t06_no_dirty_git_unchanged_multi_worktree_and_release_guards(self):
        """B-08 & T-06: Fail-fast --project-path on claim, per-worktree baseline_fingerprints_json, git worktree add, dirty/clean release."""
        from contextlib import contextmanager
        from richi import scenario_findings, scenario_runs

        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "ro-guard",
            "title": "Read Only Guard",
            "steps": [
                {
                    "id": "audit",
                    "type": "instruction",
                    "title": "Audit",
                    "needs": [],
                    "retry": {"max": 0},
                    # Omitted `mode` defaults to "unchanged" — kills M-P2-03!
                    "checks": [{"kind": "no_dirty_git"}],
                    "params": {"text": "Inspect without editing"},
                }
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "ro-guard")["run_id"]

        # 1. Claiming without --project-path fails fast and leaves attempts == 0, status == ready
        err1 = self.cli("scenario", "next", rid, "--claim", ok=False)
        self.assertEqual(err1["code"], "invalid_input")
        err2 = self.cli("scenario", "claim", rid, "audit", ok=False)
        self.assertEqual(err2["code"], "invalid_input")
        st0 = self.cli("scenario", "status", rid)["steps"][0]
        self.assertEqual(st0["status"], "ready")
        self.assertEqual(st0["attempts"], 0)

        # 2. Create two linked git worktrees: wt1 (temporary) and wt2 (clean fallback)
        wt1 = self.root / "wt1"
        wt2 = self.root / "wt2"
        _git(self.repo, "worktree", "add", "--detach", str(wt1), self.sha)
        _git(self.repo, "worktree", "add", "--detach", str(wt2), self.sha)

        # Instrument `memory.transaction` and `compute_worktree_fingerprint` to prove ZERO Git/FS I/O inside BEGIN IMMEDIATE (kills M-P2-04)!
        tx_state = {"write_depth": 0}
        fp_calls_in_write_tx = []
        orig_tx = memory.transaction
        orig_fp = scenario_findings.compute_worktree_fingerprint

        @contextmanager
        def tracked_tx(conn, *, write=True):
            if write:
                tx_state["write_depth"] += 1
            try:
                with orig_tx(conn, write=write):
                    yield
            finally:
                if write:
                    tx_state["write_depth"] -= 1

        def tracked_fp(path):
            fp_calls_in_write_tx.append(tx_state["write_depth"] > 0)
            return orig_fp(path)

        with patch.object(memory, "transaction", tracked_tx), patch.object(scenario_findings, "compute_worktree_fingerprint", tracked_fp):
            # Claim via `next --claim` in wt1, dirty wt1, release WITHOUT --project-path -> re-claiming in wt1 MUST NOT launder dirty baseline!
            self.cli("--project-path", str(wt1), "scenario", "next", rid, "--claim")
            (wt1 / "src" / "app.py").write_text("DIRTY = True\n", encoding="utf-8")
            self.cli("scenario", "release", rid, "audit")
            self.cli("--project-path", str(wt1), "scenario", "claim", rid, "audit")
            rej_launder = self.cli(
                "--project-path", str(wt1), "scenario", "report", rid, "audit", "--json", "-",
                stdin_text=json.dumps({"status": "done", "summary": "Tried laundering"}),
            )
            self.assertEqual(rej_launder["status"], "rejected")
            self.assertIn("changed during read-only step", json.dumps(rej_launder["reasons"]))

            # Reporting against wt2 WITHOUT claiming in wt2 first is also rejected!
            rej_unclaimed_wt2 = self.cli(
                "--project-path", str(wt2), "scenario", "report", rid, "audit", "--json", "-",
                stdin_text=json.dumps({"status": "done", "summary": "Wrong wt"}),
            )
            self.assertEqual(rej_unclaimed_wt2["status"], "rejected")
            self.assertIn("missing baseline worktree fingerprint", json.dumps(rej_unclaimed_wt2["reasons"]))

            # Dirty release WITH --project-path wt1 transitions step to `blocked` (recoverable via `retry` even with retry.max=0!)
            rel_dirty = self.cli("--project-path", str(wt1), "scenario", "release", rid, "audit")
            self.assertEqual(rel_dirty["status"], "blocked")
            retried = self.cli("scenario", "retry", rid, "audit")
            self.assertEqual(retried["status"], "retried")

            # 3. Deleted worktree scenario: claim in wt1, dirty wt1, delete wt1 directory -> unscoped `release` NEVER deadlocks,
            # and claiming + reporting in clean wt2 succeeds!
            self.cli("--project-path", str(wt1), "scenario", "claim", rid, "audit")
            shutil.rmtree(wt1)
            rel_deleted = self.cli("scenario", "release", rid, "audit")
            self.assertEqual(rel_deleted["status"], "released")
            self.cli("--project-path", str(wt2), "scenario", "claim", rid, "audit")

            # Broken git metadata when releasing from a subdirectory `wt2/src` STILL matches ancestor baseline and blocks (P2-CRIT-05)
            from richi import rules
            with closing(memory.connect(self.db)) as dconn, memory.transaction(dconn, write=True):
                broken_rel = scenario_runs.release_step(
                    dconn, memory, rid, "audit", checked_project="svc", project_path=wt2 / "src",
                    author=rules.Author("claude:pkg2-chat", "claude"),
                    release_fingerprint={"fingerprint": None, "is_clean": None, "head": None, "worktree_root": str((wt2 / "src").resolve()), "error": "git broken"},
                )
            self.assertEqual(broken_rel["status"], "blocked")
            self.cli("scenario", "retry", rid, "audit")
            self.cli("--project-path", str(wt2), "scenario", "claim", rid, "audit")

            # Clean release WITH --project-path wt2 clears wt2's baseline so human edits before next claim are accepted!
            rel_clean = self.cli("--project-path", str(wt2), "scenario", "release", rid, "audit")
            self.assertEqual(rel_clean["status"], "released")
            (wt2 / "HUMAN_NOTE.txt").write_text("human edit between claims\n", encoding="utf-8")
            self.cli("--project-path", str(wt2), "scenario", "claim", rid, "audit")
            acc_wt2 = self.cli(
                "--project-path", str(wt2), "scenario", "report", rid, "audit", "--json", "-",
                stdin_text=json.dumps({"status": "done", "summary": "Clean in wt2"}),
            )
            self.assertEqual(acc_wt2["status"], "accepted")

        self.assertGreaterEqual(len(fp_calls_in_write_tx), 6)
        self.assertEqual(fp_calls_in_write_tx, [False] * len(fp_calls_in_write_tx))

    def test_b04_empty_required_inputs_optional_secrets_and_ui_modal(self):
        """B-04: Reject empty ''/[] for required inputs unless default matches; omit empty secret in _context; --secret-env in plan/eval; UI JS."""
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "sec-inputs",
            "title": "Secret & Required Inputs",
            "inputs": {
                "req_str": {"type": "string", "required": True, "default": "main"},
                "req_empty_ok": {"type": "string", "required": True, "default": ""},
                "req_multi": {"type": "multiselect", "required": True, "options": ["a", "b"], "default": ["a"]},
                "req_multi_empty_ok": {"type": "multiselect", "required": True, "options": ["a", "b"], "default": []},
                "req_tok": {"type": "secret", "required": True},
                "opt_tok": {"type": "secret", "required": False},
            },
            "steps": [
                {"id": "first", "type": "instruction", "title": "First", "needs": [], "params": {"text": "Go {{inputs.req_str}} {{inputs.req_tok}}"}},
                {
                    "id": "if_truthy",
                    "type": "instruction",
                    "title": "If Truthy",
                    "needs": ["first"],
                    "if": "inputs.opt_tok",
                    "params": {"text": "Has opt_tok {{inputs.opt_tok}}"},
                },
                {
                    "id": "if_not_null",
                    "type": "instruction",
                    "title": "If Not Null",
                    "needs": ["first"],
                    "if": "inputs.opt_tok != null",
                    "params": {"text": "Opt tok not null"},
                },
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))

        # Empty override --input req_str="" or req_multi="" fails required check even though both have non-empty defaults (kills M06a, M06b)!
        pl_bad = self.cli(
            "scenario", "plan", "sec-inputs", "--project", "svc",
            "--input", "req_str=", "--input", "req_multi=", "--input", "req_multi_empty_ok=",
        )
        self.assertFalse(pl_bad["ready_to_run"])
        self.assertEqual(sorted(pl_bad["missing_required_inputs"]), ["req_multi", "req_str", "req_tok"])

        # Passing --secret-env on `scenario plan` satisfies req_tok; req_empty_ok="" and req_multi_empty_ok="" are allowed (kills M06c)!
        pl_ok = self.cli(
            "scenario", "plan", "sec-inputs", "--project", "svc",
            "--input", "req_empty_ok=", "--input", "req_multi_empty_ok=",
            "--secret-env", "req_tok=TEST_REQ_SECRET",
            extra_env={"TEST_REQ_SECRET": "s3cr3t-val"},
        )
        self.assertTrue(pl_ok["ready_to_run"])
        self.assertEqual(pl_ok["inputs"]["req_tok"], "<secret>")
        self.assertEqual(pl_ok["inputs"]["req_multi_empty_ok"], [])
        self.assertNotIn("s3cr3t-val", json.dumps(pl_ok))

        # Run with explicit empty optional secret (`--input opt_tok=` so inputs_json["opt_tok"] == ""):
        # BOTH `inputs.opt_tok` AND `inputs.opt_tok != null` must evaluate False -> skipped (kills M07)!
        r_no_opt = self.cli(
            "--project-path", str(self.repo), "scenario", "run", "sec-inputs", "--project", "svc",
            "--input", "opt_tok=", "--secret-env", "req_tok=TEST_REQ_SECRET",
            extra_env={"TEST_REQ_SECRET": "s3cr3t-val"},
        )["run_id"]
        # Empty required secret at `next --claim` (`--secret req_tok=` or empty ENV_VAR) is rejected with `missing_input` (P2-CRIT-02)!
        self.assertEqual(
            self.cli("--project-path", str(self.repo), "scenario", "next", r_no_opt, "--claim", "--secret", "req_tok=", ok=False)["code"],
            "missing_input",
        )
        self.assertEqual(
            self.cli(
                "--project-path", str(self.repo), "scenario", "claim", r_no_opt, "first",
                "--secret-env", "req_tok=EMPTY_REQ", extra_env={"EMPTY_REQ": ""}, ok=False,
            )["code"],
            "missing_input",
        )
        self.assertEqual(self.cli("scenario", "status", r_no_opt)["steps"][0]["attempts"], 0)
        self.cli(
            "--project-path", str(self.repo), "scenario", "next", r_no_opt, "--claim",
            "--secret-env", "req_tok=TEST_REQ_SECRET", extra_env={"TEST_REQ_SECRET": "s3cr3t-val"},
        )
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_no_opt, "first", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "First done"}),
        )
        st_no_opt = {s["id"]: s["status"] for s in self.cli("scenario", "status", r_no_opt)["steps"]}
        self.assertEqual(st_no_opt["if_truthy"], "skipped")
        self.assertEqual(st_no_opt["if_not_null"], "skipped")

        # Run WITH opt_tok via `scenario eval --secret-env`: BOTH conditions evaluate True -> ready!
        self.cli("scenario", "golden", "add", "--project", "svc", "--json", "-", stdin_text=json.dumps({
            "id": "sec-case", "title": "Sec Case", "base_rev": self.sha, "head_rev": self.sha,
            "expected_bugs": [{"id": "b1", "file": "src/app.py", "line_range": [1, 2]}],
        }))
        r_with_opt = self.cli(
            "--project-path", str(self.repo), "scenario", "eval", "sec-inputs", "--case", "sec-case",
            "--secret-env", "req_tok=TEST_REQ_SECRET",
            "--secret-env", "opt_tok=TEST_OPT_SECRET",
            extra_env={"TEST_REQ_SECRET": "s3cr3t-val", "TEST_OPT_SECRET": "opt-s3cr3t"},
        )["run_id"]
        self.cli(
            "--project-path", str(self.repo), "scenario", "next", r_with_opt, "--claim",
            "--secret-env", "req_tok=TEST_REQ_SECRET", extra_env={"TEST_REQ_SECRET": "s3cr3t-val"},
        )
        self.cli(
            "--project-path", str(self.repo), "scenario", "report", r_with_opt, "first", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "First done"}),
        )
        st_with_opt = {s["id"]: s["status"] for s in self.cli("scenario", "status", r_with_opt)["steps"]}
        self.assertEqual(st_with_opt["if_truthy"], "ready")
        self.assertEqual(st_with_opt["if_not_null"], "ready")
        # Claiming `if_truthy` with empty `OPT_TOK=""` returns `missing_secret` without claiming lease!
        miss_opt = self.cli(
            "--project-path", str(self.repo), "scenario", "claim", r_with_opt, "if_truthy",
            "--secret-env", "opt_tok=EMPTY_OPT", extra_env={"EMPTY_OPT": ""},
        )
        self.assertEqual(miss_opt["missing_secret"], "opt_tok")
        self.assertEqual({s["id"]: s["status"] for s in self.cli("scenario", "status", r_with_opt)["steps"]}["if_truthy"], "ready")

        # `--secret-env` with `--score` is rejected
        self.assertEqual(
            self.cli("scenario", "eval", "--case", "sec-case", "--score", r_with_opt, "--secret-env", "req_tok=X", ok=False)["code"],
            "usage_error",
        )

        # Node VM check for `scenarioRunCommand` repoPath + default clearing + `openScenarioRunModal` optional-secret checkbox (F-04, P2-CRIT-03/06/07, M11)
        node = shutil.which("node")
        if node:
            js_path = Path(memory.__file__).resolve().parent / "map_assets" / "scenarios.js"
            script = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync(process.argv[1], 'utf8');
function mkEl(tag, cls='', txt='') {
  const listeners = {};
  const node = {
    tag, className: cls, textContent: txt, value: '', checked: false, hidden: false, style: {},
    children: [],
    append(...kids) { this.children.push(...kids); },
    add(opt) { this.children.push(opt); },
    addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
    trigger(ev) { for (const fn of (listeners[ev] || [])) fn(); },
    setAttribute() {},
    showModal() {},
    close() {},
  };
  return node;
}
let shownCmd = '';
const createdEls = [];
const sandbox = {
  state: { mapStore: ['--workspace', 'w'], nodes: [], mode: 'scenarios' },
  rulesState: { editing: false },
  window: {},
  document: { createTextNode: s => ({ textContent: s }) },
  Option: function(label, val) { return { label, value: val }; },
  make: (tag, cls, txt) => { const e = mkEl(tag, cls, txt); createdEls.push(e); return e; },
  list: x => Array.isArray(x) ? x : [],
  ruleDialog: () => ({ dialog: mkEl('dialog'), body: mkEl('div'), foot: mkEl('div') }),
  ruleField: (lbl, ctrl) => { const d = mkEl('div'); d.append(ctrl); return d; },
  ruleCommandBox: () => (cmd => { shownCmd = cmd; }),
  toolButton: (lbl, fn, cls) => mkEl('button', cls, lbl),
  groupFor: () => '',
  titleFor: () => '',
  assert,
  console, Object, Array, String, Number, Boolean, Set, Map, RegExp, Math, JSON, Date, parseInt, parseFloat, isNaN, isFinite,
};
const checks = `
assert.ok(scenarioRunCommand('review', 'project', 'svc', {}, ['--workspace', 'w'], '/repo/svc').includes('--project-path /repo/svc'));
assert.ok(!scenarioRunCommand('review', 'project', 'svc', {}, ['--workspace', 'w'], '').includes('--project-path'));

scenariosState.data = {
  schema_version: 7,
  platform: { capabilities: { scenarios: true }, checks: [] },
  projects: [{ id: 'svc', name: 'Service', repo_path: '/repo/svc' }, { id: 'norepo', name: 'NoRepo', repo_path: '' }],
};
scenariosState.reviewData = {
  projects: [{ id: 'rev-only', name: 'RevOnly', repo_path: '/repo/rev-only' }],
};
assert.strictEqual(scenarioProjectRepoPath('rev-only'), '/repo/rev-only');

openScenarioRunModal({
  id: 'sec-flow', scope: 'project', project_id: 'svc',
  definition: {
    title: 'Sec Flow',
    inputs: { req_tok: { type: 'secret', required: true }, opt_tok: { type: 'secret', required: false } },
    steps: [],
  },
});
`;
vm.runInNewContext(src + '\n' + checks, sandbox);
const cmdBefore = shownCmd;
assert.ok(!cmdBefore.includes('opt_tok=OPT_TOK'));
const cb = createdEls.find(i => i.tag === 'input' && i.type === 'checkbox');
assert.ok(cb, 'Expected optional secret checkbox');
cb.checked = true;
cb.trigger('change');
const cmdAfter = shownCmd;

createdEls.length = 0;
vm.runInNewContext(`
openScenarioRunModal({
  id: 'def-flow', scope: 'project', project_id: 'svc',
  definition: {
    title: 'Def Flow',
    inputs: {
      req_str: { type: 'string', required: true, default: 'main' },
      opt_str: { type: 'string', required: false, default: 'sec' },
      plain_opt: { type: 'string', required: false },
    },
    steps: [],
  },
});
`, sandbox);
const cmdDefInitial = shownCmd;
const textInputs = createdEls.filter(i => i.tag === 'input' && i.type === 'text');
assert.strictEqual(textInputs.length, 3);
textInputs[0].value = ''; textInputs[0].trigger('input');
textInputs[1].value = ''; textInputs[1].trigger('input');
const missingHints = createdEls.filter(i => i.tag === 'div' && i.className === 'rule-field-hint' && !i.hidden && i.textContent.includes('req_str'));
assert.strictEqual(missingHints.length, 1, 'Expected missing required warning for cleared req_str');
const cmdDefCleared = shownCmd;

vm.runInNewContext(`
openScenarioRunModal({
  id: 'sec-flow-2', scope: 'project', project_id: 'norepo',
  definition: { title: 'NoRepo Flow', inputs: {}, steps: [] },
});
`, sandbox);
const cmdNoRepo = shownCmd;
console.log(JSON.stringify({ cmdBefore, cmdAfter, cmdDefInitial, cmdDefCleared, cmdNoRepo }));
"""
            proc = subprocess.run([node, "-e", script, str(js_path)], check=False, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            import shlex
            js_out = json.loads(proc.stdout.strip())
            parser = memory.parser()
            p_before = parser.parse_args(shlex.split(js_out["cmdBefore"])[1:])
            self.assertEqual(str(p_before.project_path), "/repo/svc")
            self.assertEqual(p_before.secret_envs, ["req_tok=REQ_TOK"])
            p_after = parser.parse_args(shlex.split(js_out["cmdAfter"])[1:])
            self.assertEqual(p_after.secret_envs, ["req_tok=REQ_TOK", "opt_tok=OPT_TOK"])
            p_def_init = parser.parse_args(shlex.split(js_out["cmdDefInitial"])[1:])
            self.assertEqual(p_def_init.inputs, ["req_str=main", "opt_str=sec"])
            p_def_cleared = parser.parse_args(shlex.split(js_out["cmdDefCleared"])[1:])
            self.assertEqual(p_def_cleared.inputs, ["req_str=", "opt_str="])
            p_norepo = parser.parse_args(shlex.split(js_out["cmdNoRepo"])[1:])
            self.assertIsNone(p_norepo.project_path)
            self.assertEqual(p_norepo.project, "norepo")

    def test_f09_t11_cli_expected_revision_cas_across_all_mutating_commands(self):
        """F-09 & T-11: --expected-revision N rejects stale revisions (conflict) and accepts current revision across all 10 commands."""
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "cas-flow",
            "title": "CAS Flow",
            "steps": [
                {"id": "s1", "type": "instruction", "title": "S1", "needs": [], "params": {"text": "Step 1"}},
                {"id": "g1", "type": "gate", "title": "G1", "needs": ["s1"], "params": {"question": "Proceed?", "options": ["yes", "no"]}},
                {"id": "s2", "type": "instruction", "title": "S2", "needs": ["g1"], "params": {"text": "Step 2"}},
            ],
        }
        self.cli("scenario", "apply", "--json", "-", stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}))
        rid = self.cli("--project-path", str(self.repo), "scenario", "run", "cas-flow")["run_id"]
        rev = self.cli("scenario", "status", rid)["revision"]

        # Invalid revision syntax (0) rejected by argparse, and bool rejected in Python API (P2-ARCH-05)
        self.cli("scenario", "next", rid, "--expected-revision", "0", ok=False)
        from richi import scenario_steps
        with self.assertRaises(memory.MemoryError) as bool_exc:
            scenario_steps._check_expected_revision({"id": rid, "revision": 1}, True, memory)
        self.assertEqual(bool_exc.exception.code, "invalid_input")

        # 1. `next` WITHOUT --claim MUST NOT silently ignore stale --expected-revision!
        self.assertEqual(self.cli("scenario", "next", rid, "--expected-revision", str(rev + 99), ok=False)["code"], "conflict")
        self.cli("scenario", "next", rid, "--expected-revision", str(rev))

        # 2. `next --claim` with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "next", rid, "--claim", "--expected-revision", str(rev + 99), ok=False)["code"], "conflict")
        self.cli("scenario", "next", rid, "--claim", "--expected-revision", str(rev))

        # 3. `release` with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "release", rid, "s1", "--expected-revision", str(rev - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "release", rid, "s1", "--expected-revision", str(rev))

        # 4. `claim` with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "claim", rid, "s1", "--expected-revision", str(rev - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "claim", rid, "s1", "--expected-revision", str(rev))

        # 5. `report` (fail first to test `retry`) with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(
            self.cli("scenario", "report", rid, "s1", "--expected-revision", str(rev - 1), "--json", "-", stdin_text='{"status":"failed","reason":"boom"}', ok=False)["code"],
            "conflict",
        )
        self.cli("scenario", "report", rid, "s1", "--expected-revision", str(rev), "--json", "-", stdin_text='{"status":"failed","reason":"boom"}')

        # 6. `retry` with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "retry", rid, "s1", "--expected-revision", str(rev - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "retry", rid, "s1", "--expected-revision", str(rev))

        # Finish s1 so g1 enters waiting_human
        self.cli("scenario", "claim", rid, "s1")
        rev = self.cli("scenario", "status", rid)["revision"]
        self.cli("scenario", "report", rid, "s1", "--expected-revision", str(rev), "--json", "-", stdin_text='{"status":"done","summary":"ok"}')

        # 7. `answer` with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "answer", rid, "g1", "yes", "--expected-revision", str(rev - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "answer", rid, "g1", "yes", "--expected-revision", str(rev))

        # 8. `pause` and `resume` with stale vs matching revision
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "pause", rid, "--expected-revision", str(rev - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "pause", rid, "--expected-revision", str(rev))
        rev = self.cli("scenario", "status", rid)["revision"]
        self.assertEqual(self.cli("scenario", "resume", rid, "--expected-revision", str(rev - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "resume", rid, "--expected-revision", str(rev))

        # 9. `skip` and `cancel` with stale vs matching revision (start a second run so we test cancel before done)
        rid2 = self.cli("--project-path", str(self.repo), "scenario", "run", "cas-flow")["run_id"]
        rev2 = self.cli("scenario", "status", rid2)["revision"]
        self.assertEqual(self.cli("scenario", "skip", rid2, "s1", "--reason", "na", "--expected-revision", str(rev2 + 5), ok=False)["code"], "conflict")
        self.cli("scenario", "skip", rid2, "s1", "--reason", "na", "--expected-revision", str(rev2))
        rev2 = self.cli("scenario", "status", rid2)["revision"]
        self.assertEqual(self.cli("scenario", "cancel", rid2, "--expected-revision", str(rev2 - 1), ok=False)["code"], "conflict")
        self.cli("scenario", "cancel", rid2, "--expected-revision", str(rev2))


if __name__ == "__main__":
    unittest.main()
