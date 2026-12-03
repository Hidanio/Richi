"""Project-wide material and task folders select versions independently of the card head."""

from contextlib import closing
import unittest
from unittest.mock import patch

from artifact_legacy_fixture import previous_artifact_layout
import test_artifact_storage
from richi import memory


class ArtifactCatalogViews(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()

    def create(self, identity):
        return self.store.art("put", self.store.metrics, "--id", identity, "--title", identity,
                              "--type", "note", "--project", "search", "--base", "0", "--request-id", identity)

    def test_used_material_stays_general_and_each_folder_opens_its_matching_version(self):
        store = self.store
        original_metrics = store.metrics.read_bytes()
        first = self.create("guide")
        store.art("link", first["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        store.metrics.write_bytes(b'{"p95_ms":12}\n')
        second = store.art("put", store.metrics, "--id", "guide", "--project", "search", "--task", "task:compare",
                           "--base", first["version_uid"], "--request-id", "second")
        store.art("link", second["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        general = store.run_cli("--project-path", store.root / "repo", "artifact", "list", "--general")["rows"]
        self.assertEqual(len(general), 1)
        self.assertEqual(general[0]["version"], 1)
        self.assertEqual(general[0]["project_id"], "search")
        self.assertNotIn("external_project", general[0])
        self.assertEqual(general[0]["matched_version_uri"], first["version_uri"])
        self.assertEqual(general[0]["latest_version_uri"], second["version_uri"])
        self.assertEqual(store.art("list", "--project", "search")["rows"][0]["version"], 2)

        hit, = store.art("suggest", "metr", "--project", "search", "--general")["suggestions"]
        self.assertEqual(hit["matched_version_uri"], first["version_uri"])
        self.assertEqual(hit["latest_version_uri"], second["version_uri"])
        self.assertEqual(hit["file_uri"], first["files"][0]["uri"])
        exported = store.root / "picked-metrics.json"
        store.art("export", hit["file_uri"], exported)
        self.assertEqual(exported.read_bytes(), original_metrics)

        flags = ("--project", "search", "--task", "task:compare")
        rows = store.art("list", *flags, "--all-versions")["rows"]
        self.assertEqual([(r["version"], r["roles"]) for r in rows], [(1, ["used"]), (2, ["produced", "used"])])
        rows = store.art("list", *flags, "--role", "produced")["rows"]
        self.assertEqual([r["roles"] for r in rows], [["produced", "used"]])

        self.assertEqual(store.art("list", "--project", "other", "--general")["rows"], [])
        store.art("link", "guide", "--project", "other")
        other = store.art("list", "--project", "other", "--general")["rows"]
        self.assertEqual([r["matched_version_uri"] for r in other], [second["version_uri"]])
        self.assertEqual(other[0]["project_id"], "other")
        self.assertTrue(other[0]["external_project"])
        self.assertNotIn("search", other[0].values())

    def test_corrected_uses_select_the_latest_active_version_roles_and_project(self):
        store = self.store
        first = store.publish()
        second = store.art("put", store.metrics, "--id", "bench", "--project", "search",
                           "--base", first["version_uid"], "--request-id", "second")
        task = ("--task", "task:compare")
        used = (*task, "--role", "used")
        local = ("--project", "search")
        store.sqlwrite("entry", dict(id="task:compare", kind="task", project_ids=["search", "other"],
                                     title="Compare", summary="Compare runs"))
        store.art("link", "bench", "--project", "other")
        for version, project in ((first, "other"), (first, "search"), (second, "search")):
            store.art("link", version["version_uri"], "--project", project, *used)
        tasks = store.art("show", first["version_uri"], *local, "--section", "tasks")
        observed = ("--expected-generation", tasks["generation"])

        def check(flags, versions):
            context = f"flags={flags}, expected versions={versions}"
            rows = store.art("list", *flags, "--all-versions")["rows"]
            self.assertEqual([r["version"] for r in rows], versions, context)
            self.assertEqual(store.art("list", *flags, "--all-versions", "--count")["count"], len(versions), context)
            self.assertEqual(store.art("list", *flags, "--count")["count"], int(bool(versions)), context)
            latest = store.art("list", *flags)["rows"]
            self.assertEqual([r["version"] for r in latest], versions[-1:], context)
            hits = store.art("suggest", "metrics", *flags)["suggestions"]
            self.assertEqual([r["version"] for r in hits], versions[-1:], context)
            if hits:
                self.assertEqual(hits[0]["matched_version_uri"], latest[0]["matched_version_uri"], context)
                self.assertEqual(hits[0]["project_id"], latest[0]["project_id"], context)
            return latest

        check((*used, *local), [1, 2])
        store.art("unlink", second["version_uri"], *local, *used, *observed,
                  "--expected-revision", 0, "--reason", "Wrong run")
        row, = check((*used, *local), [1])
        self.assertEqual((row["roles"], row["latest_version_uri"]), (["produced", "used"], second["version_uri"]))
        store.art("unlink", first["version_uri"], *local, *used, *observed,
                  "--expected-revision", 0, "--reason", "Wrong task")
        check((*used, *local), [])
        row, = check((*task, *local), [1])
        self.assertEqual(row["roles"], ["produced"])
        # The imported project still uses v1. The workspace role filter must
        # only project roles from projects where that selected role remains active.
        row, = check(used, [1])
        self.assertEqual((row["project_id"], row["roles"]), ("other", ["used"]))
        check((*local, "--general"), [2])
        store.art("reinstate", second["version_uri"], *local, *used, *observed,
                  "--expected-revision", 1, "--reason", "Verified second run")
        check((*used, *local), [2])
        check(used, [1, 2])

    def test_schema_six_lists_counts_and_suggests_original_roles_before_migration(self):
        store = self.store
        first = store.publish()
        store.art("link", first["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        with closing(memory.connect(store.db)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 6)
        for scope in ((), ("--project", "search")):
            flags = (*scope, "--task", "task:compare", "--role", "used")
            with self.subTest(scope=scope):
                for versions in ((), ("--all-versions",)):
                    row, = store.art("list", *versions, *flags)["rows"]
                    self.assertEqual((row["matched_version_uri"], row["roles"]),
                                     (first["version_uri"], ["produced", "used"]))
                    self.assertEqual(store.art("list", *versions, *flags, "--count")["count"], 1)
                hit, = store.art("suggest", "metrics", *flags)["suggestions"]
                self.assertEqual((hit["version"], hit["project_id"]), (1, "search"))
        self.assertEqual(store.art("list", "--general", "--project", "search")["rows"], [])
        with closing(memory.connect(store.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 6)

    def test_workspace_task_view_attributes_only_a_unique_matching_project(self):
        store = self.store
        first = self.create("guide")
        store.art("link", "guide", "--project", "other")
        store.sqlwrite("entry", dict(id="task:audit", kind="task", project_ids=["search", "other"],
                                     title="Audit", summary="Compare settings", knowledge_state="confirmed"))
        for project, expected in (("other", "other"), ("search", None)):
            store.art("link", first["version_uri"], "--project", project, "--task", "task:audit", "--role", "used")
            rows = store.art("list", "--task", "task:audit")["rows"]
            self.assertEqual([(r["project_id"], r["roles"]) for r in rows], [(expected, ["used"])])
            self.assertEqual(rows[0].get("external_project", False), expected == "other")

        command = ("show", first["version_uri"], "--section", "tasks")
        expected = [dict(project_id=project, task_id="task:audit", role="used", revision=0) for project in ("other", "search")]
        self.assertEqual(store.art(*command)["tasks"], expected)
        page = store.art(*command, "--limit", 1)
        self.assertEqual(page["tasks"], expected[:1])
        self.assertTrue(page["next_after"])
        following = store.art(*command, "--limit", 1, "--after", page["next_after"])
        self.assertEqual(following["tasks"], expected[1:])
        self.assertIsNone(following["next_after"])

    def test_role_filter_reports_all_task_roles_in_the_matching_projects(self):
        store = self.store
        task = "task:audit"
        store.sqlwrite("project", dict(id="third", name="Third"))
        store.sqlwrite("entry", dict(id=task, kind="task", project_ids=["search", "other", "third"],
                                     title="Audit", summary="Compare settings", knowledge_state="confirmed"))
        first = store.art("put", store.metrics, "--id", "guide", "--title", "Guide", "--type", "note",
                          "--project", "search", "--base", "0", "--request-id", "guide", "--task", task)
        uri = first["version_uri"]
        store.art("link", "guide", "--project", "other")
        store.art("link", uri, "--project", "other", "--task", task, "--role", "used")

        def check(flags, *matching_projects):
            with self.subTest(flags=flags, projects=matching_projects):
                row, = store.art("list", "--task", task, *flags)["rows"]
                self.assertEqual(row["matched_version_uri"], uri)
                expected_project = matching_projects[0] if len(matching_projects) == 1 else None
                self.assertEqual(row["project_id"], expected_project)
                roles = set()
                for project in matching_projects:
                    facts = store.art("show", uri, "--project", project, "--section", "tasks")["tasks"]
                    roles.update(fact["role"] for fact in facts if fact["task_id"] == task)
                self.assertEqual(row["roles"], sorted(roles))

        for role, project in (("produced", "search"), ("used", "other")):
            check(("--role", role), project)
            check(("--project", project, "--role", role), project)
            check(("--project", project), project)
        check((), "search", "other")

        store.art("link", "guide", "--project", "third")
        store.art("link", uri, "--project", "third", "--task", task, "--role", "used")
        check(("--role", "used"), "other", "third")

        store.art("link", uri, "--project", "search", "--task", task, "--role", "used")
        check(("--role", "produced"), "search")
        check(("--project", "search", "--role", "used"), "search")
        check(("--role", "used"), "other", "third", "search")

    def test_count_returns_all_matching_cards_or_versions_without_paging(self):
        store = self.store
        first = self.create("guide")
        store.art("link", first["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        second = store.art("put", store.metrics, "--id", "guide", "--project", "search", "--task", "task:compare",
                           "--base", first["version_uid"], "--request-id", "second")
        store.art("link", second["version_uri"], "--project", "search", "--task", "task:compare", "--role", "used")
        self.create("notes")
        store.publish()
        store.art("link", "guide", "--project", "other")
        metadata = store.art("list", "--id", "guide")["rows"][0]
        store.art("tag", "guide", "--add", "Trial", "--expected-updated-at", metadata["updated_at"])
        cases = [
            ((), 3, 4),
            (("--project", "search", "--general"), 2, 2),
            (("--project", "other", "--general"), 1, 2),
            (("--project", "other", "--task", "task:compare"), 0, 0),
            (("--project", "search", "--task", "task:compare"), 2, 3),
            (("--task", "task:compare", "--role", "used"), 1, 2),
            (("--project", "search", "--task", "task:compare", "--role", "produced", "--tag", "Trial"), 1, 1),
            (("--tag", "trial"), 0, 0),
            (("--type", "note"), 2, 3),
            (("--id", "notes"), 1, 1),
            (("--id", "notes", "--project", "other"), 0, 0),
            (("--id", "notes", "--project", "other", "--general"), 0, 0),
        ]
        for flags, cards, versions in cases:
            for mode, unit, expected in (((), "cards", cards), (("--all-versions",), "versions", versions)):
                with self.subTest(flags=flags, unit=unit):
                    count = store.art("list", "--count", "--limit", 1, *mode, *flags)
                    self.assertEqual(count, dict(status="ok", count=expected, unit=unit))
                    self.assertEqual(len(store.art("list", *mode, *flags)["rows"]), expected)
        cursor = store.art("list", "--limit", 1)["next_after"]
        store.assertCode("invalid_reference", store.art, "list", "--count", "--after", cursor)

    def test_show_scopes_task_links_and_continuations_for_a_project_without_a_repository(self):
        store = self.store
        version = store.publish()
        command = ("show", version["version_uri"], "--section", "tasks")
        store.sqlwrite("project", dict(id="analysis", name="Analysis"))
        store.assertCode("not_found", store.art, *command, "--project", "analysis")
        store.assertCode("invalid_reference", store.art, *command, "--project", "")
        store.art("link", "bench", "--project", "analysis")
        for task in ("task:first", "task:second"):
            store.sqlwrite("entry", dict(id=task, kind="task", project_ids=["analysis"],
                                         title=task, summary="Recheck measurements"))
            store.art("link", version["version_uri"], "--task", task, "--role", "used", "--project", "analysis")
        page = store.art(*command, "--project", "analysis", "--limit", 1)
        self.assertEqual(page["tasks"], [dict(project_id="analysis", task_id="task:first", role="used", revision=0)])
        next_page = ("--after", page["next_after"])
        self.assertEqual(store.art(*command, "--project", "analysis", *next_page)["tasks"],
                         [dict(project_id="analysis", task_id="task:second", role="used", revision=0)])
        store.assertCode("invalid_cursor", store.art, *command, "--project", "search", *next_page)
        store.assertCode("invalid_cursor", store.art, *command, *next_page)
        store.assertCode("project_mismatch", store.run_cli, "--project-path", store.root / "repo",
                         "artifact", *command, "--project", "analysis")
        file_uri = version["files"][0]["uri"]
        store.art("put", store.metrics, "--id", "report", "--type", "report", "--title", "Report",
                  "--base", "0", "--project", "search", "--request-id", "report", "--uses", "metrics.json", file_uri)
        self.assertEqual(len(store.art("show", file_uri, "--section", "incoming")["incoming"]), 1)
        incoming, _ = store.art("show", file_uri, "--project", "analysis")["read_more"]
        self.assertEqual(store.run_cli(*incoming["args"])["incoming"], [])

    def test_general_rejects_ambiguous_scopes_and_cursor_mixing(self):
        store = self.store
        self.create("first")
        self.create("second")
        for flags in ([], ["--project", "search", "--task", "task:compare"],
                      ["--project", "search", "--role", "used"]):
            with self.subTest(flags=flags):
                store.assertCode("invalid_reference", store.art, "list", "--general", *flags)
        page = store.art("list", "--project", "search", "--general", "--limit", 1)
        cursor = page["next_after"]
        self.assertTrue(cursor)
        store.assertCode("invalid_cursor", store.art, "list", "--project", "search", "--after", cursor)
        following = store.art("list", "--project", "search", "--general", "--after", cursor)
        self.assertEqual([r["artifact_id"] for r in following["rows"]], ["second"])

    def test_tag_cursor_only_continues_the_original_tag(self):
        store = self.store
        versions = {card: self.create(card) for card in ("a", "b", "c")}
        store.art("put", store.metrics, "--id", "c", "--project", "search", "--base", versions["c"]["version_uid"],
                  "--request-id", "c-v2")
        for card, tags in (("a", ["blue"]), ("b", ["red"]), ("c", ["red", "blue"])):
            revision = store.art("list", "--id", card)["rows"][0]["updated_at"]
            store.art("tag", card, "--expected-updated-at", revision,
                      *(arg for tag in tags for arg in ("--add", tag)))

        for mode, rest in (((), [("c", 2)]), (("--all-versions",), [("c", 1), ("c", 2)])):
            with self.subTest(mode=mode):
                command = ("list", "--limit", 1, *mode, "--tag")
                for tag, first, other in (("red", "b", "blue"), ("blue", "a", "red")):
                    page = store.art(*command, tag)
                    self.assertEqual([(r["artifact_id"], r["version"]) for r in page["rows"]], [(first, 1)])
                    self.assertTrue(page["has_more"])
                    cursor = page["next_after"]
                    following = store.art("list", *mode, "--tag", tag, "--after", cursor)
                    self.assertEqual([(r["artifact_id"], r["version"]) for r in following["rows"]], rest)
                    self.assertFalse(following["has_more"])
                    self.assertIsNone(following["next_after"])
                    store.assertCode("invalid_cursor", store.art, *command, other, "--after", cursor)

    def test_tag_filters_exact_full_values_including_tags_too_large_for_list(self):
        store = self.store
        self.create("first")
        self.create("second")
        before = store.art("list", "--id", "first")["rows"][0]
        self.assertEqual(before["tags"], [])
        long_tag = "x" * 1500
        tagged = store.art("tag", "first", "--expected-updated-at", before["updated_at"], "--add", long_tag,
                           "--add", "Index")
        self.assertIsNotNone(tagged)
        selected = store.art("list", "--general", "--project", "search", "--tag", "Index", "--max-chars", 2000)
        self.assertEqual([r["artifact_id"] for r in selected["rows"]], ["first"])
        row = selected["rows"][0]
        self.assertTrue(row["tags_truncated"])
        self.assertNotEqual(row["updated_at"], before["updated_at"])
        self.assertEqual(row["matched_version_uri"], before["matched_version_uri"])
        self.assertEqual(store.run_cli(*row["read_more"]["args"])["tags"], ["Index", long_tag])
        restored = store.art("list", "--tag", long_tag)["rows"][0]
        self.assertEqual((restored["artifact_id"], restored["tags"]), ("first", ["Index", long_tag]))
        self.assertEqual(store.art("list", "--tag", "index")["rows"], [])
        self.assertEqual(store.art("list", "--tag", "Index", "--project", "other")["rows"], [])

    def test_tagged_history_checks_metadata_before_reading_versions(self):
        store = self.store
        dense = self.create("a-dense")
        hit = self.create("z-hit")
        for receipt, tags in ((dense, [f"noise-{i:02}" for i in range(64)]), (hit, ["needle"])):
            card = receipt["artifact_id"]
            revision = store.art("list", "--id", card)["rows"][0]["updated_at"]
            store.art("tag", card, "--expected-updated-at", revision, *(arg for tag in tags for arg in ("--add", tag)))
        versions = [dense["version_uri"]]
        for i in range(64):
            dense = store.art("put", store.metrics, "--id", "a-dense", "--project", "search", "--base",
                              dense["version_uid"], "--request-id", f"dense-{i}")
            versions.append(dense["version_uri"])
        with closing(memory.connect(store.db)) as conn:
            conn.execute("ANALYZE")

        cases = [((), "needle", [hit["version_uri"]]),
                 (("--project", "search"), "needle", [hit["version_uri"]]),
                 (("--id", "z-hit"), "needle", [hit["version_uri"]]),
                 (("--id", "a-dense"), "needle", []),
                 (("--project", "other"), "needle", []),
                 (("--project", "search", "--type", "note"), "noise-63", versions[:32])]
        for scope, tag, expected in cases:
            with self.subTest(scope=scope, tag=tag):
                conn = memory.connect(store.db, readonly=True)
                conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
                # Reading a page fits; decoding the card's 64 tags for each version exceeds the budget.
                conn.set_progress_handler(lambda: 1, 6000)
                with patch.object(memory, "connect", return_value=conn):
                    page = store.art("list", "--all-versions", "--tag", tag,
                                     "--limit", 32, "--max-chars", 100000, *scope)
                self.assertEqual([row["matched_version_uri"] for row in page["rows"]], expected)
