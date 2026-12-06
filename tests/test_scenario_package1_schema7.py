"""Package 1 acceptance & mutation-killing tests: Schema 8 DDL, v6/v7->v8 migration/restore (T-01, T-02),
missing-UUID provisioning guard (F-06/A-06), zero-orphan run/feedback storage, and scoped golden cases (A-12).
"""
from contextlib import closing, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from artifact_legacy_fixture import previous_artifact_layout
from cli_environment import cli_environment
from richi import artifact_backup, artifact_workspace as workspace, graph, memory, rules, scenario_eval, scenario_review, scenario_runs, scenarios


def _init_git_repo(repo: Path):
    repo.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(repo.parent),
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    subprocess.run(["git", "init"], cwd=repo, env=env, check=True, capture_output=True)
    (repo / "src").mkdir(exist_ok=True)
    (repo / "src" / "app.py").write_text("def handler(x):\n    return x + 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, env=env, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, env=env, check=True, capture_output=True)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, check=True, capture_output=True, text=True).stdout.strip()
    return sha


class Package1Schema7AndMigrationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = cli_environment(self.root)
        environment = patch.dict(os.environ, env, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.parser = memory.parser()
        self.db = self.root / "memory.sqlite3"

    def run_cli(self, *args, db=None, ok=True, stdin_text=None):
        target_db = db or self.db
        argv = ["--compact-json", "--db", str(target_db), *map(str, args)]
        out, err = io.StringIO(), io.StringIO()
        stdin_stream = io.StringIO(stdin_text or "")
        with patch("sys.stdin", stdin_stream), redirect_stdout(out), redirect_stderr(err):
            code = memory.main(argv)
        raw = out.getvalue() if code == 0 else err.getvalue()
        if ok:
            self.assertEqual(code, 0, f"CLI failed ({code}): {raw}")
        else:
            self.assertNotEqual(code, 0, f"CLI unexpectedly succeeded: {raw}")
        return json.loads(raw)

    def _downgrade_store_to_schema(self, db_path: Path, version: int):
        with closing(memory.connect(db_path)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, version)

    def test_t01_live_schema8_artifact_commands_on_unmigrated_schema7_and_schema6_db(self):
        """T-01: Without mocking memory.SCHEMA (stays 8), artifact reads+writes work on user_version=7 and reads+backup on user_version=6."""
        self.assertEqual(memory.SCHEMA, 8)
        self.run_cli("init")
        self.run_cli("project", "add", str(self.root), "--id", "svc")
        doc = self.root / "spec.txt"
        doc.write_text("v1-body", encoding="utf-8")
        v1 = self.run_cli(
            "artifact", "put", str(doc), "--base", "0", "--id", "design-doc",
            "--title", "Design", "--type", "report", "--request-id", "req-v7-1", "--project", "svc",
        )
        self._downgrade_store_to_schema(self.db, 7)

        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 7)

        # Live SCHEMA=8 runtime executes read & write artifact operations on schema 7 without forcing migration
        listed = self.run_cli("artifact", "list", "--project", "svc")
        self.assertEqual(len(listed["rows"]), 1)
        self.assertEqual(self.run_cli("artifact", "cat", v1["files"][0]["uri"])["text"], "v1-body")

        doc.write_text("v2-body", encoding="utf-8")
        v2 = self.run_cli(
            "artifact", "put", str(doc), "--base", v1["version_uid"], "--id", "design-doc",
            "--request-id", "req-v7-2", "--project", "svc",
        )
        self.assertEqual(self.run_cli("artifact", "cat", v2["files"][0]["uri"])["text"], "v2-body")
        verified = self.run_cli("artifact", "verify")
        self.assertEqual(verified["status"], "ok")

        bundle_v7 = self.root / "bundle-v7"
        bk = self.run_cli("artifact", "backup", "--output", str(bundle_v7))
        self.assertEqual(bk["status"], "created")
        manifest = json.loads((bundle_v7 / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["database_schema"], 7)

        # Store remains at schema 7, and scenario run fails closed with migration_required
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 7)
        err = self.run_cli("scenario", "run", "release-notes", "--input", "version=v1.0.0", ok=False)
        self.assertEqual(err["code"], "migration_required")

        # Schema 6 also supports read + backup under live SCHEMA=8
        self._downgrade_store_to_schema(self.db, 6)
        self.assertEqual(self.run_cli("artifact", "cat", v2["files"][0]["uri"])["text"], "v2-body")
        bundle_v6 = self.root / "bundle-v6"
        self.assertEqual(self.run_cli("artifact", "backup", "--output", str(bundle_v6))["status"], "created")
        self.assertEqual(json.loads((bundle_v6 / "manifest.json").read_text(encoding="utf-8"))["database_schema"], 6)

    def _displace_db(self, name: str):
        with closing(memory.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE").fetchone()
        for suffix in ("", "-wal", "-shm", "-journal"):
            old = Path(str(self.db) + suffix)
            if old.exists():
                old.rename(self.root / (name + suffix))

    def test_t02_v6_and_v7_bundle_restore_backfills_scenario_log_and_resumes_interrupted_restore(self):
        """T-02a & T-02b: Restoring a schema 6/7 bundle upgrades to schema 8, backfills scenario-log:*, and handles interrupted v6 restore."""
        self.run_cli("init")
        self.run_cli("project", "add", str(self.root), "--id", "svc")
        doc = self.root / "note.txt"
        doc.write_text("hello-v6-bundle", encoding="utf-8")
        art = self.run_cli(
            "artifact", "put", str(doc), "--base", "0", "--id", "note-art",
            "--title", "Note", "--type", "report", "--request-id", "req-t02", "--project", "svc",
        )
        self._downgrade_store_to_schema(self.db, 6)

        # Author a scenario definition on schema 6 -> writes scenario-log:* into metadata
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "v6-authored",
            "title": "V6 Authored",
            "steps": [{"id": "s1", "type": "condition", "title": "C", "needs": [], "params": {"expr": "true"}}],
        }
        self.run_cli(
            "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "global", "definition": defn}),
        )
        with closing(sqlite3.connect(self.db)) as conn:
            pre_meta_logs = conn.execute("SELECT count(*) FROM metadata WHERE key LIKE 'scenario-log:%'").fetchone()[0]
            self.assertEqual(pre_meta_logs, 1)

        bundle = self.root / "v6-bundle"
        self.run_cli("artifact", "backup", "--output", str(bundle))

        # Displace registered DB and restore v6 bundle under live SCHEMA=8 -> upgrades to 8 and backfills scenario_events!
        self._displace_db("displaced-1.sqlite3")
        res = self.run_cli("artifact", "restore", str(bundle))
        self.assertEqual(res["status"], "restored")
        self.assertIsNone(res.get("next_command"))
        self.assertEqual(self.run_cli("check")["schema_version"], 8)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 8)
            rem_logs = conn.execute("SELECT count(*) FROM metadata WHERE key LIKE 'scenario-log:%'").fetchone()[0]
            self.assertEqual(rem_logs, 0)
            ev_count = conn.execute(
                "SELECT count(*) FROM scenario_events WHERE scenario_id = 'v6-authored' AND action = 'scenario_created'"
            ).fetchone()[0]
            self.assertEqual(ev_count, 1)
        self.assertEqual(self.run_cli("artifact", "cat", art["files"][0]["uri"])["text"], "hello-v6-bundle")

        # T-02b: Simulate a schema-6 writer interrupted before finish(), then resumed by SCHEMA=8 runtime
        self._displace_db("displaced-2.sqlite3")
        with patch.object(memory, "SCHEMA", 6), patch.object(artifact_backup, "finish", side_effect=InterruptedError):
            err = self.run_cli("artifact", "restore", str(bundle), ok=False)
        attempt_uuid = err["attempt_uuid"]
        resumed = self.run_cli("artifact", "restore", "--resume-pending", attempt_uuid)
        self.assertEqual(resumed["status"], "restored")
        self.assertEqual(resumed["schema_version"], 6)
        self.assertEqual(resumed["next_command"], "richi migrate")
        # T-02b replay path (artifact_backup.py phase == 'done'): replaying the same restore while DB is v6 still reports schema 6 + migrate!
        replayed = self.run_cli("artifact", "restore", str(bundle))
        self.assertEqual(replayed["status"], "replayed")
        self.assertEqual(replayed["schema_version"], 6)
        self.assertEqual(replayed["next_command"], "richi migrate")
        mig = self.run_cli("migrate")
        self.assertEqual(mig["schema_version"], 8)
        log_entries = self.run_cli("scenario", "log", "--id", "v6-authored")["entries"]
        self.assertEqual(len(log_entries), 1)
        self.assertEqual(log_entries[0]["action"], "scenario_created")

    def test_f06_a06_provision_rejects_missing_uuid_on_v6_and_v4_draft_without_backup(self):
        """F-06 & A-06: Missing artifact_store_uuid on schema 6 or schema 4 artifact-draft fails before backup with workspace_mismatch."""
        # Case 1: Schema 6 database missing artifact_store_uuid
        v6_bad = self.root / "corrupt-v6.sqlite3"
        self.run_cli("init", db=v6_bad)
        self._downgrade_store_to_schema(v6_bad, 6)
        with closing(sqlite3.connect(v6_bad)) as conn:
            conn.execute("DELETE FROM metadata WHERE key = 'artifact_store_uuid'")
            conn.commit()
        err_v6 = self.run_cli("migrate", db=v6_bad, ok=False)
        self.assertEqual(err_v6["code"], "workspace_mismatch")
        self.assertFalse((self.root / "backups").exists() and any((self.root / "backups").iterdir()))

        # Case 2: Schema 4 artifact-draft database missing artifact_store_uuid (is_artifact_draft() is False!)
        v4_bad = self.root / "corrupt-v4-draft.sqlite3"
        self.run_cli("init", db=v4_bad)
        self._downgrade_store_to_schema(v4_bad, 4)
        with closing(sqlite3.connect(v4_bad)) as conn:
            conn.execute("DELETE FROM metadata WHERE key = 'artifact_store_uuid'")
            conn.commit()
            self.assertFalse(graph.is_artifact_draft(conn))
        err_v4_cli = self.run_cli("migrate", db=v4_bad, ok=False)
        self.assertIn("Unrecognized schema 4 layout", err_v4_cli["error"])
        self.assertFalse((self.root / "backups").exists() and any((self.root / "backups").iterdir()))
        # Direct provision() call on schema 4 artifact-draft without UUID also fails closed with workspace_mismatch
        from richi_launcher.config import resolve_settings
        with closing(memory.connect(v4_bad)) as conn:
            with self.assertRaises(workspace.ArtifactError) as caught_v4:
                workspace.provision(resolve_settings(db=str(v4_bad)), conn, "migrate", memory)
        self.assertEqual(caught_v4.exception.code, "workspace_mismatch")

        # Case 3: graph.migrate preserves exc.code and exc.details when snapshot check fails after backup
        v6_snap = self.root / "snap-err.sqlite3"
        self.run_cli("init", db=v6_snap)
        self._downgrade_store_to_schema(v6_snap, 6)
        boom = workspace.ArtifactError("workspace_mismatch", "simulated post-backup check failure", extra_hint="preserved-hint", error="do-not-clobber")
        with closing(memory.connect(v6_snap)) as conn:
            with patch.object(graph, "_check_migration_snapshot", side_effect=boom):
                with self.assertRaises(memory.MemoryError) as caught:
                    graph.migrate(conn, v6_snap, memory)
        self.assertEqual(caught.exception.code, "workspace_mismatch")
        self.assertEqual(caught.exception.details, {"extra_hint": "preserved-hint"})
        self.assertIn("Migration failed and was rolled back", str(caught.exception))

        # Case 4 (M5b): Failed v6->v8 migration with pending registry record preserves committed UUID reservation,
        # whereas failed v3->v8 migration discards uncommitted reservation!
        v6_pending = self.root / "v6-pending.sqlite3"
        self.run_cli("init", db=v6_pending)
        self._downgrade_store_to_schema(v6_pending, 6)
        recs = workspace.registry()
        v6_key, v6_rec = workspace.entry(resolve_settings(db=str(v6_pending)), recs)
        v6_rec["state"] = "pending"
        recs[v6_key] = v6_rec
        workspace.persist(recs)
        with patch.object(graph, "_check_migration_snapshot", side_effect=boom):
            self.run_cli("migrate", db=v6_pending, ok=False)
        self.assertIn(v6_key, workspace.registry())

        v3_fail = self.root / "v3-fail.sqlite3"
        with closing(sqlite3.connect(v3_fail)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text(encoding="utf-8"))
            memory.execute_script(conn, (memory.BASE / "graph_schema.sql").read_text(encoding="utf-8").replace(", 'artifact'", ""))
            conn.execute("INSERT INTO metadata(key, value) VALUES ('search_backend', 'scan')")
            conn.execute("PRAGMA user_version = 3")
            conn.commit()
        with patch.object(graph, "_check_migration_snapshot", side_effect=boom):
            self.run_cli("migrate", db=v3_fail, ok=False)
        v3_key, _ = workspace.entry(resolve_settings(db=str(v3_fail)), workspace.registry())
        self.assertNotIn(v3_key, workspace.registry())

    def test_schema7_zero_metadata_orphans_feedback_cas_isolation_and_trusted_schema_off(self):
        """Stage 10 DDL invariants: zero metadata orphans, feedback_json isolated from revision/updated_at, trusted_schema=OFF valid."""
        repo = self.root / "repo"
        sha = _init_git_repo(repo)
        self.run_cli("init")
        self.run_cli("project", "add", str(repo), "--id", "svc")

        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "rev-ddl-check",
            "title": "Review DDL Check",
            "tags": ["review"],
            "steps": [
                {
                    "id": "scan",
                    "type": "instruction",
                    "title": "Scan",
                    "needs": [],
                    "params": {"text": "Inspect src/app.py"},
                    "outputs": {"data": {"findings": {"type": "list", "required": True}}},
                },
                {
                    "id": "followup",
                    "type": "instruction",
                    "title": "Followup",
                    "needs": ["scan"],
                    "params": {"text": "Follow up"},
                },
            ],
        }
        self.run_cli(
            "--project-path", str(repo), "scenario", "apply", "--json", "-",
            stdin_text=json.dumps({"action": "add", "scope": "project", "project": "svc", "definition": defn}),
        )
        with patch.dict(os.environ, {"RICHI_CHAT_ID": "claude:pkg1-chat"}):
            r_prod = self.run_cli("--project-path", str(repo), "scenario", "run", "rev-ddl-check", "--project", "svc")["run_id"]
            self.run_cli("scenario", "claim", r_prod, "scan", "--agent", "claude")
            rep_payload = {
                "status": "done",
                "summary": "Found issue",
                "data": {"findings": [{"file": "src/app.py", "line": 2, "severity": "P1", "title": "Off by one"}]},
            }
            self.run_cli("--project-path", str(repo), "scenario", "report", r_prod, "scan", "--json", "-", stdin_text=json.dumps(rep_payload))

            # Claim followup and record revision & updated_at before feedback
            self.run_cli("scenario", "claim", r_prod, "followup", "--agent", "claude")
            st_before = self.run_cli("scenario", "status", r_prod, "--findings")
            fid = st_before["findings"][0]["finding_id"]
            rev_before = st_before["revision"]
            upd_before = st_before["updated_at"]

            # Record feedback: MUST NOT modify revision or updated_at, and MUST NOT write scenario-feedback:* in metadata
            fb_res = self.run_cli(
                "--project-path", str(repo),
                "scenario", "feedback", r_prod, "--finding", fid, "--verdict", "actionable_bug", "--resolution", "fixed",
            )
            self.assertEqual(fb_res["status"], "recorded")
            st_after = self.run_cli("scenario", "status", r_prod, "--findings")
            self.assertEqual(st_after["revision"], rev_before)
            self.assertEqual(st_after["updated_at"], upd_before)
            self.assertEqual(st_after["findings"][0]["verdict"], "actionable_bug")

            # Concurrent report_step with expected_revision == rev_before succeeds without spurious CAS conflict!
            with closing(memory.connect(self.db)) as conn:
                with memory.transaction(conn):
                    rep2 = scenario_runs.report_step(
                        conn, memory, self.db, r_prod, "followup",
                        {"status": "done", "summary": "Done"},
                        expected_revision=rev_before,
                    )
            self.assertEqual(rep2["status"], "accepted")

            # Fork run -> parent_run_id ON DELETE SET NULL, zero scenario-run-meta:* or scenario-feedback:* in metadata
            fork_res = self.run_cli("--project-path", str(repo), "scenario", "fork", r_prod, "--from", "followup")
            r_fork = fork_res["run_id"]
            self.assertEqual(fork_res["parent_run_id"], r_prod)

        # Raw sqlite3.connect without row_factory still decodes run_meta cleanly
        with closing(sqlite3.connect(self.db)) as raw_conn:
            raw_meta = scenario_runs.get_run_meta(raw_conn, r_fork)
            self.assertEqual(raw_meta["parent_run_id"], r_prod)
            self.assertEqual(raw_meta["fork_from"], "followup")

        with closing(memory.connect(self.db)) as conn:
            # Partial set_run_meta preserves existing lineage columns, rejects unknown parent_run_id, and {} resets cleanly
            with memory.transaction(conn):
                scenario_runs.set_run_meta(conn, r_fork, {"custom_tag": "preserved"})
            merged_meta = scenario_runs.get_run_meta(conn, r_fork)
            self.assertEqual(merged_meta["parent_run_id"], r_prod)
            self.assertEqual(merged_meta["fork_from"], "followup")
            self.assertEqual(merged_meta["custom_tag"], "preserved")
            with self.assertRaises(ValueError):
                with memory.transaction(conn):
                    scenario_runs.set_run_meta(conn, r_fork, {"parent_run_id": "run-does-not-exist"})

            orphan_meta = conn.execute(
                "SELECT count(*) FROM metadata WHERE key LIKE 'scenario-run-meta:%' OR key LIKE 'scenario-feedback:%'"
            ).fetchone()[0]
            self.assertEqual(orphan_meta, 0)

            # Validate DB under PRAGMA trusted_schema=OFF via artifact_backup.validate_db
            store_uuid = workspace.metadata(conn, "artifact_store_uuid")
            conn.execute("PRAGMA trusted_schema=OFF")
            try:
                artifact_backup.validate_db(conn, store_uuid, memory, expected_schema=8, check_contents=True)
            finally:
                conn.execute("PRAGMA trusted_schema=ON")

            # CHECK (json_valid(...)) enforced on JSON columns
            with self.assertRaises(sqlite3.IntegrityError):
                with memory.transaction(conn):
                    conn.execute("UPDATE scenario_runs SET meta_json = 'not-json' WHERE id = ?", (r_prod,))
            with self.assertRaises(sqlite3.IntegrityError):
                with memory.transaction(conn):
                    conn.execute("UPDATE scenario_runs SET feedback_json = 'not-json' WHERE id = ?", (r_prod,))
            with self.assertRaises(sqlite3.IntegrityError):
                with memory.transaction(conn):
                    conn.execute("UPDATE scenario_steps SET baseline_fingerprints_json = '{bad' WHERE run_id = ?", (r_fork,))

            # Deleting parent run cascades its steps, sets child parent_run_id=NULL while keeping fork_from, and preserves scenario_events
            with memory.transaction(conn):
                conn.execute("DELETE FROM scenario_runs WHERE id = ?", (r_prod,))
            self.assertEqual(conn.execute("SELECT count(*) FROM scenario_steps WHERE run_id = ?", (r_prod,)).fetchone()[0], 0)
            child_row = conn.execute("SELECT parent_run_id, fork_from FROM scenario_runs WHERE id = ?", (r_fork,)).fetchone()
            self.assertIsNone(child_row["parent_run_id"])
            self.assertEqual(child_row["fork_from"], "followup")
            fb_events = conn.execute(
                "SELECT count(*) FROM scenario_events WHERE run_id = ? AND action = 'finding_feedback'", (r_prod,)
            ).fetchone()[0]
            self.assertEqual(fb_events, 1)

    def test_a12_golden_cases_multi_project_and_global_scope_isolation(self):
        """A-12: Same case_id coexists in global, proj-a, and proj-b without collision; remove is fail-closed."""
        repo_a = self.root / "repo-a"
        repo_b = self.root / "repo-b"
        sha_a = _init_git_repo(repo_a)
        sha_b = _init_git_repo(repo_b)
        self.run_cli("init")
        self.run_cli("project", "add", str(repo_a), "--id", "proj-a")
        self.run_cli("project", "add", str(repo_b), "--id", "proj-b")

        def _case(title, sha, proj=..., cid="shared-id", bug_id="b1"):
            obj = {
                "id": cid,
                "title": title,
                "base_rev": sha,
                "head_rev": sha,
                "expected_bugs": [{"id": bug_id, "file": "src/app.py", "line_range": [1, 2]}],
            }
            if proj is not ...:
                obj["project_id"] = proj
            return obj

        # P1-ARCH-01: Explicit "project_id": null in JSON must fail closed when combined with --project-path or --project without --global
        self.assertEqual(
            self.run_cli(
                "--project-path", str(repo_a), "scenario", "golden", "add", "--json", "-",
                stdin_text=json.dumps(_case("Null Leak", sha_a, proj=None, cid="exp-null")), ok=False,
            )["code"],
            "project_mismatch",
        )
        self.assertEqual(
            self.run_cli(
                "scenario", "golden", "add", "--project", "proj-a", "--json", "-",
                stdin_text=json.dumps(_case("Null Leak", sha_a, proj=None, cid="exp-null")), ok=False,
            )["code"],
            "project_mismatch",
        )

        # P1-ARCH-02: Scoped key wins over lexicographically earlier legacy flat key in list & get, and remove cleans both
        with closing(memory.connect(self.db)) as conn:
            with memory.transaction(conn):
                conn.execute(
                    "INSERT INTO metadata(key, value) VALUES (?, ?)",
                    ("scenario-golden:aaa-case", json.dumps({
                        "id": "aaa-case", "title": "STALE LEGACY", "project_id": "proj-a",
                        "base_rev": sha_a, "head_rev": sha_a,
                        "expected_bugs": [{"id": "b1", "file": "src/app.py", "line_range": [1, 2]}], "known_traps": [],
                    })),
                )
                conn.execute(
                    "INSERT INTO metadata(key, value) VALUES (?, ?)",
                    ("scenario-golden:project:6:proj-a:aaa-case", json.dumps({
                        "id": "aaa-case", "title": "FRESH SCOPED", "project_id": "proj-a",
                        "base_rev": sha_a, "head_rev": sha_a,
                        "expected_bugs": [{"id": "b1", "file": "src/app.py", "line_range": [1, 2]}], "known_traps": [],
                    })),
                )
        self.assertEqual(
            [c["title"] for c in self.run_cli("scenario", "golden", "list", "--project", "proj-a")["cases"]],
            ["FRESH SCOPED"],
        )
        self.run_cli("scenario", "golden", "remove", "aaa-case", "--project", "proj-a")
        self.assertEqual(self.run_cli("scenario", "golden", "list", "--project", "proj-a")["cases"], [])

        # Coexistence of global:shared-id, proj-a:shared-id, and proj-b:shared-id
        self.run_cli("scenario", "golden", "add", "--global", "--json", "-", stdin_text=json.dumps(_case("Global Title", sha_a, bug_id="b-glob")))
        self.run_cli("--project-path", str(repo_a), "scenario", "golden", "add", "--json", "-", stdin_text=json.dumps(_case("Proj A Title", sha_a, "proj-a", bug_id="b-pa")))
        self.run_cli("scenario", "golden", "add", "--project", "proj-b", "--json", "-", stdin_text=json.dumps(_case("Proj B Title", sha_b, bug_id="b-pb")))

        all_cases = self.run_cli("scenario", "golden", "list")["cases"]
        self.assertEqual(len(all_cases), 3)
        self.assertEqual([c["title"] for c in self.run_cli("scenario", "golden", "list", "--global")["cases"]], ["Global Title"])
        self.assertEqual([c["title"] for c in self.run_cli("scenario", "golden", "list", "--project", "proj-a")["cases"]], ["Proj A Title"])
        self.assertEqual([c["title"] for c in self.run_cli("scenario", "golden", "list", "--project", "proj-b")["cases"]], ["Proj B Title"])

        # P1-CRIT-03: While global + project cases coexist, unscoped remove AND unscoped eval refuse fail-closed!
        self.assertEqual(self.run_cli("scenario", "golden", "remove", "shared-id", ok=False)["code"], "project_mismatch")
        self.assertEqual(self.run_cli("scenario", "eval", "pre-commit-review", "--case", "shared-id", ok=False)["code"], "project_mismatch")

        # P1-CRIT-01 & P1-CRIT-02: Explicit --global vs --project eval runs (even in the same repo_a checkout!) and cross-scope score/compare-run isolation
        r_glob = self.run_cli("--project-path", str(repo_a), "scenario", "eval", "pre-commit-review", "--case", "shared-id", "--global")["run_id"]
        r_pa = self.run_cli("--project-path", str(repo_a), "scenario", "eval", "pre-commit-review", "--case", "shared-id", "--project", "proj-a")["run_id"]
        sc_pa = self.run_cli("scenario", "eval", "pre-commit-review", "--case", "shared-id", "--score", r_pa, "--project", "proj-a")
        self.assertEqual(sc_pa["case_title"], "Proj A Title")
        self.assertEqual(
            self.run_cli("scenario", "eval", "--case", "shared-id", "--score", r_pa, "--project", "proj-b", ok=False)["code"],
            "project_mismatch",
        )
        self.assertEqual(
            self.run_cli("scenario", "eval", "--case", "shared-id", "--score", r_glob, "--compare-run", r_pa, "--global", ok=False)["code"],
            "project_mismatch",
        )
        self.assertEqual(
            self.run_cli("scenario", "eval", "--case", "shared-id", "--score", r_pa, "--compare-run", r_glob, "--project", "proj-a", ok=False)["code"],
            "project_mismatch",
        )

        # P1-CRIT-02b: Run evaluated on global case with --project proj-b keeps scoring against global case even after proj-b adds same ID
        self.run_cli("scenario", "golden", "add", "--global", "--json", "-", stdin_text=json.dumps(_case("Global Only First", sha_b, cid="shadow-later", bug_id="b-orig-glob")))
        r_glob_on_b = self.run_cli("--project-path", str(repo_b), "scenario", "eval", "pre-commit-review", "--case", "shadow-later", "--project", "proj-b")["run_id"]
        self.run_cli("scenario", "golden", "add", "--project", "proj-b", "--json", "-", stdin_text=json.dumps(_case("Proj B Shadow", sha_b, "proj-b", cid="shadow-later", bug_id="b-new-projb")))
        sc_preserved = self.run_cli("scenario", "eval", "--case", "shadow-later", "--score", r_glob_on_b)
        self.assertEqual(sc_preserved["case_title"], "Global Only First")
        self.assertEqual(
            self.run_cli("scenario", "eval", "--case", "shadow-later", "--score", r_glob_on_b, "--project", "proj-b", ok=False)["code"],
            "project_mismatch",
        )
        self.run_cli("scenario", "golden", "remove", "shadow-later", "--global")
        self.run_cli("scenario", "golden", "remove", "shadow-later", "--project", "proj-b")

        # Removing global leaves proj-a and proj-b intact; subsequent unscoped remove refuses to touch project cases!
        self.run_cli("scenario", "golden", "remove", "shared-id", "--global")
        self.assertEqual(len(self.run_cli("scenario", "golden", "list")["cases"]), 2)
        err_unscoped_rm = self.run_cli("scenario", "golden", "remove", "shared-id", ok=False)
        self.assertEqual(err_unscoped_rm["code"], "project_mismatch")

        # Ambiguous unscoped eval lookup refuses when 2 projects define shared-id
        err_ambig = self.run_cli("scenario", "eval", "pre-commit-review", "--case", "shared-id", ok=False)
        self.assertEqual(err_ambig["code"], "project_mismatch")

        # Explicit --project removes only proj-a, leaving proj-b intact; when only global exists, unscoped remove works
        self.run_cli("scenario", "golden", "remove", "shared-id", "--project", "proj-a")
        rem = self.run_cli("scenario", "golden", "list")["cases"]
        self.assertEqual([(c["project_id"], c["title"]) for c in rem], [("proj-b", "Proj B Title")])
        self.run_cli("scenario", "golden", "add", "--global", "--json", "-", stdin_text=json.dumps(_case("Solo Global", sha_a, cid="solo-glob")))
        self.assertEqual(self.run_cli("scenario", "golden", "remove", "solo-glob")["status"], "removed")


if __name__ == "__main__":
    unittest.main()
