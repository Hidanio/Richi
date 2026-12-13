"""Task decisions are durable observations, independent of tracker ownership and task text."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
from unittest import TestCase
from unittest.mock import patch

from richi import artifact_backup, checkpoints, git_evidence, memory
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
        import shutil
        from pathlib import Path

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
        self.assertEqual([x["topic"] for x in imp["remediation_order"]], ["shard-layout", "rebalance"])
        self.assertTrue(imp["task_decision_card"]["needs_review"])
        self.assertIn("entry:note:consumer", [r["ref"] for r in imp["related_records"]])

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
