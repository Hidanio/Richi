"""HTTP boundary, workspace isolation, edit authorization for the Storage tab."""

import io
import json
import os
from contextlib import closing
from email.message import Message
from pathlib import Path
import shlex
import shutil
import sqlite3
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import zipfile

try:
    from artifact_legacy_fixture import previous_artifact_layout
    from cli_environment import cli_environment
except ModuleNotFoundError:
    from tests.artifact_legacy_fixture import previous_artifact_layout
    from tests.cli_environment import cli_environment
from richi import artifact_objects, artifact_workspace, map_access, memory, serve, serve_artifacts
from richi_launcher import config as launcher_config, workspaces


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

    def test_map_citation_membership_checks_the_exact_file_in_the_current_workspace(self):
        uri = self.alpha.bench_v1 + "/metrics.json"
        _, manifest = self.request("GET", "/api/artifacts/show?" + urlencode({"uri": uri}))
        digest = manifest["file"]["sha256"]
        alias = self._cli(self.alpha.settings, "artifact", "shorten", uri)["short_uri"]

        def membership(project, target, sha=digest):
            return self.request("GET", "/api/storage/citation-membership?" + urlencode(
                dict(project=project, uri=target, sha256=sha)))

        for schema in (memory.SCHEMA, 7, 6):
            with self.subTest(schema=schema):
                if schema != memory.SCHEMA:
                    with closing(sqlite3.connect(self.alpha.database)) as conn, conn:
                        previous_artifact_layout(conn, schema)
                for target in (uri, alias):
                    self.assertEqual(membership("search", target), (200, {"member": True}))
                    self.assertEqual(membership("other", target), (200, {"member": False}))
                for target, sha in ((uri, "0" * 64), (uri + ".missing", digest), (self.beta.bench_v1, digest)):
                    status, response = membership("other", target, sha)
                    self.assertEqual((status, response["code"]), (404, "not_found"))
                self.assertEqual(membership("absent", uri)[0], 404)
                download = "/api/artifacts/download?" + urlencode({"uri": uri, "project": "search"})
                status, _, content = self.request("GET", download, raw_response=True)
                self.assertEqual((status, content), (200, b'{"p95_ms": 8.4}\n'))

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
        self.assertEqual(ov_ro["schema_version"], memory.SCHEMA)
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

    def test_full_path_suggestion_resolves_beyond_the_tree_file_limit(self):
        source = self.root / "many-files"
        source.mkdir()
        for i in range(200):
            (source / f"{i:03}.txt").write_text("baseline")
        path = "zone-31/control.csv"
        (source / "zone-31").mkdir()
        (source / path).write_text("latency,71.4\n")
        artifact = self._cli(self.alpha.settings, "artifact", "put", source, "--id", "large-probe",
                             "--type", "report", "--title", "Large probe", "--project", "search",
                             "--task", "task:compare", "--base", "0", "--request-id", "nested-manifest")
        status, tree = self.request("GET", "/api/storage/tree?project=search")
        self.assertEqual(status, 200)
        card = next(card for card in tree["cards"] if card["artifact_id"] == "large-probe")
        self.assertNotIn(path, [f["path"] for f in card["versions"][0]["files"]])
        for prefix in (path, "ZONE-31/contr", "control.csv"):
            query = urlencode({"project": "search", "prefix": prefix})
            status, result = self.request("GET", "/api/artifacts/suggest?" + query)
            self.assertEqual(status, 200, result)
            self.assertEqual([(hit["path"], hit["file_uri"]) for hit in result["suggestions"]],
                             [(path, artifact["version_uri"] + "/" + path)])

        # A renamed directory leaves the original full path only in the older task edition.
        (source / "zone-31").rename(source / "zone-32")
        current = self._cli(self.alpha.settings, "artifact", "put", source, "--id", "large-probe",
                            "--project", "search", "--task", "task:compare", "--base", artifact["version_uid"],
                            "--request-id", "renamed-directory")
        self._cli(self.alpha.settings, "artifact", "link", current["version_uri"], "--project", "search",
                  "--task", "task:compare", "--role", "used")
        first, second = artifact["version_uri"], current["version_uri"]

        def hits(prefix, project="search", **scope):
            query = urlencode(dict(project=project, prefix=prefix, **scope))
            code, page = self.request("GET", "/api/artifacts/suggest?" + query)
            self.assertEqual(code, 200, page)
            return sorted(item["file_uri"] for item in page["suggestions"])

        produced = dict(task="task:compare", role="produced", all_versions=1)
        used = dict(produced, role="used")
        new_path = "zone-32/control.csv"
        self.assertEqual(hits(path, all_versions=1), [first + "/" + path])
        self.assertEqual(hits(path, **produced), [first + "/" + path])
        self.assertEqual(hits(path, project="other", **produced), [])
        self.assertEqual(hits(path, general=1, all_versions=1), [])
        self.assertEqual(hits("control.csv", **produced), sorted([first + "/" + path, second + "/" + new_path]))
        self.assertEqual(hits("control.csv", **used), [second + "/" + new_path])
        self.assertEqual(hits("000.txt", **produced), [second + "/000.txt"])
        self.assertEqual(hits(path), [])
        cli = self._cli(self.alpha.settings, "artifact", "suggest", path, "--project", "search")
        self.assertEqual(cli["suggestions"], [])

    def test_cli_tags_round_trip_through_map_filters_suggestions_and_edits(self):
        project = "search"
        card = self._cli(self.alpha.settings, "artifact", "list", "--id", "bench")["rows"][0]
        # The CLI accepts these exact strings, including whitespace inside a tag.
        tags = ["a" * 200, "b" * 201, "замеры\t" + "я" * 205]
        for tag in tags:
            card = self._cli(self.alpha.settings, "artifact", "tag", "bench", "--add", tag,
                             "--expected-updated-at", card["updated_at"])
        status, overview = self.request("GET", "/api/storage/overview")
        self.assertEqual(status, 200)
        self.assertEqual(set(overview["tags"]), set(tags))

        for tag in tags:
            with self.subTest(tag=tag):
                query = urlencode({"project": project, "tag": tag})
                for path, key in (("/api/artifacts/list", "rows"), ("/api/storage/tree", "cards")):
                    status, result = self.request("GET", path + "?" + query)
                    self.assertEqual(status, 200, result)
                    self.assertEqual([row["artifact_id"] for row in result[key]], ["bench"])
                query = urlencode({"project": project, "tag": tag, "prefix": tag})
                status, result = self.request("GET", "/api/artifacts/suggest?" + query)
                self.assertEqual(status, 200, result)
                self.assertEqual(result["suggestions"], [{"kind": "tag", "label": tag}])

        for action in ("remove", "add"):
            status, card = self.request("POST", "/api/artifacts/tag",
                {"id": "bench", "project": project, action: tags, "expected_updated_at": card["updated_at"]},
                key=self.secret)
            self.assertEqual(status, 200, card)
            self.assertEqual(set(card["tags"]), set(tags) if action == "add" else set())

        for selector in ("task", "project"):
            status, result = self.request("GET", "/api/artifacts/list?" + urlencode({selector: "x" * 201}))
            self.assertEqual((status, result["code"]), (400, "invalid_request"))
        status, result = self.request("GET", "/api/artifacts/list?tag=" + "x" * serve_artifacts.QUERY_LIMIT)
        self.assertEqual((status, result["code"]), (413, "limit_exceeded"))

    def test_tracker_and_project_classify_the_exact_cited_artifact_in_their_project(self):
        settings = self.alpha.settings
        report = self.alpha.rep_v1 + "/" + self.alpha.report_name
        digest = self._cli(settings, "artifact", "show", report)["file"]["sha256"]
        self._cli(settings, "artifact", "link", "bench", "--project", "other")
        self._sqlwrite(settings, "entry", {
            "id": "shared", "kind": "task", "title": "Shared", "summary": "Read both reports",
            "knowledge_state": "confirmed", "project_ids": ["search", "other"],
            "sources": [{"reference": report, "type": "artifact", "sha256": digest},
                        {"reference": self.alpha.bench_v1, "type": "artifact"},
                        {"reference": "https://reports.example/run"}],
        })
        other = self.root / "other-alpha"

        def project_source(reference):
            self._sqlwrite(settings, "project", {"id": "other", "name": "Other", "repo_path": str(other),
                                                "source": reference})
            status, page = self.request("GET", "/api/project?project=other")
            self.assertEqual(status, 200)
            return page["project_card"]["sources"][0]

        for project, expected in (("other", [False, True, None]), ("search", [True, True, None]), ("", [None]*3)):
            status, card = self.request("GET", "/api/tracker/card?" + urlencode(
                dict(ref="entry:shared", **({"project": project} if project else {}))))
            self.assertEqual(status, 200)
            self.assertEqual([source.get("in_project") for source in card["card"]["sources"]], expected)

        short = self._cli(settings, "artifact", "shorten", report)["short_uri"]
        for reference in (report, short):
            self.assertIs(project_source(reference)["in_project"], False)
        self.assertIs(project_source(self.alpha.bench_v1)["in_project"], True)
        for reference in (self.alpha.rep_v1 + "/absent", self.beta.rep_v1, "ra:bad", "https://reports.example/run"):
            self.assertNotIn("in_project", project_source(reference))

        # In a pre-catalog schema the tracker still displays a supplied reference.
        with closing(sqlite3.connect(settings.database)) as conn, conn:
            conn.execute("PRAGMA user_version=5")
        self.assertNotIn("in_project", project_source(report))
        status, card = self.request("GET", "/api/tracker/card?project=other&ref=entry:shared")
        self.assertEqual(status, 200)
        self.assertTrue(all("in_project" not in source for source in card["card"]["sources"]))

    def test_exact_task_membership_outside_the_ranked_search_page(self):
        settings = self.alpha.settings
        task = "audit-daily"
        self._cli(settings, "artifact", "link", "bench", "--project", "other")
        for tid in [task] + [f"{task}-{n:03}" for n in range(30)]:
            self._sqlwrite(settings, "entry", {
                "id": tid, "kind": "task", "project_ids": ["search", "other"],
                "title": tid, "summary": "Check latency", "knowledge_state": "confirmed",
            })
            for project in ("search", "other"):
                self._cli(settings, "artifact", "link", self.alpha.bench_v1 if tid == task else self.alpha.bench_v2,
                          "--project", project, "--task", tid, "--role", "used")

        code, ranked = self.request("GET", "/api/storage/tasks?" + urlencode(dict(project="other", q=task, limit=20)))
        self.assertEqual((code, len(ranked["tasks"])), (200, 20))
        self.assertNotIn(task, [row["id"] for row in ranked["tasks"]])
        code, overview = self.request("GET", "/api/storage/overview")
        self.assertEqual(code, 200)
        self.assertNotIn(task, [row["id"] for row in overview["tasks"]])

        def membership(project, tid):
            return self.request("GET", "/api/storage/task-membership?" + urlencode(dict(project=project, task=tid)))

        for project in ("search", "other"):
            self.assertEqual(membership(project, task), (200, {"member": True}))
            query = urlencode(dict(project=project, task=task, role="used"))
            code, cards = self.request("GET", "/api/artifacts/list?" + query)
            self.assertEqual((code, [row["matched_version_uri"] for row in cards["rows"]]), (200, [self.alpha.bench_v1]))
        self.assertEqual(membership("other", "task:regression"), (200, {"member": False}))
        self.assertEqual(membership("other", "audit-dail"), (200, {"member": False}))
        with artifact_workspace.operation_lock(settings, exclusive=True, create=True):
            code, response = membership("other", task)
        self.assertEqual((code, response["code"]), (503, "busy"))

    def test_workspace_task_counts_deduplicate_shared_cards(self):
        settings = self.alpha.settings
        task = "task:shared-review"
        self._sqlwrite(settings, "entry", {
            "id": task, "kind": "task", "project_ids": ["search", "other"],
            "title": "Shared review", "summary": "Review", "knowledge_state": "confirmed",
        })
        self._cli(settings, "artifact", "link", "bench", "--project", "other")
        for project in ("search", "other"):
            self._cli(settings, "artifact", "link", self.alpha.bench_v2,
                      "--project", project, "--task", task, "--role", "used")
        for scope in ({}, {"project": "search"}, {"project": "other"}):
            with self.subTest(scope=scope):
                status, tasks = self.request("GET", "/api/storage/tasks?" + urlencode(dict(scope, q=task)))
                self.assertEqual(status, 200)
                row, = tasks["tasks"]
                status, catalog = self.request("GET", "/api/artifacts/list?" + urlencode(dict(scope, task=task, count=1)))
                self.assertEqual((status, catalog["count"]), (200, 1))
                self.assertEqual((row["artifact_count"], row["produced_count"], row["used_count"]), (1, 0, 1))
                expected = {scope["project"]: 1} if scope else {"search": 1, "other": 1}
                self.assertEqual(row["project_artifact_counts"], expected)

    def test_map_reads_the_long_canonical_file_uri_from_the_manifest(self):
        relative = "/".join(["я" * 80] * 4 + ["замеры.txt"])
        folder = self.root / "long-manifest"
        file = folder / relative
        file.parent.mkdir(parents=True)
        file.write_text("точный файл\n", encoding="utf-8")
        version = self._cli(
            self.alpha.settings, "artifact", "put", folder, "--id", "long-path", "--base", "0",
            "--project", "search", "--type", "report", "--title", "Отчёт", "--request-id", "long-file",
        )
        status, manifest = self.request("GET", "/api/artifacts/show?" + urlencode({"uri": version["version_uri"]}))
        self.assertEqual(status, 200)
        uri = manifest["files"][0]["uri"]
        self.assertGreater(len(uri), 2048)
        query = urlencode({"uri": uri, "project": "search"})
        self.assertEqual(self.request("GET", "/api/artifacts/show?" + query)[1]["file"]["path"], relative)
        self.assertEqual(self.request("GET", "/api/artifacts/content?" + query)[1]["text"], "точный файл\n")
        code, _, data = self.request("GET", "/api/artifacts/download?" + query, raw_response=True)
        self.assertEqual((code, data), (200, file.read_bytes()))
        status, short = self.request("POST", "/api/artifacts/shorten", {"uri": uri, "project": "search"}, key=self.secret)
        self.assertEqual(status, 200)
        self.assertTrue(short["short_uri"].startswith("ra:"))
        other = urlencode({"uri": uri, "project": "other"})
        self.assertEqual(self.request("GET", "/api/artifacts/content?" + other)[0], 404)

    def test_history_accepts_its_own_cursor_for_a_long_task_id(self):
        uri = self.alpha.bench_v2
        task_ids = ["task:" + "Я" * 180 + end for end in ("a", "b")]
        for task in task_ids:
            self._sqlwrite(self.alpha.settings, "entry", {
                "id": task, "kind": "task", "project_ids": ["search"],
                "title": "Audit", "summary": "History cursor", "knowledge_state": "confirmed",
            })
            self._cli(self.alpha.settings, "artifact", "link", uri, "--project", "search", "--task", task, "--role", "used")
        params = dict(uri=uri, project="search", section="task-history", limit=1)
        endpoint = "/api/artifacts/show?"
        status, first = self.request("GET", endpoint + urlencode(params))
        self.assertEqual((status, first["task-history"][0]["task_id"]), (200, task_ids[0]))
        self.assertGreater(len(first["next_after"]), 512)
        params["after"] = first["next_after"]
        status, second = self.request("GET", endpoint + urlencode(params))
        self.assertEqual((status, second["task-history"][0]["task_id"], second["has_more"]), (200, task_ids[1], False))
        status, wrong_version = self.request("GET", endpoint + urlencode(dict(params, uri=self.alpha.bench_v1)))
        self.assertEqual((status, wrong_version["code"]), (400, "invalid_cursor"))

    def test_version_lineage_pages_and_forks_survive_tree_limits_in_each_project(self):
        inputs = self.root / "derived"
        inputs.mkdir()
        target = self.alpha.rep_v1 + "/" + self.alpha.report_name
        for path in ("a.md", "z.md"):
            (inputs / path).write_text(path)
        derived = self._cli(self.alpha.settings, "artifact", "put", inputs, "--id", "derived",
                            "--base", 0, "--project", "search", "--type", "report", "--title", "Derived",
                            "--uses", "a.md", target, "--uses", "z.md", target, "--request-id", "pair")["version_uri"]
        self._cli(self.alpha.settings, "artifact", "link", "report", "--project", "other")

        def show(uri, section, project="search", **params):
            return self.request("GET", "/api/artifacts/show?" + urlencode(dict(
                uri=uri, section=section, project=project, **params)))

        for schema in (memory.SCHEMA, 7, 6):
            with self.subTest(schema=schema), patch.object(serve_artifacts, "MAX_TREE_LINKS", 0):
                if schema != memory.SCHEMA:
                    with closing(sqlite3.connect(self.alpha.database)) as conn, conn:
                        previous_artifact_layout(conn, schema)
                for project, visible in (("other", False), ("search", True)):
                    code, tree = self.request("GET", "/api/storage/tree?project=" + project)
                    self.assertEqual(code, 200, tree)
                    card = next(c for c in tree["cards"] if c["artifact_id"] == "report")
                    self.assertEqual(card["has_forks"], visible)
                    self.assertEqual(card["versions"][0]["active_use"], visible)
                    self.assertEqual(card["versions"][0]["incoming"], [])
                    self.assertEqual(tree["links_truncated"], dict(incoming=visible, outgoing=True))
                    code, versions = show(self.alpha.rep_v1, "versions", project)
                    self.assertEqual(code, 200, versions)
                    self.assertEqual(versions["versions"][0]["active_use"], visible)
                self.assertEqual(show(self.alpha.rep_v1, "incoming", "other")[1]["incoming"], [])
                masked = show(self.alpha.rep_v1, "outgoing", "other")[1]["outgoing"][0]
                self.assertTrue(masked["external_project"])
                self.assertNotIn("card_title", masked)
                self.assertNotIn("sha256", masked)
                for uri, section, local, far, expected in (
                    (derived, "outgoing", "src_path", "target_uri", [("a.md", target), ("z.md", target)]),
                    (self.alpha.rep_v1, "incoming", "dst_path", "source_uri",
                     [(self.alpha.report_name, derived + "/" + path) for path in ("a.md", "z.md")]),
                ):
                    code, page = show(uri, section, limit=1)
                    self.assertEqual(code, 200, page)
                    cursor = page["next_after"]
                    self.assertTrue(page["has_more"])
                    code, second = show(uri, section, after=cursor, limit=1)
                    self.assertEqual(code, 200, second)
                    self.assertFalse(second["has_more"])
                    self.assertEqual([(r[local], r[far]) for r in page[section] + second[section]], expected)
                    wrong = "incoming" if section == "outgoing" else "outgoing"
                    self.assertEqual(show(uri, wrong, after=cursor)[1]["code"], "invalid_cursor")
                    if section == "incoming":
                        self.assertEqual(show(uri, section, "other", after=cursor)[1]["code"], "invalid_cursor")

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
        self.assertEqual((diff["artifact_id"], diff["card_title"]), ("report", "Отчёт о сравнении индексов"))
        self.assertEqual((diff["before_version"], diff["after_version"]), (1, 2))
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

        code, diff = self.request("GET", f"/api/artifacts/diff?before={self.alpha.bench_v2}&after_version={short_uri}&project=search")
        self.assertEqual(code, 200, diff)
        self.assertEqual((diff["before_uri"], diff["after_uri"]), (self.alpha.bench_v2, self.alpha.bench_v1))
        self.assertEqual((diff["before_version"], diff["after_version"]), (2, 1))
        self.assertEqual(diff["card_title"], "Замеры индексов")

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

        # R3-F1/F2 & R3-T1/T3: Drifted FTS5 index triggers `fts_rebuild` via `/api/storage/optimize`,
        # `SQLITE_BUSY` returns HTTP 503 `busy`, and `existing_many` resolves 16-char prefix collisions.
        from richi import artifact_shortlinks, index_check

        with closing(memory.connect(self.alpha.database)) as conn, memory.transaction(conn):
            conn.execute("DROP TRIGGER entries_fts_update")
            conn.execute("UPDATE entries SET title='Drifted via map' WHERE id='task:compare'")
            conn.execute(memory.FTS_UPDATE_TRIGGER_SQL)
        code, drift_plan = self.request("POST", "/api/storage/optimize", {"apply": False}, key=self.secret)
        self.assertEqual(code, 200)
        self.assertEqual(drift_plan["actions"][0], {"action": "fts_rebuild", "status": "planned", "reason": "repair_fts_drift"})

        with patch.object(index_check, "inspect_fts", side_effect=sqlite3.OperationalError("database is locked")):
            code, busy_resp = self.request("POST", "/api/storage/optimize", {"apply": False}, key=self.secret)
        self.assertEqual((code, busy_resp.get("code")), (503, "busy"))

        code, drift_applied = self.request("POST", "/api/storage/optimize", {"apply": True}, key=self.secret)
        self.assertEqual(code, 200)
        self.assertEqual(drift_applied["actions"][0]["action"], "fts_rebuild")
        self.assertEqual(drift_applied["actions"][0]["status"], "completed")
        self.assertEqual(self._cli(self.alpha.settings, "check")["status"], "ok")

        uri_a = self.alpha.bench_v1
        uri_b = self.alpha.bench_v2
        shared_prefix = "collisionprefix0"
        fp_a = shared_prefix + "AAAA" + "1" * 23
        fp_b = shared_prefix + "BBBB" + "2" * 23
        with closing(memory.connect(self.alpha.database)) as conn, memory.transaction(conn):
            with patch.object(
                artifact_shortlinks,
                "_fingerprint",
                side_effect=lambda u: fp_a if u == uri_a else (fp_b if u == uri_b else "z" * 43),
            ):
                short_a = artifact_shortlinks.shorten(conn, uri_a)
                short_b = artifact_shortlinks.shorten(conn, uri_b)
                resolved_many = artifact_shortlinks.existing_many(conn, [uri_a, uri_b])
            self.assertEqual(len(short_a), 19)
            self.assertEqual(len(short_b), 23)
            self.assertEqual(resolved_many, {uri_a: short_a, uri_b: short_b})
            conn.execute(
                "DELETE FROM metadata WHERE key IN (?, ?)",
                (artifact_shortlinks.KEY_PREFIX + short_a[3:], artifact_shortlinks.KEY_PREFIX + short_b[3:]),
            )

    def test_legacy_pre_artifact_schema_reports_migration_guidance_cleanly(self):
        legacy_db = self.root / "legacy.sqlite3"
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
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
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
            conn.execute("INSERT INTO metadata (key, value) VALUES ('search_backend', 'scan')")
        code, ov = self.request("GET", "/api/storage/overview")
        self.assertEqual(code, 200)
        self.assertEqual(ov["store_status"], "migration_required")
        self.assertIn("richi --workspace legacy migrate", ov["store_message"])
        # The command pauses and resumes the running map itself; no manual stop/start chain.
        self.assertNotIn("map stop", ov["store_message"])

        # Future unsupported schema version reports unsupported_schema rather than uninitialized.
        with closing(sqlite3.connect(legacy_db)) as conn, conn:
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
        with closing(sqlite3.connect(self.beta.database)) as conn, conn:
            previous_artifact_layout(conn, 6)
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
            self.assertNotIn("&&", ov_pend["recovery_command"])
        finally:
            pending_file.unlink(missing_ok=True)

        # A running map keeps recovery guidance available when its registered database disappears.
        fresh_settings.database.unlink()
        c_miss, ov_miss = self.request("GET", "/api/storage/overview")
        self.assertEqual((c_miss, ov_miss["store_status"]), (200, "restore_required"))
        self.assertFalse(ov_miss["writable"])
        self.assertIn("artifact restore", ov_miss["recovery_command"])
        self.assertNotIn("&&", ov_miss["recovery_command"])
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
        self.assertNotIn("&&", ov_miss["recovery_command"])

    def test_download_preflight_above_8mib_integrity_and_catalog_lock_key_rotation(self):
        big_file = self.root / "big-dump.bin"
        big_file.write_bytes(b"A" * (9 * 1024 * 1024))
        big_ver = self._cli(
            self.alpha.settings,
            "artifact",
            "put",
            big_file,
            "--id",
            "big-dump",
            "--base",
            "0",
            "--type",
            "dataset",
            "--title",
            "Крупный дамп",
            "--project",
            "search",
            "--request-id",
            "req-big-dump-1",
        )
        big_uri = big_ver["version_uri"]
        c_ok, ok_chk = self.request("GET", f"/api/artifacts/download?uri={big_uri}&project=search&check=1")
        self.assertEqual((c_ok, ok_chk["status"], ok_chk["size_bytes"]), (200, "ok", 9 * 1024 * 1024))

        _, shown = self.request("GET", f"/api/artifacts/show?uri={big_uri}&project=search")
        sha = shown["files"][0]["sha256"]
        alpha_rec = artifact_workspace.registration(self.alpha.settings)
        blob_file = artifact_objects.blob_path(artifact_workspace.store_root(alpha_rec), sha)
        shard_dir = blob_file.parent
        backup_blob = self.root / "saved-big.blob"
        shutil.copy2(blob_file, backup_blob)
        try:
            # 1. Oversized corrupt blob (> recorded size_bytes) above 8 MiB must fail check=1 with 409 integrity_error.
            blob_file.write_bytes(b"X" * (9 * 1024 * 1024 + 5))
            c_over, err_over = self.request("GET", f"/api/artifacts/download?uri={big_uri}&project=search&check=1")
            self.assertEqual((c_over, err_over["code"]), (409, "integrity_error"))

            # 1b. Non-bzip2 corrupt stream smaller than recorded size_bytes above 8 MiB also fails check=1 with 409 integrity_error.
            blob_file.write_bytes(b"not-bzip2-header")
            c_hdr, err_hdr = self.request("GET", f"/api/artifacts/download?uri={big_uri}&project=search&check=1")
            self.assertEqual((c_hdr, err_hdr["code"]), (409, "integrity_error"))

            # 2. Zero-byte truncated blob for non-empty object must fail check=1 with 409 integrity_error.
            blob_file.write_bytes(b"")
            c_zero, err_zero = self.request("GET", f"/api/artifacts/download?uri={big_uri}&project=search&check=1")
            self.assertEqual((c_zero, err_zero["code"]), (409, "integrity_error"))

            # 3. Symlinked shard directory must fail check=1 with 409 integrity_error (never 200 ok or 503 io_error path leak).
            shutil.copy2(backup_blob, blob_file)
            moved_shard = self.root / "moved-shard"
            shard_dir.rename(moved_shard)
            try:
                shard_dir.symlink_to(moved_shard)
                c_sym, err_sym = self.request("GET", f"/api/artifacts/download?uri={big_uri}&project=search&check=1")
                self.assertEqual((c_sym, err_sym["code"]), (409, "integrity_error"))
                self.assertNotIn(str(self.root), err_sym["error"])
            finally:
                if shard_dir.is_symlink():
                    shard_dir.unlink()
                if moved_shard.exists():
                    moved_shard.rename(shard_dir)
        finally:
            if backup_blob.exists():
                shutil.copy2(backup_blob, blob_file)

        # 4. Rotating the map edit secret while a POST waits on catalog_write_lock must reject the queued write with 403 not_editing.
        _, bench_show = self.request("GET", f"/api/artifacts/show?uri={self.alpha.bench_v1}&project=search")
        updated_at = bench_show["card"]["updated_at"]
        locks = self.handler.storage_locks
        self.assertTrue(locks.catalog_write_lock.acquire(blocking=False))
        queued_result = []
        started = threading.Event()

        def delayed_tag_post():
            started.set()
            queued_result.append(
                self.request(
                    "POST",
                    "/api/artifacts/tag",
                    {"id": "bench", "project": "search", "add": ["revoked-key-tag"], "expected_updated_at": updated_at},
                    key=self.secret,
                )
            )

        worker = threading.Thread(target=delayed_tag_post)
        try:
            worker.start()
            self.assertTrue(started.wait(timeout=5))
            # Give worker a moment to pass initial require_edit_key() and block on catalog_write_lock.acquire(timeout=10).
            threading.Event().wait(0.08)
            new_secret = map_access.redeem(self.alpha.database, map_access.issue_ticket(self.alpha.database))
            self.assertNotEqual(new_secret, self.secret)
        finally:
            locks.catalog_write_lock.release()
        worker.join(timeout=5)
        self.assertEqual(len(queued_result), 1)
        self.assertEqual((queued_result[0][0], queued_result[0][1]["code"]), (403, "not_editing"))
        _, bench_after = self.request("GET", f"/api/artifacts/show?uri={self.alpha.bench_v1}&project=search")
        self.assertNotIn("revoked-key-tag", bench_after["card"]["tags"])


if __name__ == "__main__":
    unittest.main()
