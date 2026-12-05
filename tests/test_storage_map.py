"""HTTP boundary, workspace isolation, edit authorization and UI logic for the Storage tab."""

import io
import json
import os
from email.message import Message
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

try:
    from cli_environment import cli_environment
except ModuleNotFoundError:
    from tests.cli_environment import cli_environment
from richi import artifact_objects, artifact_workspace, map_access, memory, serve, serve_artifacts
from richi_launcher import config as launcher_config, workspaces


STORAGE_JS = serve.BASE / "storage-panel.js"
MAP_HTML = serve.BASE / "map.html"
PURE_BEGIN = "  // storage-pure: begin."
PURE_END = "  // storage-pure: end."


class StorageMapHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="richi-storage-map-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = patch.dict(os.environ, cli_environment(self.root), clear=True)
        env.start()
        self.addCleanup(env.stop)

        self.parser = memory.parser()
        self.alpha = self._create_workspace("alpha", p95=8.4)
        self.beta = self._create_workspace("beta", p95=99.9)

        self.handler = serve.handler_for(
            self.alpha.database,
            config_file=self.alpha.config_file,
            workspace="alpha",
            store=["--workspace", "alpha"],
            settings=self.alpha.settings,
        )
        self.origin = "http://127.0.0.1:19877"
        self.secret = map_access.redeem(self.alpha.database, map_access.issue_ticket(self.alpha.database))

    def _create_workspace(self, name, *, p95):
        created = workspaces.create_workspace(name)
        settings = launcher_config.resolve_settings(workspace=name)
        assert Path(created["database"]).resolve() == settings.database.resolve()
        repo = self.root / f"repo-{name}"
        other = self.root / f"other-{name}"
        repo.mkdir()
        other.mkdir()
        self._cli(settings, "init")
        self._sqlwrite(settings, "project", {"id": "search", "name": "Search", "repo_path": str(repo)})
        self._sqlwrite(settings, "project", {"id": "other", "name": "Other", "repo_path": str(other)})
        for task_id, title in (("task:compare", "Compare indexes"), ("task:regression", "Check regression")):
            self._sqlwrite(
                settings,
                "entry",
                {
                    "id": task_id,
                    "kind": "task",
                    "project_ids": ["search"],
                    "title": title,
                    "summary": f"Summary for {title}",
                    "knowledge_state": "confirmed",
                },
            )

        data_dir = self.root / f"src-{name}"
        data_dir.mkdir()
        (data_dir / "metrics.json").write_text(json.dumps({"p95_ms": p95}) + "\n", encoding="utf-8")
        (data_dir / "run.log").write_text("warmup=20\n" * 120, encoding="utf-8")
        v1 = self._cli(
            settings,
            "artifact",
            "put",
            data_dir,
            "--id",
            "bench",
            "--base",
            "0",
            "--type",
            "benchmark",
            "--title",
            "Замеры индексов",
            "--project",
            "search",
            "--task",
            "task:compare",
            "--entry-path",
            "metrics.json",
            "--request-id",
            f"req-{name}-bench-1",
        )
        # Task regression uses exact v1 before v2 is published.
        self._cli(
            settings,
            "artifact",
            "link",
            v1["version_uri"],
            "--project",
            "search",
            "--task",
            "task:regression",
            "--role",
            "used",
        )
        # Publish v2 of bench in task:compare.
        (data_dir / "metrics.json").write_text(json.dumps({"p95_ms": round(p95 - 0.5, 2)}) + "\n", encoding="utf-8")
        v2 = self._cli(
            settings,
            "artifact",
            "put",
            data_dir,
            "--id",
            "bench",
            "--base",
            v1["version_uid"],
            "--project",
            "search",
            "--task",
            "task:compare",
            "--entry-path",
            "metrics.json",
            "--request-id",
            f"req-{name}-bench-2",
        )

        # Publish report v1 citing bench v1/metrics.json, then report v2 with identical bytes citing bench v2/metrics.json.
        report_file = self.root / f"report-{name}.md"
        report_file.write_text("# Итоговый отчёт\n\nЗадержка на p95 укладывается в бюджет 10 мс.\n", encoding="utf-8")
        rep_v1 = self._cli(
            settings,
            "artifact",
            "put",
            report_file,
            "--id",
            "report",
            "--base",
            "0",
            "--type",
            "report",
            "--title",
            "Отчёт о сравнении индексов",
            "--project",
            "search",
            "--task",
            "task:compare",
            "--uses",
            report_file.name,
            f"{v1['version_uri']}/metrics.json",
            "--request-id",
            f"req-{name}-rep-1",
        )
        rep_v2 = self._cli(
            settings,
            "artifact",
            "put",
            report_file,
            "--id",
            "report",
            "--base",
            rep_v1["version_uid"],
            "--project",
            "search",
            "--task",
            "task:compare",
            "--uses",
            report_file.name,
            f"{v2['version_uri']}/metrics.json",
            "--request-id",
            f"req-{name}-rep-2",
        )
        # General methodology card without producing task.
        guide_file = self.root / f"guide-{name}.md"
        guide_file.write_text("# Методика p95\n", encoding="utf-8")
        self._cli(
            settings,
            "artifact",
            "put",
            guide_file,
            "--id",
            "methodology",
            "--base",
            "0",
            "--type",
            "guide",
            "--title",
            "Методика замера p95",
            "--project",
            "search",
            "--request-id",
            f"req-{name}-guide-1",
        )
        return SimpleNamespace(
            settings=settings,
            database=settings.database,
            config_file=settings.config_file,
            bench_v1=v1["version_uri"],
            bench_v2=v2["version_uri"],
            rep_v1=rep_v1["version_uri"],
            rep_v2=rep_v2["version_uri"],
            report_name=report_file.name,
        )

    def _cli(self, settings, *args):
        parsed = self.parser.parse_args(
            ["--config", str(settings.config_file), "--db", str(settings.database), *map(str, args)]
        )
        return memory.run(parsed, self.parser)

    def _sqlwrite(self, settings, kind, payload):
        tmp = self.root / f"payload-{kind}.json"
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        return self._cli(settings, kind, "upsert" if kind == "project" else "put", "--json", tmp)

    def request(
        self,
        method,
        path,
        body=None,
        *,
        key="",
        origin=None,
        host="127.0.0.1:19877",
        raw_response=False,
        store_key=None,
        closing=None,
    ):
        page = object.__new__(self.handler)
        page.command = method
        page.path = path
        page.server = SimpleNamespace(server_address=("127.0.0.1", 19877), closing=closing)
        page.headers = Message()
        page.headers["Host"] = host
        if origin is not False:
            page.headers["Origin"] = self.origin if origin is None else origin
        if key:
            page.headers[map_access.HEADER] = key
        if store_key is not None:
            page.headers[serve_artifacts.STORE_HEADER] = store_key
        raw = b"" if body is None else json.dumps(body).encode("utf-8")
        if method == "POST":
            page.headers["Content-Type"] = "application/json"
            page.headers["Content-Length"] = str(len(raw))
        page.rfile = io.BytesIO(raw)
        page.wfile = io.BytesIO()
        status_holder = []
        resp_headers = {}
        page.send_response = status_holder.append
        page.send_header = lambda k, v: resp_headers.__setitem__(k, v)
        page.end_headers = lambda: None
        (page.do_GET if method == "GET" else page.do_POST)()
        code = status_holder[0]
        payload = page.wfile.getvalue()
        if raw_response:
            return code, resp_headers, payload
        return code, json.loads(payload.decode("utf-8"))

    def test_static_assets_and_loopback_origin_guard(self):
        for asset, mime in (("/storage-panel.css", "text/css"), ("/storage-panel.js", "text/javascript")):
            code, headers, content = self.request("GET", asset, raw_response=True)
            self.assertEqual(code, 200)
            self.assertIn(mime, headers["Content-Type"])
            self.assertEqual(headers["X-Frame-Options"], "DENY")
            self.assertIn("form-action 'none'", headers["Content-Security-Policy"])
            self.assertGreater(len(content), 100)
        self.assertEqual(self.request("GET", "/api/storage/overview", host="evil.example:19877")[0], 403)
        self.assertEqual(self.request("GET", "/api/storage/overview", origin="http://evil.example")[0], 403)

    def test_overview_catalog_isolation_and_historical_task_versions(self):
        code, ov_ro = self.request("GET", "/api/storage/overview?deep=1")
        self.assertEqual(code, 200)
        self.assertFalse(ov_ro["editing"])
        self.assertEqual(ov_ro["store_status"], "ready")
        self.assertEqual(ov_ro["schema_version"], 7)
        self.assertEqual(ov_ro["counts"], {"cards": 3, "versions": 5})
        self.assertGreater(ov_ro["storage_stats"]["artifact_objects"]["logical_bytes"], 0)
        self.assertIn("artifact_objects", ov_ro["storage_stats"]["files"]["areas"])

        code, ov_ed = self.request("GET", "/api/storage/overview", key=self.secret)
        self.assertEqual(code, 200)
        self.assertTrue(ov_ed["editing"])
        self.assertFalse(ov_ro["writable"])
        self.assertTrue(ov_ed["writable"])
        self.assertTrue(ov_ed["task_corrections_available"])
        self.assertTrue(ov_ed["verify_available"])
        self.assertTrue(ov_ed["repack_available"])
        self.assertTrue(ov_ed["optimize_available"])
        self.assertEqual(ov_ed["agent_workspace"], "alpha")
        self.assertTrue(ov_ed["store_key"])

        # General scope returns only methodology (no producer task).
        code, gen_list = self.request("GET", "/api/artifacts/list?project=search&general=1")
        self.assertEqual(code, 200)
        self.assertEqual([r["artifact_id"] for r in gen_list["rows"]], ["methodology"])

        # Task regression still points to bench v1 even though bench v2 exists!
        code, reg_list = self.request("GET", "/api/artifacts/list?project=search&task=task:regression")
        self.assertEqual(code, 200)
        self.assertEqual(len(reg_list["rows"]), 1)
        row = reg_list["rows"][0]
        self.assertEqual((row["artifact_id"], row["version"], row["roles"]), ("bench", 1, ["used"]))
        self.assertEqual(row["matched_version_uri"], self.alpha.bench_v1)
        self.assertEqual(row["latest_version_uri"], self.alpha.bench_v2)

        # Exact count endpoint.
        code, counted = self.request("GET", "/api/artifacts/list?project=search&count=1")
        self.assertEqual((code, counted["count"], counted["unit"]), (200, 3, "cards"))
        code, project_page = self.request("GET", "/api/project?project=search")
        self.assertEqual((code, project_page["artifact_count"]), (200, counted["count"]))

        # Suggest prefix finds metrics.json and Russian title prefix.
        code, sug = self.request("GET", "/api/artifacts/suggest?project=search&prefix=metr")
        self.assertEqual(code, 200)
        self.assertTrue(any(s["kind"] == "file" and s["path"] == "metrics.json" for s in sug["suggestions"]))

        # Cross-workspace isolation: beta URI is rejected by alpha's map.
        code, err = self.request("GET", f"/api/artifacts/show?uri={self.beta.bench_v1}")
        self.assertEqual((code, err["code"]), (409, "workspace_mismatch"))

        # Alpha content returns 8.4, never beta's 99.9.
        code, cat_v1 = self.request("GET", f"/api/artifacts/content?uri={self.alpha.bench_v1}/metrics.json")
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(cat_v1["text"])["p95_ms"], 8.4)

        # Storage tree endpoint exposes full version forks, files, and provenance.
        code, tree_res = self.request("GET", "/api/storage/tree?project=search")
        self.assertEqual(code, 200)
        bench_card = [c for c in tree_res["cards"] if c["artifact_id"] == "bench"][0]
        report_card = [c for c in tree_res["cards"] if c["artifact_id"] == "report"][0]
        self.assertTrue(bench_card["has_forks"])
        self.assertFalse(report_card["has_forks"], "Linear v1->v2 progression without older used/incoming links must not set has_forks")
        self.assertEqual([v["version"] for v in bench_card["versions"]], [1, 2])
        self.assertEqual(bench_card["versions"][0]["file_count"], 2)
        self.assertFalse(bench_card["versions"][0]["files_truncated"])
        self.assertEqual(sorted(f["path"] for f in bench_card["versions"][0]["files"]), ["metrics.json", "run.log"])

        # Task search endpoint supports query + with_artifacts filter with exact artifact counts.
        code, tsearch = self.request("GET", "/api/storage/tasks?project=search&q=regression&with_artifacts=1")
        self.assertEqual(code, 200)
        self.assertEqual(len(tsearch["tasks"]), 1)
        self.assertEqual((tsearch["tasks"][0]["id"], tsearch["tasks"][0]["artifact_count"]), ("task:regression", 1))

    def test_provenance_enrichment_diff_uses_and_verified_downloads(self):
        rep_file_uri = f"{self.alpha.rep_v1}/{self.alpha.report_name}"
        code, out_rel = self.request("GET", f"/api/artifacts/show?uri={rep_file_uri}&section=outgoing&project=search")
        self.assertEqual(code, 200)
        self.assertEqual(len(out_rel["outgoing"]), 1)
        target = out_rel["outgoing"][0]
        self.assertEqual((target["artifact_id"], target["card_title"], target["version"], target["path"]),
                         ("bench", "Замеры индексов", 1, "metrics.json"))

        # Incoming relation on bench v1/metrics.json points back to report v1.
        code, in_rel = self.request(
            "GET",
            f"/api/artifacts/show?uri={self.alpha.bench_v1}/metrics.json&section=incoming&project=search",
        )
        self.assertEqual(code, 200)
        self.assertEqual(in_rel["incoming"][0]["artifact_id"], "report")
        self.assertEqual(in_rel["incoming"][0]["version"], 1)

        # Diff between report v1 and v2: 0 file changes (identical bytes), 2 uses changes (-v1, +v2)!
        code, diff = self.request(
            "GET",
            f"/api/artifacts/diff?before={self.alpha.rep_v1}&after_version={self.alpha.rep_v2}&project=search",
        )
        self.assertEqual(code, 200)
        self.assertEqual(diff["files"], [])
        self.assertEqual(len(diff["uses"]), 2)
        changes = {(u["change"], u["version"]) for u in diff["uses"]}
        self.assertEqual(changes, {("removed", 1), ("added", 2)})

        # Compress large run.log (1200 B) via repack, then verify preflight (?check=1), single-file, and ZIP streaming.
        code_rep, rep_res = self.request("POST", "/api/storage/repack", {"raw": False}, key=self.secret)
        self.assertEqual(code_rep, 200)
        self.assertGreaterEqual(rep_res["checked"], 1)

        code_chk, preflight = self.request(
            "GET",
            f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search&check=1",
        )
        self.assertEqual((code_chk, preflight["status"], preflight["file_count"]), (200, "ok", 2))

        # Single file verified download (both small JSON and bzip2-compressed run.log).
        code, headers, raw_bytes = self.request(
            "GET",
            f"/api/artifacts/download?uri={self.alpha.bench_v1}/metrics.json&project=search",
            raw_response=True,
        )
        self.assertEqual(code, 200)
        self.assertIn("attachment;", headers["Content-Disposition"])
        self.assertEqual(int(headers["Content-Length"]), len(raw_bytes))
        self.assertEqual(json.loads(raw_bytes.decode("utf-8"))["p95_ms"], 8.4)

        code_log, _, log_bytes = self.request(
            "GET",
            f"/api/artifacts/download?uri={self.alpha.bench_v1}/run.log&project=search",
            raw_response=True,
        )
        self.assertEqual(code_log, 200)
        self.assertEqual(log_bytes.decode("utf-8"), "warmup=20\n" * 120)

        # Multi-file version ZIP download verifies exact decompressed bytes of compressed run.log too.
        code, headers, zip_bytes = self.request(
            "GET",
            f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search",
            raw_response=True,
        )
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/zip")
        self.assertEqual(int(headers["Content-Length"]), len(zip_bytes))
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["metrics.json", "run.log"])
            self.assertEqual(json.loads(zf.read("metrics.json").decode("utf-8"))["p95_ms"], 8.4)
            self.assertEqual(zf.read("run.log").decode("utf-8"), "warmup=20\n" * 120)

        # Oversize download returns 413 download_too_large with runnable CLI export_command.
        with patch.object(serve_artifacts, "MAX_DOWNLOAD_BYTES", 500):
            c413, err413 = self.request("GET", f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search&check=1")
            self.assertEqual((c413, err413["code"]), (413, "download_too_large"))
            export_tokens = shlex.split(err413["export_command"])
            parsed_exp = self.parser.parse_args(export_tokens[1:])
            self.assertEqual((parsed_exp.command, parsed_exp.action), ("artifact", "export"))

        # Concurrent download semaphore limit returns 503 busy when both permits are occupied.
        locks = self.handler.storage_locks
        self.assertTrue(locks.download_semaphore.acquire(blocking=False))
        self.assertTrue(locks.download_semaphore.acquire(blocking=False))
        try:
            c_busy, err_busy = self.request("GET", f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search")
            self.assertEqual((c_busy, err_busy["code"]), (503, "busy"))
        finally:
            locks.download_semaphore.release()
            locks.download_semaphore.release()

        # Missing/corrupt blob on disk is caught cleanly by both ?check=1 and full download as 409 integrity_error.
        code_show, shown_v1 = self.request("GET", f"/api/artifacts/show?uri={self.alpha.bench_v1}&project=search")
        self.assertEqual(code_show, 200)
        run_sha = [f["sha256"] for f in shown_v1["files"] if f["path"] == "run.log"][0]
        alpha_rec = artifact_workspace.registration(self.alpha.settings)
        blob_file = artifact_objects.blob_path(artifact_workspace.store_root(alpha_rec), run_sha)
        moved_blob = self.root / "moved-run.blob"
        blob_file.rename(moved_blob)
        try:
            c_miss_chk, err_miss_chk = self.request(
                "GET", f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search&check=1"
            )
            self.assertEqual((c_miss_chk, err_miss_chk["code"]), (409, "integrity_error"))
            c_miss_dl, err_miss_dl = self.request(
                "GET", f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search"
            )
            self.assertEqual((c_miss_dl, err_miss_dl["code"]), (409, "integrity_error"))
        finally:
            moved_blob.rename(blob_file)

    def test_mutations_require_edit_key_and_support_tags_shortlinks_unlink_reinstate_and_admin(self):
        # Without edit key, all mutations return 403 not_editing.
        for endpoint, payload in (
            ("/api/artifacts/shorten", {"uri": self.alpha.bench_v1}),
            ("/api/artifacts/tag", {"id": "bench", "add": ["p95"], "expected_updated_at": "2026-01-01T00:00:00Z"}),
            ("/api/storage/verify", {}),
            ("/api/storage/repack", {"raw": False}),
            ("/api/storage/optimize", {"apply": True}),
        ):
            code, err = self.request("POST", endpoint, payload)
            self.assertEqual((code, err["code"]), (403, "not_editing"), endpoint)

        # Shorten in edit mode, then verify read-only show exposes short_uri.
        code, short_res = self.request("POST", "/api/artifacts/shorten", {"uri": self.alpha.bench_v1, "project": "search"}, key=self.secret)
        self.assertEqual(code, 200)
        short_uri = short_res["short_uri"]
        self.assertTrue(short_uri.startswith("ra:"))

        code, shown = self.request("GET", f"/api/artifacts/show?uri={short_uri}&project=search")
        self.assertEqual(code, 200)
        self.assertEqual(shown["short_uri"], short_uri)
        updated_at = shown["card"]["updated_at"]

        # Tag update + optimistic concurrency conflict check.
        code, tagged = self.request(
            "POST",
            "/api/artifacts/tag",
            {"id": "bench", "project": "search", "add": ["latency"], "expected_updated_at": updated_at},
            key=self.secret,
        )
        self.assertEqual(code, 200)
        self.assertEqual(tagged["tags"], ["latency"])

        code, stale_tag = self.request(
            "POST",
            "/api/artifacts/tag",
            {"id": "bench", "project": "search", "add": ["stale"], "expected_updated_at": updated_at},
            key=self.secret,
        )
        self.assertEqual(stale_tag["code"], "version_conflict")
        self.assertEqual(code, 409)

        # Unlink & reinstate task:regression's use of bench v1 with revision journal.
        code, tasks_before = self.request(
            "GET",
            f"/api/artifacts/show?uri={self.alpha.bench_v1}&section=tasks&project=search",
        )
        self.assertEqual(code, 200)
        generation = tasks_before["generation"]
        used_row = [r for r in tasks_before["tasks"] if r["task_id"] == "task:regression"][0]
        self.assertEqual((used_row["revision"], used_row["task_title"]), (0, "Check regression"))

        code, unlinked = self.request(
            "POST",
            "/api/artifacts/unlink",
            {
                "uri": self.alpha.bench_v1,
                "project": "search",
                "task": "task:regression",
                "expected_revision": 0,
                "expected_generation": generation,
                "reason": "Wrong warmup setting",
            },
            key=self.secret,
        )
        self.assertEqual((code, unlinked["revision"], unlinked["state"]), (200, 1, "revoked"))

        # Re-linking via /link is refused with link_revoked; /reinstate restores it at revision 2.
        code, refused = self.request(
            "POST",
            "/api/artifacts/link",
            {"target": self.alpha.bench_v1, "project": "search", "task": "task:regression", "role": "used"},
            key=self.secret,
        )
        self.assertEqual((code, refused["code"]), (409, "link_revoked"))

        code, reinstated = self.request(
            "POST",
            "/api/artifacts/reinstate",
            {
                "uri": self.alpha.bench_v1,
                "project": "search",
                "task": "task:regression",
                "expected_revision": 1,
                "expected_generation": generation,
                "reason": "Verified warmup logs",
            },
            key=self.secret,
        )
        self.assertEqual((code, reinstated["revision"], reinstated["state"]), (200, 2, "reinstated"))

        # Control panel operations: verify, repack --raw, repack compress, storage optimize --apply.
        code, ver = self.request("POST", "/api/storage/verify", {}, key=self.secret)
        self.assertEqual((code, ver["status"], ver["corrupt"], ver["missing"]), (200, "ok", 0, 0))

        code, raw_rep = self.request("POST", "/api/storage/repack", {"raw": True}, key=self.secret)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(raw_rep["checked"], 1)

        code, comp_rep = self.request("POST", "/api/storage/repack", {"raw": False}, key=self.secret)
        self.assertEqual(code, 200)
        self.assertLessEqual(comp_rep["after_bytes"], comp_rep["before_bytes"])

        code, opt_plan = self.request("POST", "/api/storage/optimize", {"apply": False}, key=self.secret)
        self.assertEqual((code, opt_plan["status"]), (200, "plan"))

        code, opt_applied = self.request("POST", "/api/storage/optimize", {"apply": True}, key=self.secret)
        self.assertEqual((code, opt_applied["status"]), (200, "applied"))
        self.assertTrue(Path(opt_applied["backup"]).is_file())

    def test_legacy_pre_artifact_schema_reports_migration_guidance_cleanly(self):
        legacy_db = self.root / "legacy.sqlite3"
        with sqlite3.connect(legacy_db) as conn:
            conn.executescript((serve.BASE / "schema.sql").read_text(encoding="utf-8"))
            conn.executescript((serve.BASE / "graph_schema.sql").read_text(encoding="utf-8"))
            conn.execute("PRAGMA user_version = 5")
        legacy_settings = SimpleNamespace(database=legacy_db, workspace="legacy", config_file=None, data_dir=self.root)
        self.handler = serve.handler_for(
            legacy_db,
            workspace="legacy",
            store=["--workspace", "legacy"],
            settings=legacy_settings,
        )
        # Before search_backend is initialized, overview & tasks report cleanly without HTTP 400.
        code, ov_uninit = self.request("GET", "/api/storage/overview")
        self.assertEqual(code, 200)
        self.assertEqual(ov_uninit["store_status"], "uninitialized")
        self.assertIn("richi --workspace legacy init", ov_uninit["store_message"])

        code, tasks_uninit = self.request("GET", "/api/storage/tasks")
        self.assertEqual((code, tasks_uninit["tasks"], tasks_uninit["totals"]["total"]), (200, [], 0))

        # Once initialized on schema 5, overview reports migration_required with exact migrate command.
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("INSERT INTO metadata (key, value) VALUES ('search_backend', 'scan')")
        code, ov = self.request("GET", "/api/storage/overview")
        self.assertEqual(code, 200)
        self.assertEqual(ov["store_status"], "migration_required")
        self.assertIn("richi --workspace legacy migrate", ov["store_message"])

        # Future unsupported schema version reports unsupported_schema rather than uninitialized.
        with sqlite3.connect(legacy_db) as conn:
            conn.execute("PRAGMA user_version = 99")
        code, ov_future = self.request("GET", "/api/storage/overview")
        self.assertEqual((code, ov_future["store_status"]), (200, "unsupported_schema"))
        code, tasks_future = self.request("GET", "/api/storage/tasks")
        self.assertEqual((code, tasks_future["tasks"]), (200, []))

    def test_cross_project_provenance_masking_and_operation_lock_busy(self):
        # Publish a private card in project 'other' citing search's bench_v1, and a search card citing 'other'.
        other_md = self.root / "other-secret.md"
        other_md.write_text("Private notes in other project\n", encoding="utf-8")
        other_ver = self._cli(
            self.alpha.settings,
            "artifact",
            "put",
            other_md,
            "--id",
            "other-secret",
            "--base",
            "0",
            "--type",
            "note",
            "--title",
            "Секретная заметка другого проекта",
            "--project",
            "other",
            "--uses",
            "other-secret.md",
            f"{self.alpha.bench_v1}/metrics.json",
            "--request-id",
            "req-other-secret-1",
        )
        bridge_md = self.root / "bridge.md"
        bridge_md.write_text("Search summary referencing external input\n", encoding="utf-8")
        self._cli(
            self.alpha.settings,
            "artifact",
            "put",
            bridge_md,
            "--id",
            "search-bridge",
            "--base",
            "0",
            "--type",
            "report",
            "--title",
            "Сводка с внешним входом",
            "--project",
            "search",
            "--uses",
            "bridge.md",
            f"{other_ver['version_uri']}/other-secret.md",
            "--request-id",
            "req-search-bridge-1",
        )

        code, tree_search = self.request("GET", "/api/storage/tree?project=search")
        self.assertEqual(code, 200)
        by_id = {c["artifact_id"]: c for c in tree_search["cards"]}
        self.assertNotIn("other-secret", by_id)

        # Incoming links on bench v1 in project=search must NOT leak other-secret's URI or title.
        bench_v1_node = by_id["bench"]["versions"][0]
        incoming_ids = [lnk["artifact_id"] for lnk in bench_v1_node["incoming"]]
        self.assertIn("report", incoming_ids)
        self.assertNotIn("other-secret", incoming_ids)
        for lnk in bench_v1_node["incoming"]:
            self.assertNotIn("other-secret", lnk["source_uri"])

        # Outgoing link from search-bridge to other-secret is marked external_project=True with masked metadata.
        bridge_out = by_id["search-bridge"]["versions"][0]["outgoing"]
        self.assertEqual(len(bridge_out), 1)
        self.assertTrue(bridge_out[0]["external_project"])
        self.assertIsNone(bridge_out[0]["card_title"])
        self.assertIsNone(bridge_out[0]["artifact_id"])
        self.assertIsNone(bridge_out[0]["version"])

        # Exclusive workspace operation_lock (e.g. CLI migrate / restore) makes HTTP endpoints return 503 busy.
        with artifact_workspace.operation_lock(self.alpha.settings, exclusive=True, create=True):
            code_ov, busy_ov = self.request("GET", "/api/storage/overview")
            self.assertEqual((code_ov, busy_ov["code"]), (503, "busy"))
            code_tree, busy_tree = self.request("GET", "/api/storage/tree?project=search")
            self.assertEqual((code_tree, busy_tree["code"]), (503, "busy"))
            code_ver, busy_ver = self.request("POST", "/api/storage/verify", {}, key=self.secret)
            self.assertEqual((code_ver, busy_ver["code"]), (503, "busy"))

    def test_cross_project_content_download_and_verify_isolation(self):
        other_md = self.root / "other-only.md"
        other_md.write_text("Confidential other project payload\n", encoding="utf-8")
        other_ver = self._cli(
            self.alpha.settings,
            "artifact",
            "put",
            other_md,
            "--id",
            "other-only",
            "--base",
            "0",
            "--type",
            "note",
            "--title",
            "Внутренний документ проекта other",
            "--project",
            "other",
            "--request-id",
            "req-other-only-1",
        )
        other_file_uri = f"{other_ver['version_uri']}/other-only.md"

        # Scoped to project=search, content, download, preflight, and URI-scoped verify MUST return 404 not_found!
        c_cat, err_cat = self.request("GET", f"/api/artifacts/content?uri={other_file_uri}&project=search")
        self.assertEqual((c_cat, err_cat["code"]), (404, "not_found"))

        c_chk, err_chk = self.request("GET", f"/api/artifacts/download?uri={other_file_uri}&project=search&check=1")
        self.assertEqual((c_chk, err_chk["code"]), (404, "not_found"))

        c_dl, err_dl = self.request("GET", f"/api/artifacts/download?uri={other_file_uri}&project=search")
        self.assertEqual((c_dl, err_dl["code"]), (404, "not_found"))

        c_ver, err_ver = self.request(
            "POST",
            "/api/storage/verify",
            {"uri": other_ver["version_uri"], "project": "search"},
            key=self.secret,
        )
        self.assertEqual((c_ver, err_ver["code"]), (404, "not_found"))

        # Scoped to project=other (or workspace-wide), they succeed cleanly.
        c_ok_cat, ok_cat = self.request("GET", f"/api/artifacts/content?uri={other_file_uri}&project=other")
        self.assertEqual((c_ok_cat, ok_cat["text"]), (200, "Confidential other project payload\n"))
        c_ok_ver, ok_ver = self.request(
            "POST",
            "/api/storage/verify",
            {"uri": other_ver["version_uri"], "project": "other"},
            key=self.secret,
        )
        self.assertEqual((c_ok_ver, ok_ver["status"]), (200, "ok"))

        # Workspace-wide verify (no uri) and repack reject a project parameter with 400 project_mismatch.
        c_wide_ver, err_wide_ver = self.request("POST", "/api/storage/verify", {"project": "search"}, key=self.secret)
        self.assertEqual((c_wide_ver, err_wide_ver["code"]), (400, "project_mismatch"))
        c_rep_proj, err_rep_proj = self.request("POST", "/api/storage/repack", {"project": "search"}, key=self.secret)
        self.assertEqual((c_rep_proj, err_rep_proj["code"]), (400, "project_mismatch"))

    def test_database_identity_store_header_restore_states_and_cooperative_cancel(self):
        # 1. X-Richi-Storage-Store mismatch returns 409 store_changed (distinct from database_replaced).
        c_store, err_store = self.request("GET", "/api/storage/overview", store_key="stale-port-store-key")
        self.assertEqual((c_store, err_store["code"]), (409, "store_changed"))

        # 2. Cooperative shutdown cancellation aborts verify & repack with 503 unavailable (never misreporting corrupt).
        closing_ev = threading.Event()
        closing_ev.set()
        c_v_cancel, err_v_cancel = self.request("POST", "/api/storage/verify", {}, key=self.secret, closing=closing_ev)
        self.assertEqual((c_v_cancel, err_v_cancel["code"]), (503, "unavailable"))
        c_r_cancel, err_r_cancel = self.request("POST", "/api/storage/repack", {"raw": False}, key=self.secret, closing=closing_ev)
        self.assertEqual((c_r_cancel, err_r_cancel["code"]), (503, "unavailable"))

        # 3. Granular locks: holding maintenance_lock makes verify/repack return 503 busy, while catalog shorten still succeeds.
        locks = self.handler.storage_locks
        self.assertTrue(locks.maintenance_lock.acquire(blocking=False))
        try:
            c_m_busy, err_m_busy = self.request("POST", "/api/storage/verify", {}, key=self.secret)
            self.assertEqual((c_m_busy, err_m_busy["code"]), (503, "busy"))
            c_short_ok, short_ok = self.request(
                "POST", "/api/artifacts/shorten", {"uri": self.alpha.bench_v1, "project": "search"}, key=self.secret
            )
            self.assertEqual(c_short_ok, 200)
            self.assertTrue(short_ok["short_uri"].startswith("ra:"))
        finally:
            locks.maintenance_lock.release()

        # 4. Schema 6 compatibility mode reports accurate capability flags; custom --db sets agent_workspace=None + RICHI_DATA_DIR.
        with sqlite3.connect(self.beta.database) as conn:
            conn.execute("PRAGMA user_version = 6")
        self.handler = serve.handler_for(
            self.beta.database,
            config_file=self.beta.config_file,
            workspace="beta",
            store=["--db", str(self.beta.database)],
            settings=self.beta.settings,
        )
        s6_secret = map_access.redeem(self.beta.database, map_access.issue_ticket(self.beta.database))
        c_s6, ov_s6 = self.request("GET", "/api/storage/overview", key=s6_secret)
        self.assertEqual((c_s6, ov_s6["store_status"]), (200, "legacy_schema_6"))
        self.assertFalse(ov_s6["writable"])
        self.assertFalse(ov_s6["task_corrections_available"])
        self.assertFalse(ov_s6["repack_available"])
        self.assertTrue(ov_s6["verify_available"])
        self.assertTrue(ov_s6["optimize_available"])
        self.assertEqual(ov_s6["agent_workspace"], "beta")
        self.assertIn("RICHI_DATA_DIR=", ov_s6["cli_prefix"])

        custom_db = self.root / "custom-outside.sqlite3"
        shutil.copy2(self.beta.database, custom_db)
        custom_settings = SimpleNamespace(
            database=custom_db,
            workspace="beta",
            config_file=self.beta.config_file,
            data_dir=self.beta.settings.data_dir,
        )
        self.handler = serve.handler_for(
            custom_db,
            config_file=self.beta.config_file,
            workspace="beta",
            store=["--db", str(custom_db)],
            settings=custom_settings,
        )
        c_cust, ov_cust = self.request("GET", "/api/storage/overview")
        self.assertEqual(c_cust, 200)
        self.assertIsNone(ov_cust["agent_workspace"], "Custom --db outside workspace must not emit --workspace in agent prompt")
        self.assertIn("RICHI_DATA_DIR=", ov_cust["cli_prefix"])

        # 5. Replacing database inode on disk returns 409 database_replaced across overview, tree, and optimize.
        custom_secret = map_access.redeem(custom_db, map_access.issue_ticket(custom_db))
        replacement = self.root / "replacement.sqlite3"
        shutil.copy2(self.alpha.database, replacement)
        os.replace(replacement, custom_db)
        for method, ep, payload in (
            ("GET", "/api/storage/overview", None),
            ("GET", "/api/storage/tree", None),
            ("POST", "/api/storage/optimize", {"apply": False}),
        ):
            c_rep, err_rep = self.request(method, ep, payload, key=custom_secret)
            self.assertEqual((c_rep, err_rep["code"]), (409, "database_replaced"), ep)

        # 6. Handler started before DB creation latches once after `richi init`, then rejects subsequent replacement.
        workspaces.create_workspace("freshlatch")
        fresh_settings = launcher_config.resolve_settings(workspace="freshlatch")
        self.assertFalse(fresh_settings.database.exists())
        self.handler = serve.handler_for(
            fresh_settings.database,
            config_file=fresh_settings.config_file,
            workspace="freshlatch",
            store=["--workspace", "freshlatch"],
            settings=fresh_settings,
        )
        c_pre, ov_pre = self.request("GET", "/api/storage/overview")
        self.assertEqual((c_pre, ov_pre["store_status"]), (200, "uninitialized"))
        self._cli(fresh_settings, "init")
        c_post, ov_post = self.request("GET", "/api/storage/overview")
        self.assertEqual((c_post, ov_post["store_status"]), (200, "ready"))

        # Pending restore journal reports restore_pending with --resume-pending command.
        pending_file = artifact_workspace.journal_path(fresh_settings)
        pending_file.write_text(json.dumps({"phase": "pending", "attempt_uuid": "att-777"}), encoding="utf-8")
        try:
            c_pend, ov_pend = self.request("GET", "/api/storage/overview")
            self.assertEqual((c_pend, ov_pend["store_status"]), (200, "restore_pending"))
            self.assertIn("--resume-pending att-777", ov_pend["recovery_command"])
        finally:
            pending_file.unlink(missing_ok=True)

        # A running map keeps recovery guidance available when its registered database disappears.
        fresh_settings.database.unlink()
        c_miss, ov_miss = self.request("GET", "/api/storage/overview")
        self.assertEqual((c_miss, ov_miss["store_status"]), (200, "restore_required"))
        self.assertFalse(ov_miss["writable"])
        self.assertIn("artifact restore", ov_miss["recovery_command"])
        code, missing_tree = self.request("GET", "/api/storage/tree")
        self.assertEqual((code, missing_tree["code"]), (409, "database_replaced"))

        self.handler = serve.handler_for(
            fresh_settings.database,
            config_file=fresh_settings.config_file,
            workspace="freshlatch",
            store=["--workspace", "freshlatch"],
            settings=fresh_settings,
        )
        c_miss, ov_miss = self.request("GET", "/api/storage/overview")
        self.assertEqual((c_miss, ov_miss["store_status"]), (200, "restore_required"))
        self.assertIn("artifact restore", ov_miss["recovery_command"])


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS logic tests")
class StoragePanelLogicTests(unittest.TestCase):
    def evaluate_pure(self, script):
        source = STORAGE_JS.read_text(encoding="utf-8")
        pure = source[source.index(PURE_BEGIN):source.index(PURE_END)]
        prelude = "const assert = require('node:assert/strict');\n"
        proc = subprocess.run(
            [shutil.which("node"), "-e", prelude + pure + "\n" + script],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def test_hash_routing_and_cli_commands_parse_cleanly(self):
        commands = self.evaluate_pure(
            r"""
            assert.equal(parseStorageHash('#rules'), null);
            const route = parseStorageHash('#storage?tab=diff&project=richi&before=ra%3A1&after=ra%3A2');
            assert.equal(route.tab, 'diff');
            assert.equal(route.project, 'richi');
            assert.equal(route.before, 'ra:1');
            assert.equal(route.after, 'ra:2');
            const built = buildStorageHash({ tab: 'admin', project: 'richi', role: 'used', type: 'report', file: 'a/b.csv' });
            assert.equal(built, '#storage?tab=admin&project=richi');
            const builtCat = buildStorageHash({ tab: 'catalog', project: 'richi', task: 'task:1', role: 'used', type: 'report', file: 'dir/a (1).csv' });
            const parsedCat = parseStorageHash(builtCat);
            assert.equal(parsedCat.role, 'used');
            assert.equal(parsedCat.type, 'report');
            assert.equal(parsedCat.file, 'dir/a (1).csv');

            // RFC 3986 path encoding must escape ! ' ( ) * so special filenames work in canonical URIs
            const encSpecial = encodeCanonicalPath("dir/report (final) 'v1'!*.md");
            assert.equal(encSpecial, 'dir/report%20%28final%29%20%27v1%27%21%2A.md');
            assert.equal(
              buildCanonicalFileUri('richi://artifact/u1/artifact:c1/v1', "dir/report (final) 'v1'!*.md"),
              'richi://artifact/u1/artifact:c1/v1/dir/report%20%28final%29%20%27v1%27%21%2A.md'
            );

            // CSV parser handles mid-cell quotes cleanly and flags >300 data rows as rowsTruncated
            const midQuoteCsv = parseDelimitedTable('label,val\nfoo "bar" baz,10\n"quoted, ""ok"" end",20\n', ',');
            assert.deepEqual(midQuoteCsv.rows, [['foo "bar" baz', '10'], ['quoted, "ok" end', '20']]);
            assert.equal(midQuoteCsv.rowsTruncated, false);
            const bigCsvLines = ['c1,c2'];
            for (let i = 0; i < 305; i++) bigCsvLines.push(`r${i},${i}`);
            const bigCsv = parseDelimitedTable(bigCsvLines.join('\n'), ',');
            assert.equal(bigCsv.rows.length, 300);
            assert.equal(bigCsv.rowsTruncated, true);

            assert.equal(detectFileKind('report.html', false), 'html');
            assert.equal(detectFileKind('report.html', true), 'binary');
            console.log(JSON.stringify({
              backup: buildBundleCommand("env 'RICHI_DATA_DIR=/tmp/my space' richi --config '/tmp/my space/cfg.json' --db '/tmp/my space/db.sqlite'", 'backup'),
              restore: buildBundleCommand('richi --workspace richi', 'restore'),
              exportCmd: buildBundleCommand('richi --workspace richi', 'export', 'ra:16PpOhEDADu0S3zb'),
              migrate: buildBundleCommand('richi --workspace richi', 'migrate'),
              promptTextWs: buildAgentArtifactPrompt("team's ws", 'Замеры', 2, 'ra:16PpOhEDADu0S3zb', 'm.json', {
                agentWorkspace: "team's ws",
                isBinary: false,
                hasFile: true,
              }),
              promptCustomDb: buildAgentArtifactPrompt('alpha', 'Замеры', 2, 'richi://artifact/u/artifact:b/v/m.json', 'm.json', {
                agentWorkspace: null,
                isBinary: false,
                hasFile: true,
              }),
              promptBinary: buildAgentArtifactPrompt('richi', 'Дамп', 1, 'richi://artifact/u/artifact:b/v/dump.bin', 'dump.bin', {
                agentWorkspace: 'richi',
                isBinary: true,
                hasFile: true,
              }),
              promptNoFiles: buildAgentArtifactPrompt('richi', 'Пустой', 1, 'richi://artifact/u/artifact:b/v', '', {
                agentWorkspace: 'richi',
                isBinary: false,
                hasFile: false,
              }),
            }));
            """
        )
        parser = memory.parser()
        backup_tokens = shlex.split(commands["backup"])
        self.assertEqual(backup_tokens[:2], ["env", "RICHI_DATA_DIR=/tmp/my space"])
        parsed_backup = parser.parse_args(backup_tokens[3:])
        self.assertEqual((parsed_backup.command, parsed_backup.action, parsed_backup.config),
                         ("artifact", "backup", "/tmp/my space/cfg.json"))
        parsed_restore = parser.parse_args(shlex.split(commands["restore"])[1:])
        self.assertEqual((parsed_restore.command, parsed_restore.action), ("artifact", "restore"))
        parsed_export = parser.parse_args(shlex.split(commands["exportCmd"])[1:])
        self.assertEqual((parsed_export.command, parsed_export.action, parsed_export.uri),
                         ("artifact", "export", "ra:16PpOhEDADu0S3zb"))
        parsed_migrate = parser.parse_args(shlex.split(commands["migrate"])[1:])
        self.assertEqual(parsed_migrate.command, "migrate")

        # Validate agent prompt commands never leak --db/--config and pick cat vs export vs show accurately.
        for key_name, expected_action in (
            ("promptTextWs", "cat"),
            ("promptCustomDb", "cat"),
            ("promptBinary", "export"),
            ("promptNoFiles", "show"),
        ):
            prompt_text = commands[key_name]
            self.assertNotIn("--db", prompt_text)
            self.assertNotIn("--config", prompt_text)
            cmd_line = prompt_text.split("командой: ", 1)[1].strip()
            parsed_p = parser.parse_args(shlex.split(cmd_line)[1:])
            self.assertEqual((parsed_p.command, parsed_p.action), ("artifact", expected_action))
        self.assertIn("--workspace 'team'\"'\"'s ws'", commands["promptTextWs"])
        self.assertNotIn("--workspace", commands["promptCustomDb"])

    def test_map_html_wires_storage_tab_and_sandboxed_html_preview(self):
        html = MAP_HTML.read_text(encoding="utf-8")
        self.assertIn('id="storage-tab"', html)
        self.assertIn('id="storage-panel"', html)
        self.assertIn('href="/storage-panel.css"', html)
        self.assertIn('src="/storage-panel.js"', html)
        self.assertIn("'storage'", html)

        js = STORAGE_JS.read_text(encoding="utf-8")
        # HTML preview iframe must use strict empty sandbox without allow-same-origin or allow-scripts.
        self.assertIn("sandbox: ''", js)
        self.assertNotIn("allow-same-origin", js)

    def test_keyed_vdom_preserves_input_identity_and_reorders_keyed_rows(self):
        self.evaluate_pure(
            r"""
            class FakeNode {
              constructor(tag) {
                this.tag = tag;
                this.parentNode = null;
                this.childNodes = [];
                this.attrs = {};
                this.style = { props: {}, setProperty(k, v) { this.props[k] = v; } };
                this.className = '';
                this.value = '';
                this.listeners = {};
              }
              appendChild(node) { return this.insertBefore(node, null); }
              insertBefore(node, ref) {
                if (node.parentNode) node.parentNode.removeChild(node);
                node.parentNode = this;
                if (ref === null) {
                  this.childNodes.push(node);
                } else {
                  const idx = this.childNodes.indexOf(ref);
                  assert.notEqual(idx, -1);
                  this.childNodes.splice(idx, 0, node);
                }
                return node;
              }
              removeChild(node) {
                const idx = this.childNodes.indexOf(node);
                if (idx >= 0) {
                  this.childNodes.splice(idx, 1);
                  node.parentNode = null;
                }
                return node;
              }
              replaceChild(next, old) {
                const idx = this.childNodes.indexOf(old);
                assert.notEqual(idx, -1);
                if (next.parentNode) next.parentNode.removeChild(next);
                next.parentNode = this;
                old.parentNode = null;
                this.childNodes[idx] = next;
                return old;
              }
              setAttribute(k, v) { this.attrs[k] = String(v); }
              removeAttribute(k) { delete this.attrs[k]; if (k === 'style') this.style = { props: {}, setProperty(p, v) { this.props[p] = v; } }; }
              addEventListener(evt, fn) {
                if (!this.listeners[evt]) this.listeners[evt] = [];
                this.listeners[evt].push(fn);
              }
              removeEventListener(evt, fn) {
                if (!this.listeners[evt]) return;
                this.listeners[evt] = this.listeners[evt].filter((f) => f !== fn);
              }
              dispatch(evt, evObj = {}) {
                for (const fn of [...(this.listeners[evt] || [])]) fn(evObj);
              }
            }
            globalThis.document = {
              createElement: (tag) => new FakeNode(tag),
              createTextNode: (text) => { const n = new FakeNode('#text'); n.nodeValue = text; return n; },
            };

            const host = new FakeNode('section');
            let clicked = '';
            const renderTree = (query, items) => h('div', { className: 'shell' },
              h('input', { key: 'search-box', value: query }),
              h('ul', { key: 'list' }, items.map((id) =>
                h('li', { key: id, onClick: () => { clicked = id; } }, id)
              ))
            );

            let vtree = patchNode(host, null, renderTree('met', ['bench', 'report']));
            const inputEl = vtree.el.childNodes[0];
            const benchEl = vtree.el.childNodes[1].childNodes[0];
            const reportEl = vtree.el.childNodes[1].childNodes[1];

            vtree = patchNode(host, vtree, renderTree('metrics', ['report', 'methodology', 'bench']));
            assert.equal(vtree.el.childNodes[0], inputEl, 'Search input DOM node must stay preserved for focus');
            assert.equal(inputEl.value, 'metrics');
            assert.equal(vtree.el.childNodes[1].childNodes[0], reportEl, 'Keyed report row reused');
            assert.equal(vtree.el.childNodes[1].childNodes[2], benchEl, 'Keyed bench row moved without recreation');

            let clickCount = 0;
            benchEl.dispatch('click', {});
            assert.equal(clicked, 'bench');
            assert.equal(benchEl.listeners.click.length, 1, 'Must register exactly 1 click listener');

            // Re-patching event handlers multiple times must NOT accumulate duplicate listeners on the DOM element
            const btnHost = new FakeNode('div');
            let btnTree = null;
            for (let i = 0; i < 5; i++) {
              btnTree = patchNode(btnHost, btnTree, h('button', { key: 'b', onClick: () => { clickCount += 1; } }, `Run ${i}`));
            }
            assert.equal(btnTree.el.listeners.click.length, 1, 'Wrapper listener must be attached only once across re-renders');
            btnTree.el.dispatch('click', {});
            assert.equal(clickCount, 1, 'Single click after 5 re-renders must invoke handler once, not 5 times');
            btnTree = patchNode(btnHost, btnTree, h('button', { key: 'b', onClick: null }, 'Disabled'));
            btnTree.el.dispatch('click', {});
            assert.equal(clickCount, 1, 'Cleared handler must not fire');
            btnTree = patchNode(btnHost, btnTree, h('button', { key: 'b', onClick: () => { clickCount += 10; } }, 'Re-enabled'));
            assert.equal(btnTree.el.listeners.click.length, 1, 'Re-attaching handler after null must NOT add a 2nd wrapper listener');
            btnTree.el.dispatch('click', {});
            assert.equal(clickCount, 11);

            // Select element value must apply AFTER option children exist so empty '' value selects 'Любой тип' instead of blank
            class FakeSelect extends FakeNode {
              constructor() { super('select'); this._val = '__unset__'; }
              get value() { return this._val; }
              set value(v) {
                const match = this.childNodes.find((opt) => (opt.attrs.value ?? '') === v);
                this._val = match ? v : '__blank_no_options_yet__';
              }
            }
            globalThis.document.createElement = (tag) => (tag === 'select' ? new FakeSelect() : new FakeNode(tag));
            const selHost = new FakeNode('div');
            let selTree = patchNode(selHost, null, h('select', { value: '' },
              h('option', { value: '' }, 'Любой тип'),
              h('option', { value: 'report' }, 'report')
            ));
            assert.equal(selTree.el.value, '', 'Initial <select value=""> must resolve after options mount');
            selTree = patchNode(selHost, selTree, h('select', { value: 'benchmark' },
              h('option', { value: '' }, 'Любой тип'),
              h('option', { value: 'benchmark' }, 'benchmark')
            ));
            assert.equal(selTree.el.value, 'benchmark', 'Patched <select> must resolve newly added option value');

            // Multiple sibling text nodes must have key: null so re-renders never duplicate text nodes
            const txtHost = new FakeNode('div');
            let txtTree = patchNode(txtHost, null, h('span', null, h('i', null, '▾'), '📌', 'Общее'));
            assert.equal(txtTree.el.childNodes.length, 3);
            txtTree = patchNode(txtHost, txtTree, h('span', null, h('i', null, '▸'), '📌', 'Общее'));
            txtTree = patchNode(txtHost, txtTree, h('span', null, h('i', null, '▾'), '📌', 'Общее (1)'));
            assert.equal(txtTree.el.childNodes.length, 3, 'Sibling text nodes must update in place without duplicating');
            assert.equal(txtTree.el.childNodes[1].nodeValue, '📌');
            assert.equal(txtTree.el.childNodes[2].nodeValue, 'Общее (1)');

            // Nested file tree & CSV parser helpers
            const nested = buildNestedFileTree([
              { path: 'runs/candidate/metrics.json', size_bytes: 94 },
              { path: 'runs/baseline/metrics.json', size_bytes: 90 },
              { path: 'summary.html', size_bytes: 400 },
            ]);
            assert.equal(nested.length, 2);
            assert.equal(nested[0].kind, 'dir');
            assert.equal(nested[0].name, 'runs');
            assert.equal(nested[0].fileCount, 2);
            assert.equal(nested[1].kind, 'file');
            assert.equal(nested[1].name, 'summary.html');

            const csv = parseDelimitedTable('engine,p95_ms\n"fts5,opt",7.8\n', ',');
            assert.deepEqual(csv.headers, ['engine', 'p95_ms']);
            assert.deepEqual(csv.rows, [['fts5,opt', '7.8']]);
            assert.deepEqual(detectNumericColumns(csv.headers, csv.rows), [false, true]);

            // Custom CSS property (--depth) must apply via style.setProperty
            const varHost = new FakeNode('div');
            const varNode = patchNode(varHost, null, h('div', { style: { '--depth': 3, color: 'red' } }));
            assert.equal(varNode.el.style.props['--depth'], '3');
            assert.equal(varNode.el.style.color, 'red');

            // Coupled split-pane clamping guarantees Inspector >= 340/360px and auto-compacts < 1160px
            const halfScreen = clampSplitWidths({ containerWidth: 920, prefScope: 248, prefTree: 344, filtersCollapsed: false, userPinnedFilters: false });
            assert.equal(halfScreen.effectiveCollapsed, true, '< 1160px auto-collapses Col 1 into 2-column mode');
            assert.equal(halfScreen.treeWidth, 344);
            assert.ok(920 - halfScreen.treeWidth - 1 >= 340, 'Inspector gets >= 575px at 920px');

            const phone = clampSplitWidths({ containerWidth: 360, prefScope: 248, prefTree: 344, filtersCollapsed: false, userPinnedFilters: true });
            assert.equal(phone.effectiveCollapsed, true, 'Phone must expose the filter drawer even after a desktop pin');

            const elastic = clampSplitWidths({ containerWidth: 1200, prefScope: 260, prefTree: 620, filtersCollapsed: false, userPinnedFilters: true });
            assert.equal(elastic.scopeWidth, 218, 'Scope elastically shrinks to protect 360px Inspector');
            assert.equal(elastic.treeWidth, 620);
            assert.ok(1200 - elastic.scopeWidth - elastic.treeWidth - 2 >= 360);
            """
        )

    def test_full_storage_panel_renders_diff_task_history_and_admin_contracts(self):
        script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');

        class FakeEl {
          constructor(tag) {
            this.tag = tag;
            this.tagName = tag.toUpperCase();
            this.parentNode = null;
            this.childNodes = [];
            this.attrs = {};
            this.style = { props: {}, setProperty(k, v) { this.props[k] = String(v); } };
            this.className = '';
            this.hidden = false;
            this.clientWidth = 1280;
            this.listeners = {};
            this._val = '';
          }
          get value() { return this._val; }
          set value(v) { this._val = String(v ?? ''); }
          get textContent() {
            if (this.tag === '#text') return this.nodeValue || '';
            return this.childNodes.map((c) => c.textContent).join('');
          }
          set textContent(v) {
            this.childNodes = [];
            if (v) {
              const t = new FakeEl('#text');
              t.nodeValue = String(v);
              this.appendChild(t);
            }
          }
          appendChild(n) { return this.insertBefore(n, null); }
          insertBefore(n, ref) {
            if (n.parentNode) n.parentNode.removeChild(n);
            n.parentNode = this;
            if (ref === null) this.childNodes.push(n);
            else {
              const i = this.childNodes.indexOf(ref);
              this.childNodes.splice(i >= 0 ? i : this.childNodes.length, 0, n);
            }
            return n;
          }
          removeChild(n) {
            const i = this.childNodes.indexOf(n);
            if (i >= 0) { this.childNodes.splice(i, 1); n.parentNode = null; }
            return n;
          }
          replaceChild(next, old) {
            const i = this.childNodes.indexOf(old);
            if (next.parentNode) next.parentNode.removeChild(next);
            next.parentNode = this;
            old.parentNode = null;
            this.childNodes[i] = next;
            return old;
          }
          setAttribute(k, v) { this.attrs[k] = String(v); }
          removeAttribute(k) { delete this.attrs[k]; }
          addEventListener(e, fn) {
            if (!this.listeners[e]) this.listeners[e] = [];
            this.listeners[e].push(fn);
          }
          removeEventListener(e, fn) {
            if (!this.listeners[e]) return;
            this.listeners[e] = this.listeners[e].filter((f) => f !== fn);
          }
          async dispatchAsync(e, evObj = {}) {
            for (const fn of [...(this.listeners[e] || [])]) await fn(evObj);
          }
          focus() { document.activeElement = this; }
          showModal() { this.open = true; this.returnFocus = document.activeElement; findNode(this, (n) => 'autofocus' in n.attrs)?.focus(); }
          close() { this.open = false; this.returnFocus?.focus(); }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          closest() { return null; }
        }

        const mount = new FakeEl('section');
        const dataNote = new FakeEl('span');
        globalThis.document = {
          body: new FakeEl('body'),
          createElement: (t) => new FakeEl(t),
          createTextNode: (txt) => { const n = new FakeEl('#text'); n.nodeValue = String(txt); return n; },
          getElementById: (id) => (id === 'storage-panel' ? mount : id === 'data-note' ? dataNote : findNode(mount, (n) => n.attrs.id === id)),
          addEventListener: () => {},
        };
        globalThis.location = { hash: '#storage' };
        globalThis.history = { state: null, pushState: (_s, _t, h) => { location.hash = h; }, replaceState: (_s, _t, h) => { location.hash = h; } };
        let secretTok = 'secret-tok';
        globalThis.localStorage = { getItem: () => null, setItem: () => {} };
        globalThis.sessionStorage = {
          getItem: () => secretTok,
          removeItem: () => { secretTok = null; },
        };

        const v1 = 'richi://artifact/store1/bench/versions/uid1';
        const v2 = 'richi://artifact/store1/bench/versions/uid2';
        const recordedPosts = [];
        let rejectEditNext = false;
        let delayV1Resolve = null;
        let rejectOtherTree = true;
        let versionPageReads = 0;
        let diffRetries = 0;
        let holdDiffPage = null;

        globalThis.fetch = async (url, init = {}) => {
          const method = init.method || 'GET';
          const hdrs = init.headers || {};
          const u = new URL(url, 'http://127.0.0.1');
          const p = u.pathname;
          const s = u.searchParams;
          if (s.get('project') === 'other') {
            if (p === '/api/storage/tree' && rejectOtherTree) {
              rejectOtherTree = false;
              return { ok: false, status: 503, json: async () => ({ error: 'Дерево временно недоступно' }) };
            }
            const empty = p === '/api/storage/tree' ? { cards: [] } : s.get('count') ? { count: 0 } : { rows: [] };
            return { ok: true, status: 200, json: async () => empty };
          }
          if (p === '/api/artifacts/list' && s.get('id') === 'missing') {
            return { ok: true, status: 200, json: async () => ({ rows: [] }) };
          }
          if (p === '/api/artifacts/suggest') {
            return { ok: true, status: 200, json: async () => ({ suggestions: [
              { kind: 'file', artifact_id: 'bench', label: 'metrics.json', file_uri: v2 + '/metrics.json' },
              { kind: 'file', artifact_id: 'bench', label: 'report.html', file_uri: v2 + '/report.html' },
            ] }) };
          }
          if (method === 'POST') {
            const parsedBody = init.body ? JSON.parse(init.body) : {};
            recordedPosts.push({ path: p, headers: hdrs, body: parsedBody });
            if (rejectEditNext) {
              rejectEditNext = false;
              return { ok: false, status: 403, json: async () => ({ code: 'not_editing', error: 'Key expired' }) };
            }
            if (p === '/api/artifacts/tag') return { ok: true, status: 200, json: async () => ({ status: 'ok', tags: ['p95', ...(parsedBody.add || [])] }) };
            if (p === '/api/artifacts/link') return { ok: true, status: 200, json: async () => ({ status: 'ok', revision: 1 }) };
            if (p === '/api/artifacts/reinstate') return { ok: true, status: 200, json: async () => ({ status: 'ok', revision: 2, state: 'reinstated' }) };
            if (p === '/api/storage/verify') {
              return {
                ok: false,
                status: 409,
                json: async () => ({
                  code: 'integrity_error',
                  error: 'Corrupt object detected',
                  status: 'failed',
                  checked: 7,
                  corrupt: 1,
                  missing: 0,
                  orphan_count: 2,
                  unique_bytes: 2048,
                  stored_bytes: 1500,
                  compressed_objects: 1,
                  examples: [{ kind: 'corrupt', sha256: 'deadbeef1234' }],
                }),
              };
            }
          }
          let body = { status: 'ok' };
          if (p === '/api/storage/overview') {
            body = {
              status: 'ok', editing: Boolean(secretTok), writable: Boolean(secretTok),
              task_corrections_available: Boolean(secretTok), verify_available: Boolean(secretTok),
              repack_available: Boolean(secretTok), optimize_available: Boolean(secretTok),
              store_key: 'store-key-alpha',
              workspace: 'alpha', agent_workspace: 'alpha', cli_prefix: 'richi --workspace alpha',
              store_status: 'ready', schema_version: 7, generation: 'gen-1',
              projects: [{ id: 'search', name: 'Search' }, { id: 'other', name: 'Other' }],
              tasks: [{ id: 'task:regression', title: 'Check regression', project_id: 'search', projects: ['search'], artifact_count: 1 }],
              recent_tasks: [{ id: 'task:regression', title: 'Check regression', project_id: 'search', projects: ['search'], artifact_count: 1 }],
              task_totals: { total: 2, with_artifacts: 1 },
              artifact_types: ['benchmark'], tags: ['p95'],
              counts: { cards: 1, versions: 2 },
              storage_stats: s.get('deep') ? {
                artifact_objects: { logical_bytes: 4096, unique_bytes: 2048, unique_objects: 2 },
                database_files: { main: { bytes: 8192 }, wal: { bytes: 0 } },
                files: { areas: { artifact_objects: { bytes: 1500 } } },
              } : null,
            };
          } else if (p === '/api/storage/tasks') {
            assert.equal(s.has('with_artifacts'), false, 'A task without artifacts must be eligible for its first link');
            body = { tasks: s.get('q') === 'other match'
              ? [{id:'task:other', title:'Other match', project_id:'other', projects:['other'], artifact_count:0}]
              : [] };
          } else if (p === '/api/artifacts/list') {
            body = s.get('count')
              ? { status: 'ok', count: 1 }
              : { status: 'ok', rows: [{ artifact_id: 'bench', title: 'Замеры', version: 2, project_id: 'search', matched_version_uri: v2, latest_version_uri: v2 }], has_more: false, next_after: null };
          } else if (p === '/api/storage/tree') {
            // Card has v1 without producer (general) and v2 produced by task:regression -> appears in BOTH sections without key collision!
            body = {
              status: 'ok',
              cards: [{
                artifact_id: 'bench', title: 'Замеры', projects: ['search'], latest_version: 2, latest_version_uri: v2, has_forks: true,
                versions: [
                  { version: 1, version_uri: v1, file_count: 1, files: [{ path: 'metrics.json', size_bytes: 120 }], tasks: [{ task_id: 'task:regression', project_id: 'search', role: 'used' }] },
                  { version: 2, version_uri: v2, file_count: 2, files: [{ path: 'metrics.json', size_bytes: 184 }, { path: 'report.html', size_bytes: 310 }], tasks: [{ task_id: 'task:regression', project_id: 'search', role: 'produced' }] },
                ],
              }],
            };
          } else if (p === '/api/artifacts/show') {
            const reqUri = s.get('uri');
            if (reqUri === v1 && delayV1Resolve) {
              await new Promise((resolve, reject) => {
                init.signal?.addEventListener('abort', () => {
                  const ab = new Error('Aborted');
                  ab.name = 'AbortError';
                  reject(ab);
                });
                delayV1Resolve = resolve;
              });
            }
            const sec = s.get('section');
            const isV1 = reqUri === v1;
            if (!sec) {
              body = {
                status: 'ok', artifact_id: 'bench', project_id: 'search', version: isV1 ? 1 : 2, version_uri: isV1 ? v1 : v2, entry_path: 'metrics.json',
                card: { artifact_id: 'bench', title: 'Замеры', projects: ['search','other'], tags: ['p95'], updated_at: '2026-12-05T06:00:00Z' },
                files: isV1
                  ? [{ path: 'metrics.json', size_bytes: 120, mime: 'application/json', uri: v1 + '/metrics.json' }]
                  : [
                      { path: 'metrics.json', size_bytes: 184, mime: 'application/json', uri: v2 + '/metrics.json' },
                      { path: 'report.html', size_bytes: 310, mime: 'text/html', uri: v2 + '/report.html' },
                    ],
              };
            } else if (sec === 'versions') {
              if (s.get('after') === 'version-page-2') {
                versionPageReads++;
                body = { status: 'ok', versions: [{ version: 2, version_uri: v2 }], has_more: false };
              } else {
                body = { status: 'ok', versions: [{ version: 1, version_uri: v1 }], has_more: true, next_after: 'version-page-2' };
              }
            }
            else if (sec === 'tasks') body = { status: 'ok', generation: 'gen-1', tasks: [] };
            else if (sec === 'task-history') body = { status: 'ok', generation: 'gen-1', 'task-history': [{ project_id: 'search', task_id: 'task:regression', task_title: 'Check regression', role: 'used', revision: 1, state: 'revoked', reason: 'Outdated warmup', at: '2026-12-05T06:00:00Z' }] };
            else body = { status: 'ok', outgoing: [], incoming: [] };
          } else if (p === '/api/artifacts/content') {
            const targetUri = s.get('uri') || '';
            assert.ok(!targetUri.startsWith('ra:'), 'Content endpoint must receive canonical URI, never shortlink/path');
            if (targetUri.endsWith('/report.html')) {
              body = { status: 'ok', binary: false, size_bytes: 310, text: '<h1>Отчёт HTML</h1><script>evil()</script>', truncated: false };
            } else {
              body = { status: 'ok', binary: false, size_bytes: 184, text: targetUri.includes('uid1') ? '{"p95": 8.4}\n' : '{"p95": 7.9}\n', truncated: false };
            }
          } else if (p === '/api/artifacts/diff') {
            const cursor = s.get('after');
            if (cursor) {
              assert.equal(cursor, 'more-uses');
              assert.equal(s.get('before'), 'ra:111');
              assert.equal(s.get('after_version'), 'ra:222');
              if (!diffRetries++) return { ok: false, status: 503, json: async () => ({ error: 'Busy' }) };
              if (holdDiffPage) await holdDiffPage;
            }
            body = {
              status: 'ok', artifact_id: 'bench', before_uri: v1, after_uri: v2,
              has_more: !cursor, next_after: cursor ? null : 'more-uses',
              files: cursor ? [] : [{ path: 'metrics.json', change: 'changed', before: { sha256: 'a', size_bytes: 120 }, after: { sha256: 'b', size_bytes: 184 } }],
              uses: (cursor ? [2] : [1]).map((version) => ({
                relation: 'uses', change: version === 1 ? 'removed' : 'added', source_path: 'report.md',
                path: 'metrics.json', artifact_id: 'bench', target_uri: (version === 1 ? v1 : v2) + '/metrics.json',
                card_title: 'Замеры', version,
              })),
            };
          }
          return { ok: true, status: 200, json: async () => body };
        };

        const findNode = (node, pred) => {
          if (pred(node)) return node;
          for (const c of node.childNodes) { const hit = findNode(c, pred); if (hit) return hit; }
          return null;
        };

        const bundleCode = fs.readFileSync(process.env.STORAGE_JS_PATH, 'utf8');
        eval(bundleCode);

        const assertNoDuplicateListeners = (node) => {
          for (const [evt, arr] of Object.entries(node.listeners || {})) {
            assert.ok(arr.length <= 1, `Element <${node.tag}> accumulated ${arr.length} '${evt}' listeners`);
          }
          for (const c of node.childNodes) assertNoDuplicateListeners(c);
        };

        (async () => {
          // 1. Admin tab renders uniqueBytes AND preserves full stats when verify returns 409 integrity_error
          location.hash = '#storage?tab=admin';
          await globalThis.RichiStorage.activate(location.hash);
          assert.match(mount.textContent, /Уникальных SHA-256: 2/);
          assert.match(mount.textContent, /2,05\s*КБ/);
          const verifyBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Проверить целостность'));
          await verifyBtn.dispatchAsync('click', {});
          assert.match(mount.textContent, /Повреждено: 1 · Отсутствует: 0 · Сирот: 2/);
          assert.match(mount.textContent, /deadbeef1234/);
          assert.equal(recordedPosts[0].headers['X-Richi-Map-Secret'], 'secret-tok');
          assert.equal(recordedPosts[0].headers['X-Richi-Storage-Store'], 'store-key-alpha');

          // 2. Shortlink diff (`ra:before` / `ra:after`) uses canonical before_uri/after_uri when loading file preview
          location.hash = '#storage?tab=diff&before=ra%3A111&after=ra%3A222';
          await globalThis.RichiStorage.activate(location.hash);
          assert.match(mount.textContent, /report\.md/, 'Diff uses table must display source_path');
          assert.match(mount.textContent, /120 Б → 184 Б/, 'Diff files table must display nested before/after size_bytes');
          const previewBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Текст до / после'));
          await previewBtn.dispatchAsync('click', {});
          assert.match(mount.textContent, /"p95": 8\.4/);
          assert.match(mount.textContent, /"p95": 7\.9/);

          const loadMore = () => findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Показать ещё');
          const scrollPane = findNode(mount, (n) => n.className === 'st-diff-wrap');
          scrollPane.scrollTop = 320;
          await loadMore().dispatchAsync('click');
          assert.match(mount.textContent, /Не удалось загрузить продолжение/);
          assert.equal(document.getElementById('st-diff-preview')?.textContent.includes('"p95"'), true);
          const retryPage = findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Повторить загрузку');
          await retryPage.dispatchAsync('click');
          assert.equal(loadMore(), null);
          assert.equal(findNode(mount, (n) => n.className === 'st-diff-wrap'), scrollPane);
          assert.equal(scrollPane.scrollTop, 320);
          assert.equal(findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Текст до / после')), previewBtn);
          const compareSource = findNode(mount, (n) => n.tag === 'button' && n.textContent.startsWith('Сравнить metrics.json'));
          await compareSource.dispatchAsync('click', {});
          assert.match(mount.textContent, /До · v1/);
          assert.match(mount.textContent, /После · v2/);
          await globalThis.RichiStorage.activate(location.hash);
          let releasePage;
          holdDiffPage = new Promise((resolve) => { releasePage = resolve; });
          const pendingPage = loadMore().dispatchAsync('click');
          const swap = findNode(mount, (n) => n.attrs['aria-label'] === 'Поменять версии местами');
          await swap.dispatchAsync('click', {});
          releasePage();
          await pendingPage;
          assert.equal(findNode(mount, (n) => n.tag === 'button' && n.textContent.startsWith('Сравнить metrics.json')), null,
            'A late page for the original version pair must not reappear after swapping versions');
          assert.equal(document.getElementById('st-diff-after').value, 'ra:111');
          assert.equal(document.getElementById('st-diff-preview'), null);

          await globalThis.RichiStorage.activate('#storage?tab=diff');
          assert.equal(document.getElementById('st-diff-before').value, '');
          assert.equal(document.getElementById('st-diff-after').value, '');
          assert.doesNotMatch(mount.textContent, /120 Б → 184 Б/);

          // 3. Multi-project filter reset on hash navigation (#storage?project=search&task=task:regression -> #storage)
          location.hash = `#storage?project=search&task=task%3Aregression&uri=${encodeURIComponent(v2 + '/report.html')}`;
          await globalThis.RichiStorage.activate(location.hash);
          const iframeEl = findNode(mount, (n) => n.tag === 'iframe');
          assert.ok(iframeEl, 'HTML file must render sandboxed iframe');
          assert.ok(versionPageReads > 0, 'Version selector follows server cursors before naming the latest version');
          const versionSelect = findNode(mount, (n) => n.attrs['aria-label'] === 'Выбор версии артефакта');
          assert.deepEqual(versionSelect.childNodes.map((n) => n.textContent), ['v1 (историч.)', 'v2 (актуальная)']);
          assert.equal(iframeEl.attrs.sandbox, '');
          assert.match(iframeEl.srcdoc, /default-src 'none'/);

          location.hash = '#storage';
          await globalThis.RichiStorage.activate(location.hash);
          const projSelect = findNode(mount, (n) => n.attrs.id === 'st-project-select');
          assert.equal(projSelect.value, '', 'Navigating back to #storage in multi-project workspace must clear project filter');

          assert.equal(location.hash, '#storage', 'Automatic desktop preview must keep the explorer history entry');
          assert.equal(findNode(mount, (n) => n.tag === 'iframe'), null, 'Returning to the explorer restores the default file');

          // A failed tree after switching projects cannot retain the previous project’s file or controls.
          projSelect.value = 'other';
          await projSelect.dispatchAsync('change', { target: projSelect });
          assert.equal(location.hash, '#storage?project=other');
          assert.match(mount.textContent, /Дерево временно недоступно/);
          assert.equal(findNode(mount, (n) => n.className === 'st-file-switcher'), null);
          const retryTree = findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Повторить');
          await retryTree.dispatchAsync('click');
          assert.match(mount.textContent, /В этом разделе нет материалов/);

          // Missing explicit targets must not open another file.
          await globalThis.RichiStorage.activate('#storage?id=missing');
          assert.match(mount.textContent, /Карточка «missing» не найдена/);
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}&file=missing.csv`);
          assert.match(mount.textContent, /нет файла «missing.csv»/);
          assert.equal(findNode(mount, (n) => n.className === 'st-file-switcher'), null);

          // Clearing the query cancels the pending autocomplete. ArrowUp from an unopened selection starts at the last result.
          await globalThis.RichiStorage.activate('#storage');
          const searchInput = document.getElementById('st-search-input');
          searchInput.value = 'report';
          await searchInput.dispatchAsync('input', { target: searchInput });
          await searchInput.dispatchAsync('keydown', { key: 'Escape' });
          await new Promise((r) => setTimeout(r, 120));
          assert.equal(searchInput.attrs['aria-expanded'], 'false');
          searchInput.value = 'report';
          await searchInput.dispatchAsync('input', { target: searchInput });
          await new Promise((r) => setTimeout(r, 120));
          await searchInput.dispatchAsync('keydown', { key: 'ArrowUp', preventDefault() {} });
          assert.equal(searchInput.attrs['aria-activedescendant'], 'st-suggestion-1');
          await searchInput.dispatchAsync('keydown', { key: 'Escape', preventDefault() {} });
          await searchInput.dispatchAsync('keydown', { key: 'Escape' });

          // 4. Out-of-order AbortController check: slow v1 followed by fast v2 must keep v2 active
          delayV1Resolve = true;
          const slowOpen = globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v1)}`);
          await new Promise((r) => setTimeout(r, 10));
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}`);
          await slowOpen.catch(() => {});
          assert.match(mount.textContent, /v2 \(актуальная\)/);

          // Desktop tree, reading mode, and mobile back must each expose one usable navigation path.
          const visibleGrid = () => findNode(mount, (n) => n.className.startsWith('st-catalog-grid'));
          const fileStrip = () => findNode(mount, (n) => n.className === 'st-bundle-strip');
          const buttonWithText = (t) => findNode(mount, (n) => n.tag === 'button' && n.textContent === t);
          assert.equal(fileStrip(), null, 'The tree already displays the files on desktop');
          await buttonWithText('⤢ Чтение').dispatchAsync('click');
          assert.ok(fileStrip(), 'Full-width reading exposes the file strip');
          mount.clientWidth = 360;
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}`);
          assert.match(visibleGrid().className, /is-single-pane/);
          assert.doesNotMatch(visibleGrid().className, /is-tree-collapsed/);
          assert.equal(buttonWithText('⤢ Чтение'), null);
          assert.ok(fileStrip());
          await buttonWithText('← Проводник').dispatchAsync('click');
          assert.doesNotMatch(visibleGrid().className, /is-mobile-detail|is-tree-collapsed/);
          assert.ok(findNode(mount, (n) => n.attrs.id === 'st-filter-toggle'));
          mount.clientWidth = 1280;
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}`);
          assert.doesNotMatch(visibleGrid().className, /is-tree-collapsed/);
          assert.equal(fileStrip(), null);

          // 5. Tasks & Tags POST payloads (tag, reinstate) + 403 not_editing secret eviction + 0 listener leaks
          const tasksTabBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Задачи и теги'));
          await tasksTabBtn.dispatchAsync('click', {});
          assert.match(mount.textContent, /Восстановить \(reinstate\)/);
          assert.match(mount.textContent, /rev 1 \(отозвана\)/);

          const linkFilter = findNode(mount, (n) => n.attrs['aria-label'] === 'Поиск задачи для привязки');
          const linkForm = linkFilter.parentNode;
          await linkFilter.dispatchAsync('input', {target:{value:'no match'}});
          assert.match(linkForm.textContent, /Задач не найдено/);
          const linkButton = findNode(linkForm, (n) => n.tag === 'button' && n.attrs.type === 'submit');
          assert.ok('disabled' in linkButton.attrs || linkButton.disabled);
          await linkForm.dispatchAsync('submit', {preventDefault() {}});
          assert.equal(recordedPosts.filter((r) => r.path === '/api/artifacts/link').length, 0);
          await linkFilter.dispatchAsync('input', {target:{value:'other match'}});
          assert.equal(findNode(linkForm, (n) => n.tag === 'select').value, 'task:other');
          await linkForm.dispatchAsync('submit', {preventDefault() {}});
          const taskLink = recordedPosts.find((r) => r.path === '/api/artifacts/link');
          assert.equal(taskLink.body.project, 'other');
          assert.equal(taskLink.body.task, 'task:other');
          assert.equal(taskLink.body.target, v2);

          const reinstateBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Восстановить (reinstate)'));
          reinstateBtn.focus();
          await reinstateBtn.dispatchAsync('click', {});
          const reasonDialog = document.getElementById('st-reason-dialog');
          assert.equal(reasonDialog.open, true);
          assert.equal(document.activeElement.attrs.id, 'st-reason-input');
          await reasonDialog.dispatchAsync('cancel', { preventDefault() {} });
          assert.equal(document.activeElement, reinstateBtn);
          assert.equal(document.getElementById('st-reason-dialog'), null);
          await reinstateBtn.dispatchAsync('click', {});
          const reasonInp = findNode(mount, (n) => n.attrs.id === 'st-reason-input');
          reasonInp.value = 'Verified warmup parameters';
          await reasonInp.dispatchAsync('input', { target: reasonInp });
          assert.equal(globalThis.RichiStorage.hasUnsavedDraft(), true);
          const dialogForm = findNode(mount, (n) => n.tag === 'form' && n.className === 'st-dialog');
          await dialogForm.dispatchAsync('submit', { preventDefault() {} });

          const reinstatePost = recordedPosts.find((r) => r.path === '/api/artifacts/reinstate');
          assert.ok(reinstatePost, 'Reinstate form submit must POST /api/artifacts/reinstate');
          assert.equal(reinstatePost.body.expected_revision, 1);
          assert.equal(reinstatePost.body.expected_generation, 'gen-1');
          assert.equal(reinstatePost.body.reason, 'Verified warmup parameters');

          // Trigger 403 not_editing on tag delete -> clears sessionStorage secret and downgrades UI to read-only
          rejectEditNext = true;
          const delTagBtn = findNode(mount, (n) => n.tag === 'button' && n.attrs.title === 'Удалить тег #p95');
          await delTagBtn.dispatchAsync('click', {});
          assert.equal(secretTok, null, '403 not_editing must clear stale edit secret from sessionStorage');
          assert.match(mount.textContent, /Только чтение/);

          assertNoDuplicateListeners(mount);
        })().catch((err) => { console.error(err); process.exit(1); });
        """
        proc = subprocess.run(
            [shutil.which("node"), "-e", script],
            env={**os.environ, "STORAGE_JS_PATH": str(STORAGE_JS)},
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_map_html_cold_start_defer_order_activates_storage_and_keeps_data_note(self):
        """Executing map.html inline script BEFORE deferred storage-panel.js on #storage must activate cleanly."""
        script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');

        class FakeClassList {
          constructor(owner) { this.owner = owner; this.set = new Set(); }
          add(...cls) { for (const c of cls) this.set.add(c); this._sync(); }
          remove(...cls) { for (const c of cls) this.set.delete(c); this._sync(); }
          toggle(c, force) {
            const next = force === undefined ? !this.set.has(c) : Boolean(force);
            if (next) this.set.add(c); else this.set.delete(c);
            this._sync();
            return next;
          }
          contains(c) { return this.set.has(c); }
          _sync() { this.owner.className = Array.from(this.set).join(' '); }
        }

        class FakeEl {
          constructor(tag, id = '') {
            this.tag = tag;
            this.tagName = tag.toUpperCase();
            this.id = id;
            this.parentNode = null;
            this.childNodes = [];
            this.attrs = id ? { id } : {};
            this.dataset = {};
            this.style = { props: {}, setProperty(k, v) { this.props[k] = String(v); }, removeProperty(k) { delete this.props[k]; } };
            this.className = '';
            this.classList = new FakeClassList(this);
            this.hidden = false;
            this.disabled = false;
            this.checked = false;
            this.clientWidth = 1280;
            this.clientHeight = 800;
            this.listeners = {};
            this._val = '';
          }
          get value() { return this._val; }
          set value(v) { this._val = String(v ?? ''); }
          get textContent() {
            if (this.tag === '#text') return this.nodeValue || '';
            return this.childNodes.map((c) => c.textContent).join('');
          }
          set textContent(v) {
            this.childNodes = [];
            if (v !== '' && v !== null && v !== undefined) {
              const t = new FakeEl('#text');
              t.nodeValue = String(v);
              this.appendChild(t);
            }
          }
          set innerHTML(_v) { this.childNodes = []; }
          get innerHTML() { return ''; }
          replaceChildren(...nodes) {
            this.childNodes = [];
            this.append(...nodes);
          }
          append(...nodes) {
            for (const n of nodes) {
              if (typeof n === 'string') {
                const t = new FakeEl('#text');
                t.nodeValue = n;
                this.appendChild(t);
              } else if (n) {
                this.appendChild(n);
              }
            }
          }
          appendChild(n) {
            if (n.parentNode) n.parentNode.removeChild(n);
            n.parentNode = this;
            this.childNodes.push(n);
            return n;
          }
          insertBefore(n, ref) {
            if (n.parentNode) n.parentNode.removeChild(n);
            n.parentNode = this;
            const i = ref ? this.childNodes.indexOf(ref) : -1;
            if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n);
            return n;
          }
          removeChild(n) {
            const i = this.childNodes.indexOf(n);
            if (i >= 0) { this.childNodes.splice(i, 1); n.parentNode = null; }
            return n;
          }
          replaceChild(next, old) {
            const i = this.childNodes.indexOf(old);
            if (next.parentNode) next.parentNode.removeChild(next);
            next.parentNode = this;
            old.parentNode = null;
            this.childNodes[i] = next;
            return old;
          }
          setAttribute(k, v) { this.attrs[k] = String(v); }
          getAttribute(k) { return this.attrs[k] ?? null; }
          removeAttribute(k) { delete this.attrs[k]; }
          addEventListener(e, fn, opts) {
            if (!this.listeners[e]) this.listeners[e] = [];
            this.listeners[e].push({ fn, once: Boolean(opts && opts.once) });
          }
          removeEventListener(e, fn) {
            if (!this.listeners[e]) return;
            this.listeners[e] = this.listeners[e].filter((x) => x.fn !== fn);
          }
          dispatch(e, ev = {}) {
            const list = [...(this.listeners[e] || [])];
            if (this.listeners[e]) this.listeners[e] = this.listeners[e].filter((x) => !x.once);
            for (const item of list) item.fn(ev);
          }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          closest() { return null; }
          getBoundingClientRect() { return { left: 0, top: 0, width: 1280, height: 800 }; }
          getContext() {
            return new Proxy({}, { get: () => () => ({ width: 40 }) });
          }
        }

        const elements = new Map();
        const getOrCreate = (id, tag = 'div') => {
          if (!elements.has(id)) elements.set(id, new FakeEl(tag, id));
          return elements.get(id);
        };
        getOrCreate('canvas', 'canvas');
        getOrCreate('storage-panel', 'section').hidden = true;
        getOrCreate('data-note', 'span');
        getOrCreate('view-hint', 'span');

        const winListeners = {};
        globalThis.window = globalThis;
        globalThis.addEventListener = (e, fn, opts) => {
          if (!winListeners[e]) winListeners[e] = [];
          winListeners[e].push({ fn, once: Boolean(opts && opts.once) });
        };
        globalThis.removeEventListener = (e, fn) => {
          if (!winListeners[e]) return;
          winListeners[e] = winListeners[e].filter((x) => x.fn !== fn);
        };
        globalThis.dispatchEvent = (ev) => {
          const type = ev.type;
          const list = [...(winListeners[type] || [])];
          if (winListeners[type]) winListeners[type] = winListeners[type].filter((x) => !x.once);
          for (const item of list) item.fn(ev);
        };
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        globalThis.HashChangeEvent = class { constructor(type) { this.type = type; } };
        globalThis.ResizeObserver = class { observe() {} disconnect() {} };
        globalThis.Option = class extends FakeEl {
          constructor(text = '', val = '') { super('option'); this.textContent = text; this.value = val; }
        };
        const realSetTimeout = globalThis.setTimeout;
        globalThis.setInterval = () => 1;
        globalThis.clearInterval = () => {};
        globalThis.setTimeout = (fn, ms) => (ms > 200 ? 1 : realSetTimeout(fn, ms));
        globalThis.clearTimeout = () => {};
        globalThis.requestAnimationFrame = () => 1;
        globalThis.cancelAnimationFrame = () => {};
        globalThis.devicePixelRatio = 1;
        globalThis.innerWidth = 1280;
        globalThis.innerHeight = 800;

        const docBody = new FakeEl('body');
        globalThis.document = {
          readyState: 'loading',
          body: docBody,
          documentElement: new FakeEl('html'),
          createElement: (t) => new FakeEl(t),
          createTextNode: (txt) => { const n = new FakeEl('#text'); n.nodeValue = String(txt); return n; },
          getElementById: (id) => getOrCreate(id),
          querySelector: () => new FakeEl('div'),
          querySelectorAll: () => [],
          addEventListener: (e, fn, opts) => docBody.addEventListener(e, fn, opts),
        };
        globalThis.location = { hash: '#storage?tab=admin', pathname: '/', search: '', href: 'http://127.0.0.1/#storage?tab=admin' };
        globalThis.history = { state: null, pushState: (st, _t, h) => { history.state = st; location.hash = h; }, replaceState: (st, _t, h) => { history.state = st; location.hash = h; } };
        globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
        globalThis.sessionStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

        let overviewCalls = 0;
        globalThis.fetch = async (url) => {
          const u = new URL(url, 'http://127.0.0.1');
          const p = u.pathname;
          if (p === '/api/storage/overview') {
            overviewCalls += 1;
            return {
              ok: true, status: 200,
              json: async () => ({
                status: 'ok', editing: false, writable: false, workspace: 'alpha', cli_prefix: 'richi --workspace alpha',
                store_status: 'ready', schema_version: 7, projects: [{ id: 'search', name: 'Search' }],
                tasks: [], recent_tasks: [], task_totals: { total: 0, with_artifacts: 0 },
                artifact_types: [], tags: [], counts: { cards: 3, versions: 5 },
                storage_stats: { artifact_objects: { logical_bytes: 1024, unique_bytes: 512, unique_objects: 1 }, database_files: {}, files: { areas: { artifact_objects: { bytes: 400 } } } },
              }),
            };
          }
          if (p === '/api/artifacts/list') return { ok: true, status: 200, json: async () => ({ status: 'ok', rows: [], count: 3, has_more: false }) };
          if (p === '/api/storage/tree') return { ok: true, status: 200, json: async () => ({ status: 'ok', cards: [] }) };
          if (p === '/api/graph') return { ok: true, status: 200, json: async () => ({ meta: { workspace: 'alpha', editing: false }, nodes: [], edges: [], projects: [], kinds: [] }) };
          return { ok: true, status: 200, json: async () => ({ status: 'ok', workspaces: [], current: 'alpha' }) };
        };

        const html = fs.readFileSync(process.env.MAP_HTML_PATH, 'utf8');
        const inlineMatch = html.match(/<script>([\s\S]*?)<\/script>/);
        assert.ok(inlineMatch, 'Inline script in map.html must exist');

        (async () => {
          // Step 1: Execute map.html inline script FIRST while RichiStorage is undefined (real <script defer> order!)
          eval(inlineMatch[1]);
          assert.equal(docBody.classList.contains('storage-mode'), true, 'Body must get storage-mode class on cold start');
          assert.equal(getOrCreate('storage-panel').hidden, false, 'Storage panel must be visible on cold start');
          assert.equal(overviewCalls, 0, 'RichiStorage has not loaded yet');

          // Step 2: Now execute deferred storage-panel.js and wait for async activation
          const storageBundle = fs.readFileSync(process.env.STORAGE_JS_PATH, 'utf8');
          eval(storageBundle);
          document.readyState = 'complete';
          docBody.dispatch('DOMContentLoaded');
          await new Promise((r) => setTimeout(r, 40));

          assert.ok(overviewCalls >= 1, 'Deferred storage-panel.js must auto-activate via richi-storage-ready without waiting for hashchange');
          assert.match(getOrCreate('storage-panel').textContent, /Панель управления хранилищем/);
          assert.match(getOrCreate('data-note').textContent, /Хранилище/, '#data-note must retain Storage note even after loadGraph resolves');
        })().catch((err) => { console.error(err); process.exit(1); });
        """
        proc = subprocess.run(
            [shutil.which("node"), "-e", script],
            env={**os.environ, "MAP_HTML_PATH": str(MAP_HTML), "STORAGE_JS_PATH": str(STORAGE_JS)},
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
