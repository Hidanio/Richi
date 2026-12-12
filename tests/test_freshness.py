"""Unit tests for src/richi/freshness.py (Step 1 / AC-1)."""

from contextlib import closing
from pathlib import Path
import json
import sqlite3
import subprocess
import tempfile
import unittest

try:
    from cli_environment import isolate_cli
except ModuleNotFoundError:
    from tests.cli_environment import isolate_cli
from richi import freshness, freshness_ops, git_evidence, graph, memory, tracker


def _git(repo, *args):
    result = subprocess.run(
        ["git", *args], cwd=str(repo), check=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    return result.stdout.strip()


def _init_git_repo(root):
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q")
    _git(root, "config", "user.email", "test@example.invalid")
    _git(root, "config", "user.name", "Test User")
    (root / "src").mkdir(exist_ok=True)
    (root / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
    (root / "src" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
    _git(root, "add", ".")
    _git(root, "commit", "-q", "-m", "initial")
    return _git(root, "rev-parse", "HEAD")


class FreshnessCoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        isolate_cli(self, self.root)
        self.db = self.root / "memory.sqlite3"
        self.repo = self.root / "repo"
        self.initial_commit = _init_git_repo(self.repo)
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(lambda: self.conn.close())
        memory.initialize(self.conn, self.db)
        with memory.transaction(self.conn, write=True):
            memory.project_put(self.conn, {
                "id": "demo", "name": "Demo", "repo_path": str(self.repo), "description": "Synthetic repo",
            })
            memory.project_put(self.conn, {
                "id": "other", "name": "Other", "repo_path": None, "description": "Second project",
            })

    def add_entry(self, entry_id, **overrides):
        obj = {
            "id": entry_id,
            "kind": "fact",
            "title": "Title " + entry_id,
            "summary": "Summary for " + entry_id,
            "knowledge_state": "confirmed",
            "verified_at": "2026-10-01",
            "sources": [{"reference": "obs://" + entry_id, "type": "observation"}],
            "project_ids": ["demo"],
        }
        obj.update(overrides)
        with memory.transaction(self.conn, write=True):
            memory.entry_put(self.conn, obj)
        return memory.entry_get(self.conn, entry_id)

    def test_calendar_and_quarantine_exact_boundaries(self):
        ext = self.add_entry("ext-web", sources=[{"reference": "https://example.invalid/spec", "type": "web_page"}],
                             verified_at="2026-09-06")
        hyp = self.add_entry("hyp-draft", kind="note", knowledge_state="hypothesis",
                             sources=[], verified_at="2026-11-21")
        living = self.add_entry("living-dec", kind="decision", verified_at="2026-06-08")
        store = freshness.load_store(self.conn)

        # 89d vs 90d external
        ev89 = freshness.evaluate_record(ext, "entry:ext-web", store, as_of="2026-12-04")
        ev90 = freshness.evaluate_record(ext, "entry:ext-web", store, as_of="2026-12-05")
        self.assertEqual((ev89["status"], ev89["needs_recheck"], ev89["age_days"]), ("fresh", False, 89))
        self.assertEqual((ev90["status"], ev90["needs_recheck"], ev90["age_days"]), ("stale", True, 90))
        self.assertEqual(ev90["class"], "external")
        self.assertEqual(ev90["recheck_code"], "ttl_expired")

        # 13d vs 14d hypothesis quarantine
        h13 = freshness.evaluate_record(hyp, "entry:hyp-draft", store, as_of="2026-12-04")
        h14 = freshness.evaluate_record(hyp, "entry:hyp-draft", store, as_of="2026-12-05")
        self.assertEqual((h13["status"], h13["needs_recheck"]), ("fresh", False))
        self.assertEqual((h14["status"], h14["needs_recheck"]), ("quarantine_expired", True))
        self.assertEqual(h14["recheck_code"], "hypothesis_quarantine_expired")

        # 179d vs 180d living_confirmed
        l179 = freshness.evaluate_record(living, "entry:living-dec", store, as_of="2026-12-04")
        l180 = freshness.evaluate_record(living, "entry:living-dec", store, as_of="2026-12-05")
        self.assertEqual((l179["status"], l179["needs_recheck"]), ("fresh", False))
        self.assertEqual((l180["status"], l180["needs_recheck"]), ("stale", True))
        self.assertEqual(l180["class"], "living_confirmed")

    def test_exemptions_historical_tracker_todos_superseded_and_links(self):
        done_task = self.add_entry("task:done-1", kind="task", work_state="released", verified_at="2025-01-01")
        done_exp = self.add_entry("exp:done-1", kind="experiment", work_state="done", verified_at="2025-01-01")
        done_inv = self.add_entry("inv:done-1", kind="investigation", work_state="done", verified_at="2025-01-01")
        pending_done_task = self.add_entry(
            "task:pending-dc", kind="task", work_state="done", verified_at="2025-01-01",
            decision_card={"question": "Keep old limit?", "observations": [], "decision": {"status": "pending"}},
        )
        superseded = self.add_entry("dec:old", kind="decision", knowledge_state="superseded", verified_at="2024-01-01")

        # Open tracker todo (hypothesis note inside tracker_items)
        with memory.transaction(self.conn, write=True):
            captured = tracker.command(
                self.conn, "capture",
                {"project": "demo", "text": "Idea in backlog", "source": None, "request_id": "req-todo-1"},
            )
        todo_id = captured["todo_id"]
        with memory.transaction(self.conn, write=True):
            self.conn.execute("UPDATE entries SET updated_at = '2025-01-01T00:00:00Z' WHERE id = ?", (todo_id,))
        todo_rec = memory.entry_get(self.conn, todo_id)

        # Confirmed graph edge with very old verified_at
        with memory.transaction(self.conn, write=True):
            graph.put(self.conn, {
                "id": "edge:old-link", "from_ref": "entry:task:done-1", "to_ref": "entry:exp:done-1",
                "kind": "supports", "description": "Historical link",
                "sources": [{"reference": "obs://edge"}], "knowledge_state": "confirmed",
                "verified_at": "2024-01-01",
            }, "edge", memory)
        edge_rec = graph.get(self.conn, "edge", "edge:old-link", memory)

        store = freshness.load_store(self.conn)
        for rec, expected_class in (
            (done_task, "historical"),
            (done_exp, "historical"),
            (done_inv, "historical"),
            (superseded, "superseded"),
            (todo_rec, "tracker_todo"),
            (edge_rec, "link"),
        ):
            ref = ("edge:" if expected_class == "link" else "entry:") + rec["id"]
            ev = freshness.evaluate_record(rec, ref, store, as_of="2026-12-05")
            self.assertEqual(ev["status"], "exempt", ref)
            self.assertEqual(ev["class"], expected_class, ref)
            self.assertFalse(ev["needs_recheck"], ref)

        # A done task with a still-pending decision_card is NOT exempt.
        ev_pending = freshness.evaluate_record(pending_done_task, "entry:task:pending-dc", store, as_of="2026-12-05")
        self.assertEqual(ev_pending["status"], "stale")
        self.assertTrue(ev_pending["needs_recheck"])

    def test_source_classification_pr_links_code_git_and_mixed(self):
        pr_card = self.add_entry(
            "pr-card", kind="decision", verified_at="2026-08-01",
            sources=[{"reference": "https://github.com/org/repo/pull/54", "type": "pull_request"}],
        )
        captured_src = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        git_card = self.add_entry(
            "git-card", kind="decision", verified_at="2025-01-01",
            sources=[captured_src, {"reference": "https://example.invalid/docs", "type": "web_page"}],
        )
        legacy_git_card = self.add_entry(
            "legacy-git", kind="fact", verified_at="2025-01-01",
            sources=[{"reference": f"git:{self.initial_commit}:src/core.py"}],
        )
        unanchored = self.add_entry(
            "unanchored", kind="fact", verified_at="2026-11-01",
            sources=[{"reference": f"git:{self.initial_commit}", "type": "code"}],
        )

        store = freshness.load_store(self.conn)
        # PR link is living_confirmed (180d), NOT external (90d): 126d is fresh.
        ev_pr = freshness.evaluate_record(pr_card, "entry:pr-card", store, as_of="2026-12-05")
        self.assertEqual((ev_pr["class"], ev_pr["status"]), ("living_confirmed", "fresh"))

        # Mixed git + web defaults to code_git / git_only, exposing has_external_sources=True.
        ev_git = freshness.evaluate_record(git_card, "entry:git-card", store, as_of="2026-12-05")
        self.assertEqual((ev_git["class"], ev_git["mode"], ev_git["status"]), ("code_git", "git_only", "fresh"))
        self.assertTrue(ev_git["has_external_sources"])

        # Legacy git:<sha>:<path> also classifies as code_git.
        ev_leg = freshness.evaluate_record(legacy_git_card, "entry:legacy-git", store, as_of="2026-12-05")
        self.assertEqual((ev_leg["class"], ev_leg["status"]), ("code_git", "fresh"))

        # Bare commit without path gets unanchored_code info hint.
        ev_un = freshness.evaluate_record(unanchored, "entry:unanchored", store, as_of="2026-12-05")
        self.assertEqual(ev_un["class"], "living_confirmed")
        self.assertTrue(ev_un["unanchored_code"])

        # Switching workspace mixed_git_and_external turns mixed card into git_and_calendar (stale at 2026-12-05).
        with memory.transaction(self.conn, write=True):
            freshness_ops.policy_set(self.conn, memory, scope="workspace", mixed_mode="git_and_calendar")
        store2 = freshness.load_store(self.conn)
        ev_git2 = freshness.evaluate_record(git_card, "entry:git-card", store2, as_of="2026-12-05")
        self.assertEqual((ev_git2["mode"], ev_git2["status"]), ("git_and_calendar", "stale"))

    def test_inheritance_tie_breaking_requires_and_contract_hash_fallback(self):
        captured_src = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        card = self.add_entry(
            "multi-proj", kind="decision", verified_at="2026-10-01",
            sources=[captured_src], project_ids=["demo", "other"],
        )
        with memory.transaction(self.conn, write=True):
            freshness_ops.policy_set(self.conn, memory, scope="workspace", living_days=120)
            freshness_ops.policy_set(self.conn, memory, scope="project", project="demo", code_git_mode="calendar", living_days=60)
            freshness_ops.rule_add(
                self.conn, memory, "broad-src", scope="project", project="demo",
                mode="calendar", ttl_days=45, path_globs=["src/*.py"], priority=5,
            )
            freshness_ops.rule_add(
                self.conn, memory, "narrow-core", scope="project", project="demo",
                mode="pinned", path_globs=["src/core.py"], git_trigger="contract_hash", priority=5,
            )
            # Inject an unsupported future-format policy row and an invalid row.
            self.conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                ("freshness:rule:future-v2", json.dumps({"format": 2, "requires": 2, "id": "future-v2"})),
            )
            self.conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                ("freshness:rule:broken", "{not-json"),
            )

        store = freshness.load_store(self.conn)
        self.assertEqual(len(store["unsupported_policies"]), 1)
        self.assertEqual(store["unsupported_policies"][0]["requires"], 2)
        self.assertEqual(len(store["invalid_policies"]), 1)

        # More specific glob prefix ("src/core.py" > "src/*.py") wins at equal priority.
        ev = freshness.evaluate_record(card, "entry:multi-proj", store, as_of="2026-12-05")
        self.assertEqual(ev["policy_source"], "rule:narrow-core")
        self.assertEqual(ev["status"], "pinned")
        self.assertEqual(ev["git_trigger"], "contract_hash")
        self.assertEqual(ev["git_trigger_effective"], "bytes")
        self.assertEqual(ev["git_trigger_fallback"], "no_contract_hash")
        self.assertTrue(ev["policy_trace"]["multi_match"])

        # Per-card override beats project rule.
        with memory.transaction(self.conn, write=True):
            freshness_ops.set_override(self.conn, "entry:multi-proj", memory, mode="calendar", ttl_days=30, reason="Hot area")
        ev2 = freshness.evaluate_record(card, "entry:multi-proj", freshness.load_store(self.conn), as_of="2026-12-05")
        self.assertEqual(ev2["policy_source"], "override:entry:multi-proj")
        self.assertEqual(ev2["status"], "stale")
        self.assertEqual(ev2["ttl_days"], 30)

    def test_snooze_boundaries_and_pinned_git_drift(self):
        captured_src = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        card = self.add_entry("pin-code", kind="decision", verified_at="2025-01-01", sources=[captured_src])
        ext = self.add_entry("snooze-ext", sources=[{"reference": "https://example.invalid/a", "type": "web_page"}],
                             verified_at="2026-08-01")
        with memory.transaction(self.conn, write=True):
            freshness_ops.set_override(self.conn, "entry:pin-code", memory, pin=True, reason="Core invariant")
            freshness_ops.set_override(self.conn, "entry:snooze-ext", memory, snooze_until="2027-01-04", as_of="2026-12-05")

        store = freshness.load_store(self.conn)
        # Snooze active on 2027-01-03, expired on 2027-01-04.
        self.assertEqual(freshness.evaluate_record(ext, "entry:snooze-ext", store, as_of="2027-01-03")["status"], "snoozed")
        self.assertEqual(freshness.evaluate_record(ext, "entry:snooze-ext", store, as_of="2027-01-04")["status"], "stale")

        # Pinned without drift is pinned; pinned WITH Git drift still flags git_drift!
        ev_clean = freshness.evaluate_record(card, "entry:pin-code", store, as_of="2026-12-05")
        self.assertEqual((ev_clean["status"], ev_clean["needs_recheck"]), ("pinned", False))
        ev_drift = freshness.evaluate_record(
            card, "entry:pin-code", store, as_of="2026-12-05",
            git_results=[{"source_index": 1, "status": "changed", "path": "src/core.py", "diff_stat": {"added": 2, "removed": 1, "lines": 3}}],
        )
        self.assertEqual((ev_drift["status"], ev_drift["needs_recheck"]), ("git_drift", True))

    def test_git_scan_confirm_reanchor_and_archive_guards(self):
        src_core = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        src_core["label"] = "Core constant"
        src_core["measurements"] = [{"metric": "value", "value": "1", "unit": "count", "sample": "initial"}]
        src_old = git_evidence.capture(self.repo, "demo", "src/old.py", revision="HEAD", worktree=False)
        card_changed = self.add_entry("code-changed", kind="decision", verified_at="2026-10-01", sources=[src_core])
        card_deleted = self.add_entry("code-deleted", kind="fact", verified_at="2026-10-01", sources=[src_old])
        hyp = self.add_entry("hyp-arch", kind="note", knowledge_state="hypothesis", sources=[], verified_at="2026-10-01")
        with memory.transaction(self.conn, write=True):
            captured = tracker.command(
                self.conn, "capture",
                {"project": "demo", "text": "Tracked idea", "source": None, "request_id": "req-t-2"},
            )
        todo_id = captured["todo_id"]

        # Modify src/core.py and delete src/old.py in a new commit.
        (self.repo / "src" / "core.py").write_text("VALUE = 2\nEXTRA = 3\n", encoding="utf-8")
        (self.repo / "src" / "old.py").unlink()
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "change core and delete old")
        head = _git(self.repo, "rev-parse", "HEAD")

        scan = freshness_ops.scan_git_drift(self.conn, memory, self.db)
        self.assertEqual(scan["checked_sources"], 2)
        changed_obs = scan["records"]["entry:code-changed"]["results"][0]
        deleted_obs = scan["records"]["entry:code-deleted"]["results"][0]
        self.assertEqual(changed_obs["status"], "changed")
        self.assertGreater(changed_obs["diff_stat"]["lines"], 0)
        self.assertEqual(deleted_obs["status"], "deleted")

        # --reanchor-git without reason is rejected.
        with self.assertRaises(memory.MemoryError) as ctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.confirm_record(
                    self.conn, "entry:code-changed", memory,
                    expected_updated_at=card_changed["updated_at"], reanchor_git=True,
                )
        self.assertEqual(ctx.exception.code, "reason_required")

        # --reanchor-git on deleted file is rejected cleanly.
        with self.assertRaises(memory.MemoryError) as ctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.confirm_record(
                    self.conn, "entry:code-deleted", memory,
                    expected_updated_at=card_deleted["updated_at"], reanchor_git=True, reason="Checked",
                )
        self.assertEqual(ctx.exception.code, "file_deleted_in_head")

        # --reanchor-git with reason succeeds, updates git anchor & verified_at, preserves label/measurements & history.
        with memory.transaction(self.conn, write=True):
            res = freshness_ops.confirm_record(
                self.conn, "entry:code-changed", memory,
                expected_updated_at=card_changed["updated_at"], reanchor_git=True,
                reason="Cosmetic constant bump verified", as_of="2026-12-05", database=self.db,
            )
        self.assertEqual(res["verified_at"], "2026-12-05")
        self.assertEqual(res["reanchored"][0]["to_commit"], head)
        after = memory.entry_get(self.conn, "code-changed", history=True)
        self.assertEqual(after["sources"][0]["git"]["commit"], head)
        self.assertEqual(after["sources"][0]["label"], "Core constant")
        self.assertEqual(after["sources"][0]["measurements"][0]["metric"], "value")
        self.assertEqual(len(after["history"]), 2)

        # Stale expected_updated_at fails with conflict.
        with self.assertRaises(memory.MemoryError) as ctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.confirm_record(
                    self.conn, "entry:code-changed", memory, expected_updated_at=card_changed["updated_at"],
                )
        self.assertEqual(ctx.exception.code, "conflict")

        # Archive works on non-tracker hypothesis, refuses confirmed and tracker todos.
        with self.assertRaises(memory.MemoryError) as ctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.archive_hypothesis(self.conn, "entry:code-changed", memory, expected_updated_at=after["updated_at"])
        self.assertEqual(ctx.exception.code, "not_a_hypothesis")

        todo_rec = memory.entry_get(self.conn, todo_id)
        with self.assertRaises(memory.MemoryError) as ctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.archive_hypothesis(self.conn, "entry:" + todo_id, memory, expected_updated_at=todo_rec["updated_at"])
        self.assertEqual(ctx.exception.code, "tracker_todo")

        with memory.transaction(self.conn, write=True):
            arch = freshness_ops.archive_hypothesis(
                self.conn, "entry:hyp-arch", memory, expected_updated_at=hyp["updated_at"], reason="Superseded draft",
            )
        self.assertEqual(arch["knowledge_state"], "superseded")

        # Handoff packet includes remaining drifted deleted card.
        packet = freshness_ops.build_handoff(self.conn, memory, self.db, as_of="2026-12-05", workspace="demo-ws")
        self.assertTrue(any(item["ref"] == "entry:code-deleted" for item in packet["items"]))
        self.assertIn("entry:code-deleted", packet["prompt"])

    def test_works_on_legacy_schema_1_and_schema_5_without_migration(self):
        # Schema 1 (base tables only, no tracker_items, no entities/graph_edges).
        db1 = self.root / "legacy1.sqlite3"
        with closing(sqlite3.connect(str(db1))) as c1:
            c1.row_factory = sqlite3.Row
            c1.executescript((memory.BASE / "schema.sql").read_text(encoding="utf-8"))
            c1.execute("PRAGMA user_version = 1")
            c1.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('old-web', 'fact', 'Web', 'Body', 'confirmed', ?, '[]', '[]', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z', '2026-01-01')",
                (json.dumps([{"reference": "https://example.invalid/x", "type": "web_page"}]),),
            )
            c1.commit()
            status = freshness_ops.inspect_status(c1, memory, db1, as_of="2026-12-05")
            self.assertEqual(status["summary"]["ttl_expired"], 1)
            self.assertEqual(c1.execute("PRAGMA user_version").fetchone()[0], 1)

        # Schema 5 (with tracker_items and board_schema, before artifact store schema 6/7).
        db5 = self.root / "legacy5.sqlite3"
        with closing(sqlite3.connect(str(db5))) as c5:
            c5.row_factory = sqlite3.Row
            for sql_file in ("schema.sql", "graph_schema.sql", "tracker_schema.sql", "board_schema.sql"):
                c5.executescript((memory.BASE / sql_file).read_text(encoding="utf-8"))
            c5.execute("PRAGMA user_version = 5")
            c5.commit()
            with memory.transaction(c5, write=True):
                memory.project_put(c5, {"id": "p5", "name": "P5", "source": "fixture"})
                memory.entry_put(c5, {
                    "id": "ext-5", "kind": "fact", "title": "Web5", "summary": "Body5",
                    "knowledge_state": "confirmed", "verified_at": "2026-01-01",
                    "sources": [{"reference": "https://example.invalid/5", "type": "web_page"}],
                    "project_ids": ["p5"],
                })
                freshness_ops.policy_set(c5, memory, scope="workspace", external_days=60)
            st5 = freshness_ops.inspect_status(c5, memory, db5, as_of="2026-12-05")
            self.assertEqual(st5["summary"]["ttl_expired"], 1)
            self.assertEqual(st5["items"][0]["freshness"]["ttl_days"], 60)
            self.assertEqual(c5.execute("PRAGMA user_version").fetchone()[0], 5)

    def test_recall_brief_and_punisher_share_freshness_model(self):
        from argparse import Namespace
        from richi import punisher, recall, task_brief

        captured_src = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        self.add_entry(
            "rec-ext-stale", kind="fact", title="External benchmark latency",
            summary="Measured external benchmark latency for widget sync.",
            sources=[{"reference": "https://example.invalid/bench", "type": "web_page"}],
            verified_at="2026-01-01",
        )
        self.add_entry(
            "rec-code-fresh", kind="decision", title="Core widget constant",
            summary="Core widget constant VALUE governs sync behavior.",
            sources=[captured_src],
            verified_at="2025-01-01",
        )
        self.add_entry(
            "rec-done-hist", kind="task", work_state="released", title="Old release widget",
            summary="Released widget v1.0 historically.",
            verified_at="2025-01-01",
        )

        # 1. recall: stale external -> needs_recheck=True; old code_git -> needs_recheck=False.
        args_ext = Namespace(
            query="External benchmark latency", project="demo", limit=8, max_chars=16000,
            include_hypotheses=False, include_superseded=False, explain=False, expect=None,
            also=None, read_order=None, rerank_model=None, no_semantic=True, where=None,
        )
        res_ext = recall.recall(self.conn, args_ext, memory)
        card_ext = next(c for c in res_ext["results"] if c["ref"] == "entry:rec-ext-stale")
        self.assertTrue(card_ext["needs_recheck"])
        self.assertEqual(card_ext["freshness"]["status"], "stale")
        self.assertEqual(card_ext["freshness"]["class"], "external")

        args_code = Namespace(
            query="Core widget constant VALUE", project="demo", limit=8, max_chars=16000,
            include_hypotheses=False, include_superseded=False, explain=False, expect=None,
            also=None, read_order=None, rerank_model=None, no_semantic=True, where=None,
        )
        res_code = recall.recall(self.conn, args_code, memory)
        card_code = next(c for c in res_code["results"] if c["ref"] == "entry:rec-code-fresh")
        self.assertFalse(card_code["needs_recheck"])
        self.assertEqual(card_code["freshness"]["status"], "fresh")
        self.assertEqual(card_code["freshness"]["class"], "code_git")

        # 2. punisher: external flags verification_age; code_git and released historical task do NOT.
        p_res = punisher.punisher(self.conn, Namespace(
            project="demo", limit=50, offset=0, max_chars=16000, stale_days=None, as_of="2026-12-05",
        ), memory)
        age_refs = [ref for f in p_res["findings"] if f["code"] == "verification_age" for ref in f["refs"]]
        self.assertIn("entry:rec-ext-stale", age_refs)
        self.assertNotIn("entry:rec-code-fresh", age_refs)
        self.assertNotIn("entry:rec-done-hist", age_refs)
        self.assertFalse(p_res["coverage"]["source_content_checked"])

        # 3. brief --check-sources: after modifying src/core.py, upgrades freshness.status to git_drift.
        (self.repo / "src" / "core.py").write_text("VALUE = 99\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "drift core")
        b_args = Namespace(
            query="Core widget constant VALUE", project="demo", base=None, target=None, worktree=False,
            repo=None, check_sources=True, check_limit=12, limit=8, max_chars=16000,
            include_hypotheses=False, include_superseded=False, no_semantic=True,
        )
        b_res = task_brief.brief(self.conn, b_args, memory, self.db)
        b_card = next(c for c in b_res["results"] if c["ref"] == "entry:rec-code-fresh")
        self.assertTrue(b_card["needs_recheck"])
        self.assertEqual(b_card["freshness"]["status"], "git_drift")

        # 4. brief --check-sources with check_limit=1 sets git_unverified on unbudgeted 2nd card without duplicating recheck_reasons.
        self.add_entry(
            "rec-code-top", kind="decision", title="Priority widget constant",
            summary="Priority widget constant VALUE checked first.",
            sources=[captured_src], verified_at="2025-01-01",
        )
        b_skip_args = Namespace(
            query="Priority Core widget constant VALUE", project="demo", base=None, target=None, worktree=False,
            repo=None, check_sources=True, check_limit=1, limit=8, max_chars=16000,
            include_hypotheses=False, include_superseded=False, no_semantic=True,
        )
        b_skip = task_brief.brief(self.conn, b_skip_args, memory, self.db)
        b_skip_card = next(c for c in b_skip["results"] if c["freshness"]["status"] == "git_unverified")
        self.assertTrue(b_skip_card["needs_recheck"])
        self.assertEqual(b_skip_card["freshness"]["status"], "git_unverified")
        self.assertEqual(len(b_skip_card["recheck_reasons"]), len(set(b_skip_card["recheck_reasons"])))

        # 5. Sidecar .freshness.json never leaks into deterministic recall or CLI punisher.
        freshness_ops.scan_git_drift(self.conn, memory, self.db, save=True)
        res_code_after_cache = recall.recall(self.conn, args_code, memory)
        card_code_after = next(c for c in res_code_after_cache["results"] if c["ref"] == "entry:rec-code-fresh")
        self.assertEqual(card_code_after["freshness"]["status"], "fresh")
        self.assertFalse(card_code_after["needs_recheck"])
        p_after = punisher.punisher(self.conn, Namespace(
            project="demo", limit=50, offset=0, max_chars=16000, stale_days=None, as_of="2026-12-05",
        ), memory)
        self.assertFalse(p_after["coverage"]["source_content_checked"])

    def test_confirm_reanchor_preserves_reference_locator_and_decision_card(self):
        parser = memory.parser()
        todo = memory.run(parser.parse_args([
            "--db", str(self.db), "tracker", "capture", "Tracked refactor",
            "--project", "demo", "--request-id", "req-t1", "--source", "https://example.invalid/issue/1",
        ]), parser)
        promoted = memory.run(parser.parse_args([
            "--db", str(self.db), "tracker", "promote", todo["id"],
            "--project", "demo", "--request-id", "req-t2", "--outcome", "task",
        ]), parser)
        task_id = promoted.get("id") or promoted["item"]["id"]
        settings = type("S", (), {"database": self.db, "workspace": "default", "data_dir": self.root})()

        with memory.transaction(self.conn, write=True):
            existing = memory.entry_get(self.conn, task_id)
            orig_ref = existing["sources"][0]["reference"]
            git_src = dict(
                git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False),
                reference=orig_ref,
                label="Core file",
                locator="lines 1-5",
                measurements=[{"metric": "latency_ms", "value": "4.2", "unit": "ms", "sample": "bench"}],
            )
            memory.entry_put(self.conn, {
                "id": task_id, "kind": "task", "title": "Tracked refactor", "summary": "Body",
                "knowledge_state": "confirmed", "verified_at": "2026-11-01",
                "project_ids": ["demo"], "sources": [git_src],
                "decision_card": {
                    "question": "Keep v1?",
                    "observations": [],
                    "decision": {"status": "accepted", "by": "human", "text": "Yes", "reference": "obs://dec"},
                },
                "expected_updated_at": existing["updated_at"],
            }, settings=settings)

        (self.repo / "src" / "core.py").write_text("VALUE = 77\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "edit core 77")

        before = memory.entry_get(self.conn, task_id)
        with memory.transaction(self.conn, write=True):
            res = freshness_ops.confirm_record(
                self.conn, "entry:" + task_id, memory,
                expected_updated_at=before["updated_at"],
                reanchor_git=True, reason="Verified refactor", database=self.db, settings=settings,
            )
        self.assertEqual(len(res["reanchored"]), 1)
        after = memory.entry_get(self.conn, task_id)
        self.assertEqual(after["sources"][0]["reference"], orig_ref)
        self.assertEqual(after["sources"][0]["locator"], "lines 1-5")
        self.assertEqual(after["sources"][0]["measurements"][0]["metric"], "latency_ms")
        self.assertEqual(after["decision_card"]["decision"]["status"], "accepted")

    def test_plain_confirm_tag_edits_revert_and_legacy_git_guards(self):
        src_core = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        src_help = git_evidence.capture(self.repo, "demo", "src/old.py", revision="HEAD", worktree=False)
        self.add_entry("drift-struct", kind="decision", sources=[src_core], verified_at="2026-10-01")
        self.add_entry("drift-legacy", kind="fact",
                       sources=[{"reference": f"git:{self.initial_commit}:src/core.py"}], verified_at="2026-10-01")
        self.add_entry("drift-mixed", kind="decision",
                       sources=[src_help, {"reference": f"git:{self.initial_commit}:src/core.py"}], verified_at="2026-10-01")

        (self.repo / "src" / "core.py").write_text("VALUE = 123\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "drift core")

        # Before any .freshness.json exists, plain confirm still catches live Git drift!
        cur = memory.entry_get(self.conn, "drift-struct")
        with self.assertRaises(memory.MemoryError) as ctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.confirm_record(self.conn, "entry:drift-struct", memory,
                                             expected_updated_at=cur["updated_at"], reanchor_git=False, database=self.db)
        self.assertEqual(ctx.exception.code, "git_drift_requires_reanchor")

        # Out-of-band tag/summary edit via entry_put preserves cached git_drift (sources_fingerprint unchanged),
        # while editing sources invalidates stale cache (kills M-9).
        freshness_ops.scan_git_drift(self.conn, memory, self.db, save=True)
        with memory.transaction(self.conn, write=True):
            memory.entry_put(self.conn, dict(
                {k: v for k, v in cur.items() if k not in ("created_at", "updated_at", "history")},
                tags=["reviewed-tag"], expected_updated_at=cur["updated_at"],
            ))
        st_after_tag = freshness_ops.inspect_status(self.conn, memory, self.db, as_of="2026-12-05")
        self.assertIn("entry:drift-struct", [i["ref"] for i in st_after_tag["items"]])

        # Legacy solo and mixed cards hide confirm_reanchor and reject reanchor with legacy_git_drift_requires_upgrade.
        st_all = freshness_ops.inspect_status(self.conn, memory, self.db, as_of="2026-12-05")
        by_ref = {i["ref"]: i for i in st_all["items"]}
        self.assertNotIn("confirm_reanchor", by_ref["entry:drift-legacy"]["allowed_actions"])
        self.assertNotIn("confirm_reanchor", by_ref["entry:drift-mixed"]["allowed_actions"])
        for target_id in ("drift-legacy", "drift-mixed"):
            rec = memory.entry_get(self.conn, target_id)
            with self.assertRaises(memory.MemoryError) as lctx:
                with memory.transaction(self.conn, write=True):
                    freshness_ops.confirm_record(
                        self.conn, "entry:" + target_id, memory,
                        expected_updated_at=rec["updated_at"], reanchor_git=True, reason="try", database=self.db,
                    )
            self.assertEqual(lctx.exception.code, "legacy_git_drift_requires_upgrade")

        # Reverting src/core.py back to original content allows plain confirm to succeed!
        (self.repo / "src" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "revert core")
        cur2 = memory.entry_get(self.conn, "drift-struct")
        with memory.transaction(self.conn, write=True):
            ok = freshness_ops.confirm_record(
                self.conn, "entry:drift-struct", memory,
                expected_updated_at=cur2["updated_at"], reanchor_git=False, database=self.db, as_of="2026-12-05",
            )
        self.assertEqual(ok["status"], "updated")
        st_clean = freshness_ops.inspect_status(self.conn, memory, self.db, as_of="2026-12-05")
        self.assertNotIn("entry:drift-struct", [i["ref"] for i in st_clean["items"]])

    def test_scan_budget_rotation_multi_project_merge_and_backup_replace(self):
        import os as _os
        import shutil
        repo2 = self.root / "repo2"
        _init_git_repo(repo2)
        with memory.transaction(self.conn, write=True):
            memory.project_put(self.conn, {"id": "proj2", "name": "Proj2", "repo_path": str(repo2)})

        s1 = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        s2 = git_evidence.capture(repo2, "proj2", "src/core.py", revision="HEAD", worktree=False)
        for idx in range(4):
            self.add_entry(f"clean-{idx}", kind="decision", sources=[s1], verified_at="2026-11-01")
        self.add_entry("shared-ab", kind="decision", sources=[s1, s2], project_ids=["demo", "proj2"], verified_at="2026-11-01")

        # Partial scan (source_limit=2) never flags clean skipped cards as git_drift and rotates on next scan.
        scan1 = freshness_ops.scan_git_drift(self.conn, memory, self.db, source_limit=2, save=True)
        self.assertTrue(scan1["partial"])
        st1 = freshness_ops.inspect_status(self.conn, memory, self.db, as_of="2026-12-05")
        self.assertEqual(st1["summary"]["git_drift"], 0)
        scan2 = freshness_ops.scan_git_drift(self.conn, memory, self.db, source_limit=4, save=True)
        cache_after = freshness.load_cache(self.db, conn=self.conn)
        self.assertGreaterEqual(len(cache_after["records"]), 5)

        # Drift repo2 and verify scanning project='demo' preserves proj2's drift on shared-ab!
        (repo2 / "src" / "core.py").write_text("VALUE = 888\n", encoding="utf-8")
        _git(repo2, "add", "src/core.py")
        _git(repo2, "commit", "-q", "-m", "drift repo2")
        freshness_ops.scan_git_drift(self.conn, memory, self.db, project="proj2", save=True)
        freshness_ops.scan_git_drift(self.conn, memory, self.db, project="demo", save=True)
        st_proj2 = freshness_ops.inspect_status(self.conn, memory, self.db, project="proj2", as_of="2026-12-05")
        self.assertEqual(st_proj2["summary"]["git_drift"], 1)

        # Truncation via tight max_chars=2000
        for idx in range(15):
            self.add_entry(f"stale-pad-{idx}", kind="fact", verified_at="2020-01-01",
                           summary="Long summary padding " * 15,
                           sources=[{"reference": f"https://example.invalid/{idx}", "type": "web_page"}])
        trunc = freshness_ops.inspect_status(self.conn, memory, self.db, limit=20, max_chars=2000, as_of="2026-12-05")
        self.assertTrue(trunc["truncated"])
        self.assertIsNotNone(trunc["next_offset"])

        # Read-only directory backup copy does not crash inspect_status(check_git=True)
        ro_dir = self.root / "ro_copy"
        ro_dir.mkdir()
        ro_db = ro_dir / "memory.sqlite3"
        self.conn.execute("VACUUM INTO ?", (str(ro_db),))
        _os.chmod(ro_dir, 0o555)
        try:
            with closing(memory.connect(ro_db, readonly=True)) as ro_conn:
                ro_res = freshness_ops.inspect_status(ro_conn, memory, ro_db, project="demo", check_git=True, as_of="2026-12-05")
                self.assertIn("summary", ro_res)
        finally:
            _os.chmod(ro_dir, 0o755)

        # os.replace(backup_db, db) invalidates .freshness.json unconditionally on Schema 8
        bkp = self.root / "flat_backup.sqlite3"
        shutil.copy2(self.db, bkp)
        self.assertIsNotNone(freshness.load_cache(self.db, conn=self.conn))
        self.conn.close()
        _os.replace(bkp, self.db)
        self.conn = memory.connect(self.db)
        self.assertIsNone(freshness.load_cache(self.db, conn=self.conn))

    def test_artifact_tracker_task_edge_git_drift_and_component_scopes(self):
        from argparse import Namespace
        from richi import punisher, recall

        # 1. Published artifact entity is exempt (not stuck in unverified) and scoped via artifact_projects.
        parser = memory.parser()
        with memory.transaction(self.conn, write=True):
            self.conn.execute(
                "INSERT INTO entities(id, kind, title, summary, knowledge_state, sources, aliases, created_at, updated_at, verified_at) "
                "VALUES ('artifact:spec-doc', 'artifact', 'Spec Doc', 'Managed artifact projection.', 'confirmed', ?, '[]', '2026-11-01T00:00:00Z', '2026-11-01T00:00:00Z', NULL)",
                (json.dumps([{"reference": "artifact://spec-doc/v1"}]),),
            )
            self.conn.execute("INSERT INTO artifact_catalog(entity_id, artifact_type) VALUES ('artifact:spec-doc', 'report')")
            self.conn.execute("INSERT INTO artifact_projects(entity_id, project_id) VALUES ('artifact:spec-doc', 'demo')")
        shown_art = freshness_ops.show_record(self.conn, "entity:artifact:spec-doc", memory, self.db, as_of="2026-12-05")
        self.assertEqual(shown_art["freshness"]["status"], "exempt")
        self.assertEqual(shown_art["project_ids"], ["demo"])
        with self.assertRaises(memory.MemoryError) as actx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.confirm_record(self.conn, "entity:artifact:spec-doc", memory,
                                             expected_updated_at=shown_art["updated_at"])
        self.assertEqual(actx.exception.code, "managed_artifact")

        # 2. Active tracker task (role='task' in hypothesis) is exempt and refuses archive_hypothesis (kills M-13).
        todo = memory.run(parser.parse_args([
            "--db", str(self.db), "tracker", "capture", "Board task",
            "--project", "demo", "--request-id", "req-bt1", "--source", "https://example.invalid/issue/2",
        ]), parser)
        prom = memory.run(parser.parse_args([
            "--db", str(self.db), "tracker", "promote", todo["id"],
            "--project", "demo", "--request-id", "req-bt2", "--outcome", "task",
        ]), parser)
        bt_id = prom.get("id") or prom["item"]["id"]
        with memory.transaction(self.conn, write=True):
            self.conn.execute("UPDATE entries SET updated_at = '2025-01-01T00:00:00Z' WHERE id = ?", (bt_id,))
        bt_show = freshness_ops.show_record(self.conn, "entry:" + bt_id, memory, self.db, as_of="2026-12-05")
        self.assertEqual(bt_show["freshness"]["status"], "exempt")
        self.assertEqual(bt_show["freshness"]["class"], "tracker_task")
        with self.assertRaises(memory.MemoryError) as tctx:
            with memory.transaction(self.conn, write=True):
                freshness_ops.archive_hypothesis(self.conn, "entry:" + bt_id, memory,
                                                 expected_updated_at=bt_show["updated_at"])
        self.assertEqual(tctx.exception.code, "tracker_task")

        # 3. Component entity with project rule matches in BOTH freshness status AND recall!
        src_core = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        with memory.transaction(self.conn, write=True):
            graph.put(self.conn, {
                "id": "comp-router", "kind": "component", "title": "Router Component",
                "summary": "Core HTTP router component.", "knowledge_state": "confirmed",
                "verified_at": "2024-01-01", "sources": [{"reference": "doc://router"}],
            }, "entity", memory)
            # Edge with Git anchor and verified_at=None
            graph.put(self.conn, {
                "id": "used-router", "from_ref": "entity:comp-router", "to_ref": "project:demo",
                "kind": "used_in", "knowledge_state": "confirmed", "sources": [src_core],
            }, "edge", memory)
            freshness_ops.rule_add(self.conn, memory, "pin-demo-comp", scope="project", project="demo",
                                   mode="pinned", kinds=["component"])

        rec_res = recall.recall(self.conn, Namespace(
            query="Router Component", project=None, limit=8, max_chars=16000,
            include_hypotheses=False, include_superseded=False, explain=False, expect=None,
            also=None, read_order=None, rerank_model=None, no_semantic=True, where=None,
        ), memory)
        comp_card = next(c for c in rec_res["results"] if c["ref"] == "entity:comp-router")
        self.assertEqual(comp_card["freshness"]["status"], "pinned")
        self.assertFalse(comp_card["needs_recheck"])

        # Unchanged edge with verified_at=None is exempt (does not flood unverified), then drifts when code changes!
        st_before = freshness_ops.inspect_status(self.conn, memory, self.db, project="demo", check_git=True, as_of="2026-12-05")
        self.assertEqual(st_before["summary"]["unverified"], 0)
        (self.repo / "src" / "core.py").write_text("VALUE = 555\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "drift edge")
        st_after = freshness_ops.inspect_status(self.conn, memory, self.db, project="demo", check_git=True, as_of="2026-12-05")
        self.assertIn("edge:used-router", [i["ref"] for i in st_after["items"]])
        pmap = punisher.map_report(self.conn, memory, database=self.db, as_of="2026-12-05")
        self.assertEqual(pmap["freshness_summary"]["git_drift"], 1)

    def test_code_git_calendar_snooze_pin_large_rule_log_and_historical_as_of(self):
        from datetime import datetime, timezone
        src_core = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        self.add_entry("cg-old", kind="decision", sources=[src_core], verified_at="2025-01-01")

        # code_git_mode='calendar' falls back to 180d and skips git_drift
        with memory.transaction(self.conn, write=True):
            freshness_ops.policy_set(self.conn, memory, scope="workspace", code_git_mode="calendar")
        (self.repo / "src" / "core.py").write_text("VALUE = 321\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "drift ignored in calendar-only mode")
        shown = freshness_ops.show_record(self.conn, "entry:cg-old", memory, self.db, check_git=True, as_of="2026-12-05")
        self.assertEqual(shown["freshness"]["status"], "stale")
        self.assertEqual(shown["freshness"]["ttl_days"], 180)

        # Snooze -> Pin evaluates to pinned; same-day hypothesis -> confirmed invalidates snooze (kills M-3)
        hyp = self.add_entry("hyp-same-day", kind="note", knowledge_state="hypothesis", sources=[], verified_at=None)
        with memory.transaction(self.conn, write=True):
            freshness_ops.set_override(self.conn, "entry:hyp-same-day", memory, snooze_days=30, as_of="2026-12-05")
            freshness_ops.set_override(self.conn, "entry:cg-old", memory, snooze_days=30, as_of="2026-12-05")
            freshness_ops.set_override(self.conn, "entry:cg-old", memory, pin=True, as_of="2026-12-05")
        self.assertEqual(freshness_ops.show_record(self.conn, "entry:cg-old", memory, self.db, as_of="2026-12-05")["freshness"]["status"], "pinned")

        # Promote hyp-same-day to confirmed via entry_put on the same day with old external date -> snooze invalidated!
        with memory.transaction(self.conn, write=True):
            memory.entry_put(self.conn, {
                "id": "hyp-same-day", "kind": "fact", "title": "Promoted", "summary": "Body",
                "knowledge_state": "confirmed", "verified_at": "2026-01-01",
                "sources": [{"reference": "https://example.invalid/doc", "type": "web_page"}],
                "project_ids": ["demo"], "expected_updated_at": hyp["updated_at"],
            })
        self.assertEqual(
            freshness_ops.show_record(self.conn, "entry:hyp-same-day", memory, self.db, as_of="2026-12-05")["freshness"]["status"],
            "stale",
        )

        # Updating a ~9KB rule succeeds (MAX_LOG_STORED accommodates before + after)
        globs = [f"src/module_{i:02d}/" + ("sub_" * 35) + "*.py" for i in range(30)]
        with memory.transaction(self.conn, write=True):
            r1 = freshness_ops.rule_add(self.conn, memory, "big-rule", scope="workspace", mode="pinned",
                                        path_globs=globs, reason="x" * 400)
            r2 = freshness_ops.rule_add(self.conn, memory, "big-rule", scope="workspace", mode="git_only",
                                        path_globs=globs, reason="y" * 400)
            rm = freshness_ops.rule_remove(self.conn, "big-rule", expected_updated_at=r2["rule"]["updated_at"],
                                           actor="antigravity:long-actor-identifier")
        self.assertEqual(r1["status"], "created")
        self.assertEqual(r2["status"], "updated")
        self.assertEqual(rm["status"], "removed")

        # Historical as_of_commit store load excludes future overrides
        past_store = freshness.load_store(self.conn, max_updated_at=datetime(2020, 6, 1, tzinfo=timezone.utc))
        self.assertEqual(past_store["overrides"], {})

    def test_round2_partial_reanchor_project_rotation_historical_walkback_and_exemptions(self):
        # 1. Partial --reanchor-git --source 1 refuses when source #2 also drifted, without poisoning .freshness.json
        src1 = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        src2 = git_evidence.capture(self.repo, "demo", "src/old.py", revision="HEAD", worktree=False)
        multi = self.add_entry("multi-src", kind="decision", sources=[src1, src2], verified_at="2026-10-01")

        (self.repo / "src" / "core.py").write_text("VALUE = 10\n", encoding="utf-8")
        (self.repo / "src" / "old.py").write_text("OLD = 20\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "drift both files")

        with self.assertRaises(memory.MemoryError) as mctx:
            freshness_ops.confirm_record(
                self.conn, "entry:multi-src", memory, expected_updated_at=multi["updated_at"],
                reanchor_git=True, source_index=1, reason="Only checked core.py", database=self.db, as_of="2026-12-05",
            )
        self.assertEqual(mctx.exception.code, "git_drift_requires_reanchor")
        self.assertIsNone(freshness.cached_git_for("entry:multi-src", memory.entry_get(self.conn, "multi-src"),
                                                   freshness.load_cache(self.db, conn=self.conn)))

        # Revert src/old.py so only source #1 is drifted -> --source 1 succeeds and caches complete verified state!
        (self.repo / "src" / "old.py").write_text("OLD = 1\n", encoding="utf-8")
        _git(self.repo, "add", "src/old.py")
        _git(self.repo, "commit", "-q", "-m", "revert old.py")
        cur_multi = memory.entry_get(self.conn, "multi-src")
        ok_partial = freshness_ops.confirm_record(
            self.conn, "entry:multi-src", memory, expected_updated_at=cur_multi["updated_at"],
            reanchor_git=True, source_index=1, reason="Checked core.py", database=self.db, as_of="2026-12-05",
        )
        self.assertEqual(len(ok_partial["reanchored"]), 1)
        cached_multi = freshness.load_cache(self.db, conn=self.conn)["records"]["entry:multi-src"]
        self.assertEqual(len(cached_multi["results"]), 2)
        self.assertIsNotNone(cached_multi.get("complete_checked_at"))

        # 2. --repo pointing to a diverged linked worktree drops cache entry instead of poisoning .freshness.json
        wt_dir = self.root / "wt_div"
        _git(self.repo, "worktree", "add", "-q", "-b", "wt_branch", str(wt_dir))
        (wt_dir / "src" / "core.py").write_text("VALUE = 777\n", encoding="utf-8")
        _git(wt_dir, "add", "src/core.py")
        _git(wt_dir, "commit", "-q", "-m", "wt commit")
        cur_multi2 = memory.entry_get(self.conn, "multi-src")
        freshness_ops.confirm_record(
            self.conn, "entry:multi-src", memory, expected_updated_at=cur_multi2["updated_at"],
            reanchor_git=True, source_index=1, repo_override=wt_dir, reason="Checked in wt",
            database=self.db, as_of="2026-12-05",
        )
        self.assertNotIn("entry:multi-src", freshness.load_cache(self.db, conn=self.conn)["records"])

        # 3. Project-scoped scan_git_drift advances complete_checked_at and rotates across budget limits
        s_clean = git_evidence.capture(self.repo, "demo", "src/old.py", revision="HEAD", worktree=False)
        for idx in range(4):
            self.add_entry(f"proj-rot-{idx}", kind="fact", sources=[s_clean], verified_at="2026-11-01")
        freshness_ops.scan_git_drift(self.conn, memory, self.db, project="demo", source_limit=3, save=True)
        freshness_ops.scan_git_drift(self.conn, memory, self.db, project="demo", source_limit=3, save=True)
        rot_records = freshness.load_cache(self.db, conn=self.conn)["records"]
        for idx in range(4):
            self.assertIn(f"entry:proj-rot-{idx}", rot_records)
            self.assertIsNotNone(rot_records[f"entry:proj-rot-{idx}"].get("complete_checked_at"))

        # 4. Expired snooze-only override does not strip historical exemption; hypothesis/unverified/invalid dates respected
        active_t = self.add_entry("task:snoozed-then-done", kind="task", work_state="in_progress", verified_at="2026-09-01")
        with memory.transaction(self.conn, write=True):
            freshness_ops.set_override(self.conn, "entry:task:snoozed-then-done", memory, snooze_days=5, as_of="2026-09-02")
            memory.entry_put(self.conn, dict(
                {k: v for k, v in active_t.items() if k not in ("created_at", "updated_at", "history")},
                work_state="released", expected_updated_at=active_t["updated_at"],
            ))
        st_hist = freshness_ops.show_record(self.conn, "entry:task:snoozed-then-done", memory, self.db, as_of="2026-12-05")
        self.assertEqual((st_hist["freshness"]["status"], st_hist["freshness"]["class"]), ("exempt", "historical"))

        hyp_done = self.add_entry("task:hyp-done", kind="task", knowledge_state="hypothesis",
                                  work_state="done", sources=[], verified_at="2026-10-01")
        st_hyp_done = freshness_ops.show_record(self.conn, "entry:" + hyp_done["id"], memory, self.db, as_of="2026-12-05")
        self.assertEqual(st_hyp_done["freshness"]["status"], "quarantine_expired")

        with memory.transaction(self.conn, write=True):
            self.conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, work_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('task:done-no-ver', 'task', 'Done No Ver', 'Distinct body 1', 'confirmed', 'done', ?, '[]', '[]', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', NULL)",
                (json.dumps([{"reference": "obs://dnv"}]),),
            )
            self.conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('sup-bad-date', 'fact', 'Sup Bad', 'Distinct body 2', 'superseded', '[]', '[]', '[]', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', 'not-a-date')"
            )
        self.assertEqual(
            freshness_ops.show_record(self.conn, "entry:task:done-no-ver", memory, self.db, as_of="2026-12-05")["freshness"]["status"],
            "unverified",
        )
        self.assertEqual(
            freshness_ops.show_record(self.conn, "entry:sup-bad-date", memory, self.db, as_of="2026-12-05")["freshness"]["status"],
            "invalid_date",
        )

        # 5. Historical metadata walk-back preserves override across confirm, reconstructs deleted policy, and guards log rotation
        ov_card = self.add_entry("ov-walk", kind="fact", verified_at="2026-10-01")
        with memory.transaction(self.conn, write=True):
            ov1 = freshness_ops.set_override(self.conn, "entry:ov-walk", memory, mode="calendar", ttl_days=25,
                                             snooze_days=10, as_of="2026-11-01")
            t_after_ov = ov1["override"]["updated_at"]
            pol1 = freshness_ops.policy_set(self.conn, memory, scope="workspace", external_days=42)
            t_after_pol = pol1["policy"]["updated_at"]
        freshness_ops.confirm_record(self.conn, "entry:ov-walk", memory,
                                     expected_updated_at=ov_card["updated_at"], as_of="2026-12-05")
        with memory.transaction(self.conn, write=True):
            freshness_ops.policy_reset(self.conn, memory, scope="workspace")

        hist_store = freshness.load_store(self.conn, max_updated_at=t_after_pol)
        self.assertIn("entry:ov-walk", hist_store["overrides"])
        self.assertEqual(hist_store["overrides"]["entry:ov-walk"]["ttl_days"], 25)
        self.assertEqual(hist_store["workspace_policy"]["defaults"]["external"]["ttl_days"], 42)
        _ = t_after_ov

        # 6. >200 routine confirm_record logs live in freshness-act: and never evict historical policy snapshots
        spam_card = self.add_entry("confirm-spam", kind="fact", verified_at="2026-10-01")
        cur_upd = spam_card["updated_at"]
        for idx in range(205):
            cres = freshness_ops.confirm_record(
                self.conn, "entry:confirm-spam", memory, expected_updated_at=cur_upd,
                verified_at="2026-10-%02d" % ((idx % 28) + 1), as_of="2026-12-05",
            )
            cur_upd = cres["updated_at"]
        act_count = self.conn.execute(
            "SELECT COUNT(*) FROM metadata WHERE key >= 'freshness-act:' AND key < 'freshness-act;'"
        ).fetchone()[0]
        self.assertEqual(act_count, freshness.MAX_LOG)
        hist_after_spam = freshness.load_store(self.conn, max_updated_at=t_after_pol)
        self.assertEqual(hist_after_spam["workspace_policy"]["defaults"]["external"]["ttl_days"], 42)

        # 7. Multi-repo confirm --repo scopes worktree override to matching repo and still detects drift on sibling repo
        lib_repo = self.root / "lib-repo"
        _init_git_repo(lib_repo)
        unrelated_repo = self.root / "unrelated-repo"
        _init_git_repo(unrelated_repo)
        with memory.transaction(self.conn, write=True):
            memory.project_put(self.conn, {
                "id": "lib", "name": "Lib", "repo_path": str(lib_repo), "description": "Second Git repo",
            })
        s_demo = git_evidence.capture(self.repo, "demo", "src/old.py", revision="HEAD", worktree=False)
        s_lib = git_evidence.capture(lib_repo, "lib", "src/core.py", revision="HEAD", worktree=False)
        mr_card = self.add_entry("multi-repo-card", kind="decision", sources=[s_demo, s_lib],
                                 project_ids=["demo", "lib"], verified_at="2026-10-01")
        (lib_repo / "src" / "core.py").write_text("VALUE = 777\n", encoding="utf-8")
        _git(lib_repo, "add", "src/core.py")
        _git(lib_repo, "commit", "-q", "-m", "lib drift")
        with self.assertRaises(memory.MemoryError) as ctx_mr:
            freshness_ops.confirm_record(
                self.conn, "entry:multi-repo-card", memory, expected_updated_at=mr_card["updated_at"],
                repo_override=wt_dir, database=self.db, as_of="2026-12-05",
            )
        self.assertEqual(ctx_mr.exception.code, "git_drift_requires_reanchor")
        with self.assertRaises(memory.MemoryError) as ctx_unrel:
            freshness_ops.confirm_record(
                self.conn, "entry:multi-repo-card", memory, expected_updated_at=mr_card["updated_at"],
                repo_override=unrelated_repo, database=self.db, as_of="2026-12-05",
            )
        self.assertIn("registered repository or one of its linked worktrees", str(ctx_unrel.exception))

        # 8. set_override(..., also_confirm=True) runs outside BEGIN IMMEDIATE, forwards checked_root, and updates cache on drift
        with memory.transaction(self.conn, write=True):
            self.conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('unver-drift-pin', 'decision', 'Unver Drift', 'Distinct unver drift body', 'confirmed', ?, '[]', '[]', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', NULL)",
                (json.dumps([s_lib]),),
            )
            self.conn.execute("INSERT INTO entry_projects(entry_id, project_id) VALUES ('unver-drift-pin', 'lib')")
        self.assertFalse(self.conn.in_transaction)
        with self.assertRaises(memory.MemoryError) as ctx_pin_drift:
            freshness_ops.set_override(
                self.conn, "entry:unver-drift-pin", memory, pin=True, also_confirm=True,
                expected_updated_at="2026-10-01T00:00:00Z", database=self.db, as_of="2026-12-05",
            )
        self.assertEqual(ctx_pin_drift.exception.code, "git_drift_requires_reanchor")
        self.assertIn("entry:unver-drift-pin", freshness.load_cache(self.db, conn=self.conn)["records"])

        s_wt_only = git_evidence.capture(wt_dir, "demo", "src/core.py", revision="HEAD", worktree=False)
        with memory.transaction(self.conn, write=True):
            self.conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('unver-wt-pin', 'decision', 'Unver WT', 'Distinct unver wt body', 'confirmed', ?, '[]', '[]', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', NULL)",
                (json.dumps([s_wt_only]),),
            )
            self.conn.execute("INSERT INTO entry_projects(entry_id, project_id) VALUES ('unver-wt-pin', 'demo')")
        pin_wt_ok = freshness_ops.set_override(
            self.conn, "entry:unver-wt-pin", memory, pin=True, also_confirm=True,
            expected_updated_at="2026-10-01T00:00:00Z", database=self.db,
            checked_project="demo", checked_root=wt_dir, as_of="2026-12-05",
        )
        self.assertEqual(pin_wt_ok["confirmed"]["verified_at"], "2026-12-05")

        # 9. Project code_git_mode pinned -> git_and_calendar inherits workspace code_git_days; rule_add rejects --kind artifact
        with memory.transaction(self.conn, write=True):
            freshness_ops.policy_set(self.conn, memory, scope="workspace", code_git_mode="git_and_calendar", code_git_days=45)
            freshness_ops.policy_set(self.conn, memory, scope="project", project="demo", code_git_mode="pinned")
            eff_pinned = freshness_ops.policy_show(self.conn, memory, project="demo")["effective"]["defaults"]["code_git"]
            self.assertEqual((eff_pinned["mode"], eff_pinned["ttl_days"]), ("pinned", None))
            freshness_ops.policy_set(self.conn, memory, scope="project", project="demo", code_git_mode="git_and_calendar")
            eff_recal = freshness_ops.policy_show(self.conn, memory, project="demo")["effective"]["defaults"]["code_git"]
            self.assertEqual((eff_recal["mode"], eff_recal["ttl_days"]), ("git_and_calendar", 45))
            with self.assertRaises(memory.MemoryError):
                freshness_ops.rule_add(self.conn, memory, "bad-art-kind", scope="workspace", mode="pinned", kinds=["artifact"])

    def test_round4_glob_nfa_artifact_pin_exempt_confirm_budget_and_index_hygiene(self):
        import time
        from richi import search_index

        # 1. Adversarial multi-** glob runs in linear time (< 0.25s) and mixed path+arch-zone marks waiting_for_arch_index
        adv_glob = "/".join(["**"] * 20) + "/never.py"
        deep_path = "/".join(["pkg"] * 28) + "/actual.py"
        t0 = time.perf_counter()
        self.assertFalse(freshness._glob_match(deep_path, adv_glob))
        self.assertLess(time.perf_counter() - t0, 0.25)

        with memory.transaction(self.conn, write=True):
            freshness_ops.rule_add(
                self.conn, memory, "arch-plus-path", scope="workspace", mode="pinned",
                path_globs=["src/**/*.py"], arch_zones=["core"],
            )
        shown_pol = freshness_ops.policy_show(self.conn, memory)
        mixed_rule = next(r for r in shown_pol["rules"] if r["id"] == "arch-plus-path")
        self.assertTrue(mixed_rule["waiting_for_arch_index"])

        # 2. Pinned artifact entity (verified_at is NULL by schema design) does NOT get false 'No verified_at is recorded.'
        parser = memory.parser()
        r4_db = self.root / "r4_store.sqlite3"
        memory.run(parser.parse_args(["--db", str(r4_db), "init"]), parser)
        with closing(memory.connect(r4_db)) as r4_conn, memory.transaction(r4_conn, write=True):
            memory.project_put(r4_conn, {
                "id": "demo", "name": "Demo", "repo_path": str(self.repo), "description": "Demo repo",
            })
        art_file = self.root / "arch_spec.md"
        art_file.write_text("# Architecture Spec\nUnique token zqxvspec for artifact recall.\n", encoding="utf-8")
        memory.run(parser.parse_args([
            "--db", str(r4_db), "artifact", "put", str(art_file),
            "--id", "arch-spec", "--type", "report", "--project", "demo",
            "--base", "0", "--title", "Architecture zqxvspec", "--request-id", "req-r4-art",
        ]), parser)
        with closing(memory.connect(r4_db)) as r4_conn:
            freshness_ops.set_override(r4_conn, "entity:artifact:arch-spec", memory, pin=True, database=r4_db, as_of="2026-12-05")
        rec_art = memory.run(parser.parse_args(["--db", str(r4_db), "recall", "zqxvspec", "--project", "demo"]), parser)
        art_card = next(r for r in rec_art["results"] if r["ref"] == "entity:artifact:arch-spec")
        self.assertFalse(art_card["needs_recheck"])
        self.assertEqual(art_card["recheck_reasons"], [])
        br_art = memory.run(parser.parse_args(["--db", str(r4_db), "brief", "zqxvspec", "--project", "demo"]), parser)
        br_card = next(r for r in br_art["results"] if r["ref"] == "entity:artifact:arch-spec")
        self.assertFalse(br_card["needs_recheck"])
        self.assertEqual(br_card["recheck_reasons"], [])

        # 3. Exempt completed task & superseded card with drifted Git file can be confirmed / calendar-overridden cleanly
        src_drifted = git_evidence.capture(self.repo, "demo", "src/core.py", revision="HEAD", worktree=False)
        (self.repo / "src" / "core.py").write_text("VALUE = 12345\n", encoding="utf-8")
        _git(self.repo, "add", "src/core.py")
        _git(self.repo, "commit", "-q", "-m", "drift core for exempt test")
        with memory.transaction(self.conn, write=True):
            self.conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, work_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('task:done-drifted', 'task', 'Done Drifted', 'Distinct done drifted summary', 'confirmed', 'done', ?, '[]', '[]', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', NULL)",
                (json.dumps([src_drifted]),),
            )
            self.conn.execute("INSERT INTO entry_projects(entry_id, project_id) VALUES ('task:done-drifted', 'demo')")
            self.conn.execute(
                "INSERT INTO entries(id, kind, title, summary, knowledge_state, sources, tags, aliases, created_at, updated_at, verified_at) "
                "VALUES ('sup-drifted', 'decision', 'Sup Drifted', 'Distinct superseded drifted summary', 'superseded', ?, '[]', '[]', '2026-10-01T00:00:00Z', '2026-10-01T00:00:00Z', NULL)",
                (json.dumps([src_drifted]),),
            )
            self.conn.execute("INSERT INTO entry_projects(entry_id, project_id) VALUES ('sup-drifted', 'demo')")

        conf_done = freshness_ops.confirm_record(
            self.conn, "entry:task:done-drifted", memory,
            expected_updated_at="2026-10-01T00:00:00Z", database=self.db, as_of="2026-12-05",
        )
        self.assertEqual(conf_done["verified_at"], "2026-12-05")
        self.assertNotIn("entry:task:done-drifted", (freshness.load_cache(self.db, conn=self.conn) or {}).get("records", {}))

        ov_sup = freshness_ops.set_override(
            self.conn, "entry:sup-drifted", memory, pin=True,
            also_confirm=True, expected_updated_at="2026-10-01T00:00:00Z",
            database=self.db, as_of="2026-12-05",
        )
        self.assertEqual(ov_sup["confirmed"]["verified_at"], "2026-12-05")
        self.assertEqual(
            freshness_ops.show_record(self.conn, "entry:sup-drifted", memory, self.db, as_of="2026-12-05")["freshness"]["status"],
            "exempt",
        )
        self.assertNotIn("entry:sup-drifted", (freshness.load_cache(self.db, conn=self.conn) or {}).get("records", {}))

        # 4. Tight --max-chars budget in recall and brief never leaves needs_recheck=True with empty recheck_reasons=[]
        for idx in range(6):
            self.add_entry(
                f"budget-stale-{idx}", kind="fact", title=f"Budget zqxvbudget card {idx}",
                summary=f"Detailed external summary {idx} " + ("alpha beta gamma " * 35),
                sources=[{"reference": f"https://example.invalid/b/{idx}", "type": "web_page"}],
                verified_at="2025-01-01",
            )
        rec_tight = memory.run(
            parser.parse_args(["--db", str(self.db), "recall", "current zqxvbudget", "--project", "demo", "--max-chars", "2000"]),
            parser,
        )
        self.assertTrue(rec_tight["results"])
        for card in rec_tight["results"]:
            if card["needs_recheck"]:
                self.assertTrue(any("TTL expired" in r for r in card["recheck_reasons"]), card)
                self.assertTrue(any("current status" in r for r in card["recheck_reasons"]), card)
        br_tight = memory.run(
            parser.parse_args(["--db", str(self.db), "brief", "current zqxvbudget", "--project", "demo", "--max-chars", "4000"]),
            parser,
        )
        self.assertTrue(br_tight["results"])
        for card in br_tight["results"]:
            if card["needs_recheck"]:
                self.assertTrue(any("TTL expired" in r for r in card["recheck_reasons"]), card)
                self.assertTrue(any("current status" in r for r in card["recheck_reasons"]), card)

        # 5. PR #57 write-path index hygiene: search_index, entries_fts, source_anchors & artifacts stay valid after reanchor & archive
        with closing(memory.connect(r4_db)) as r4_conn:
            with memory.transaction(r4_conn, write=True):
                memory.entry_put(r4_conn, {
                    "id": "idx-reanchor", "kind": "decision", "title": "Idx Reanchor",
                    "summary": "Distinct index reanchor summary", "knowledge_state": "confirmed",
                    "sources": [src_drifted], "project_ids": ["demo"], "verified_at": "2026-10-01",
                })
                memory.entry_put(r4_conn, {
                    "id": "idx-hyp", "kind": "note", "title": "Idx Hyp",
                    "summary": "Distinct index hypothesis summary", "knowledge_state": "hypothesis",
                    "sources": [], "project_ids": ["demo"], "verified_at": "2026-10-01",
                })
                search_index.build(r4_conn, memory)
            drift_card = memory.entry_get(r4_conn, "idx-reanchor")
            hyp_card = memory.entry_get(r4_conn, "idx-hyp")
            freshness_ops.confirm_record(
                r4_conn, "entry:" + drift_card["id"], memory,
                expected_updated_at=drift_card["updated_at"], reanchor_git=True,
                reason="Verified after drift for index check", database=r4_db, as_of="2026-12-05",
            )
            freshness_ops.archive_hypothesis(
                r4_conn, "entry:" + hyp_card["id"], memory,
                expected_updated_at=hyp_card["updated_at"],
            )
        chk = memory.run(parser.parse_args(["--db", str(r4_db), "check"]), parser)
        self.assertEqual(chk["status"], "ok", chk)
        self.assertEqual(chk["derived_indexes"]["entries_fts"], "ok")
        self.assertEqual(chk["derived_indexes"]["search_index"], "ok")
        self.assertEqual(chk["derived_indexes"]["source_anchors"], "ok")
        self.assertEqual(chk["derived_indexes"]["artifact_catalog"], "ok")


if __name__ == "__main__":
    unittest.main()
