"""Reversible task-use corrections on disposable local stores."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from itertools import islice
import json
import subprocess
import sys
import unittest
import uuid

import test_artifact_storage
from artifact_legacy_fixture import previous_artifact_layout
from richi import artifact_task_uses, memory


class ArtifactUseCorrections(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.version = self.store.publish()
        self.uri = self.version["version_uri"]
        self.use = ("--project", "search", "--task", "task:compare", "--role", "used")
        self.link = ("link", self.uri, *self.use)
        self.history = ("show", self.uri, "--project", "search", "--section", "task-history")
        self.art = self.store.art
        self.reject = self.store.assertCode
        self.generation = self.art(*self.history)["generation"]

    def correction(self, action, revision, reason, *, generation=None):
        return (action, self.uri, *self.use, "--expected-revision", str(revision),
                "--expected-generation", generation if generation is not None else self.generation, "--reason", reason)

    def test_exact_replay_after_commit_and_conflicting_updates(self):
        self.art(*self.link)
        self.assertEqual(self.art(*self.link)["status"], "existing")
        unlink = self.correction("unlink", 0, " Attached the wrong version ")
        self.reject("invalid_state", self.art, *self.correction("reinstate", 0, "Already active"))
        first = self.art(*unlink)
        self.assertEqual(first["reason"], "Attached the wrong version")
        self.assertEqual(first["at"][-1], "Z")
        self.assertEqual(first, self.art(*unlink))
        with self.assertRaises(memory.MemoryError) as revoked:
            self.art(*self.link)
        self.assertEqual(revoked.exception.code, "link_revoked")
        history = self.store.run_cli(*revoked.exception.details["read_more"]["args"])["task-history"]
        self.assertEqual((history[0]["state"], history[0]["revision"], history[0]["at"], history[0]["reason"]),
                         ("active", 0, None, None))
        self.assertEqual(history[1], {k: v for k, v in first.items() if k not in ("status", "version_uri")})
        self.reject("invalid_state", self.art, *self.correction("unlink", 1, "Already revoked"))
        self.reject("revision_conflict", self.art, *self.correction("unlink", 0, "Different reason"))
        reinstate = self.correction("reinstate", 1, "Verified source")
        second = self.art(*reinstate)
        self.assertEqual(second, self.art(*reinstate))
        self.assertEqual((second["revision"], second["state"]), (2, "reinstated"))
        self.assertEqual(self.art(*self.link)["status"], "existing")
        self.reject("revision_conflict", self.art, *unlink)
        current = self.art("show", self.uri, "--section", "tasks")["tasks"]
        self.assertEqual([(r["role"], r.get("revision")) for r in current], [("produced", None), ("used", 2)])
        self.assertEqual([r["revision"] for r in self.art(*self.history)["task-history"]], [0, 1, 2])
        self.art(*self.correction("unlink", 2, first["reason"]))
        self.reject("revision_conflict", self.art, *unlink)
        self.assertEqual([r["revision"] for r in self.art(*self.history)["task-history"]], [0, 1, 2, 3])

    def test_unlink_in_importing_project_preserves_the_publication_projects_use(self):
        self.store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                          title="Compare", summary="Compare runs"))
        self.art("link", "bench", "--project", "other")
        self.art(*self.link)
        imported = ("--project", "other", "--task", "task:compare", "--role", "used")
        self.art("link", self.uri, *imported)

        published_history = self.art(*self.history)
        history = ("show", self.uri, "--project", "other", "--section", "task-history")
        observed = self.art(*history)
        initial, = observed["task-history"]
        receipt = self.art("unlink", self.uri, *imported, "--expected-revision", initial["revision"],
                           "--expected-generation", observed["generation"], "--reason", "Wrong input for this project")

        self.assertEqual((receipt["project_id"], receipt["revision"], receipt["state"]), ("other", 1, "revoked"))
        self.assertEqual(self.art(*self.history), published_history)
        first, revoked = self.art(*history)["task-history"]
        self.assertEqual(first, initial)
        self.assertEqual(revoked, {k: v for k, v in receipt.items() if k not in ("status", "version_uri")})
        self.assertEqual(self.art("list", *self.use, "--count")["count"], 1)
        self.assertEqual(self.art("list", *imported, "--count")["count"], 0)

    def test_restore_replays_only_the_committed_request_and_requires_a_fresh_read_for_pending_writes(self):
        self.art(*self.link)
        original = self.correction("unlink", 0, "Incorrect version")
        pending = self.correction("reinstate", 1, "Source checked")
        first = self.art(*original)
        bundle = self.store.root / "revoked"
        self.art("backup", "--output", bundle)
        self.store.lose_db()
        self.art("restore", bundle)
        restored = self.art(*self.history)
        self.assertNotEqual(restored["generation"], self.generation)
        self.assertEqual(self.art(*original), first)
        self.reject("revision_conflict", self.art, *pending)
        self.assertEqual(self.art(*self.history), restored)
        retry = self.correction("reinstate", 1, "Source checked", generation=restored["generation"])
        self.assertEqual(self.art(*retry)["revision"], 2)

    def test_divergent_generation_rejects_stale_initial_and_later_requests(self):
        self.art(*self.link)
        initial = self.store.root / "initial"
        self.art("backup", "--output", initial)
        unlink = self.correction("unlink", 0, "Wrong run")
        reinstate = self.correction("reinstate", 1, "Reviewed again")
        self.art(*unlink)
        self.art(*reinstate)
        for reason in ("Other author's reason", "Wrong run"):
            with self.subTest(reason=reason):
                self.store.lose_db()
                self.art("restore", initial)
                page = self.art(*self.history)
                self.assertEqual([row["revision"] for row in page["task-history"]], [0])
                self.reject("revision_conflict", self.art, *unlink)
                self.assertEqual(self.art(*self.history), page)
                fresh_unlink = self.correction("unlink", 0, reason, generation=page["generation"])
                independently_revoked = self.art(*fresh_unlink)
                observed = self.art(*self.history)
                self.reject("revision_conflict", self.art, *unlink)
                self.reject("revision_conflict", self.art, *reinstate)
                self.assertEqual(self.art(*self.history), observed)
                self.assertEqual(independently_revoked, self.art(*fresh_unlink))

    def test_effective_project_and_invalid_corrections(self):
        flags = ("--expected-revision", 0, "--expected-generation", self.generation, "--reason", "Reviewed evidence")
        self.reject("not_found", self.art, "unlink", self.uri, *self.use, *flags)
        self.reject("project_mismatch", self.art, "unlink", self.uri, "--task", "task:missing",
                    "--project", "search", "--role", "used", *flags)
        self.art(*self.link)
        self.reject("invalid_reference", self.art, *self.correction("unlink", 0, "Wrong run", generation="invalid"))
        with self.assertRaisesRegex(memory.UsageError, "invalid choice"):
            self.art("unlink", self.uri, "--project", "search", "--task", "task:compare", "--role", "produced", *flags)
        tasks = self.art("show", self.uri, "--section", "tasks")
        self.assertEqual(tasks["generation"], self.generation)
        self.assertEqual([row["role"] for row in tasks["tasks"]], ["produced", "used"])
        self.assertEqual([(row["state"], row["revision"]) for row in self.art(*self.history)["task-history"]],
                         [("active", 0)])
        self.reject("not_found", self.art, "unlink", self.uri, "--project", "other",
                    "--task", "task:compare", "--role", "used", *flags)
        for uri in (self.version["files"][0]["uri"], self.uri + "/nonexistent", "bench"):
            self.reject("invalid_reference", self.art, "unlink", uri, *self.use, *flags)
        alien = self.uri.replace(self.uri.split("/")[3], str(uuid.uuid4()))
        self.reject("workspace_mismatch", self.art, "unlink", alien, *self.use, *flags)
        for reason in ("", "  ", "x" * 301, "x\ny", "\treason", "x\u0085", "\udc80"):
            self.reject("invalid_reference", self.art, *self.correction("unlink", 0, reason))
        self.reject("project_mismatch", self.art, "show", self.uri, "--section", "task-history")
        self.reject("project_mismatch", self.art, "unlink", self.uri, *self.use[2:], *flags)
        self.reject("project_mismatch", self.store.run_cli, "--project-path", self.store.root / "other",
                    "artifact", "unlink", self.uri, *self.use, *flags)
        scoped = ("--project-path", self.store.root / "repo", "artifact")
        self.assertEqual(self.store.run_cli(*scoped, "unlink", self.uri, *self.use[2:], *flags)["revision"], 1)
        self.assertEqual(len(self.store.run_cli(*scoped, "show", self.uri, "--section", "task-history")["task-history"]), 2)

    def test_history_pages_are_scoped_and_tasks_can_resume_after_anchor_revocation(self):
        self.art(*self.link)
        self.art(*self.correction("unlink", 0, "Wrong run"))
        self.art(*self.correction("reinstate", 1, "Checked report"))
        self.store.sqlwrite("entry", dict(id="task:a", kind="task", project_ids=["other"],
                                          title="Other project", summary="Compare runs"))
        self.art("link", "bench", "--project", "other")
        self.art("link", self.uri, "--task", "task:a", "--role", "used", "--project", "other")
        # Identifiers can include punctuation that would collide with a naive cursor delimiter.
        others = ("task:second.тест-α", "task:third")
        for task in others:
            self.store.sqlwrite("entry", dict(id=task, kind="task", project_ids=["search"],
                                               title="Review measurements", summary="Compare runs"))
            self.art("link", self.uri, "--task", task, "--role", "used", "--project", "search")
        pages = []
        token = None
        while True:
            page = self.art(*self.history, "--limit", 1, *(("--after", token) if token else ()))
            if not pages:
                self.assertEqual([(r["project_id"], r["task_id"], r["revision"]) for r in page["task-history"]],
                                 [("search", "task:compare", 0)])
            pages.append(page)
            token = page["next_after"]
            if not token:
                break
            self.assertLess(len(pages), 6)
        self.assertEqual([(r["task_id"], r["revision"]) for p in pages for r in p["task-history"]],
                         [("task:compare", i) for i in (0, 1, 2)] + [(task, 0) for task in others])
        first = pages[0]["next_after"]
        second = self.art("put", self.store.source, "--id", "bench", "--project", "search",
                          "--request-id", "second", "--base", self.version["version_uid"])
        for changed in (("show", self.uri, "--project", "other", "--section", "task-history"),
                        ("show", second["version_uri"], "--project", "search", "--section", "task-history"),
                        ("show", self.uri, "--project", "search", "--section", "tasks"),
                        ("show", self.uri, "--project", "search", "--section", "files")):
            self.reject("invalid_cursor", self.art, *changed, "--after", first)
        for section in ("files", "tasks"):
            other = self.art("show", self.uri, "--project", "search", "--section", section, "--limit", 1)
            self.reject("invalid_cursor", self.art, *self.history, "--after", other["next_after"])
        tasks = ("show", self.uri, "--project", "search", "--section", "tasks")
        anchor = self.art(*tasks, "--limit", 2)["next_after"]
        self.art(*self.correction("unlink", 2, "Reviewed again"))
        suffix = self.art(*tasks, "--after", anchor)["tasks"]
        self.assertEqual([r["task_id"] for r in suffix], list(others))

    def test_two_writers_and_interrupted_transaction(self):
        self.art(*self.link)
        # Exit after the INSERT, before the calling write transaction commits.
        crash = """
