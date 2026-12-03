"""Latest catalog pages seek through project membership and exact task facts."""

from contextlib import closing
import unittest
from unittest.mock import patch

import test_artifact_query_plans
from richi import memory


class LatestCatalogPlans(unittest.TestCase):
    def setUp(self):
        self.fixture = test_artifact_query_plans.ArtifactQueryPlans()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()
        self.store = self.fixture.store
        self.first = self.fixture.first
        self.task = ("--project", "search", "--task", "task:compare")

    def analyze(self):
        with closing(memory.connect(self.store.db)) as conn:
            conn.execute("ANALYZE")

    def create(self, name, *flags, kind="note"):
        return self.store.art("put", self.store.metrics, "--id", name, "--title", name, "--type", kind,
                              "--base", 0, "--project", "search", "--request-id", name, *flags)

    def page(self, flags, expected, after=None, *, budget=4000):
        args = ("--after", after) if after is not None else ()
        page, steps = self.fixture.measured("list", *flags, "--limit", 1, *args)
        self.assertEqual([r["matched_version_uri"] for r in page["rows"]], [expected["version_uri"]])
        self.assertLess(steps, budget, (flags, steps))
        return page["next_after"]

    def file_hit(self, flags, budget):
        hit, steps = self.fixture.measured("suggest", "run.log", *flags, "--limit", 1)
        file = next(f for f in self.first["files"] if f["path"] == "run.log")
        self.assertEqual([r["file_uri"] for r in hit["suggestions"]], [file["uri"]])
        self.assertLess(steps, budget, (flags, steps))

    def test_project_task_and_import_skip_unrelated_cards(self):
        self.store.art("link", "bench", "--project", "other")
        self.analyze()
        cards = []
        for size in (32, 96):
            for i in range(len(cards), size):
                cards.append(self.create(f"a-{i:03}"))
            for flags in (self.task, ("--task", "task:compare"), ("--project", "other")):
                self.assertIsNone(self.page(flags, self.first))
                self.file_hit(flags, 4000)
            for flags in (("--project", "search"), ()):
                after = self.page(flags, cards[0])
                self.assertIsNotNone(after)
                self.page(flags, cards[1], after)
                # Suggestions rank all visible cards even for a single hit.
                self.file_hit(flags, 400 * size + 5000)

    def test_task_uses_its_old_version_through_sibling_and_own_history_growth(self):
        sibling = self.create("a-heavy")
        self.analyze()
        scopes = (self.task, ("--task", "task:compare"))
        for size in (128, 512):
            self.fixture.extend_history(sibling, size, produced=False)
            for flags in scopes:
                self.assertIsNone(self.page(flags, self.first))
                self.file_hit(flags, 4000)
        self.fixture.extend_history(self.first, 512, produced=False)
        self.analyze()
        for flags in scopes:
            self.assertIsNone(self.page(flags, self.first))
            self.file_hit(flags, 4000)

    def test_rare_task_type_and_tag_page_without_querying_each_rejected_card(self):
        task = ("--task", "task:compare")
        for i in range(96):
            self.create(f"a-{i:03}", *task)
        last = self.create("z-match", *task, kind="benchmark")
        for card in (self.first, last):
            entity = self.store.run_cli("entity", "get", "artifact:" + card["artifact_id"])
            self.store.art("tag", card["artifact_id"], "--add", "rare", "--expected-updated-at", entity["updated_at"])
        self.analyze()
        for selector in (("--type", "benchmark"), ("--tag", "rare")):
            with self.subTest(selector=selector):
                statements = []
                with closing(memory.connect(self.store.db, readonly=True)) as conn:
                    conn.set_trace_callback(statements.append)
                    with patch.object(memory, "connect", return_value=conn):
                        page = self.store.art("list", *task, *selector, "--limit", 1)
                self.assertEqual([r["matched_version_uri"] for r in page["rows"]], [self.first["version_uri"]])
                self.assertTrue(page["has_more"])
                self.assertIsNone(self.page((*task, *selector), last, page["next_after"]))
                reads = sum(sql.lstrip().upper().startswith(("SELECT", "WITH")) for sql in statements)
                self.assertLess(reads, 32)

    def test_type_filter_skips_the_dense_history_of_a_rejected_card(self):
        card = self.create("a-heavy", "--task", "task:compare")
        self.fixture.extend_history(card, 1024, produced=True)
        self.analyze()
        self.assertIsNone(self.page((*self.task, "--type", "benchmark"), self.first))

    def test_dense_task_opens_the_head_and_its_manifest_across_projects(self):
        self.store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                         title="Compare", summary="Compare runs"))
        self.store.art("link", "bench", "--project", "other")
        self.analyze()
        uid = self.fixture.extend_history(self.first, 512, produced=True)
        head = self.store.art("receipt", uid)
        self.store.art("link", head["version_uri"], "--project", "other", "--task", "task:compare", "--role", "used")
        self.analyze()
        for flags, project in ((self.task, "search"), (("--task", "task:compare"), None),
                               (("--task", "task:compare", "--role", "used"), "other")):
            # With STAT4 the workspace role projection costs about 8,000
            # instructions at both 64 and 4,096 versions in this fixture.
            self.assertIsNone(self.page(flags, head, budget=12000 if "--role" in flags else 4000))
            hit, steps = self.fixture.measured("suggest", "record", *flags, "--limit", 1)
            self.assertEqual([(r["file_uri"], r["project_id"]) for r in hit["suggestions"]],
                             [(head["version_uri"] + "/record", project)])
            self.assertLess(steps, 40000, flags)

    def test_dense_task_streams_short_pages_across_both_roles(self):
        self.analyze()
        cards = []
        for i in range(64):
            flags = ("--task", "task:compare") if i % 2 == 0 else ()
            card = self.create(f"a-{i:03}", *flags)
            if i % 2 or i == 0:
                self.store.art("link", card["version_uri"], "--project", "search",
                               "--task", "task:compare", "--role", "used")
            cards.append(card)
        for refreshed in (False, True):
            if refreshed:
                self.analyze()
            after = None
            for card in cards[:3]:
                after = self.page(self.task, card, after)
                self.assertIsNotNone(after)
            self.page((*self.task, "--role", "used"), cards[0])
            self.page((*self.task, "--role", "produced"), cards[0])
