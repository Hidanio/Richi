"""Acceptance tests for O(log N) technical source anchors across entries, entities, and artifacts."""

from contextlib import closing
import hashlib
import json
import sqlite3
import unittest
import uuid

import test_artifact_storage
from richi import artifact_objects, artifact_shortlinks, graph, memory, recall, source_anchors


class SourceAnchorRecallTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def test_recall_finds_file_paths_symbols_commits_and_short_links_in_o_log_n(self):
        unicode_file = self.store.source / "отчёт" / "метрики_сжатия.json"
        unicode_file.parent.mkdir(parents=True, exist_ok=True)
        unicode_file.write_text('{"gain": 64}')
        pub = self.store.publish()
        file_uri = next(f["uri"] for f in pub["files"] if f["path"].endswith("метрики_сжатия.json"))
        file_sha = hashlib.sha256('{"gain": 64}'.encode("utf-8")).hexdigest()
        short_uri = self.store.art("shorten", file_uri)["short_uri"]
        commit_sha = "fe12345647a9a8881360929323fcf7e87546d23a"

        long_path = "packages/analytics/services/compression_worker/internal/handlers/ArtifactDispatcher.py"
        cpp_sym = "Staging::install"
        low_sym = "source_anchors.lookup_ids"
        rust_sym = "storage::repack"
        all_digit_commit = "90184726" + "c" * 32
        pr_url = "https://github.com/org/repo/pull/42"
        file_url = "file:///workspace/repo/src/pool%20v2.py#L42"

        # Add FE-101 and BE-1 tasks so series `fe-` and `be-` exist in the store (B-1)!
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(
                conn,
                {
                    "id": "task:FE-101",
                    "kind": "task",
                    "jira_key": "FE-101",
                    "title": "Frontend Redis session cache",
                    "summary": "Redis session TTL and Nightly backup notes.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [{"reference": "https://tracker.example.test/browse/FE-101"}],
                },
            )
            memory.entry_put(
                conn,
                {
                    "id": "task:BE-1",
                    "kind": "task",
                    "jira_key": "BE-1",
                    "title": "Backend worker queue",
                    "summary": "Worker backup policy.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [{"reference": "https://tracker.example.test/browse/BE-1"}],
                },
            )
            for idx in range(2000):
                memory.entry_put(
                    conn,
                    {
                        "id": "note:noise-%04d" % idx,
                        "kind": "note",
                        "title": "Routine observation card",
                        "summary": "General background note without the target file name.",
                        "knowledge_state": "confirmed",
                        "project_ids": ["search"],
                        "sources": [{"reference": "https://example.org/item/%d" % idx}],
                    },
                )
            memory.entry_put(
                conn,
                {
                    "id": "decision:compression-threshold",
                    "kind": "decision",
                    "title": "Порог адаптивного сжатия объектов",
                    "summary": "Кодируем только объекты от 1024 байт при экономии от 64 байт и 2 процентов.",
                    "knowledge_state": "confirmed",
                    "project_ids": ["search"],
                    "sources": [
                        {
                            "type": "code",
                            "reference": "search:src/richi/artifact_objects.py",
                            "locator": f"Staging.install, {cpp_sym}, {low_sym}, {rust_sym}",
                            "observed_at": "2026-12-05T00:00:00Z",
                            "revision": "git:" + commit_sha,
                            "sha256": "a" * 64,
                            "git": {
                                "version": 1,
                                "repo_id": "search",
                                "path": "src/richi/artifact_objects.py",
                                "commit": commit_sha,
                                "blob": "b" * 40,
                                "mode": "commit",
                                "dirty": False,
                            },
                        },
                        {
                            "type": "code",
                            "reference": long_path,
                            "revision": "git:" + all_digit_commit,
                        },
                        {
                            "type": "code",
                            "reference": "src/richi/foo__x__bar.py",
                        },
                        {
                            "type": "url",
                            "reference": pr_url,
                        },
                        {
                            "type": "code",
                            "reference": file_url,
                        },
                        {
                            "type": "artifact",
                            "reference": file_uri,
                            "sha256": file_sha,
                        },
                    ],
                },
            )

        queries = (
            ("artifact_objects.py", {"entry:decision:compression-threshold"}),
            ("artifact_objects.py:215", {"entry:decision:compression-threshold"}),
            ("src/richi/artifact_objects.py:215", {"entry:decision:compression-threshold"}),
            ("artifact_objects.py#L215", {"entry:decision:compression-threshold"}),
            ("Staging.install", {"entry:decision:compression-threshold"}),
            (cpp_sym, {"entry:decision:compression-threshold"}),
            (low_sym, {"entry:decision:compression-threshold"}),
            (rust_sym, {"entry:decision:compression-threshold"}),
            (long_path, {"entry:decision:compression-threshold"}),
            ("foo__x__bar.py", {"entry:decision:compression-threshold"}),
            (pr_url, {"entry:decision:compression-threshold"}),
            ("file:///workspace/repo/src/pool%20v2.py", {"entry:decision:compression-threshold"}),
            ("pool v2.py", {"entry:decision:compression-threshold"}),
            (file_uri, {"entry:decision:compression-threshold", "entity:artifact:bench"}),
            (file_sha, {"entry:decision:compression-threshold", "entity:artifact:bench"}),
            ("a" * 64, {"entry:decision:compression-threshold"}),
            ("git:90184726", {"entry:decision:compression-threshold"}),
            ("git:fe123456", {"entry:decision:compression-threshold"}),
            ("fe123456", {"entry:decision:compression-threshold"}),
            (short_uri, {"entry:decision:compression-threshold", "entity:artifact:bench"}),
            ("метрики_сжатия.json", {"entry:decision:compression-threshold", "entity:artifact:bench"}),
        )

        before = {
            q: [item["ref"] for item in self.store.run_cli("recall", q, "--explain")["results"]]
            for q, _ in queries
        }
        self.store.run_cli("search-index", "build")
        for q, expected_refs in queries:
            with self.subTest(query=q):
                explained = self.store.run_cli("recall", q, "--explain")
                got = [item["ref"] for item in explained["results"]]
                self.assertEqual(got, before[q], q)
                self.assertTrue(expected_refs.issubset(set(got)), (q, got))
                # No %-escaped URI or anchor may fall back to CANDIDATE_LIMIT scanning!
                self.assertLessEqual(explained["explain"]["counts"]["entries_scanned"], 4, q)
                top_reasons = explained["results"][0]["match_reasons"]
                self.assertTrue(any(r.startswith("source_anchor:") for r in top_reasons), top_reasons)

        # B-1 guards:
        # 1) Unrecorded compact Jira key in series `fe-` still abstains via jira_guard!
        abstained = self.store.run_cli("recall", "Что сделали в задаче fe99999 Redis?")
        self.assertTrue(abstained["no_match"])
        self.assertEqual(abstained["selection"]["abstention_reason"], "no_matching_issue_key")
        # 2) Jira URLs and branch names still find FE-101!
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "https://jira.local/browse/FE-101")["results"]],
            ["entry:task:FE-101"],
        )
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "feature/FE-101-redis")["results"]],
            ["entry:task:FE-101"],
        )
        # 3) %-escaped bytes in `file_uri` (%BA -> 'ba') must NOT let unrelated "backup" prose cards pass subject_guard!
        backup_uri_res = self.store.run_cli("recall", "backup " + file_uri)
        self.assertNotIn("entry:task:FE-101", [r["ref"] for r in backup_uri_res["results"]])
        self.assertNotIn("entry:task:BE-1", [r["ref"] for r in backup_uri_res["results"]])
        # 4) Single anchor `foo__x__bar.py` must count as 1 logical unit in coverage_gate and NOT appear in absent_terms!
        weak_anchor = self.store.run_cli("recall", "foo__x__bar.py kubernetes cassandra zookeeper")
        self.assertTrue(weak_anchor["no_match"])
        self.assertEqual(weak_anchor["selection"]["abstention_reason"], "below_coverage_threshold")
        self.assertNotIn("foo", weak_anchor["selection"].get("absent_terms", []))
        self.assertNotIn("bar.py", weak_anchor["selection"].get("absent_terms", []))
        hit_anchor = self.store.run_cli("recall", "Where is foo__x__bar.py?")
        self.assertNotIn("absent_terms", hit_anchor["selection"])

        # Substring `extra:...`, abbreviations (`e.g.`, `i.e.`), bare domains, and rate slashes are not source anchors.
        extra_anchors = source_anchors.query_anchors(None, "extra:artifact_objects.py")
        self.assertFalse(any(a["label"].startswith("ra:") for a in extra_anchors), extra_anchors)
        for non_anchor in ("5 MB/s", "5MB/s", "CI/CD", "read/write", "e.g.", "i.e.", "https://example.org/"):
            self.assertEqual(source_anchors.query_anchors(None, non_anchor), [], non_anchor)

        # Cross-project `--project-path` must not expand foreign `ra:...` in primary query OR `--also` (M14)!
        other_path = self.store.root / "other"
        scoped_foreign = self.store.run_cli("--project-path", other_path, "recall", short_uri)
        scoped_absent = self.store.run_cli("--project-path", other_path, "recall", "ra:" + "0" * 16)
        self.assertTrue(scoped_foreign["no_match"])
        self.assertEqual(scoped_foreign["results"], scoped_absent["results"])
        also_foreign = self.store.run_cli(
            "--project-path", other_path, "recall", "unrecorded_topic_probe_xyz", "--also", short_uri
        )
        self.assertTrue(also_foreign["no_match"])
        self.assertEqual(also_foreign.get("candidates", []), [])
        self.assertEqual(self.store.run_cli("--project-path", other_path, "discover", short_uri)["results"], [])
        self.assertEqual(self.store.run_cli("--project-path", other_path, "brief", short_uri)["results"], [])

        # Base64url token containing `__z` must not fail short_subject_guard.
        first_uri = pub["files"][0]["uri"]
        with unittest.mock.patch.object(artifact_shortlinks, "_fingerprint", return_value="abcdefghijklm__z" + "q" * 27):
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                tricky_short = artifact_shortlinks.shorten(conn, first_uri)
            self.assertEqual(tricky_short, "ra:abcdefghijklm__z")
            tricky_recall = self.store.run_cli("recall", tricky_short)
            self.assertIn("entity:artifact:bench", [r["ref"] for r in tricky_recall["results"]])
            with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
                conn.execute("DELETE FROM metadata WHERE key = ?", (artifact_shortlinks.KEY_PREFIX + "abcdefghijklm__z",))

    def test_synchronous_refresh_legacy_sql_triggers_and_pre_anchor_fallback(self):
        # search-index status includes `source_anchors` even before search-index build (B-6).
        pre_status = self.store.run_cli("search-index", "status")
        self.assertEqual(pre_status["status"], "absent")
        self.assertEqual(pre_status["source_anchors"]["status"], "absent")

        self.store.run_cli("search-index", "build")

        # M10: Catalog.publish refreshes source_anchors synchronously (`dirty.entity == 0`) across v1 and v2!
        v1 = self.store.publish()
        st1 = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(st1["dirty"], {"entry": 0, "entity": 0})
        (self.store.source / "README.md").write_text("Mixed-case README in v2")
        v2 = self.store.art(
            "put", self.store.source, "--id", "bench", "--project", "search",
            "--base", v1["version_uid"], "--request-id", "pub-v2-sync",
        )
        st2 = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(st2["dirty"], {"entry": 0, "entity": 0})
        readme_uri = next(f["uri"] for f in v2["files"] if f["path"] == "README.md")
        self.assertIn("entity:artifact:bench", [r["ref"] for r in self.store.run_cli("recall", readme_uri)["results"]])
        self.assertIn("entity:artifact:bench", [r["ref"] for r in self.store.run_cli("recall", "README.md")["results"]])

        # M12: CLI `entry put` and `entity put` refresh `source_anchors` synchronously (`dirty == 0`)!
        entry_payload = self.store.root / "sync_entry.json"
        entry_payload.write_text(json.dumps({
            "id": "note:sync-entry",
            "kind": "note",
            "title": "Sync entry",
            "summary": "Synchronous anchor refresh check.",
            "knowledge_state": "confirmed",
            "project_ids": ["search"],
            "sources": [{"type": "code", "reference": "src/richi/sync_entry_target.py"}],
        }))
        self.store.run_cli("entry", "put", "--json", entry_payload)
        entity_payload = self.store.root / "sync_entity.json"
        entity_payload.write_text(json.dumps({
            "id": "component:sync-comp",
            "kind": "component",
            "title": "Sync component",
            "summary": "Synchronous entity anchor refresh check.",
            "knowledge_state": "confirmed",
            "sources": [{"type": "code", "reference": "src/richi/sync_entity_target.py"}],
        }))
        self.store.run_cli("entity", "put", "--json", entity_payload)
        st_after_puts = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(st_after_puts["dirty"], {"entry": 0, "entity": 0})

        # Protect `source_anchor:*` seeds from eviction by 1-hop graph neighbors at `--limit 2` (B-1).
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {
                "id": "note:second-sync", "kind": "note", "title": "Second sync card",
                "summary": "Also cites sync_entry_target.", "knowledge_state": "confirmed",
                "project_ids": ["search"],
                "sources": [{"type": "code", "reference": "src/richi/sync_entry_target.py"}],
            })
            memory.entry_put(conn, {
                "id": "note:neighbor", "kind": "note", "title": "Connected neighbor",
                "summary": "Neighbor without anchor.", "knowledge_state": "confirmed",
                "project_ids": ["search"],
                "sources": [{"reference": "https://example.org/n"}],
            })
            graph.put(conn, {
                "id": "rel-sync-neighbor", "from_ref": "entry:note:sync-entry", "to_ref": "entry:note:neighbor",
                "kind": "relates_to", "description": "Link", "knowledge_state": "confirmed",
                "sources": [{"reference": "https://example.org/edge"}],
            }, "edge", memory)
        lim2 = self.store.run_cli("recall", "sync_entry_target.py", "--limit", "2")
        self.assertEqual(
            {r["ref"] for r in lim2["results"]},
            {"entry:note:sync-entry", "entry:note:second-sync"},
        )

        # M11: Direct SQL version close (`VERSION_CLOSE_TRIGGER`) marks `entity` dirty so new files are found!
        manual_uid = str(uuid.uuid4())
        manual_sha = hashlib.sha256(b"manual v3 content").hexdigest()
        with closing(sqlite3.connect(str(self.store.db))) as raw_conn, raw_conn:
            raw_conn.execute(
                "INSERT INTO artifact_versions (entity_id, version, version_uid, parent_uid, request_id, digest, "
                "project_id, created_at, closed) VALUES (?, 3, ?, ?, 'manual-v3', 'd3', 'search', '2026-12-06T00:00:00Z', 0)",
                ("artifact:bench", manual_uid, v2["version_uid"]),
            )
            raw_conn.execute("INSERT OR IGNORE INTO artifact_blobs VALUES (?, 17)", (manual_sha,))
            raw_conn.execute(
                "INSERT INTO artifact_files VALUES ('artifact:bench', ?, 'manual_v3_only.rs', ?, 'text/plain')",
                (manual_uid, manual_sha),
            )
            raw_conn.execute("UPDATE artifact_versions SET closed = 1 WHERE version_uid = ?", (manual_uid,))
        st_manual = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(st_manual["dirty"]["entity"], 1)
        self.assertIn(
            "entity:artifact:bench",
            [r["ref"] for r in self.store.run_cli("recall", "manual_v3_only.rs")["results"]],
        )

        # M15: Store with `richi_search_v2` ready but `source_anchors` absent falls back to scan cleanly!
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            for tname in source_anchors._trigger_names("entries") + source_anchors._trigger_names("entities"):
                conn.execute("DROP TRIGGER IF EXISTS " + tname)
            conn.execute("DROP TRIGGER IF EXISTS " + source_anchors.VERSION_CLOSE_TRIGGER)
            conn.execute("DROP TRIGGER IF EXISTS " + source_anchors.BLOB_TRIGGER)
            conn.execute("DROP INDEX IF EXISTS " + source_anchors.ANCHORS_RECORD)
            conn.execute("DROP TABLE IF EXISTS " + source_anchors.ANCHORS)
            conn.execute("DROP TABLE IF EXISTS " + source_anchors.ANCHOR_DIRTY)
            conn.execute("DROP TABLE IF EXISTS " + source_anchors.BLOB_DIRTY)
            conn.execute("DELETE FROM metadata WHERE key = ?", (source_anchors.ANCHOR_VERSION_KEY,))
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "sync_entity_target.py")["results"]],
            ["entity:component:sync-comp"],
        )
        self.assertIn(
            "entry:note:sync-entry",
            [r["ref"] for r in self.store.run_cli("recall", "sync_entry_target.py")["results"]],
        )

    def test_large_and_multiversion_artifacts_never_drop_tail_anchors(self):
        # 1. Oversized entry (> 4096 distinct anchors within <= 100 sources) uses `fallback_records`
        #    and finds `z_tail_0099.py` and `Mod99.sym_24` (B-3).
        many_sources = [
            {
                "type": "code",
                "reference": f"pkg/layer_{i:02d}/sub_{i:02d}/z_tail_{i:04d}.py",
                "locator": ", ".join(f"Mod{i:02d}.sym_{i:02d}_{j:02d}" for j in range(25)),
            }
            for i in range(100)
        ]
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {
                "id": "note:oversized-sources",
                "kind": "note",
                "title": "Oversized source list",
                "summary": "Holds over 4096 anchor keys.",
                "knowledge_state": "confirmed",
                "project_ids": ["search"],
                "sources": many_sources,
            })
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "z_tail_0099.py")["results"]],
            ["entry:note:oversized-sources"],
        )
        self.store.run_cli("search-index", "build")
        anc_status = self.store.run_cli("search-index", "status")["source_anchors"]
        self.assertEqual(anc_status["fallback_records"]["entry"], 1)
        self.assertEqual(self.store.run_cli("check")["status"], "ok")
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "z_tail_0099.py")["results"]],
            ["entry:note:oversized-sources"],
        )
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "Mod99.sym_99_24")["results"]],
            ["entry:note:oversized-sources"],
        )

        # 2. Artifact with 900 files + mixed-case slug `BenchV2` finds tail file, URI, and sha256 without truncation!
        big_dir = self.store.root / "big_art"
        big_dir.mkdir()
        for idx in range(900):
            (big_dir / f"file_{idx:04d}.py").write_text(f"# module {idx}\n")
        pub_big = self.store.art(
            "put", big_dir, "--id", "BenchV2", "--base", "0", "--request-id", "big-900",
            "--title", "Big 900-file artifact", "--type", "report", "--project", "search",
            "--max-chars", "100000",
        )
        tail_sha = hashlib.sha256(b"# module 899\n").hexdigest()
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            store_uuid = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()[0]
        tail_uri = artifact_objects.address(store_uuid, "artifact:BenchV2", pub_big["version_uid"], "file_0899.py")
        for probe in ("file_0899.py", tail_uri, tail_sha):
            got_refs = [r["ref"] for r in self.store.run_cli("recall", probe)["results"]]
            self.assertIn("entity:artifact:BenchV2", got_refs, probe)

        # 3. Non-catalog entities with `artifact:` ID prefix do not synthesize fake `richi://artifact/...` URIs,
        #    and uppercase `ENTRY:module.py` node prefixes are skipped symmetrically with `entry:module.py`.
        self.assertEqual(source_anchors.query_anchors(None, "ENTRY:module.py"), [])
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            graph.put(
                conn,
                {
                    "id": "artifact:parser",
                    "kind": "component",
                    "title": "Parser component",
                    "summary": "Plain component entity, not a catalog artifact.",
                    "knowledge_state": "confirmed",
                    "sources": [{"reference": "https://example.org/parser"}],
                },
                "entity",
                memory,
            )
        fake_card_uri = f"richi://artifact/{store_uuid}/parser"
        self.assertEqual(self.store.run_cli("recall", fake_card_uri)["results"], [])
        self.assertEqual(self.store.run_cli("check")["status"], "ok")

    def test_as_of_cutoff_excludes_future_artifact_versions(self):
        from types import SimpleNamespace
        import unittest.mock

        t1_dir = self.store.root / "as_of_v1"
        t1_dir.mkdir()
        (t1_dir / "v1_baseline.py").write_text("# v1\n")
        with unittest.mock.patch.object(memory, "now", return_value="2026-01-10T00:00:00Z"):
            v1 = self.store.art(
                "put", t1_dir, "--id", "timeline", "--base", "0", "--request-id", "as-of-v1",
                "--title", "Timeline report", "--type", "report", "--project", "search",
            )
        t2_dir = self.store.root / "as_of_v2"
        t2_dir.mkdir()
        (t2_dir / "v1_baseline.py").write_text("# v1\n")
        (t2_dir / "v2_future_only.py").write_text("# v2 future\n")
        import subprocess

        repo_dir = self.store.root / "repo"
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
        (repo_dir / "README.md").write_text("init\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "README.md"], check=True)
        subprocess.run(
            ["git", "-C", str(repo_dir), "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "init"],
            check=True,
        )
        v2_commit = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
        with unittest.mock.patch.object(memory, "now", return_value="2026-06-10T00:00:00Z"):
            v2 = self.store.art(
                "put", t2_dir, "--id", "timeline", "--base", v1["version_uid"], "--request-id", "as-of-v2",
                "--project", "search", "--repo-project", "search", "--commit", v2_commit,
            )
        v2_sha = hashlib.sha256(b"# v2 future\n").hexdigest()
        self.store.run_cli("search-index", "build")
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            store_uuid = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()[0]
            v2_uri = artifact_objects.address(store_uuid, "artifact:timeline", v2["version_uid"], "v2_future_only.py")

            def recall_at(q, cutoff):
                ns = SimpleNamespace(
                    query=q, project="search", checked_project="search", where=None, limit=10, max_chars=16000,
                    include_hypotheses=False, include_superseded=False, explain=False, expect=None,
                    max_edge_updated_at=cutoff, allow_network_io=False,
                )
                return [r["ref"] for r in memory.recall_cards(conn, ns)["results"]]

            self.assertIn("entity:artifact:timeline", recall_at("v1_baseline.py", "2026-03-01T00:00:00Z"))
            future_probes = ["v2_future_only.py", v2_uri, v2_sha, v2_commit, "git:" + v2_commit[:10]]
            if any(ch.isdigit() for ch in v2_commit[:10]) and any(ch in "abcdef" for ch in v2_commit[:10]):
                future_probes.append(v2_commit[:10])
            for future_probe in future_probes:
                self.assertEqual(recall_at(future_probe, "2026-03-01T00:00:00Z"), [], future_probe)
                self.assertIn("entity:artifact:timeline", recall_at(future_probe, "2026-09-01T00:00:00Z"), future_probe)

        # R2-F2 & R2-T5 (M7a):
        # 1) Short link `ra:...` to future `v2` file does not expand before `v2.created_at`.
        short_v2 = self.store.art("shorten", v2_uri)["short_uri"]
        # 2) Non-catalog `entity:artifact:plain-comp` (`kind='component'`) keeps its `sources` anchors under `as_of`.
        # 3) `task_brief.brief` (`_annotation_matches`) respects `max_edge_dt` on post-cutoff `v2` anchors (`M7a`).
        from richi import measurements

        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            with unittest.mock.patch.object(memory, "now", return_value="2026-01-10T00:00:00Z"):
                graph.put(
                    conn,
                    {
                        "id": "artifact:plain-comp",
                        "kind": "component",
                        "title": "Plain component with artifact prefix",
                        "summary": "Component summary.",
                        "knowledge_state": "confirmed",
                        "sources": [{"type": "code", "reference": "src/plain_comp_target.py"}],
                    },
                    "entity",
                    memory,
                )
            ent_row = conn.execute("SELECT updated_at, sources FROM entities WHERE id='artifact:timeline'").fetchone()
            ent_sources = json.loads(ent_row[1])
            ent_sources[0]["measurements"] = [
                {"metric": "latency", "value": "14", "unit": "ms", "sample": "bench"}
            ]
            measurements.store(
                conn,
                "entity",
                {"id": "artifact:timeline", "updated_at": ent_row[0], "sources": ent_sources},
                1,
            )
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            def recall_cut(q, cutoff):
                ns = SimpleNamespace(
                    query=q, project="search", checked_project="search", where=None, limit=10, max_chars=16000,
                    include_hypotheses=False, include_superseded=False, explain=False, expect=None,
                    max_edge_updated_at=cutoff, allow_network_io=False,
                )
                return [r["ref"] for r in memory.recall_cards(conn, ns)["results"]]

            def brief_cut(q, cutoff):
                ns = SimpleNamespace(
                    query=q, project="search", checked_project="search", where=None, limit=10, max_chars=16000,
                    include_hypotheses=False, include_superseded=False, explain=False, expect=None,
                    base=None, target=None, worktree=False, repo=None, check_sources=False,
                    max_edge_updated_at=cutoff, allow_network_io=False, allow_git_io=False,
                )
                return [r["ref"] for r in memory.brief_cards(conn, ns, self.store.db)["results"]]

            self.assertEqual(recall_cut(short_v2, "2026-03-01T00:00:00Z"), [])
            self.assertIn("entity:artifact:timeline", recall_cut(short_v2, "2026-09-01T00:00:00Z"))
            self.assertEqual(recall_cut("plain_comp_target.py", "2026-03-01T00:00:00Z"), ["entity:artifact:plain-comp"])
            self.assertEqual(brief_cut("latency bench v2_future_only.py", "2026-03-01T00:00:00Z"), [])
            self.assertIn("entity:artifact:timeline", brief_cut("latency bench v2_future_only.py", "2026-09-01T00:00:00Z"))

        # R2-F1: Project-scoped `scenario` run (`memory.recall` & `memory.brief`) isolates foreign project's `ra:...`!
        other_repo = self.store.root / "other"
        scen_json = self.store.root / "iso_scen.json"
        scen_json.write_text(
            json.dumps({
                "action": "add",
                "scope": "project",
                "project": "other",
                "definition": {
                    "format": "richi-scenario",
                    "format_version": 1,
                    "id": "iso-check",
                    "title": "Isolation Check",
                    "steps": [
                        {"id": "rec", "type": "memory.recall", "params": {"query": short_v2}},
                        {"id": "brf", "type": "memory.brief", "needs": ["rec"], "params": {"question": short_v2}},
                    ],
                },
            })
        )
        self.store.run_cli("--project-path", other_repo, "scenario", "apply", "--json", scen_json)
        scen_run = self.store.run_cli("--project-path", other_repo, "scenario", "run", "iso-check")
        self.assertEqual(scen_run["status"], "done")
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            step_by_id = {
                sid: json.loads(rjson)["data"]
                for sid, rjson in conn.execute(
                    "SELECT step_id, result_json FROM scenario_steps WHERE run_id = ?", (scen_run["run_id"],)
                )
            }
        self.assertEqual(step_by_id["rec"]["refs"], [])
        self.assertEqual(step_by_id["brf"]["refs"], [])

    def test_issue_urls_host_prefixes_file_line_locators_and_brief_edge_protection(self):
        import subprocess

        repo_dir = self.store.root / "repo"
        subprocess.run(["git", "-C", str(repo_dir), "init", "-q"], check=True)
        (repo_dir / "changed_mod.py").write_text("x = 1\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "changed_mod.py"], check=True)
        subprocess.run(
            ["git", "-C", str(repo_dir), "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "c1"],
            check=True,
        )
        base_sha = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
        (repo_dir / "changed_mod.py").write_text("x = 2\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "changed_mod.py"], check=True)
        subprocess.run(
            ["git", "-C", str(repo_dir), "-c", "user.name=T", "-c", "user.email=t@e.com", "commit", "-qm", "c2"],
            check=True,
        )

        hex_commit = "fe123456" + "a" * 32
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {
                "id": "task:FE-101", "kind": "task", "jira_key": "FE-101", "title": "Frontend task",
                "summary": "Tracks FE-101.", "knowledge_state": "confirmed", "project_ids": ["search"],
            })
            # R2-F3: URL and path containing recorded issue key `FE-101` only in `sources[]`.
            memory.entry_put(conn, {
                "id": "note:fe-sourced", "kind": "note", "title": "Handler follow-up",
                "summary": "Covers rollout steps.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [
                    {"reference": "https://tracker.example.test/browse/FE-101"},
                    {"reference": "src/FE-101/handler.py"},
                ],
            })
            # R2-T3 (M4): Hex-anchor seed (`fe123456` under `fe-` series) with a 1-hop neighbor!
            memory.entry_put(conn, {
                "id": "decision:hex-seed", "kind": "decision", "title": "Hex commit decision",
                "summary": "Pinned commit.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "src/only_hex.py", "revision": hex_commit}],
            })
            memory.entry_put(conn, {
                "id": "note:hex-neighbor", "kind": "note", "title": "Connected context",
                "summary": "Linked neighbor without issue key.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "https://example.org/ctx"}],
            })
            graph.put(conn, {
                "id": "edge:hex-1hop", "from_ref": "entry:decision:hex-seed", "to_ref": "entry:note:hex-neighbor",
                "kind": "depends_on", "description": "1-hop witness.", "knowledge_state": "confirmed",
                "sources": [{"reference": "https://example.org/ctx"}],
            }, "edge", memory)
            # R2-A3 & R2-F7(b): `source.git.path` suppresses host directories; `file://...:line` works symmetrically!
            memory.entry_put(conn, {
                "id": "note:git-captured", "kind": "note", "title": "Captured checkout file",
                "summary": "Uses captured git path.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [
                    {
                        "type": "code",
                        "reference": "/Users/alice/worktrees/secret_host_dir/README.md:12",
                        "revision": "git:" + base_sha,
                        "sha256": "c" * 64,
                        "observed_at": "2026-01-10T00:00:00Z",
                        "git": {
                            "version": 1,
                            "repo_id": "search",
                            "path": "README.md",
                            "commit": base_sha,
                            "blob": "b" * 40,
                            "mode": "commit",
                            "dirty": False,
                        },
                    },
                    {"reference": "file:///workspace/svc/line_indexed.py:77"},
                ],
            })
            # R2-F5(a) & (b): `brief` protects `source_anchor:*` + `code_change` cards & matches `edge` source anchors!
            memory.entry_put(conn, {
                "id": "note:anc-card-1", "kind": "note", "title": "Anchor card 1",
                "summary": "First direct anchor.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "src/protected_anchor.py"}],
            })
            memory.entry_put(conn, {
                "id": "note:anc-card-2", "kind": "note", "title": "Anchor card 2",
                "summary": "Second direct anchor.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "src/protected_anchor.py"}],
            })
            memory.entry_put(conn, {
                "id": "note:anc-card-3", "kind": "note", "title": "Anchor card 3",
                "summary": "Third direct anchor.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "src/protected_anchor.py"}],
            })
            graph.put(conn, {
                "id": "edge:anc-1hop", "from_ref": "entry:note:anc-card-1", "to_ref": "entry:note:hex-neighbor",
                "kind": "relates_to", "description": "Neighbor of anc-card-1.", "knowledge_state": "confirmed",
                "sources": [{"reference": "https://example.org/rel"}],
            }, "edge", memory)
            graph.put(conn, {
                "id": "edge:measured-edge", "from_ref": "entry:note:anc-card-1", "to_ref": "entry:note:anc-card-2",
                "kind": "depends_on", "description": "Measured link.", "knowledge_state": "confirmed",
                "sources": [{
                    "reference": "src/edge_throughput_probe.py",
                    "measurements": [{"metric": "throughput", "value": "450", "unit": "req/s", "sample": "prod"}],
                }],
            }, "edge", memory)

        self.store.run_cli("search-index", "build")
        # R2-F3 checks:
        self.assertIn(
            "entry:note:fe-sourced",
            [r["ref"] for r in self.store.run_cli("recall", "https://tracker.example.test/browse/FE-101")["results"]],
        )
        self.assertIn(
            "entry:note:fe-sourced",
            [r["ref"] for r in self.store.run_cli("recall", "src/FE-101/handler.py")["results"]],
        )
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "What happened in FE-101 only_hex.py?")["results"]],
            ["entry:task:FE-101"],
        )
        # R2-T3 (M4) check:
        self.assertEqual(
            {r["ref"] for r in self.store.run_cli("recall", "fe123456")["results"]},
            {"entry:decision:hex-seed", "entry:note:hex-neighbor"},
        )
        # R2-A3 & R2-F7(b) checks:
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "/Users/alice/worktrees/secret_host_dir/README.md")["results"]],
            ["entry:note:git-captured"],
        )
        self.assertEqual(
            self.store.run_cli("recall", "secret_host_dir/README.md")["results"],
            [],
        )
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "line_indexed.py")["results"]],
            ["entry:note:git-captured"],
        )
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "file:///workspace/svc/line_indexed.py:99")["results"]],
            ["entry:note:git-captured"],
        )
        # R2-F5(a) & (b) checks:
        brief_prot = self.store.run_cli("brief", "protected_anchor.py", "--limit", "3")
        self.assertEqual(
            {r["ref"] for r in brief_prot["results"]},
            {"entry:note:anc-card-1", "entry:note:anc-card-2", "entry:note:anc-card-3"},
        )
        brief_edge = self.store.run_cli("brief", "throughput 450 req/s edge_throughput_probe.py")
        self.assertIn("edge:edge:measured-edge", [r["ref"] for r in brief_edge["results"]])

        # R3-T6 (M7): Source-only issue-key match (`src/FE-101/handler.py`) does NOT bypass `short_subject_guard` (`Z`)!
        self.assertNotIn(
            "entry:note:fe-sourced",
            [r["ref"] for r in self.store.run_cli("recall", "src/FE-101/handler.py Z")["results"]],
        )
        self.assertNotIn(
            "entry:note:fe-sourced",
            [r["ref"] for r in self.store.run_cli("brief", "src/FE-101/handler.py Z")["results"]],
        )

        # R3-F4 & R3-F5 & R3-A3: `sha256:<hex>` (including Storage Explorer `sha256:<10-hex>…`, Jira-prefix `fe...`,
        # all-digit 10-hex, and 40-hex `commit_oid` exclusion), Unicode/IRI HTTP(S) URLs, `%2F` preservation,
        # queryless <-> query-bearing URL matching, unmatched percent-encoded URL `subject_guard`, and backtick `file://`.
        sha_fe = "fe98765432" + "b" * 54
        sha_digits = "9018472600" + "c" * 54
        commit_40 = "ab12cd34ef" + "0" * 30
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {
                "id": "note:sha-and-urls", "kind": "note", "title": "Compression digest & wiki report",
                "summary": "Covers compression report metrics.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [
                    {"reference": "report/metrics.json", "sha256": sha_fe},
                    {"reference": "sha256:" + sha_digits},
                    {"reference": "https://wiki.example.test/pages/отчёт_сжатия"},
                    {"reference": "https://gitlab.example.test/api/v4/projects/team%2Frepo/merge_requests/17"},
                    {"reference": "https://grafana.example.test/d/abc/storage?orgId=1"},
                ],
            })
            memory.entry_put(conn, {
                "id": "note:commit40-only", "kind": "note", "title": "Commit 40 card",
                "summary": "Only 40-char commit.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "git:" + commit_40}],
            })
            memory.entry_put(conn, {
                "id": "note:query-page-2", "kind": "note", "title": "Other query page",
                "summary": "Different query id.", "knowledge_state": "confirmed", "project_ids": ["search"],
                "sources": [{"reference": "https://grafana.example.test/d/abc/storage?orgId=2"}],
            })
        self.store.run_cli("search-index", "build")
        for q in (
            "sha256:" + sha_fe,
            "sha256:fe98765432…",
            "sha256:fe98765432… compression report",
            "sha256:9018472600…",
            "https://wiki.example.test/pages/%D0%BE%D1%82%D1%87%D1%91%D1%82_%D1%81%D0%B6%D0%B0%D1%82%D0%B8%D1%8F",
            "https://wiki.example.test/pages/%D0%BE%D1%82%D1%87%D1%91%D1%82_%D1%81%D0%B6%D0%B0%D1%82%D0%B8%D1%8F?utm_source=chat",
            "https://gitlab.example.test/api/v4/projects/team%2Frepo/merge_requests/17",
            "https://grafana.example.test/d/abc/storage",
            "https://grafana.example.test/d/abc/storage?orgId=1",
        ):
            hits = [r["ref"] for r in self.store.run_cli("recall", q)["results"]]
            self.assertIn("entry:note:sha-and-urls", hits, q)
        # `?orgId=1` must NOT match sibling `?orgId=2`, `%2F` must NOT match `team/repo`, `sha256:` must NOT match 40-hex commit,
        # and unmatched `sha256:` / percent-encoded URL must trigger `subject_guard`!
        self.assertNotIn(
            "entry:note:query-page-2",
            [r["ref"] for r in self.store.run_cli("recall", "https://grafana.example.test/d/abc/storage?orgId=1")["results"]],
        )
        self.assertEqual(self.store.run_cli("recall", "team/repo/merge_requests/17")["results"], [])
        self.assertEqual(self.store.run_cli("recall", "sha256:ab12cd34ef")["results"], [])
        self.assertEqual(self.store.run_cli("recall", "sha256:deadbeef99 compression report")["results"], [])
        self.assertEqual(
            self.store.run_cli("recall", "compression report https://unknown.example.test/%D0%BD%D0%B5%D1%82")["results"],
            [],
        )
        self.assertEqual(
            [r["ref"] for r in self.store.run_cli("recall", "`file:///workspace/svc/line_indexed.py:99`")["results"]],
            ["entry:note:git-captured"],
        )

        # R3-T4 (M4b): Publishing `v2` (and tagging) on an `'oversized'` artifact preserves `reason == 'oversized'`!
        oversized_dir = self.store.root / "oversized_art"
        oversized_dir.mkdir()
        for idx in range(4):
            (oversized_dir / f"part_{idx}.py").write_text(f"# part {idx}\n")
        with unittest.mock.patch.object(source_anchors, "MAX_ANCHORS_PER_RECORD", 3):
            over_v1 = self.store.art(
                "put", oversized_dir, "--id", "over-art", "--base", "0", "--type", "dataset",
                "--title", "Oversized Artifact", "--project", "search", "--request-id", "over-v1",
            )
            self.store.run_cli("search-index", "build")
            with closing(memory.connect(self.store.db, readonly=True)) as conn:
                r_v1 = conn.execute(
                    "SELECT reason FROM " + source_anchors.ANCHOR_DIRTY + " WHERE family='entity' AND id='artifact:over-art'"
                ).fetchone()
            self.assertEqual(r_v1[0], "oversized")
            (oversized_dir / "part_4.py").write_text("# part 4\n")
            self.store.art(
                "put", oversized_dir, "--id", "over-art", "--base", over_v1["version_uid"], "--project", "search", "--request-id", "over-v2",
            )
            ent_over = self.store.run_cli("entity", "get", "artifact:over-art")
            self.store.art(
                "tag", "over-art", "--project", "search", "--add", "large",
                "--expected-updated-at", ent_over["updated_at"],
            )
            with closing(memory.connect(self.store.db, readonly=True)) as conn:
                r_v2 = conn.execute(
                    "SELECT reason FROM " + source_anchors.ANCHOR_DIRTY + " WHERE family='entity' AND id='artifact:over-art'"
                ).fetchone()
            self.assertEqual(r_v2[0], "oversized")
            self.assertEqual(self.store.run_cli("check")["status"], "ok")
            self.assertIn(
                "entity:artifact:over-art",
                [r["ref"] for r in self.store.run_cli("recall", "part_4.py")["results"]],
            )


if __name__ == "__main__":
    unittest.main()