import os, sys
from unittest.mock import patch
from richi import artifact_task_uses, memory
correct = artifact_task_uses.correct
def interrupt(*args):
    correct(*args)
    os._exit(70)
with patch.object(artifact_task_uses, 'correct', interrupt):
    sys.exit(memory.main(sys.argv[1:]))
"""
        def run(code, reason):
            return subprocess.run(
                [sys.executable, "-c", code, "--db", str(self.store.db), "artifact",
                 *self.correction("unlink", 0, reason)], capture_output=True, text=True, timeout=30,
            )

        interrupted = run(crash, "Process stopped")
        self.assertEqual(interrupted.returncode, 70, interrupted.stderr)
        self.assertEqual(len(self.art(*self.history)["task-history"]), 1)
        with ThreadPoolExecutor(max_workers=2) as pool:
            def compete(reason):
                return run("import sys; from richi import memory; sys.exit(memory.main(sys.argv[1:]))", reason)
            results = list(pool.map(compete, ("First review", "Second review")))
        winner, loser = sorted(results, key=lambda p: p.returncode)
        self.assertEqual(winner.returncode, 0, winner.stderr)
        self.assertEqual(loser.returncode, 1, loser.stderr)
        self.assertEqual(json.loads(loser.stderr)["code"], "revision_conflict")
        first = json.loads(winner.stdout)
        self.assertEqual(first, self.art(*self.correction("unlink", 0, first["reason"])))
        with closing(memory.connect(self.store.db)) as conn:
            self.assertEqual(conn.execute("SELECT count(*) FROM artifact_task_events").fetchone()[0], 1)

    def test_long_history_seeks_to_the_cursor_and_latest_revision(self):
        self.art(*self.link)
        scope = ("artifact:bench", self.version["version_uid"], "search")
        key = (*scope, "task:compare")
        with closing(memory.connect(self.store.db)) as conn:
            at = memory.now()
            with memory.transaction(conn):
                conn.executemany(
                    """INSERT INTO artifact_task_events VALUES (?,?,?,?,'used',?,?,?,?,?)""",
                    ((*key, n, "revoked" if n % 2 else "reinstated", "Reviewed evidence", at, self.generation)
                     for n in range(1, 4097)),
                )
            conn.execute("ANALYZE")
            steps = 0

            def progress():
                nonlocal steps
                steps += 1
                return 0

            conn.set_progress_handler(progress, 1)
            self.assertEqual(artifact_task_uses.latest(conn, key)["revision"], 4096)
            rows = artifact_task_uses.history_rows(conn, scope, ("task:compare", 4094))
            self.assertEqual([row["revision"] for _, row in islice(rows, 2)], [4095, 4096])
            self.assertLess(steps, 500)

    def test_old_schema_keeps_existing_tasks_sections_and_requires_migration_for_corrections(self):
        self.art(*self.link)
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 6)
        tasks = self.art("show", self.uri, "--project", "search", "--section", "tasks")["tasks"]
        self.assertEqual([r["role"] for r in tasks], ["produced", "used"])
        self.assertTrue(all("revision" not in row for row in tasks))
        # Schema 6 retains the general entity editor for existing card metadata.
        card = self.store.run_cli("entity", "get", "artifact:bench")
        update = {k: v for k, v in card.items() if k not in ("created_at", "updated_at", "history")}
        self.store.sqlwrite("entity", dict(update, expected_updated_at=card["updated_at"], tags=["baseline"]))
        self.assertEqual(self.art("list", "--tag", "baseline")["rows"][0]["matched_version_uri"], self.uri)
        tag = ("tag", "bench", "--add", "new", "--expected-updated-at", card["updated_at"])
        for command in (self.history, self.link, tag, self.correction("unlink", 0, "Reviewed evidence"),
                        self.correction("reinstate", 1, "Checked source"),
                        ("repack",), ("repack", "--raw"), ("shorten", self.uri)):
            self.reject("migration_required", self.art, *command)
        self.store.run_cli("migrate")
        self.assertEqual(self.art(*self.history)["task-history"][0]["revision"], 0)
        self.assertEqual(self.art(*self.correction("unlink", 0, "Reviewed evidence"))["revision"], 1)
