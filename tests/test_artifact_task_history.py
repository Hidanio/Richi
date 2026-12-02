"""Tagged task history stays ordered across sparse facts, dense histories and project roles."""

from contextlib import closing
import json
import unittest

import test_artifact_query_plans
from richi import memory


class TaggedTaskHistory(unittest.TestCase):
    def setUp(self):
        self.fixture = test_artifact_query_plans.ArtifactQueryPlans()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.store = self.fixture.store
        self.first = self.fixture.first
        self.command = ("list", "--task", "task:compare", "--all-versions")

    def set_tags(self, tags):
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("UPDATE entities SET tags=? WHERE id='artifact:bench'", (json.dumps(tags),))

    def analyze(self):
        with closing(memory.connect(self.store.db)) as conn:
            conn.execute("ANALYZE")

    def version_uris(self, count, *, start=1):
        with closing(memory.connect(self.store.db)) as conn:
            versions = conn.execute("""SELECT version_uid FROM artifact_versions WHERE entity_id='artifact:bench'
                                       AND version>=? ORDER BY version LIMIT ?""", (start, count))
            return [self.first["version_uri"].replace(self.first["version_uid"], uid) for uid, in versions]

    def test_dense_positive_pages_and_negative_tag_skip_the_rest_of_history(self):
        self.set_tags(["a-match"] + [f"other-{n:02}" for n in range(99)])
        self.analyze()
        self.fixture.extend_history(self.first, 1024, produced=True)
        expected = self.version_uris(2)
        for fresh in (False, True):
            if fresh:
                self.analyze()
            for scope in ((), ("--project", "search")):
                with self.subTest(fresh=fresh, scope=scope):
                    command = (*self.command, *scope, "--limit", 1)
                    absent, steps = self.fixture.measured(*command, "--tag", "absent")
                    self.assertEqual(absent["rows"], [])
                    self.assertLess(steps, 2500)
                    after = ()
                    for uri in expected:
                        page, steps = self.fixture.measured(*command, "--tag", "a-match", *after)
                        self.assertEqual([r["matched_version_uri"] for r in page["rows"]], [uri])
                        self.assertLess(steps, 2500)
                        self.assertTrue(page["has_more"])
                        after = ("--after", page["next_after"])

    def test_sparse_old_facts_end_the_last_page_without_walking_newer_versions(self):
        self.set_tags(["match"])
        self.analyze()
        self.fixture.extend_history(self.first, 4096, produced=False)
        expected = self.version_uris(17)
        prev = 1
        for count in (1, 4, 5, 6, 17):
            for uri in expected[prev:count]:
                self.store.art("link", uri, "--project", "search", "--task", "task:compare", "--role", "used")
            prev = count
            self.analyze()
            for scope in ((), ("--project", "search")):
                with self.subTest(count=count, scope=scope):
                    command = (*self.command, *scope, "--tag", "match")
                    after = ()
                    if count > 1:
                        prior = self.store.art(*command, "--limit", count - 1)
                        self.assertEqual([r["matched_version_uri"] for r in prior["rows"]], expected[:count - 1])
                        after = ("--after", prior["next_after"])
                    last, steps = self.fixture.measured(*command, "--limit", 1, *after)
                    self.assertEqual([r["matched_version_uri"] for r in last["rows"]], [expected[count - 1]])
                    self.assertFalse(last["has_more"])
                    self.assertLess(steps, 4000)

        late = self.version_uris(2, start=4095)
        for uri in late:
            self.store.art("link", uri, "--project", "search", "--task", "task:compare", "--role", "used")
        for scope in ((), ("--project", "search")):
            command = (*self.command, *scope, "--tag", "match")
            page = self.store.art(*command, "--limit", 18)
            self.assertEqual([r["matched_version_uri"] for r in page["rows"]], expected + late[:1])
            last, steps = self.fixture.measured(*command, "--limit", 1, "--after", page["next_after"])
            self.assertEqual([r["matched_version_uri"] for r in last["rows"]], late[1:])
            self.assertFalse(last["has_more"])
            self.assertLess(steps, 4000)

    def test_task_facts_in_multiple_projects_share_rows_and_exclude_open_versions(self):
        self.set_tags(["match"])
        self.store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                         title="Compare", summary="Compare runs", knowledge_state="confirmed"))
        self.store.art("link", "bench", "--project", "other")
        for project in ("search", "other"):
            self.store.art("link", self.first["version_uri"], "--project", project, "--task", "task:compare",
                           "--role", "used")
        with closing(memory.connect(self.store.db)) as conn, memory.transaction(conn):
            conn.execute("""INSERT INTO artifact_versions
                (entity_id,version,version_uid,parent_uid,request_id,digest,project_id,created_at)
                VALUES ('artifact:bench',2,'open',?,'open','trial','search','2026-01-01')""", (self.first["version_uid"],))
            conn.execute("INSERT INTO artifact_tasks VALUES ('artifact:bench','open','search','task:compare','produced')")
        flags = (*self.command, "--tag", "match", "--id", "bench")
        for scope, project, roles in (((), None, ["produced", "used"]),
                                      (("--role", "produced"), "search", ["produced", "used"]),
                                      (("--project", "other"), "other", ["used"])):
            with self.subTest(scope=scope):
                row, = self.store.art(*flags, *scope)["rows"]
                self.assertEqual((row["matched_version_uri"], row["latest_version_uri"]),
                                 (self.first["version_uri"], self.first["version_uri"]))
                self.assertEqual((row["project_id"], row["roles"]), (project, roles))
        self.assertEqual(self.store.art(*flags, "--type", "other-type")["rows"], [])
