"""Task decisions are durable observations, independent of tracker ownership and task text."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
from unittest import TestCase
from unittest.mock import patch

from richi import artifact_backup, checkpoints, git_evidence, memory
from richi.checkpoint_data import analysis
import test_artifact_storage
import test_git_evidence
import test_tracker_cli


def point(identity="c1", **changes):
    values = dict(id=identity, base=None, topic="batch-size", stage="trial", status="rejected", by="owner",
                  summary="Keep the smaller batch.", why="Larger batches exceeded the latency budget.",
                  conditions={"rows": "50", "workers": "2"}, revisit_when="The worker count changes.",
                  sources=[{"reference": "trial.csv", "locator": "row 7"}])
    return dict(values, **changes)


class CheckpointTests(TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.cli = self.store.run_cli
        self.task = "task:compare"

    def put(self, data, project="search", task=None):
        with patch("sys.stdin", io.StringIO(json.dumps(data))):
            return self.cli("checkpoint", "put", task or self.task, "--project", project, "--json", "-")["results"]

    def listing(self, *args):
        return self.cli("--project-path", self.store.root / "repo", "checkpoint", "list", self.task, *args)

    def check(self, *conditions, topic="batch-size"):
        args = [s for c in conditions for s in ("--condition", c)]
        return self.cli("checkpoint", "check", self.task, "--project", "search", "--topic", topic, *args)

    def test_branches_pin_historical_points_without_creating_dependencies(self):
        trial = point("t1", topic="approach", branch_from="c1", status="in_progress")
        failed = point("t2", topic="approach", base="t1")
        self.put([point(), point("dependent", topic="budget", depends_on=["c1"]),
                  point("c2", base="c1"), trial, failed,
                  point("nested", topic="variant", branch_from="t1"),
                  point("sibling", topic="alternative", branch_from="c1")])
        self.cli("checkpoint", "confirm", self.task, "t2", "--id", "t3", "--project", "search")
        items = {p["id"]: p for p in self.listing("--history")["items"]}
        for cid in ("t1", "t2", "t3", "sibling"):
            self.assertEqual(items[cid]["branch_from"], "c1")
            self.assertFalse(items[cid]["needs_recheck"])
        self.assertEqual(items["nested"]["branch_from"], "t1")
        self.assertFalse(items["nested"]["needs_recheck"])
        self.assertNotIn("branch_from", items["c2"])
        self.assertTrue(items["dependent"]["needs_recheck"])
        impact = self.cli("checkpoint", "impact", self.task, "c1", "--project", "search")
        self.assertEqual([row["checkpoint"]["id"] for row in impact["affected_checkpoints"]], ["dependent"])
        diff = self.cli("checkpoint", "diff", self.task, "t1", "nested", "--project", "search")
        self.assertEqual(diff["field_changes"]["branch_from"], {"before": "c1", "after": "t1"})
        for payload in (trial, failed, dict(failed, branch_from="c1")):
            self.assertEqual(self.put(payload)[0]["status"], "replayed")
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.put(dict(failed, branch_from="c2"))

    def test_branch_anchor_scope_immutability_size_and_atomicity(self):
        task = dict(id=self.task, kind="task", project_ids=["search", "other"], title="Shared", summary="Compare")
        self.store.sqlwrite("entry", task)
        self.store.sqlwrite("entry", dict(task, id="task:another"))
        self.put(point("other-project"), project="other")
        self.put(point("other-task"), task="task:another")
        for anchor in (None, "", 42, "a\nb", "other-project", "other-task", "self"):
            with self.subTest(anchor=anchor), self.assertRaises(memory.MemoryError):
                self.put(point("self", branch_from=anchor))
        with self.assertRaises(memory.MemoryError):
            self.put([point(), point("first", topic="a", branch_from="later"),
                      point("later", topic="b", branch_from="first")])
        self.assertFalse(self.listing()["items"])
        self.put([point(), point("branch", topic="trial", branch_from="c1")])
        for invalid in (point("c2", base="c1", branch_from="branch"),
                        point("moved", topic="trial", base="branch", branch_from="branch")):
            with self.assertRaises(checkpoints.CheckpointConflict):
                self.put(invalid)
        large = point("oversize", topic="trial", base="branch")
        large["summary"] += "x" * (checkpoints.MAX_CHARS - len(memory.dumps(large)))
        with self.assertRaisesRegex(memory.MemoryError, "6000"):
            self.put(large)

    def test_backup_and_integrity_validate_branch_order_and_inheritance(self):
        self.put([point(), point("c2", base="c1"), point("t1", topic="trial", branch_from="c1"),
                  point("t2", topic="trial", base="t1", branch_from="c1")])
        before = self.listing("--history")
        bundle = self.store.root / "backup"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        self.store.art("restore", bundle)
        self.assertEqual(self.listing("--history"), before)
        with closing(memory.connect(self.store.db)) as conn:
            prefix = checkpoints.POINTS + checkpoints.scope_key("search", self.task)
            for cid, anchor in (("t1", "t2"), ("t1", None), ("t2", "c2"), ("t2", "missing"), ("t2", "")):
                with self.subTest(cid=cid, anchor=anchor), self.assertRaisesRegex(
                    memory.MemoryError, "Corrupt checkpoint metadata"
                ), memory.transaction(conn):
                    key = prefix + cid
                    saved = json.loads(conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()[0])
                    if anchor == "":
                        del saved["branch_from"]
                    else:
                        saved["branch_from"] = anchor
                    conn.execute("UPDATE metadata SET value=? WHERE key=?", (memory.dumps(saved), key))
                    checkpoints.validate_store(conn, memory)
            checkpoints.validate_store(conn, memory)

    def test_long_lineage_includes_the_earliest_branch_and_dependency_anchor(self):
        with closing(memory.connect(self.store.db)) as conn:
            journal = checkpoints.open_journal(conn, self.task, "search")
            for n in range(10001):
                journal.cache[str(n)] = dict(id=str(n), topic="limit", base=str(n - 1) if n else None)
            self.assertEqual(journal.lineage("0", "10000"), "ancestor")
            self.assertEqual(journal.lineage("10000", "0"), "reverse_ancestor")
            self.assertEqual(analysis._ancestor_ids(journal.get("10000"), journal.cache)[-1], "0")

    def test_topic_limit_does_not_prevent_finishing_or_replaying_a_long_trial(self):
        with patch.object(checkpoints, "MAX_TASK_TOPICS", 1):
            self.put([point("c1", status="in_progress"), point("c2", base="c1", status="in_progress")])
            with self.assertRaisesRegex(memory.MemoryError, "topic limit"):
                self.put([point("other", topic="another")])
            final = point("c3", base="c2", status="done")
            self.assertEqual(self.put([final])[0]["status"], "created")
            self.assertEqual(self.put([final])[0]["status"], "replayed")
            self.assertEqual(len(self.listing("--history")["items"]), 3)

    def test_concurrent_confirmation_keeps_a_single_revision_on_the_same_branch(self):
        self.put([point(), point("trial", topic="experiment", branch_from="c1")])

        def confirm(_):
            return self.cli("checkpoint", "confirm", self.task, "trial", "--id", "confirmed",
                            "--project", "search")["status"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(confirm, range(2)), ["created", "replayed"])
        rows = self.listing("--history", "--topic", "experiment")["items"]
        self.assertEqual([(r["id"], r["branch_from"]) for r in rows], [("confirmed", "c1"), ("trial", "c1")])

    def test_confirmation_does_not_replay_an_unrelated_revision_or_changed_arguments(self):
        self.put([point(), point("c2", base="c1", summary="A different conclusion")])
        args = ("checkpoint", "confirm", self.task, "--project", "search")
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.cli(*args, "c1", "--id", "c2")
        with self.assertRaisesRegex(memory.MemoryError, "6000"):
            self.cli(*args, "c2", "--id", "c3", "--reason", "x" * 12000)
        self.cli(*args, "c2", "--id", "c3", "--by", "reviewer", "--reason", "Same inputs")
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.cli(*args, "c2", "--id", "c3")
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.put(point("c3", base="c2", summary="A different conclusion"))
        self.assertEqual(self.cli(*args, "c2", "--id", "c3", "--by", "reviewer",
                                  "--reason", "Same inputs")["status"], "replayed")

    def test_confirmation_compares_reviewed_dependencies_and_replays_even_after_a_later_revision(self):
        self.put([point("a1", topic="alpha"), point("b1", topic="beta", depends_on=["a1"]),
                  point("a2", topic="alpha", base="a1", status="accepted", summary="50 ms")])
        args = ("checkpoint", "confirm", self.task, "b1", "--id", "b2", "--project", "search")
        reviewed = self.check(topic="beta")["checkpoint"]["confirmation_review"]
        self.assertEqual(reviewed["depends_on"], ["a2"])
        with self.assertRaisesRegex(checkpoints.CheckpointConflict, "review-token"):
            self.cli(*args)
        self.put(point("a3", topic="alpha", base="a2", summary="500 ms", status="rejected"))
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.cli(*args, "--review-token", reviewed["token"])
        fresh = self.check(topic="beta")["checkpoint"]["confirmation_review"]
        self.assertEqual(fresh["depends_on"], ["a3"])
        guarded = (*args, "--review-token", fresh["token"])
        self.assertEqual(self.cli(*guarded)["status"], "created")
        self.assertEqual(self.check(topic="beta")["checkpoint"]["depends_on"], ["a3"])
        self.put(point("a4", topic="alpha", base="a3"))
        self.assertEqual(self.cli(*guarded)["status"], "replayed")
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.cli(*args, "--review-token", reviewed["token"])

    def test_confirmation_compares_reviewed_experiment_and_source_revisions(self):
        for kind in ("experiment", "note"):
            self.store.sqlwrite("entry", dict(id=kind, title="Trial", kind=kind, project_ids=["search"],
                                               summary="50 rows", knowledge_state="confirmed"))
        self.put(point(experiment="experiment", sources=[{"reference": "entry:note"}]))
        args = ("checkpoint", "confirm", self.task, "c1", "--id", "c2", "--project", "search")
        for kind in ("experiment", "note"):
            previous = self.listing()["items"][0].get("confirmation_review")
            self.store.sqlwrite("entry", dict(id=kind, title="Trial", kind=kind, project_ids=["search"],
                                               summary="500 rows", knowledge_state="confirmed"))
            with self.assertRaises(checkpoints.CheckpointConflict):
                self.cli(*args, *(("--review-token", previous["token"]) if previous else ()))
        review = self.listing()["items"][0]["confirmation_review"]
        self.assertEqual(set(review["evidence_revisions"]), {"experiment", "note"})
        self.assertEqual(self.cli(*args, "--review-token", review["token"])["status"], "created")
        self.assertEqual(self.listing()["items"][0]["evidence_revisions"], review["evidence_revisions"])
        diff = self.cli("checkpoint", "diff", self.task, "c1", "c2", "--project", "search")
        self.assertFalse(diff["identical"])
        self.assertEqual(set(diff["evidence_changes"]), {"experiment", "note"})
        for key, versions in diff["evidence_changes"].items():
            self.assertEqual(versions["before"], diff["before"]["evidence_revisions"][key])
            self.assertEqual(versions["after"], review["evidence_revisions"][key])
        self.assertEqual(diff["field_changes"]["confirmation"]["after"], {"by": None, "reason": None})

    def test_projected_topic_cycle_is_rejected_and_legacy_cycle_can_be_repaired(self):
        self.put([point("a1", topic="alpha"), point("b1", topic="beta"),
                  point("c1", topic="charlie", depends_on=["b1"]),
                  point("b2", topic="beta", base="b1", depends_on=["a1"])])
        cycle = point("a2", topic="alpha", base="a1", depends_on=["c1"])
        with self.assertRaisesRegex(memory.MemoryError, "Circular topic dependency"):
            self.put(cycle)
        # Simulate a journal written before projected-topic validation.
        with patch.object(checkpoints._Journal, "_check_dependencies"):
            self.put(cycle)
        args = ("checkpoint", "impact", self.task, "a2", "--project", "search")
        legacy = self.cli(*args)
        self.assertEqual(legacy["remediation_order"], [])
        self.assertEqual(legacy["remediation_blocked_by_cycle"], ["alpha", "beta", "charlie"])
        self.put(point("a3", topic="alpha", base="a2"))
        self.assertEqual(self.cli(*args)["remediation_blocked_by_cycle"], [])
        self.assertEqual(len(self.listing("--history")["items"]), 6)

    def test_impact_orders_only_live_dependencies_when_topics_change_direction(self):
        self.put([point("root", topic="root", status="accepted"),
                  point("b1", topic="beta", depends_on=["root"]),
                  point("c1", topic="charlie", depends_on=["b1"]),
                  point("c2", topic="charlie", base="c1", depends_on=["root"]),
                  point("b2", topic="beta", base="b1", depends_on=["c2"])])
        impact = self.cli("checkpoint", "impact", self.task, "root", "--project", "search")
        self.assertEqual([item["checkpoint_id"] for item in impact["remediation_order"]], ["c2", "b2"])
        self.assertEqual(impact["remediation_blocked_by_cycle"], [])

    def test_diff_tracks_source_and_locator_across_measurement_swaps_and_reordering(self):
        def measured(ref, locator, value):
            return {"reference": ref, "locator": locator,
                    "measurements": [{"metric": "p95", "value": value, "unit": "ms", "sample": "1k"}]}

        before = [measured("one", "a", "200"), measured("two", "a", "100"), measured("two", "b", "50")]
        after = [measured("two", "b", "100"), measured("one", "a", "50"), measured("two", "a", "200")]
        self.put([point(sources=before), point("c2", base="c1", sources=list(reversed(before))),
                  point("c3", base="c2", sources=after)])
        args = ("checkpoint", "diff", self.task, "c1", "--project", "search")
        self.assertTrue(self.cli(*args, "c2")["identical"])
        result = self.cli(*args, "c3")
        self.assertFalse(result["identical"])
        self.assertEqual(result["unchanged_measurements_count"], 0)
        self.assertEqual([(m["after"]["reference"], m["after"]["locator"], m["delta"])
                          for m in result["measurement_changes"]],
                         [("one", "a", "-150"), ("two", "a", "+100"), ("two", "b", "+50")])

    def test_same_file_revisions_bind_each_measurement(self):
        def measured(revision, value):
            return dict(reference="run.csv", locator="row 1", revision=revision,
                        measurements=[dict(metric="p95", unit="ms", value=value, sample="1k")])
        self.put([point(sources=[measured("v1", "100"), measured("v2", "200")]),
                  point("c2", base="c1", sources=[measured("v1", "200"), measured("v2", "100")]),
                  point("c3", base="c2", sources=[measured("v1", "150"), measured("v2", "150")])])
        diff = self.cli("checkpoint", "diff", self.task, "c1", "c2", "--project", "search")
        self.assertFalse(diff["identical"])
        self.assertEqual([(m["after"]["revision"], m["delta"]) for m in diff["measurement_changes"]],
                         [("v1", "+100"), ("v2", "-100")])
        report = self.cli("checkpoint", "report", self.task, "--project", "search")
        self.assertEqual(report["counts"]["measurements"], 6)
        self.assertIn("run.csv (row 1) · v2", report["markdown"])

    def test_exported_report_is_private_with_a_shared_directory_umask(self):
        import os
        path = self.store.root / "private-report.md"
        previous = os.umask(0o022)
        try:
            checkpoints.write_report(str(path), {"markdown": "Project decisions"})
        finally:
            os.umask(previous)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_export_follows_parent_links_before_traversing_dotdot(self):
        root = self.store.root
        nested = root / "reports" / "drafts"
        nested.mkdir(parents=True)
        (root / "shortcut").symlink_to(nested, target_is_directory=True)
        payload = {"markdown": "Project decisions"}
        checkpoints.write_report(str(root / "shortcut" / ".." / "out.md"), payload)
        self.assertFalse((root / "out.md").exists())
        self.assertEqual((nested.parent / "out.md").read_text(), payload["markdown"])
        with self.assertRaises(memory.MemoryError):
            checkpoints.write_report(str(root / "missing" / ".." / "other.md"), payload)
        self.assertFalse((root / "other.md").exists())

    def test_publication_requires_the_reviewed_markdown(self):
        import hashlib
        self.put(point())
        args = ("checkpoint", "report", self.task, "--project", "search")
        reviewed = self.cli(*args)["markdown"]
        guard = ("--expected-sha256", hashlib.sha256(reviewed.encode()).hexdigest())
        self.assertEqual(self.cli(*args, *guard)["markdown"], reviewed)
        self.put(point("revision", base="c1", why="Changed before publication"))
        path = self.store.root / "stale.md"
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.cli(*args, *guard, "--output", str(path))
        self.assertFalse(path.exists())

    def test_confirmations_preserve_decision_author_and_do_not_inflate_trials(self):
        self.put([point(), point("c2", base="c1", reopen_reason="Different hardware")])
        for i in range(2, 6):
            self.cli("checkpoint", "confirm", self.task, "c%d" % i, "--id", "c%d" % (i + 1),
                     "--project", "search", "--by", "reviewer", "--reason", "Formatting")
        head = self.listing()["items"][0]
        self.assertEqual((head["by"], head["reopen_reason"]), ("owner", "Different hardware"))
        self.assertEqual(head["confirmation"], {"by": "reviewer", "reason": "Formatting"})
        past = self.check("workers=2", "rows=50")["past_attempts"]
        self.assertEqual([p["id"] for p in past], ["c1"])
        report = self.cli("checkpoint", "report", self.task, "--project", "search")
        self.assertEqual(report["counts"]["revisions"], 6)
        self.assertEqual(report["counts"]["rejected"], 2)

    def test_decimal_delta_is_exact_or_unavailable_with_extreme_exponents(self):
        delta = analysis._decimal_delta
        self.assertEqual(delta("1", "1e29"), "+" + "9" * 29)
        self.assertEqual(delta("0", "1e-500"), "+1E-500")
        self.assertIsNone(delta("0", "1e-1000500"))
        self.assertIsNone(delta("1", "1e500"))
        self.assertIsNone(delta("1", "NaN"))

    def test_batch_topics_history_clock_replay_after_completion(self):
        initial = self.cli("entry", "get", self.task, "--history")
        first = point(topic="cache:容量[*]")
        second = point("c2", topic=first["topic"], base="c1", by="agent", status="in_progress",
                       reopen_reason="Workers doubled.", next_step="Read the existing job result.")
        third = point("c3", topic="rollout", status="done")
        with patch.object(memory, "now", return_value="2026-01-01T00:00:00.000000Z"):
            receipts = self.put([first, second, third])
        self.assertEqual(self.cli("entry", "get", self.task, "--history"), initial)
        self.assertEqual([x["status"] for x in receipts], ["created"] * 3)
        latest = self.listing()["items"]
        self.assertEqual([x["id"] for x in latest], ["c3", "c2"])
        self.assertGreater(latest[0]["created_at"], latest[1]["created_at"])
        page = self.listing("--history", "--limit", 2)
        self.assertTrue(page["has_more"])
        self.assertEqual(page["next_offset"], 2)
        end = self.listing("--history", "--limit", 2, "--offset", page["next_offset"])
        self.assertFalse(end["has_more"])
        self.assertIsNone(end["next_offset"])
        self.assertFalse(end["items"][0]["current"])
        self.assertEqual([p["id"] for p in self.listing("--topic", first["topic"], "--history")["items"]],
                         ["c2", "c1"])
        task = initial.copy()
        for key in ("history", "created_at"):
            task.pop(key)
        task.update(work_state="done", expected_updated_at=task.pop("updated_at"))
        self.store.sqlwrite("entry", task)
        self.assertEqual(self.put(first), [dict(receipts[0], status="replayed")])
        self.assertEqual(self.listing()["items"], latest)
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.put(dict(first, why="New wording"))

    def test_optimistic_writers_and_atomic_rollback(self):
        self.put(point())
        with self.assertRaises(checkpoints.CheckpointConflict):
            self.put([point("c2", topic="other"), point("c3")])
        self.assertEqual(self.listing("--topic", "other")["items"], [])

        def submit(identity):
            with closing(memory.connect(self.store.db)) as conn:
                try:
                    with memory.transaction(conn):
                        return checkpoints.put(conn, self.task, "search", point(identity, base="c1"), memory)["status"]
                except checkpoints.CheckpointConflict:
                    return "conflict"

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(submit, ("c2", "c3")), ["created", "conflict"])
        self.assertEqual(len(self.listing("--history")["items"]), 2)

    def test_only_projects_with_decisions_must_be_retained_and_superseded_tasks_need_review(self):
        task = dict(id=self.task, kind="task", project_ids=["search"], title="Compare", summary="Compare")
        self.store.sqlwrite("entry", dict(task, project_ids=["search", "other"]))
        self.put(point())
        for change in (dict(kind="note"), dict(project_ids=["other"])):
            with self.assertRaisesRegex(memory.MemoryError, "checkpoints"):
                self.store.sqlwrite("entry", dict(task, **change))
        self.store.sqlwrite("entry", dict(task, knowledge_state="superseded"))
        advice = self.check("workers=2", "rows=50")
        self.assertEqual(advice["action"], "review")
        self.assertEqual(advice["checkpoint"]["recheck_reasons"], ["task_superseded"])

    def test_compare_inputs_and_classify_attempts_without_rerunning(self):
        self.assertEqual(self.check()["action"], "no_record")
        self.put(point())
        self.assertEqual(self.check("workers=2", "rows=50")["action"], "reuse")
        self.assertEqual(self.check()["action"], "review")
        result = self.check("workers=4", "load=2x")
        self.assertEqual(result["action"], "compare_changes")
        self.assertEqual(result["changes"], {
            "workers": {"previous": "2", "proposed": "4"},
            "rows": {"previous": "50", "proposed": None},
            "load": {"previous": None, "proposed": "2x"},
        })
        for arg in (("bad",), ("load=1", "load=2"), ("=2",), ("workers=",)):
            with self.assertRaises(memory.MemoryError):
                self.check(*arg)
        for status, action in (("in_progress", "resume"), ("invalid", "repeat_invalid"),
                               ("inconclusive", "review"), ("proposed", "review")):
            self.put(point(status, topic=status, status=status))
            self.assertEqual(self.check("workers=2", "rows=50", topic=status)["action"], action)
        self.assertEqual(len(self.listing("--history")["items"]), 5)

    def test_transitive_invalidation_and_recovery_only_for_affected_topics(self):
        self.put([point(), point("c2", topic="budget", depends_on=["c1"]),
                  point("c3", topic="plan", depends_on=["c2"]), point("safe", topic="other")])
        self.put(point("revised", base="c1", why="New baseline", status="inconclusive"))
        for topic in ("plan", "budget"):
            advice = self.check("workers=2", "rows=50", topic=topic)
            self.assertEqual(advice["action"], "review")
            self.assertEqual(advice["checkpoint"]["recheck_reasons"], ["checkpoint_replaced:c1"])
        self.assertFalse(self.check(topic="other")["checkpoint"]["needs_recheck"])
        with self.assertRaises(memory.MemoryError):
            self.put(point("c4", topic="new", depends_on=["c1"]))
        self.put([point("c5", topic="budget", base="c2", depends_on=["revised"]),
                  point("c6", topic="plan", base="c3", depends_on=["c5"])])
        self.assertFalse(self.check(topic="plan")["checkpoint"]["needs_recheck"])

    def test_experiment_and_source_revisions_are_pinned_to_the_scoped_record(self):
        exp = dict(id="experiment:trial", title="Trial", kind="experiment", project_ids=["search"],
                   summary="50 rows", knowledge_state="confirmed")
        self.store.sqlwrite("entry", exp)
        before = self.cli("entry", "get", exp["id"])
        self.put([point(experiment=exp["id"]), point("release", topic="rollout",
                  sources=[{"reference": "entry:" + exp["id"]}])])
        self.store.sqlwrite("entry", dict(exp, summary="500 rows"))
        for p in self.listing()["items"]:
            self.assertEqual(p["evidence_revisions"], {exp["id"]: before["updated_at"]})
            self.assertEqual(p["recheck_reasons"], ["entry_changed:" + exp["id"]])
        self.store.sqlwrite("entry", dict(exp, project_ids=["other"]))
        self.assertEqual(self.listing()["items"][0]["recheck_reasons"], ["entry_unavailable:" + exp["id"]])
        with self.assertRaises(memory.MemoryError):
            self.put(point("new", topic="test", experiment=exp["id"]))

    def test_reject_bad_evidence_and_unscoped_or_invalid_writes(self):
        with self.assertRaises(memory.MemoryError):
            self.cli("checkpoint", "list", self.task)
        with self.assertRaises(memory.MemoryError):
            self.listing("--project", "other")
        with self.assertRaises(memory.MemoryError):
            self.put(point(), project="other")
        bad = [{k: v for k, v in point().items() if k != "base"}]
        for field, value in (("depends_on", ["missing"]), ("why", ""), ("by", None),
                             ("depends_on", ["x", "x"]), ("experiment", self.task), ("status", "yes"),
                             ("conditions", {"bad=key": "4"}), ("conditions", {"x": 4}),
                             ("sources", []), ("sources", [{"reference": "missing", "type": "artifact"}]),
                             ("summary", "a" * 6000), ("extra", True)):
            bad.append(point(**{field: value}))
        for invalid in bad:
            with self.subTest(fields=invalid.keys()), self.assertRaises(memory.MemoryError):
                self.put(invalid)
        self.assertFalse(self.listing()["items"])

    def test_artifact_identity_and_workspace_project_boundaries(self):
        file = self.store.publish()["files"][0]
        uri = file["uri"]
        short = self.store.art("shorten", uri)["short_uri"]
        source = dict(type="artifact", reference=uri, sha256=file["sha256"], locator="row 2")
        with self.assertRaises(memory.MemoryError):
            self.put(point(sources=[dict(source, sha256="a" * 64)]))
        large = point(sources=[dict(source, reference=short)])
        large["summary"] += "x" * (checkpoints.MAX_CHARS - len(memory.dumps(large)))
        with self.assertRaisesRegex(memory.MemoryError, "6000"):
            self.put(large)
        self.put(point(sources=[dict(source, reference=short)]))
        self.assertEqual(self.put(point(sources=[source]))[0]["status"], "replayed")
        self.assertEqual(self.listing()["items"][0]["sources"], [source])
        self.store.sqlwrite("entry", dict(id=self.task, kind="task", project_ids=["search", "other"],
                                         title="Shared", summary="Compare"))
        for ref in (short, uri):
            with self.assertRaises(memory.MemoryError):
                self.put(point(sources=[dict(source, reference=ref)]), project="other")
        self.put(point(summary="Separate decision"), project="other")
        self.assertEqual(self.listing()["items"][0]["summary"], point()["summary"])
        self.assertEqual(self.cli("checkpoint", "list", self.task, "--project", "other")["items"][0]["summary"],
                         "Separate decision")

    def test_backup_keeps_historical_snapshot_even_after_a_correction(self):
        repo = test_git_evidence.GitEvidenceTests()
        self.addCleanup(repo.doCleanups)
        repo.setUp()
        repo.file.write_bytes(b"answer = 2\n")
        # A valid capture from another store has no local snapshot.
        with self.assertRaises(memory.MemoryError):
            self.put(point(sources=[repo.capture(worktree=True)]))
        directory = git_evidence.snapshot_directory(self.store.db)
        source = git_evidence.capture(repo.repo, "search", "code.py", worktree=True, artifact_dir=directory)
        self.put([point(sources=[source]), point("new", base="c1")])
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            _, snapshots, _ = artifact_backup.inventory(conn)
            self.assertEqual(snapshots, {source["sha256"]})
        bundle = self.store.root / "backup"
        self.store.art("backup", "--output", bundle)
        self.store.lose_db()
        snapshot = directory / source["git"]["snapshot"]
        snapshot.unlink()
        self.store.art("restore", bundle)
        self.assertEqual(snapshot.read_bytes(), repo.file.read_bytes())
        self.assertEqual(self.listing("--history")["items"][1]["sources"], [source])

    def test_resume_verifies_scratch_experiments_artifacts_and_settled_constraints(self):
        import shlex
        import shutil
        from pathlib import Path
        from richi_launcher.config import resolve_settings

        exp_live = self.cli("--project-path", self.store.root / "repo", "cleanup", "start")
        live_file = Path(exp_live["scratch_dir"]) / "partial.bin"
        live_file.write_bytes(b"sample")
        self.addCleanup(lambda: shutil.rmtree(exp_live["scratch_dir"], ignore_errors=True))

        exp_gone = self.cli("--project-path", self.store.root / "repo", "cleanup", "start")
        shutil.rmtree(exp_gone["scratch_dir"], ignore_errors=True)

        self.store.sqlwrite("project", {"id": "other", "name": "Other"})
        other_repo = self.store.root / "other-repo"
        other_repo.mkdir()
        self.store.sqlwrite("project", {"id": "other", "name": "Other", "repo_path": str(other_repo)})
        exp_other = self.cli("--project-path", other_repo, "cleanup", "start")
        self.addCleanup(lambda: shutil.rmtree(exp_other["scratch_dir"], ignore_errors=True))

        with self.assertRaises(memory.MemoryError):
            self.put(point("bad-id", cleanup_experiment="not-a-hex-id"))
        with self.assertRaisesRegex(memory.MemoryError, "different project"):
            self.put(point("wrong-proj", cleanup_experiment=exp_other["experiment"]))

        published = self.store.publish()["files"][0]
        short = self.store.art("shorten", published["uri"])["short_uri"]
        art_source = {"type": "artifact", "reference": short, "sha256": published["sha256"]}

        self.put([
            point("settled-1", topic="codec", status="accepted", summary="Use zstd level 3."),
            point("live-1", topic="index-build", status="in_progress",
                  cleanup_experiment=exp_live["experiment"],
                  next_step="Finish merge benchmark.", sources=[art_source]),
            point("gone-1", topic="cold-restore", status="in_progress",
                  cleanup_experiment=exp_gone["experiment"],
                  next_step="Recreate cold cache directory.", sources=[art_source]),
            point("flawed-1", topic="clock-skew", status="invalid",
                  why="NTP stepped during run.", next_step="Pin monotonic timer."),
        ])

        res = self.cli("checkpoint", "resume", self.task, "--project", "search")
        self.assertEqual(res["resumable_count"], 3)
        self.assertEqual([s["topic"] for s in res["settled"]], ["codec"])
        by_topic = {item["topic"]: item for item in res["items"]}
        self.assertEqual(by_topic["index-build"]["recovery_action"], "resume_scratch")
        self.assertEqual(by_topic["index-build"]["scratch"]["status"], "intact")
        self.assertTrue(by_topic["index-build"]["all_sources_available"])
        self.assertEqual(by_topic["index-build"]["verified_sources"][0]["short_uri"], short)
        self.assertEqual(by_topic["cold-restore"]["recovery_action"], "recreate_environment")
        self.assertEqual(by_topic["cold-restore"]["scratch"]["status"], "cleaned")
        self.assertEqual(by_topic["clock-skew"]["recovery_action"], "fix_and_rerun")
        self.assertTrue(any("cleanup report" in cmd for cmd in res["continuation"]["commands"]))
        self.assertIn("codec", res["continuation"]["prompt"])
        cli_parser = memory.parser()
        for cmd in res["continuation"]["commands"]:
            argv = shlex.split(cmd)
            self.assertEqual(argv[0], "richi")
            cli_parser.parse_args(argv[1:])
            if argv[1:3] == ["artifact", "cat"]:
                cat_out = self.store.art("cat", argv[3])
                self.assertEqual(cat_out["status"], "ok")

        # Empty surviving scratch_dir remains intact; timed-out scan reports incomplete -> resume_step.
        exp_empty = self.cli("--project-path", self.store.root / "repo", "cleanup", "start")
        self.addCleanup(lambda: shutil.rmtree(exp_empty["scratch_dir"], ignore_errors=True))
        self.put(point("empty-1", topic="empty-scratch", status="in_progress",
                       cleanup_experiment=exp_empty["experiment"], sources=[{"reference": "ra:note-7"}]))
        res_empty = self.cli("checkpoint", "resume", self.task, "--project", "search", "--topic", "empty-scratch")
        self.assertEqual(res_empty["items"][0]["scratch"]["status"], "intact")
        self.assertEqual(res_empty["items"][0]["recovery_action"], "resume_scratch")
        self.assertEqual(res_empty["items"][0]["verified_sources"][0]["source_kind"], "external")
        self.assertIsNone(res_empty["items"][0]["all_sources_available"])

        from richi import cleanup
        settings = resolve_settings(db=self.store.db)
        timed_out = cleanup.recovery_state(settings, exp_live["experiment"],
                                           checked_project="search", deadline=0.0)
        self.assertEqual(timed_out["status"], "incomplete")

        # Replay idempotency holds even after cleanup_experiment receipt disappears from disk.
        receipt_file = cleanup.registry_dir(settings) / (exp_empty["experiment"] + ".json")
        receipt_file.unlink()
        replay_res = self.put(point("empty-1", topic="empty-scratch", status="in_progress",
                                    cleanup_experiment=exp_empty["experiment"], sources=[{"reference": "ra:note-7"}]))
        self.assertEqual(replay_res[0]["status"], "replayed")
        confirmed = self.cli("checkpoint", "confirm", self.task, "empty-1", "--id", "empty-2", "--project", "search")
        self.assertEqual(confirmed["status"], "created")
        with self.assertRaisesRegex(memory.MemoryError, "Experiment not found"):
            self.put(point("empty-3", topic="empty-scratch", base="empty-2", cleanup_experiment=exp_empty["experiment"]))

        single = self.cli("checkpoint", "resume", self.task, "--project", "search", "--topic", "codec")
        self.assertEqual(single["resumable_count"], 1)
        self.assertEqual(single["items"][0]["recovery_action"], "revisit_conditions")

    def test_diff_compares_lineage_conditions_decimal_measurements_and_sources(self):
        v1 = point(
            "d1", topic="batch-size", status="rejected",
            conditions={"rows": "50", "workers": "2", "drop_me": "yes"},
            sources=[{"reference": "https://example.test/v1", "locator": "row 1",
                      "measurements": [
                          {"metric": "p95 latency", "value": "230.25", "unit": "ms", "sample": "1000 req"},
                          {"metric": "throughput", "value": "400", "unit": "rps", "sample": "1000 req"},
                      ]}],
        )
        v2 = point(
            "d2", base="d1", topic="batch-size", status="in_progress",
            conditions={"rows": "50", "workers": "4"},
            sources=[{"reference": "https://example.test/v1", "locator": "row 2"}],
        )
        v3 = point(
            "d3", base="d2", topic="batch-size", status="accepted",
            reopen_reason="Doubled workers.",
            conditions={"rows": "50", "workers": "4", "queue": "bounded"},
            sources=[{"reference": "https://example.test/v3",
                      "measurements": [
                          {"metric": "p95 latency", "value": "145.00", "unit": "ms", "sample": "1000 req"},
                          {"metric": "throughput", "value": "400", "unit": "rps", "sample": "1000 req"},
                          {"metric": "error rate", "value": "0.0", "unit": "%", "sample": "1000 req"},
                      ]}],
        )
        other_topic = point("o1", topic="compression", status="accepted")
        self.put([v1, v2, v3, other_topic])

        direct = self.cli("checkpoint", "diff", self.task, "d1", "d2", "--project", "search")
        self.assertEqual(direct["lineage"], "direct_revision")
        self.assertTrue(direct["same_topic"])

        span = self.cli("checkpoint", "diff", self.task, "d1", "d3", "--project", "search")
        self.assertEqual(span["lineage"], "ancestor")
        self.assertFalse(span["identical"])
        self.assertEqual(span["field_changes"]["status"], {"before": "rejected", "after": "accepted"})
        self.assertEqual(span["unchanged_conditions"], {"rows": "50"})
        self.assertEqual(span["condition_changes"], {
            "drop_me": {"change": "removed", "before": "yes", "after": None},
            "queue": {"change": "added", "before": None, "after": "bounded"},
            "workers": {"change": "changed", "before": "2", "after": "4"},
        })
        self.assertEqual(span["unchanged_measurements_count"], 1)
        by_metric = {m["metric"]: m for m in span["measurement_changes"]}
        self.assertEqual(by_metric["p95 latency"]["delta"], "-85.25")
        self.assertEqual(by_metric["error rate"]["change"], "added")
        self.assertEqual(len(span["source_changes"]["added"]), 1)
        self.assertEqual(len(span["source_changes"]["removed"]), 1)

        reverse = self.cli("checkpoint", "diff", self.task, "d3", "d1", "--project", "search")
        self.assertEqual(reverse["lineage"], "reverse_ancestor")
        same = self.cli("checkpoint", "diff", self.task, "d3", "d3", "--project", "search")
        self.assertTrue(same["identical"])
        self.assertEqual(same["lineage"], "identical")
        cross = self.cli("checkpoint", "diff", self.task, "d3", "o1", "--project", "search")
        self.assertFalse(cross["same_topic"])
        self.assertEqual(cross["lineage"], "separate_topics")

    def test_impact_traces_transitive_dependents_related_records_and_report_output(self):
        exp = dict(id="exp:seed", kind="experiment", project_ids=["search"],
                   title="Seed collision test", summary="Initial 10k sample.",
                   sources=[{"reference": "https://example.test/seed"}])
        self.store.sqlwrite("entry", exp)
        related_note = dict(id="note:consumer", kind="decision", project_ids=["search"],
                            title="Consumer routing", summary="Uses exp:seed.",
                            sources=[{"reference": "entry:exp:seed"}])
        self.store.sqlwrite("entry", related_note)
        task = self.cli("entry", "get", self.task)
        for k in ("created_at", "history"):
            task.pop(k, None)
        task["expected_updated_at"] = task.pop("updated_at")
        task["decision_card"] = {
            "question": "Which hash seed?",
            "observations": [{"text": "0% collisions on 10k.", "reference": "entry:exp:seed"}],
            "recommendation": None,
            "decision": {"status": "accepted", "by": "owner", "text": "Use 32-bit seed.",
                         "reference": "entry:exp:seed"},
            "reconsider_when": "Skew exceeds 5%.",
        }
        self.store.sqlwrite("entry", task)

        self.put([
            point("h1", topic="hash-seed", status="accepted", experiment="exp:seed",
                  sources=[{"reference": "entry:exp:seed"}]),
            point("s1", topic="shard-layout", status="accepted", depends_on=["h1"]),
            point("r1", topic="rebalance", status="done", depends_on=["s1"]),
            point("m1", topic="migrated-topic", status="accepted", depends_on=["h1"]),
            point("ind-1", topic="independent", status="accepted"),
        ])
        # Migrate m1 off h1, then invalidate h1 via h2.
        self.put([
            point("m2", base="m1", topic="migrated-topic", status="accepted", depends_on=["ind-1"]),
            point("h2", base="h1", topic="hash-seed", status="invalid",
                  summary="Skew reached 14.8% | pipe test.",
                  why="Regional prefix collision.",
                  sources=[{"reference": "https://example.test/skew",
                            "measurements": [{"metric": "skew | max", "value": "14.8",
                                              "unit": "%", "sample": "250k tenants"}]}]),
        ])

        imp = self.cli("checkpoint", "impact", self.task, "h1", "--project", "search")
        self.assertEqual(imp["mode"], "erroneous_or_stale")
        self.assertEqual([x["id"] for x in imp["topic_replacements"]], ["h2"])
        self.assertEqual(imp["counts"]["current_affected"], 2)
        self.assertEqual(imp["counts"]["active_risk"], 2)
        self.assertEqual(imp["counts"]["migrated_historical"], 1)
        self.assertEqual([x["topic"] for x in imp["remediation_order"]], ["hash-seed", "shard-layout", "rebalance"])
        self.assertTrue(imp["task_decision_card"]["needs_review"])
        self.assertIn("entry:note:consumer", [r["ref"] for r in imp["related_records"]])

        # Impact called directly on the newly appended invalidating head h2 finds unmigrated dependents of h1.
        imp_h2 = self.cli("checkpoint", "impact", self.task, "h2", "--project", "search")
        self.assertEqual(imp_h2["counts"]["current_affected"], 2)
        self.assertEqual(imp_h2["counts"]["active_risk"], 2)
        self.assertEqual(imp_h2["counts"]["migrated_historical"], 0)
        self.assertEqual([x["topic"] for x in imp_h2["remediation_order"]], ["hash-seed", "shard-layout", "rebalance"])
        self.assertTrue(imp_h2["task_decision_card"]["needs_review"])
        self.assertEqual([(r["ref"], r["relation"]) for r in imp_h2["related_records"]],
                         [("entry:note:consumer", "cites_experiment")])

        out_md = self.store.root / "assembled-report.md"
        rep = self.cli("checkpoint", "report", self.task, "--project", "search",
                       "--language", "en", "--output", str(out_md))
        self.assertFalse(rep["ready_to_close"])
        self.assertEqual(rep["counts"]["needs_recheck"], 2)
        self.assertTrue(out_md.is_file())
        md_text = out_md.read_text(encoding="utf-8")
        self.assertIn("skew \\| max", md_text)
        self.assertIn("Conclusions requiring recheck", md_text)
        self.assertIn("Rejected alternatives and failed attempts", md_text)
        with self.assertRaisesRegex(memory.MemoryError, "already exists"):
            self.cli("checkpoint", "report", self.task, "--project", "search", "--output", str(out_md))

        # Guard managed workspace paths, case-folded DB sidecars, and directory/dot paths in write_report.
        from richi import artifact_workspace
        from richi_launcher.config import resolve_settings
        settings = resolve_settings(db=self.store.db)
        for bad_out in (
            str(self.store.db.parent / (self.store.db.name.upper() + "-wal")),
            str(artifact_workspace.journal_path(settings)),
            str(self.store.root) + "/",
            str(self.store.root / "."),
        ):
            with self.subTest(bad_out=bad_out), self.assertRaises(memory.MemoryError):
                self.cli("checkpoint", "report", self.task, "--project", "search", "--output", bad_out)

    def test_order_independent_measurement_diff_shortlink_impact_cycles_and_check_hints(self):
        from richi import graph
        from richi.errors import ArtifactError

        pub = self.store.publish()
        published = pub["files"][0]
        short = self.store.art("shorten", published["uri"])["short_uri"]
        ver_uri = pub["version_uri"]

        # Task decision card stores raw ra:<16> shortlink while checkpoint stores canonical file URI.
        task = self.cli("entry", "get", self.task)
        for k in ("created_at", "history"):
            task.pop(k, None)
        task["expected_updated_at"] = task.pop("updated_at")
        task["decision_card"] = {
            "question": "Adopt trace parameters?",
            "observations": [{"text": "Measured trace.", "reference": short}],
            "recommendation": None,
            "decision": {"status": "accepted", "by": "owner", "text": "Adopt.", "reference": short},
            "reconsider_when": "Trace shifts.",
        }
        self.store.sqlwrite("entry", task)
        self.store.sqlwrite("project", {"id": "foreign", "name": "Foreign"})
        self.store.sqlwrite("entry", {"id": "exp:local", "kind": "experiment", "project_ids": ["search"],
                                      "title": "Local exp", "summary": "S", "sources": [{"reference": "x"}]})
        self.store.sqlwrite("entry", {"id": "note:ver-cite", "kind": "note", "project_ids": ["search"],
                                      "title": "Cites version", "summary": "S",
                                      "sources": [{"type": "artifact", "reference": ver_uri}]})
        self.store.sqlwrite("entry", {"id": "note:foreign", "kind": "note", "project_ids": ["foreign"],
                                      "title": "Foreign secret", "summary": "S",
                                      "sources": [{"reference": "entry:exp:local"}]})
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            graph.put(conn, {"id": "edge:cross", "from_ref": "entry:exp:local", "to_ref": "entry:note:foreign",
                             "kind": "informs", "description": "Cross", "knowledge_state": "confirmed",
                             "sources": [{"reference": "x"}]}, "edge", memory)

        self.put([
            point("a1", topic="alpha", status="accepted",
                  conditions={"batch_size": "50", "workers": "2"},
                  sources=[{"type": "artifact", "reference": short, "sha256": published["sha256"],
                            "observed_at": "2026-12-01",
                            "measurements": [
                                {"metric": "p95", "value": "100", "unit": "ms", "sample": "steady-1k"},
                                {"metric": "p95", "value": "500", "unit": "ms", "sample": "warmup"},
                            ]},
                           {"reference": "entry:exp:local"}]),
            point("b1", topic="beta", status="accepted", depends_on=["a1"]),
        ])

        # Reject circular topic dependency (a2 -> b1 -> a1).
        with self.assertRaisesRegex(memory.MemoryError, "Circular topic dependency"):
            self.put(point("a-cycle", base="a1", topic="alpha", depends_on=["b1"]))

        # Invalidating current head flags direct dependent with dependency_invalid.
        self.put(point("inv-root", topic="inv-topic", status="invalid"))
        self.put(point("inv-child", topic="inv-child-topic", status="accepted", depends_on=["inv-root"]))
        child_view = self.cli("checkpoint", "list", self.task, "--project", "search", "--topic", "inv-child-topic")["items"][0]
        self.assertTrue(child_view["needs_recheck"])
        self.assertIn("dependency_invalid:inv-root", child_view["recheck_reasons"])

        # Order-independent two-pass measurement diff + observed_at source diff.
        self.put([
            point("m-order-1", topic="m-order", status="rejected",
                  sources=[{"reference": "https://example.test/m", "observed_at": "2026-12-01",
                            "measurements": [
                                {"metric": "p95", "value": "145", "unit": "ms", "sample": "4w"},
                                {"metric": "p95", "value": "230", "unit": "ms", "sample": "2w"},
                            ]}]),
            point("m-order-2", base="m-order-1", topic="m-order", status="rejected",
                  sources=[{"reference": "https://example.test/m", "observed_at": "2026-12-02",
                            "measurements": [
                                {"metric": "p95", "value": "230", "unit": "ms", "sample": "2w"},
                                {"metric": "p95", "value": "140", "unit": "ms", "sample": "4w-5k"},
                            ]}]),
            point("m-order-3", base="m-order-2", topic="m-order", status="rejected",
                  sources=[{"reference": "https://example.test/m", "observed_at": "2026-12-02",
                            "measurements": [
                                {"metric": "p95", "value": "230", "unit": "ms", "sample": "2w"},
                                {"metric": "p95", "value": "145", "unit": "ms", "sample": "4w"},
                            ]}]),
        ])
        d_fwd = self.cli("checkpoint", "diff", self.task, "m-order-1", "m-order-2", "--project", "search")
        d_rev = self.cli("checkpoint", "diff", self.task, "m-order-3", "m-order-2", "--project", "search")
        forward, reverse = d_fwd["measurement_changes"], d_rev["measurement_changes"]
        self.assertEqual(forward[0]["before"]["observed_at"], "2026-12-01")
        self.assertEqual(reverse[0]["before"]["observed_at"], "2026-12-02")
        self.assertEqual(forward[0]["after"], reverse[0]["after"])
        self.assertEqual(forward[0]["delta"], reverse[0]["delta"])
        self.assertEqual(d_fwd["measurement_changes"][0]["delta"], "-5")
        self.assertEqual(len(d_fwd["source_changes"]["modified"]), 1)

        # Shortlink & version-vs-file matching + cross-project graph_edges isolation in impact.
        self.put(point("a2", base="a1", topic="alpha", status="invalid",
                       summary="Триал `a2`\r\nстрока 2", why="Причина `x`\rразделитель",
                       conditions={"cmd": "run `bench`"},
                       sources=[{"reference": "https://example.test/ru"}]))
        imp_a2 = self.cli("checkpoint", "impact", self.task, "a2", "--project", "search")
        self.assertTrue(imp_a2["task_decision_card"]["needs_review"])
        inherited = [r["ref"] for r in imp_a2["related_records"]]
        self.assertIn("entry:note:ver-cite", inherited)
        self.assertNotIn("entry:note:foreign", inherited)
        imp_a1 = self.cli("checkpoint", "impact", self.task, "a1", "--project", "search")
        rel_refs = [r["ref"] for r in imp_a1["related_records"]]
        self.assertIn("entry:note:ver-cite", rel_refs)
        self.assertNotIn("entry:note:foreign", rel_refs)

        # Check diagnostics: existing_topics on typo, omitted_conditions & suspected_key_drift on synonym.
        no_rec = self.cli("checkpoint", "check", self.task, "--project", "search",
                          "--topic", "alfa", "--condition", "workers=2")
        self.assertEqual(no_rec["action"], "no_record")
        self.assertIn("alpha", no_rec["existing_topics"])
        drift_chk = self.cli("checkpoint", "check", self.task, "--project", "search",
                             "--topic", "alpha", "--condition", "worker_count=2")
        # Reset alpha to accepted (with CR/LF in summary) to test compare_changes drift & report CR stripping.
        self.put(point("a3", base="a2", topic="alpha", status="accepted",
                       summary="Принятый вывод\r\nвторая строка\rтретья",
                       conditions={"batch_size": "50", "workers": "2"}))
        # Guard huge scientific exponents, -0.00 delta, and duplicate (metric, unit, sample) row order.
        self.put([
            point("exp-1", topic="huge-exp", status="rejected",
                  sources=[{"reference": "https://example.test/e",
                            "measurements": [
                                {"metric": "huge", "value": "1e999999999", "unit": "ops", "sample": "s1"},
                                {"metric": "zero", "value": "0", "unit": "ms", "sample": "s1"},
                                {"metric": "dup", "value": "100", "unit": "ms", "sample": "same"},
                                {"metric": "dup", "value": "200", "unit": "ms", "sample": "same"},
                            ]}]),
            point("exp-2", base="exp-1", topic="huge-exp", status="rejected",
                  sources=[{"reference": "https://example.test/e",
                            "measurements": [
                                {"metric": "huge", "value": "2e999999999", "unit": "ops", "sample": "s1"},
                                {"metric": "zero", "value": "-0.00", "unit": "ms", "sample": "s1"},
                                {"metric": "dup", "value": "200", "unit": "ms", "sample": "same"},
                                {"metric": "dup", "value": "150", "unit": "ms", "sample": "same"},
                            ]}]),
        ])
        huge_diff = self.cli("checkpoint", "diff", self.task, "exp-1", "exp-2", "--project", "search")
        self.assertEqual(huge_diff["unchanged_measurements_count"], 1)
        by_m = {m["metric"]: m for m in huge_diff["measurement_changes"]}
        self.assertEqual(by_m["zero"]["delta"], "0")
        self.assertEqual(by_m["dup"]["delta"], "+50")
        self.assertTrue(by_m["huge"]["delta"] is None or len(by_m["huge"]["delta"]) < 64)
        drift_chk = self.cli("checkpoint", "check", self.task, "--project", "search",
                             "--topic", "alpha", "--condition", "worker_count=2")
        self.assertEqual(drift_chk["action"], "compare_changes")
        self.assertEqual(drift_chk["omitted_conditions"], ["batch_size", "workers"])
        self.assertEqual(drift_chk["suspected_key_drift"][0]["recorded_key"], "workers")
        self.assertEqual(drift_chk["suspected_key_drift"][0]["proposed_key"], "worker_count")

        # Russian pluralization & Markdown code/carriage-return escaping + preview read_more.
        rep_ru = self.cli("checkpoint", "report", self.task, "--project", "search", "--language", "ru")
        self.assertIn("``", rep_ru["markdown"])
        self.assertNotIn("\r", rep_ru["markdown"])
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            prev = checkpoints.preview(conn, self.task, "search")
            self.assertEqual(prev["read_more"],
                             {"command": "checkpoint list", "task": self.task, "project": "search"})

        # Malformed checkpoint metadata in restore bundle maps cleanly to invalid_bundle instead of KeyError.
        bundle = self.store.root / "bad-bundle"
        self.store.art("backup", "--output", bundle)
        bdb = bundle / "database.sqlite3"
        bdb.chmod(0o600)
        with closing(memory.connect(bdb)) as bconn, bconn:
            bconn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                          (checkpoints.POINTS + '["search","t"]:corrupt', "{}"))
        size, sha = artifact_backup.size_digest(bdb)
        mpath = bundle / "manifest.json"
        mpath.chmod(0o600)
        manifest = json.loads(mpath.read_text(encoding="utf-8"))
        manifest["database"].update(size_bytes=size, sha256=sha)
        mpath.write_text(json.dumps(manifest), encoding="utf-8")
        self.store.lose_db()
        with self.assertRaises(ArtifactError) as ctx:
            self.store.art("restore", bundle)
        self.assertEqual(ctx.exception.code, "invalid_bundle")


class CheckpointCliTests(TestCase):
    def test_handoff_across_chats_finish_and_workspace_isolation(self):
        store = test_tracker_cli.TrackerCliTests()
        self.addCleanup(store.doCleanups)
        store.setUp()
        cli = store.invoke
        project = ("--project", "a")
        first, second, unrelated = (("--chat", who) for who in ("writer", "reader", "other"))
        for chat in (first, second):
            cli(*chat, "chat", "bind", "--current")
        task = cli(*first, "tracker", "add", "Compare batches", *project, "--outcome", "Choose size",
                   "--request-id", "create")["task_id"]
        plan = cli(*first, "tracker", "plan", task, *project, "--request-id", "plan")
        claim = cli(*first, "tracker", "claim", task, *project, "--revision", str(plan["revision"]),
                    "--request-id", "claim")
        write = ("checkpoint", "put", task, *project, "--json", "-")
        cli(*first, *write, payload=point())
        brief = cli(*second, "brief", task, *project, "--for-planning", "--include-hypotheses")
        latest = brief["results"][0]["checkpoints"]["items"][0]
        self.assertEqual(latest["why"], point()["why"])
        self.assertEqual(latest["source"], point()["sources"][0])
        conflict = cli(*second, *write, payload=point("c2"), ok=False)
        self.assertEqual(conflict["code"], "conflict")
        cli(*first, *write, payload=point("c3", base="c1", status="done"))
        cli(*first, "tracker", "finish", task, *project, "--revision", str(claim["revision"]),
            "--claim-id", claim["claim_id"], "--result", "Compared", "--request-id", "finish")
        read = ("checkpoint", "list", task, *project, "--history")
        self.assertEqual([p["id"] for p in cli(*second, *read)["items"]], ["c3", "c1"])
        cli("workspace", "create", "other")
        cli(*unrelated, "chat", "bind", "other")
        cli(*unrelated, "init")
        cli(*unrelated, "project", "upsert", "--json", "-", payload={"id": "a", "name": "a"})
        cli(*unrelated, "entry", "put", "--json", "-",
            payload=dict(id=task, kind="task", title="Compare", summary="Compare", project_ids=["a"]))
        self.assertEqual(cli(*unrelated, *read)["items"], [])

    def test_comparative_benchmark_fixture_and_overwrite_guard(self):
        import importlib.util
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        bench = root / "benchmarks/checkpoints"
        spec = importlib.util.spec_from_file_location("evaluate_checkpoints", bench / "evaluate_checkpoints.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        fixture_path = bench / "checkpoint_effectiveness_cases.json"
        fixture = json.loads(fixture_path.read_text(encoding="utf-8"))
        self.assertEqual([c["id"] for c in fixture["cases"]], list(mod.CASE_RUNNERS))
        with patch("sys.stderr", io.StringIO()):
            self.assertEqual(mod.main(["--output", str(fixture_path)]), 1)
        import tempfile
        collision = next(c for c in fixture["cases"] if c["id"] == "parallel_topic_collision")
        with tempfile.TemporaryDirectory() as tmp:
            arms = mod._run_case_4(Path(tmp), collision, fixture["project"], 60, mod._subprocess_config())
            self.assertEqual(set(arms), set(mod.ARMS))
            for arm in arms.values():
                self.assertTrue(arm.checks["stale_write_blocked"])
                self.assertTrue(arm.checks["unambiguous_parallel_role_decisions"])
                self.assertTrue(arm.database_unchanged_by_reads)

    def test_confirm_finish_readiness_tracker_search_punisher_and_integrity(self):
        from contextlib import closing
        import sqlite3
        from richi import checkpoints, memory

        store = test_tracker_cli.TrackerCliTests()
        self.addCleanup(store.doCleanups)
        store.setUp()
        cli = store.invoke
        project = ("--project", "a")
        actor = ("--chat", "writer")
        cli(*actor, "chat", "bind", "--current")
        task = cli(*actor, "tracker", "add", "Investigate shard hashing", *project,
                   "--outcome", "Select shard function", "--request-id", "add-t1")["task_id"]
        exp = dict(id="experiment:hash-1", kind="experiment", title="Hash trial",
                   summary="Measured SipHash.", project_ids=["a"], knowledge_state="confirmed",
                   sources=[{"reference": "bench.log"}])
        cli(*actor, "entry", "put", "--json", "-", payload=exp)

        # 1. Upstream topic A and downstream topic B, then benign edit on experiment + replacement on A.
        write = ("checkpoint", "put", task, *project, "--json", "-")
        cli(*actor, *write, payload=point("a1", topic="hash-fn", status="accepted",
                                          summary="Use SipHash-2-4.", why="Zero bucket skew.",
                                          conditions={"hash": "siphash24"}, experiment="experiment:hash-1"))
        cli(*actor, *write, payload=point("b1", topic="pool-workers", status="in_progress",
                                          summary="Testing 64 workers.", why="Scale over SipHash.",
                                          conditions={"workers": "64"}, depends_on=["a1"]))

        # Tracker search finds the task by checkpoint topic, rationale, and condition=value.
        for q in ("siphash24", "hash=siphash24", "Zero bucket skew", "workers=64"):
            found = cli(*actor, "tracker", "list", *project, "--view", "tasks", "--query", q)
            self.assertEqual([it["id"] for it in found["items"]], [task], q)
        self.assertEqual(cli(*actor, "tracker", "list", "--project", "b", "--view", "tasks", "--query", "siphash24")["items"], [])

        # Benign edit on experiment marks a1 (and transitively b1) as needs_recheck.
        loaded_exp = cli(*actor, "entry", "get", "experiment:hash-1")
        cli(*actor, "entry", "put", "--json", "-", payload=dict(
            exp, summary="Measured SipHash (typo fixed).", expected_updated_at=loaded_exp["updated_at"]))
        items = {p["topic"]: p for p in cli(*actor, "checkpoint", "list", task, *project)["items"]}
        self.assertTrue(items["hash-fn"]["needs_recheck"])
        self.assertTrue(items["pool-workers"]["needs_recheck"])

        # Cannot confirm downstream b1 before upstream a1 is confirmed.
        premature = cli(*actor, "checkpoint", "confirm", task, "b1", "--id", "b2", *project, ok=False)
        self.assertIn("Confirm upstream dependency first", premature["error"])

        # Confirm a1 -> a2 (and test idempotent replay of a2).
        review = items["hash-fn"]["confirmation_review"]
        args = (*actor, "checkpoint", "confirm", task, "a1", "--id", "a2", *project,
                "--by", "reviewer", "--reason", "Editorial update only", "--review-token", review["token"])
        c_a2 = cli(*args)
        self.assertEqual(c_a2["status"], "created")
        replay_a2 = cli(*args)
        self.assertEqual(replay_a2["status"], "replayed")

        # Confirming stale non-head a1 with a new ID conflicts.
        stale_conf = cli(*actor, "checkpoint", "confirm", task, "a1", "--id", "a3", *project, ok=False)
        self.assertEqual(stale_conf["code"], "conflict")

        # Confirm downstream b1 -> b2: upgrades depends_on from ["a1"] to ["a2"] and clears needs_recheck.
        b1 = cli(*actor, "checkpoint", "list", task, *project, "--topic", "pool-workers")["items"][0]
        c_b2 = cli(*actor, "checkpoint", "confirm", task, "b1", "--id", "b2", *project,
                   "--review-token", b1["confirmation_review"]["token"])
        self.assertEqual(c_b2["status"], "created")
        refreshed = {p["topic"]: p for p in cli(*actor, "checkpoint", "list", task, *project)["items"]}
        self.assertFalse(refreshed["hash-fn"]["needs_recheck"])
        self.assertFalse(refreshed["pool-workers"]["needs_recheck"])
        self.assertEqual(refreshed["pool-workers"]["depends_on"], ["a2"])
        self.assertEqual(refreshed["hash-fn"]["confirmation"]["reason"], "Editorial update only")

        # 2. Finishing a task while b2 is still in_progress surfaces checkpoint_readiness AND punisher review finding.
        plan = cli(*actor, "tracker", "plan", task, *project, "--request-id", "plan-t1")
        claim = cli(*actor, "tracker", "claim", task, *project, "--revision", str(plan["revision"]), "--request-id", "claim-t1")
        fin = cli(*actor, "tracker", "finish", task, *project, "--revision", str(claim["revision"]),
                  "--claim-id", claim["claim_id"], "--result", "Done early", "--request-id", "fin-t1")
        self.assertIn("checkpoint_readiness", fin)
        self.assertFalse(fin["checkpoint_readiness"]["ready_to_close"])
        self.assertEqual(fin["checkpoint_readiness"]["unfinished_topics"], ["pool-workers"])

        pun = cli(*actor, "punisher", *project)
        self.assertIn("finished_task_open_checkpoints", pun["finding_counts"])

        stale = cli(*actor, "punisher", *project, "--as-of", "2099-01-01", "--stale-days", "7")
        self.assertIn("stale_checkpoint", stale["finding_counts"])
        self.assertNotIn("stale_checkpoint", cli(*actor, "punisher", "--project", "b",
                                                  "--as-of", "2099-01-01")["finding_counts"])
        self.assertEqual(cli(*actor, "storage", "stats")["task_checkpoints"],
                         {"journals": 1, "topics": 2, "revisions": 4, "in_progress": 1})

        # 3. Corrupting checkpoint metadata is caught by richi check, punisher, and checkpoints.validate_store.
        from pathlib import Path
        cli(*actor, "check")
        db_path = Path(cli("workspace", "list")["workspaces"][0]["database"])
        with closing(sqlite3.connect(db_path)) as raw_conn, raw_conn:
            raw_conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                             ('checkpoint:v1:index:["a","' + task + '"]:head:ghost', "missing-pt"))
        bad_check = cli(*actor, "check", ok=False)
        self.assertIn("Corrupt checkpoint metadata", bad_check["error"])
        bad_pun = cli(*actor, "punisher", *project)
        self.assertEqual(bad_pun["health"]["status"], "error")
        self.assertIn("corrupt_checkpoint_metadata", bad_pun["finding_counts"])
        with closing(memory.connect(db_path, readonly=True)) as v_conn:
            with self.assertRaisesRegex(memory.MemoryError, "Corrupt checkpoint metadata"):
                checkpoints.validate_store(v_conn, memory)
