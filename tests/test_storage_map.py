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
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

try:
    from cli_environment import cli_environment
except ModuleNotFoundError:
    from tests.cli_environment import cli_environment
from richi import artifact_workspace, map_access, memory, serve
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

    def request(self, method, path, body=None, *, key="", origin=None, host="127.0.0.1:19877", raw_response=False):
        page = object.__new__(self.handler)
        page.command = method
        page.path = path
        page.server = SimpleNamespace(server_address=("127.0.0.1", 19877))
        page.headers = Message()
        page.headers["Host"] = host
        if origin is not False:
            page.headers["Origin"] = self.origin if origin is None else origin
        if key:
            page.headers[map_access.HEADER] = key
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
        self.assertTrue(bench_card["has_forks"])
        self.assertEqual([v["version"] for v in bench_card["versions"]], [1, 2])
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

        # Single file verified download.
        code, headers, raw_bytes = self.request(
            "GET",
            f"/api/artifacts/download?uri={self.alpha.bench_v1}/metrics.json&project=search",
            raw_response=True,
        )
        self.assertEqual(code, 200)
        self.assertIn("attachment;", headers["Content-Disposition"])
        self.assertEqual(json.loads(raw_bytes.decode("utf-8"))["p95_ms"], 8.4)

        # Multi-file version ZIP download.
        code, headers, zip_bytes = self.request(
            "GET",
            f"/api/artifacts/download?uri={self.alpha.bench_v1}&project=search",
            raw_response=True,
        )
        self.assertEqual(code, 200)
        self.assertEqual(headers["Content-Type"], "application/zip")
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            self.assertEqual(sorted(zf.namelist()), ["metrics.json", "run.log"])
            self.assertEqual(json.loads(zf.read("metrics.json").decode("utf-8"))["p95_ms"], 8.4)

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
            const built = buildStorageHash({ tab: 'admin', project: 'richi' });
            assert.equal(built, '#storage?tab=admin&project=richi');
            assert.equal(detectFileKind('report.html', false), 'html');
            assert.equal(detectFileKind('report.html', true), 'binary');
            console.log(JSON.stringify({
              backup: buildBundleCommand("richi --config '/tmp/my space/cfg.json' --db '/tmp/my space/db.sqlite'", 'backup'),
              restore: buildBundleCommand('richi --workspace richi', 'restore'),
              exportCmd: buildBundleCommand('richi --workspace richi', 'export', 'ra:16PpOhEDADu0S3zb'),
              migrate: buildBundleCommand('richi --workspace richi', 'migrate'),
            }));
            """
        )
        parser = memory.parser()
        parsed_backup = parser.parse_args(shlex.split(commands["backup"])[1:])
        self.assertEqual((parsed_backup.command, parsed_backup.action, parsed_backup.config),
                         ("artifact", "backup", "/tmp/my space/cfg.json"))
        parsed_restore = parser.parse_args(shlex.split(commands["restore"])[1:])
        self.assertEqual((parsed_restore.command, parsed_restore.action), ("artifact", "restore"))
        parsed_export = parser.parse_args(shlex.split(commands["exportCmd"])[1:])
        self.assertEqual((parsed_export.command, parsed_export.action, parsed_export.uri),
                         ("artifact", "export", "ra:16PpOhEDADu0S3zb"))
        parsed_migrate = parser.parse_args(shlex.split(commands["migrate"])[1:])
        self.assertEqual(parsed_migrate.command, "migrate")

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
              addEventListener(evt, fn) { this.listeners[evt] = fn; }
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

            benchEl.listeners.click({});
            assert.equal(clicked, 'bench');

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
          addEventListener(e, fn) { this.listeners[e] = fn; }
          removeEventListener(e) { delete this.listeners[e]; }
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
          getElementById: (id) => (id === 'storage-panel' ? mount : id === 'data-note' ? dataNote : null),
          addEventListener: () => {},
        };
        globalThis.location = { hash: '#storage' };
        globalThis.history = { state: null, pushState: (_s, _t, h) => { location.hash = h; }, replaceState: (_s, _t, h) => { location.hash = h; } };
        globalThis.localStorage = { getItem: () => null, setItem: () => {} };
        globalThis.sessionStorage = { getItem: () => 'secret-tok' };

        const v1 = 'richi://artifact/store1/bench/uid1';
        const v2 = 'richi://artifact/store1/bench/uid2';
        globalThis.fetch = async (url) => {
          const u = new URL(url, 'http://127.0.0.1');
          const p = u.pathname;
          const s = u.searchParams;
          let body = { status: 'ok' };
          if (p === '/api/storage/overview') {
            body = {
              status: 'ok', editing: true, workspace: 'alpha', cli_prefix: 'richi --workspace alpha',
              store_status: 'ready', schema_version: 7, generation: 'gen-1',
              projects: [{ id: 'search', name: 'Search' }],
              tasks: [{ id: 'task:regression', title: 'Check regression', project_id: 'search', projects: ['search'], artifact_count: 1 }],
              recent_tasks: [{ id: 'task:regression', title: 'Check regression', project_id: 'search', projects: ['search'], artifact_count: 1 }],
              task_totals: { total: 1, with_artifacts: 1 },
              artifact_types: ['benchmark'], tags: ['p95'],
              counts: { cards: 1, versions: 2 },
              storage_stats: s.get('deep') ? {
                artifact_objects: { logical_bytes: 4096, unique_bytes: 2048, unique_objects: 2 },
                database_files: { main: { bytes: 8192 }, wal: { bytes: 0 } },
                files: { areas: { artifact_objects: { bytes: 1500 } } },
              } : null,
            };
          } else if (p === '/api/artifacts/list') {
            body = s.get('count')
              ? { status: 'ok', count: 1 }
              : { status: 'ok', rows: [{ artifact_id: 'bench', title: 'Замеры', version: 2, project_id: 'search', matched_version_uri: v2, latest_version_uri: v2 }], has_more: false };
          } else if (p === '/api/storage/tree') {
            body = { status: 'ok', cards: [{ artifact_id: 'bench', title: 'Замеры', latest_version: 2, latest_version_uri: v2, has_forks: true, versions: [{ version: 1, version_uri: v1, files: [{ path: 'metrics.json', size_bytes: 120 }] }, { version: 2, version_uri: v2, files: [{ path: 'metrics.json', size_bytes: 184 }] }] }] };
          } else if (p === '/api/artifacts/show') {
            const sec = s.get('section');
            if (!sec) body = { status: 'ok', artifact_id: 'bench', version: 2, version_uri: v2, entry_path: 'metrics.json', card: { artifact_id: 'bench', title: 'Замеры', projects: ['search'], tags: ['p95'], updated_at: '2026-12-05T06:00:00Z' }, files: [{ path: 'metrics.json', size_bytes: 184, mime: 'application/json', uri: v2 + '/metrics.json' }] };
            else if (sec === 'versions') body = { status: 'ok', versions: [{ version: 1, version_uri: v1 }, { version: 2, version_uri: v2 }], has_more: false };
            else if (sec === 'tasks') body = { status: 'ok', generation: 'gen-1', tasks: [] };
            else if (sec === 'task-history') body = { status: 'ok', generation: 'gen-1', 'task-history': [{ project_id: 'search', task_id: 'task:regression', task_title: 'Check regression', role: 'used', revision: 1, state: 'revoked', reason: 'Outdated warmup', at: '2026-12-05T06:00:00Z' }] };
            else body = { status: 'ok', outgoing: [], incoming: [] };
          } else if (p === '/api/artifacts/content') {
            body = { status: 'ok', binary: false, size_bytes: 184, text: '{"p95": 7.9}\n', truncated: false };
          } else if (p === '/api/artifacts/diff') {
            body = {
              status: 'ok', before_uri: v1, after_uri: v2,
              files: [{ path: 'metrics.json', change: 'changed', before: { sha256: 'a', size_bytes: 120 }, after: { sha256: 'b', size_bytes: 184 } }],
              uses: [{ relation: 'uses', change: 'added', source_path: 'report.md', path: 'metrics.json', target_uri: v2 + '/metrics.json', card_title: 'Замеры', version: 2 }],
            };
          }
          return { ok: true, status: 200, json: async () => body };
        };

        const bundleCode = fs.readFileSync(process.env.STORAGE_JS_PATH, 'utf8');
        eval(bundleCode);

        (async () => {
          // 1. Admin tab renders uniqueBytes without ReferenceError
          location.hash = '#storage?tab=admin';
          await globalThis.RichiStorage.activate(location.hash);
          const adminText = mount.textContent;
          assert.match(adminText, /Уникальных SHA-256: 2/);
          assert.match(adminText, /2,05\s*КБ/);

          // 2. Diff tab renders source_path ('report.md') and nested before/after size_bytes ('120 Б → 184 Б')
          location.hash = `#storage?tab=diff&before=${encodeURIComponent(v1)}&after=${encodeURIComponent(v2)}`;
          await globalThis.RichiStorage.activate(location.hash);
          const diffText = mount.textContent;
          assert.match(diffText, /report\.md/, 'Diff uses table must display source_path');
          assert.match(diffText, /120 Б → 184 Б/, 'Diff files table must display nested before/after size_bytes');

          // 3. Catalog + Tasks & Tags subtab renders state='revoked' reinstate banner & Russian label
          location.hash = `#storage?project=search&uri=${encodeURIComponent(v2)}`;
          await globalThis.RichiStorage.activate(location.hash);
          // Find and click the 'tasks' tab button in the rendered tree
          const findBtn = (node, pred) => {
            if (node.tag === 'button' && pred(node.textContent)) return node;
            for (const c of node.childNodes) { const hit = findBtn(c, pred); if (hit) return hit; }
            return null;
          };
          const tasksTabBtn = findBtn(mount, (txt) => txt.includes('Задачи и теги'));
          assert.ok(tasksTabBtn, 'Tasks & Tags tab button must exist');
          await tasksTabBtn.listeners.click({});
          const tasksText = mount.textContent;
          assert.match(tasksText, /Восстановить \(reinstate\)/, 'Revoked task use must render reinstate CTA');
          assert.match(tasksText, /rev 1 \(отозвана\)/, 'Task history must map ev.state="revoked" to Russian label');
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


if __name__ == "__main__":
    unittest.main()
