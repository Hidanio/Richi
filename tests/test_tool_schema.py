"""Tool schema upgrades use disposable databases, including legacy indexes."""

from contextlib import closing, redirect_stderr
from pathlib import Path
import io
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

import ast
from cli_environment import cli_environment
import richi_bootstrap
from richi import graph, memory, search_index
from richi_launcher import installation


class ToolSchemaTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="richi-tool-schema-")
        self.addCleanup(self.temp.cleanup)
        self.db = Path(self.temp.name) / "legacy.sqlite3"
        self.conn = memory.connect(self.db, create=True)
        self.addCleanup(self.conn.close)

    def legacy(self, version=2, title_definition="title TEXT NOT NULL"):
        memory.execute_script(self.conn, (memory.BASE / "schema.sql").read_text())
        memory.execute_script(self.conn, memory.FTS_SQL)
        self.conn.execute("INSERT INTO metadata VALUES ('search_backend', 'fts5')")
        if version >= 2:
            legacy_sql = (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", "")
            if version == 2:
                legacy_sql = legacy_sql.replace(", 'tool'", "")
            memory.execute_script(self.conn, legacy_sql.replace("title TEXT NOT NULL", title_definition, 1))
        if version >= 4:
            memory.execute_script(self.conn, (memory.BASE / "tracker_schema.sql").read_text())
        if version >= 5:
            memory.execute_script(self.conn, (memory.BASE / "board_schema.sql").read_text())
            graph.index_tracker_sources(self.conn)
        self.conn.execute("PRAGMA user_version = " + str(version))
        with memory.transaction(self.conn):
            memory.project_put(self.conn, {"id": "demo", "name": "Demo"})
            memory.entry_put(self.conn, {"id": "task:demo", "kind": "task", "title": "Check formatting",
                "summary": "Synthetic task", "project_ids": ["demo"], "knowledge_state": "confirmed"})

    @staticmethod
    def entity(**changes):
        return dict({"id": "tool:lint", "kind": "tool", "title": "Lint Demo",
                     "summary": "Checks synthetic sources", "knowledge_state": "confirmed",
                     "sources": [{"reference": "test://lint"}], "expected_updated_at": None}, **changes)

    def put_entity(self, **changes):
        with memory.transaction(self.conn):
            return graph.put(self.conn, self.entity(**changes), "entity", memory)

    def backups(self):
        folder = self.db.parent / "backups"
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def unchanged_at_schema_2(self, before):
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_new_store_supports_tool_with_graph_and_immutable_history(self):
        self.assertEqual(memory.initialize(self.conn, self.db)["schema_version"], memory.SCHEMA)
        self.put_entity()
        record = graph.get(self.conn, "entity", "tool:lint", memory)
        self.assertEqual(record["kind"], "tool")
        self.assertEqual(record["history"][0]["after"]["kind"], "tool")
        self.assertEqual(self.conn.execute("SELECT ref FROM graph_nodes").fetchone()[0], "entity:tool:lint")
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute("UPDATE entity_history SET changed_at = 'changed'")

    def test_old_store_reads_and_old_writes_do_not_implicitly_migrate(self):
        self.legacy()
        self.put_entity(id="concept:lint", kind="concept")
        before = list(self.conn.iterdump())
        self.assertEqual(memory.backend(self.conn), "fts5")
        graph.require_v2(self.conn, memory)
        self.assertEqual(graph.get(self.conn, "entity", "concept:lint", memory)["kind"], "concept")
        with self.assertRaisesRegex(memory.MemoryError, "schema 3.*migrate"):
            self.put_entity()
        with self.assertRaisesRegex(memory.MemoryError, "explicit migrate"):
            memory.initialize(self.conn, self.db)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 2)

    def test_v2_migration_preserves_rows_histories_custom_objects_and_search_index(self):
        self.legacy()
        self.put_entity(id="concept:lint", kind="concept")
        initial = graph.get(self.conn, "entity", "concept:lint", memory, history=False)
        self.put_entity(id="concept:lint", kind="concept", summary="New stable explanation",
                        expected_updated_at=initial["updated_at"])
        with memory.transaction(self.conn):
            graph.put(self.conn, {"id": "used", "kind": "uses", "from_ref": "entry:task:demo",
                "to_ref": "entity:concept:lint", "knowledge_state": "confirmed",
                "sources": [{"reference": "test://run"}]}, "edge", memory)
            search_index.build(self.conn, memory)
        self.conn.execute("CREATE INDEX custom_entity_title ON entities(title)")
        self.conn.execute("CREATE TRIGGER custom_entity_guard BEFORE UPDATE ON entities WHEN new.title = '' BEGIN SELECT RAISE(ABORT, 'empty title'); END")
        tables = [row[0] for row in self.conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
        before = {name: self.conn.execute('SELECT * FROM "' + name + '"').fetchall() for name in tables}
        history = graph.get(self.conn, "entity", "concept:lint", memory)
        index_status = search_index.status(self.conn)
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["from_version"], 2)
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "existing")
        after = {name: self.conn.execute('SELECT * FROM "' + name + '"').fetchall() for name in tables}
        after["metadata"] = [r for r in after["metadata"] if r[0] not in {"artifact_store_uuid","artifact_generation"}]
        self.assertEqual(before, after)
        self.assertEqual(graph.get(self.conn, "entity", "concept:lint", memory), history)
        self.assertEqual(search_index.status(self.conn), index_status)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.put_entity()
        self.assertEqual(search_index.status(self.conn)["dirty"]["entity"], 0)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM graph_nodes WHERE ref = 'entity:tool:lint'").fetchone()[0], 1)
        self.assertTrue(self.conn.execute("SELECT sql FROM sqlite_master WHERE name = 'custom_entity_title'").fetchone())
        with self.assertRaisesRegex(sqlite3.IntegrityError, "empty title"):
            self.conn.execute("UPDATE entities SET title = '' WHERE id = 'tool:lint'")
        with self.assertRaisesRegex(memory.MemoryError, "update conflict"):
            self.put_entity(id="concept:lint", kind="concept", expected_updated_at=initial["updated_at"])

    def test_migration_preserves_external_entity_references_and_connection_rename_mode(self):
        self.legacy(version=4)
        self.put_entity(id="concept:lint", kind="concept")
        self.conn.execute("CREATE VIEW entity_titles AS SELECT title FROM entities")
        self.conn.execute("CREATE TABLE observed_titles(title TEXT)")
        self.conn.execute("""CREATE TRIGGER observe_entity_titles AFTER INSERT ON projects
                             BEGIN INSERT INTO observed_titles SELECT title FROM entities; END""")
        for original_mode in (0, 1):
            with self.subTest(legacy_alter_table=original_mode):
                path = self.db.with_name("rename-%s.sqlite3" % original_mode)
                with closing(memory.connect(path, create=True)) as conn:
                    self.conn.backup(conn)
                    conn.execute("PRAGMA legacy_alter_table = " + str(original_mode))
                    def refuse_rename(action, *args):
                        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_ALTER_TABLE else sqlite3.SQLITE_OK
                    conn.set_authorizer(refuse_rename)
                    with self.assertRaisesRegex(memory.MemoryError, "rolled back"):
                        graph.migrate(conn, path, memory)
                    conn.set_authorizer(lambda *args: sqlite3.SQLITE_OK)
                    self.assertEqual(conn.execute("PRAGMA legacy_alter_table").fetchone()[0], original_mode)
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)
                    self.assertEqual(conn.execute("SELECT title FROM entity_titles").fetchone()[0], "Lint Demo")
                    self.assertEqual(graph.migrate(conn, path, memory)["status"], "migrated")
                    self.assertEqual(conn.execute("PRAGMA legacy_alter_table").fetchone()[0], original_mode)
                    self.assertEqual(conn.execute("SELECT title FROM entity_titles").fetchone()[0], "Lint Demo")
                    memory.project_put(conn, {"id": "observer", "name": "Observer"})
                    self.assertEqual(conn.execute("SELECT title FROM observed_titles").fetchone()[0], "Lint Demo")

    def test_failed_rebuild_rolls_back_schema_data_and_foreign_keys(self):
        self.legacy()
        self.put_entity(id="concept:lint", kind="concept")
        before = list(self.conn.iterdump())
        migrate = graph._migrate_entities_v3
        def fail_after_rebuild(conn, api):
            migrate(conn, api)
            raise RuntimeError("synthetic interruption")
        with mock.patch.object(graph, "_migrate_entities_v3", side_effect=fail_after_rebuild):
            with self.assertRaisesRegex(RuntimeError, "synthetic interruption"):
                graph.migrate(self.conn, self.db, memory)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(self.conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)

    def test_migration_preserves_user_triggers_on_the_graph_links_view(self):
        self.legacy(version=4)
        self.conn.execute("CREATE TABLE observed_links(id TEXT)")
        self.conn.execute("""CREATE TRIGGER record_insert INSTEAD OF INSERT ON graph_links
                             BEGIN INSERT INTO observed_links VALUES (NEW.id); END""")
        self.conn.execute("""CREATE TRIGGER reject_update INSTEAD OF UPDATE ON graph_links
                             BEGIN SELECT RAISE(ABORT, 'explicit update required'); END""")
        def definitions():
            return list(self.conn.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                                          "AND tbl_name='graph_links' ORDER BY name"))
        original = definitions()
        self.conn.execute("INSERT INTO graph_links(id) VALUES ('before')")
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "migrated")
        self.assertEqual(definitions(), original)
        self.conn.execute("INSERT INTO graph_links(id) VALUES ('after')")
        self.assertEqual([r[0] for r in self.conn.execute("SELECT id FROM observed_links ORDER BY rowid")],
                         ["before", "after"])
        with self.assertRaisesRegex(sqlite3.IntegrityError, "explicit update required"):
            self.conn.execute("UPDATE graph_links SET kind='other'")

    def test_v5_rebuild_preserves_triggers_declared_on_mixed_case_entities(self):
        self.legacy(version=5)
        self.conn.execute("CREATE TABLE observed_entities(id, observer)")
        for observer in ("z_first", "a_second"):
            self.conn.execute('CREATE TRIGGER ' + observer + ' AFTER INSERT ON "EnTiTiEs" '
                              "BEGIN INSERT INTO observed_entities VALUES (NEW.id, '" + observer + "'); END")
        self.put_entity(id="before")
        def observed(identity):
            return [row[0] for row in self.conn.execute(
                "SELECT observer FROM observed_entities WHERE id=? ORDER BY rowid", (identity,))]
        before = observed("before")
        self.assertCountEqual(before, ["z_first", "a_second"])
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "migrated")
        self.put_entity(id="after")
        self.assertEqual(observed("after"), before)

    def test_v1_preserves_trigger_sharing_the_new_graph_view_name(self):
        self.legacy(version=1)
        self.conn.execute("CREATE TABLE observed_projects(id)")
        self.conn.execute("""CREATE TRIGGER graph_links AFTER INSERT ON projects
                             BEGIN INSERT INTO observed_projects VALUES (NEW.id); END""")
        memory.project_put(self.conn, {"id": "before", "name": "Before"})
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["from_version"], 1)
        memory.project_put(self.conn, {"id": "after", "name": "After"})
        self.assertEqual([r[0] for r in self.conn.execute("SELECT id FROM observed_projects ORDER BY rowid")],
                         ["before", "after"])
        self.assertEqual(self.conn.execute("SELECT to_ref FROM graph_links").fetchone()[0], "project:demo")
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "existing")

    def test_migration_preserves_named_quoted_view_sql_and_its_trigger(self):
        self.legacy(version=5)
        self.conn.execute("DROP VIEW graph_links")
        self.conn.execute("CREATE TABLE observed_links(id)")
        for index, name in enumerate(('[GrApH_LiNkS]', '"GRAPH_LINKS"', "'Graph_Links'", '`graph_links`')):
            with self.subTest(name=name):
                path = self.db.with_name("quoted-%s.sqlite3" % index)
                with closing(memory.connect(path, create=True)) as conn:
                    self.conn.backup(conn)
                    conn.execute("CREATE VIEW IF NOT EXISTS main." + name + """ /* VIEW graph_links */
                        (id,native_id,from_ref,to_ref,kind,knowledge_state,origin) AS
                        SELECT 'edge:demo','demo','entry:task:demo','project:demo','uses','confirmed','VIEW graph_links'""")
                    conn.execute("""CREATE TRIGGER record_insert INSTEAD OF INSERT ON "Graph_Links"
                                    BEGIN INSERT INTO observed_links VALUES (NEW.id); END""")
                    before = tuple(conn.execute("SELECT * FROM graph_links").fetchone())
                    self.assertEqual(graph.migrate(conn, path, memory)["status"], "migrated")
                    for view in ("artifact_legacy_links", "graph_links"):
                        self.assertEqual(tuple(conn.execute("SELECT * FROM " + view).fetchone()), before)
                    conn.execute("INSERT INTO graph_links(id) VALUES ('after')")
                    self.assertEqual(conn.execute("SELECT id FROM observed_links").fetchone()[0], "after")

    def test_v5_refuses_extended_or_reordered_actual_graph_view_columns(self):
        self.legacy(version=5)
        self.conn.execute("DROP VIEW graph_links")
        for name, fields in (("extended", "id,native_id,from_ref,to_ref,kind,knowledge_state,origin,extra"),
                             ("reordered", "id,native_id,to_ref,from_ref,kind,knowledge_state,origin")):
            with self.subTest(name=name):
                path = self.db.with_name(name + ".sqlite3")
                with closing(memory.connect(path, create=True)) as conn:
                    self.conn.backup(conn)
                    conn.execute("CREATE TABLE owner_links(" + fields + ")")
                    conn.execute("CREATE VIEW graph_links AS SELECT * FROM owner_links")
                    conn.execute("""CREATE TRIGGER record_insert INSTEAD OF INSERT ON graph_links
                                    BEGIN INSERT INTO owner_links(id) VALUES (NEW.id); END""")
                    conn.execute("INSERT INTO graph_links(id) VALUES ('before')")
                    with self.assertRaisesRegex(memory.MemoryError, "Unexpected columns in graph_links"):
                        graph.migrate(conn, path, memory)
                    copy, = path.parent.glob("backups/" + name + "-schema5-*.sqlite3")
                    with closing(memory.connect(copy, readonly=True)) as saved:
                        self.assertEqual(list(conn.iterdump()), list(saved.iterdump()))
                    self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
                    conn.execute("INSERT INTO graph_links(id) VALUES ('after')")
                    self.assertEqual([row[0] for row in conn.execute("SELECT id FROM graph_links ORDER BY id")],
                                     ["after", "before"])

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 31), "SQLite lacks trusted_schema")
    def test_migration_refuses_graph_view_that_a_bundle_cannot_read(self):
        self.legacy(version=5)
        conn = self.conn
        canonical = conn.execute("SELECT sql FROM sqlite_master WHERE type='view' AND name='graph_links'").fetchone()[0]
        conn.execute("DROP VIEW graph_links")
        conn.execute(canonical.replace("CREATE VIEW graph_links", "CREATE VIEW owner_links", 1))
        conn.execute("""CREATE VIEW graph_links AS SELECT * FROM owner_links WHERE native_id IN
                        (SELECT id FROM entries_fts WHERE entries_fts MATCH 'formatting')""")
        select = "SELECT native_id FROM graph_links"
        self.assertEqual([row[0] for row in conn.execute(select)], ["task:demo"])
        with self.assertRaisesRegex(memory.MemoryError, "artifact backup.*unsafe use"):
            graph.migrate(conn, self.db, memory)
        self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 5)
        self.assertEqual(conn.execute("PRAGMA trusted_schema").fetchone()[0], 1)
        self.assertEqual([row[0] for row in conn.execute(select)], ["task:demo"])
        backup, = self.backups()
        with closing(sqlite3.connect(backup)) as saved:
            self.assertEqual(saved.execute(select).fetchall(), [("task:demo",)])

        conn.execute("DROP VIEW graph_links")
        conn.execute(canonical)
        self.assertEqual(graph.migrate(conn, self.db, memory)["status"], "migrated")
        self.assertEqual([row[0] for row in conn.execute(select)], ["task:demo"])

    def test_graph_edge_budget_counts_distinct_ids_in_owner_view(self):
        self.legacy(5)
        conn = self.conn
        canonical = conn.execute("SELECT sql FROM sqlite_master WHERE name='graph_links'").fetchone()[0]
        conn.execute("DROP VIEW graph_links")
        conn.execute(canonical.replace("CREATE VIEW graph_links", "CREATE VIEW owner_links", 1))
        conn.execute("CREATE TABLE review_labels(entry_id, label)")
        conn.executemany("INSERT INTO review_labels VALUES ('task:demo', ?)", [("checked",), ("accepted",)])
        conn.execute("""CREATE VIEW graph_links AS SELECT l.* FROM owner_links l
                        JOIN review_labels r ON r.entry_id = l.native_id""")
        parser = memory.parser()
        for schema in (5, 6):
            if schema == 6:
                graph.migrate(conn, self.db, memory)
            for args in (["graph", "export"], ["graph", "neighbors", "entry:task:demo", "--view", "compact"]):
                for cap in (1, 2):
                    with self.subTest(schema=schema, args=args, cap=cap), mock.patch.object(graph, "MAX_EDGES", cap):
                        result = graph.export(conn, parser.parse_args(args), memory)
                        self.assertEqual([edge["id"] for edge in result["edges"]], ["membership:9:task:demo:demo"])
                        self.assertFalse(result["limits"]["edges_truncated"])

    def test_artifact_draft_requires_ordered_graph_views_and_keeps_its_public_project_id(self):
        memory.initialize(self.conn, self.db)
        for table in ("tracker_board", "tracker_receipts", "tracker_links", "tracker_items"):
            self.conn.execute("DROP TABLE " + table)
        self.conn.execute("PRAGMA user_version=4")
        self.conn.execute("DROP VIEW graph_links")
        self.conn.execute("""CREATE VIEW graph_links AS
            SELECT id,native_id,to_ref,from_ref,kind,knowledge_state,origin FROM artifact_legacy_links""")
        with self.assertRaisesRegex(memory.MemoryError, "Unexpected columns in graph_links"):
            graph.migrate(self.conn, self.db, memory)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertIsNone(self.conn.execute("SELECT name FROM sqlite_master WHERE name='tracker_items'").fetchone())
        self.conn.execute("DROP VIEW graph_links")
        self.conn.execute("""CREATE VIEW graph_links AS
            SELECT *,NULL AS project_id FROM artifact_legacy_links UNION ALL
            SELECT id,id,from_ref,to_ref,kind,knowledge_state,origin,project_id FROM artifact_projected_links""")
        self.conn.execute("CREATE VIEW stored_projects AS SELECT project_id FROM graph_links")
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["from_version"], 4)
        self.assertEqual(self.conn.execute("SELECT project_id FROM stored_projects").fetchall(), [])
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "existing")

    def test_migration_keeps_positional_graph_consumers_working(self):
        self.legacy(version=5)
        self.conn.execute("CREATE VIEW named_links(a,b,c,d,e,f,g) AS SELECT * FROM graph_links")
        self.conn.execute("CREATE TABLE audit AS SELECT * FROM graph_links WHERE 0")
        self.conn.execute("""CREATE TRIGGER audit_project AFTER INSERT ON projects
                             BEGIN INSERT INTO audit SELECT * FROM graph_links; END""")
        before = list(map(tuple, self.conn.execute("SELECT * FROM named_links ORDER BY a")))
        self.assertTrue(before)
        for phase in ("before", "after"):
            if phase == "after":
                self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "migrated")
            with memory.transaction(self.conn):
                memory.project_put(self.conn, {"id": phase, "name": phase})
            self.assertEqual(list(map(tuple, self.conn.execute("SELECT * FROM named_links ORDER BY a"))), before)
            self.assertEqual(list(map(tuple, self.conn.execute("SELECT * FROM audit ORDER BY id"))), before)
            self.conn.execute("DELETE FROM audit")

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 31), "SQLite lacks generated columns")
    def test_migration_preserves_generated_columns_and_dependent_view_on_refusal(self):
        self.legacy(version=5)
        for storage in ("VIRTUAL", "STORED"):
            self.conn.execute("ALTER TABLE entities ADD COLUMN title_" + storage +
                              " TEXT GENERATED ALWAYS AS (lower(title)) " + storage)
        self.put_entity()
        self.conn.execute("CREATE VIEW folded AS SELECT title_virtual, title_stored FROM entities")

        with self.assertRaisesRegex(memory.MemoryError, "entities columns"):
            graph.migrate(self.conn, self.db, memory)
        copy, = self.backups()
        with closing(sqlite3.connect(str(copy))) as saved:
            for database in (self.conn, saved):
                self.assertEqual(database.execute("PRAGMA user_version").fetchone()[0], 5)
                self.assertEqual(tuple(database.execute("SELECT * FROM folded").fetchone()),
                                 ("lint demo", "lint demo"))

    def test_migration_refuses_to_drop_owner_constraints_with_unchanged_columns(self):
        self.legacy(version=5, title_definition="title TEXT NOT NULL DEFAULT 'demo' UNIQUE CHECK(length(title)>2)")
        self.put_entity()
        self.put_entity(id="tool:build", title="Build")
        with self.assertRaisesRegex(memory.MemoryError, "entities table definition"):
            graph.migrate(self.conn, self.db, memory)
        copy, = self.backups()
        with closing(sqlite3.connect(str(copy))) as saved:
            for database in (self.conn, saved):
                self.assertEqual(database.execute("PRAGMA user_version").fetchone()[0], 5)
                columns = {row[1]: row[4] for row in database.execute("PRAGMA table_info(entities)")}
                self.assertEqual(columns["title"], "'demo'")
                for invalid in ("x", "Build"):
                    with self.assertRaises(sqlite3.IntegrityError):
                        database.execute("UPDATE entities SET title=? WHERE id='tool:lint'", (invalid,))

    def test_v1_upgrades_directly_to_current_schema_and_allows_tool(self):
        self.legacy(version=1)
        result = graph.migrate(self.conn, self.db, memory)
        self.assertEqual(result, {"status": "migrated", "from_version": 1, "schema_version": memory.SCHEMA, "database": str(self.db),
                                  "backup": result["backup"]})
        self.assertRegex(Path(result["backup"]).name, r"^legacy-schema1-")
        self.put_entity()
        self.assertEqual(self.conn.execute("SELECT count(*) FROM graph_nodes").fetchone()[0], 3)

    def test_migration_backs_up_the_old_store_first(self):
        self.legacy()
        self.put_entity(id="concept:lint", kind="concept")
        before = list(self.conn.iterdump())
        copy = Path(graph.migrate(self.conn, self.db, memory)["backup"])
        self.assertEqual(self.backups(), [copy])

        self.assertRegex(copy.name, r"^legacy-schema2-\d{8}T\d{12}Z\.sqlite3$")
        self.assertEqual(copy.stat().st_mode & 0o777, 0o600)
        with closing(sqlite3.connect(str(copy))) as saved:
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(list(saved.iterdump()), before)
        self.assertEqual(self.conn.execute("PRAGMA user_version").fetchone()[0], memory.SCHEMA)
        # A current store is left alone: no second copy.
        self.assertEqual(graph.migrate(self.conn, self.db, memory),
                         {"status": "existing", "schema_version": memory.SCHEMA, "database": str(self.db)})
        self.assertEqual(self.backups(), [copy])

    def test_schema_three_adds_an_empty_tracker_preserving_canonical_cards(self):
        self.legacy(version=3)
        self.put_entity()
        task = memory.entry_get(self.conn, "task:demo", history=True)
        tool = graph.get(self.conn, "entity", "tool:lint", memory)
        before = list(self.conn.execute("SELECT * FROM graph_links ORDER BY id"))
        with self.assertRaisesRegex(memory.MemoryError, "explicit migrate"):
            memory.initialize(self.conn, self.db)
        result = graph.migrate(self.conn, self.db, memory)
        self.assertEqual((result["from_version"], result["schema_version"]), (3, memory.SCHEMA))
        with closing(memory.connect(Path(result["backup"]), readonly=True)) as saved:
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertIsNone(saved.execute("SELECT name FROM sqlite_master WHERE name='tracker_items'").fetchone())
        with closing(memory.connect(self.db)) as upgraded:
            self.assertEqual(memory.entry_get(upgraded, "task:demo", history=True), task)
            self.assertEqual(graph.get(upgraded, "entity", "tool:lint", memory), tool)
            self.assertEqual(list(upgraded.execute("SELECT id,native_id,from_ref,to_ref,kind,knowledge_state,origin FROM graph_links ORDER BY id")), before)
            self.assertEqual(upgraded.execute("SELECT count(*) FROM tracker_items").fetchone()[0], 0)
            self.assertEqual(upgraded.execute("SELECT count(*) FROM tracker_receipts").fetchone()[0], 0)

    def test_populated_tracker_v4_upgrade_keeps_receipts_sources_and_empty_board(self):
        from richi import tracker
        self.legacy(version=4)
        with memory.transaction(self.conn):
            idea = tracker.command(self.conn, "capture", {"project": "demo", "text": "Compare reports",
                                   "source": "entry:task:demo", "request_id": "capture"})
            promote = {"project": "demo", "todo_id": idea["id"], "request_id": "promote", "outcome": "Save comparison"}
            task = tracker.command(self.conn, "promote", promote)
        tables = ("tracker_items", "tracker_links", "tracker_receipts", "graph_edges", "entry_history")
        def contents(conn):
            return [list(conn.execute("SELECT * FROM " + table + " ORDER BY rowid")) for table in tables]
        before = contents(self.conn)
        result = graph.migrate(self.conn, self.db, memory)
        self.assertEqual((result["from_version"], result["schema_version"]), (4, memory.SCHEMA))
        self.assertIn(graph.TRACKER_SOURCE_INDEX, [row["name"] for row in self.conn.execute("PRAGMA index_list(tracker_items)")])
        with closing(memory.connect(Path(result["backup"]), readonly=True)) as saved:
            self.assertEqual(contents(saved), before)
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertEqual(contents(self.conn), before)
        self.assertEqual(self.conn.execute("SELECT count(*) FROM tracker_board").fetchone()[0], 0)
        with memory.transaction(self.conn):
            self.assertEqual(tracker.command(self.conn, "promote", promote), task)

    def test_existing_v5_adds_sticker_index_once_on_explicit_migration(self):
        from richi import tracker
        self.legacy(version=4)
        memory.execute_script(self.conn, (memory.BASE / "board_schema.sql").read_text())
        self.conn.execute("PRAGMA user_version=5")
        with memory.transaction(self.conn):
            task = tracker.command(self.conn, "add", dict(project="demo", request_id="task", text="Task", outcome="Done"))
            tracker.command(self.conn, "plan", dict(project="demo", request_id="plan", task_id=task["id"]))
            claim = dict(project="demo", request_id="claim", task_id=task["id"], actor="chat:owner", revision=1)
            receipt = tracker.command(self.conn, "claim", claim)
        before = list(self.conn.iterdump())
        with self.assertRaisesRegex(memory.MemoryError, "explicit migrate"):
            memory.initialize(self.conn, self.db)
        self.assertEqual(list(self.conn.iterdump()), before)
        result = graph.migrate(self.conn, self.db, memory)
        self.assertEqual((result["status"], result["from_version"], result["schema_version"]), ("migrated", 5, memory.SCHEMA))
        backup = Path(result["backup"])
        with closing(sqlite3.connect(backup.as_uri() + "?mode=ro&immutable=1", uri=True)) as saved:
            self.assertEqual(list(saved.iterdump()), before)
        # Schema 6 adds the artifact catalog and expands the entity-kind constraint.
        # The existing tracker rows and board assignments must survive byte for byte.
        after = list(self.conn.iterdump())
        tracker_rows = lambda dump: [line for line in dump if line.startswith('INSERT INTO "tracker_')]
        self.assertEqual(tracker_rows(after), tracker_rows(before))
        self.assertTrue(any(graph.TRACKER_SOURCE_INDEX in line for line in after))
        self.assertTrue(graph.has_artifacts(self.conn))
        with memory.transaction(self.conn):
            self.assertEqual(tracker.command(self.conn, "claim", claim), receipt)
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "existing")
        self.assertEqual(self.backups(), [backup])

    def test_foreign_schema_four_refused_before_writes_or_backup(self):
        self.legacy(version=3)
        self.conn.execute("CREATE TABLE artifact_catalog (id TEXT PRIMARY KEY)")
        self.conn.execute("PRAGMA user_version=4")
        before = list(self.conn.iterdump())
        for operation in (lambda: memory.backend(self.conn), lambda: memory.initialize(self.conn, self.db),
                          lambda: graph.migrate(self.conn, self.db, memory)):
            with self.assertRaisesRegex(memory.MemoryError, "Unrecognized schema 4"):
                operation()
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.backups(), [])

    def test_conflicting_tracker_index_is_preserved_and_refused_before_backup(self):
        memory.initialize(self.conn, self.db)
        name = graph.TRACKER_SOURCE_INDEX
        self.conn.execute("DROP INDEX " + name)
        definitions = ("ON entries(title)", "ON tracker_items(role)",
                       "ON tracker_items(source_ref, project_id) WHERE role='task'")
        for definition in definitions:
            with self.subTest(definition=definition):
                self.conn.execute("CREATE INDEX " + name + " " + definition)
                before = list(self.conn.iterdump())
                with self.assertRaisesRegex(memory.MemoryError, "used by a different schema object"):
                    graph.migrate(self.conn, self.db, memory)
                self.assertEqual(list(self.conn.iterdump()), before)
                self.assertEqual(self.backups(), [])
                self.conn.execute("DROP INDEX " + name)

    def test_equivalent_sticker_index_is_current_without_integrity_scan(self):
        memory.initialize(self.conn, self.db)
        self.conn.execute("DROP INDEX " + graph.TRACKER_SOURCE_INDEX)
        self.conn.execute('''CREATE INDEX "TRACKER_ITEMS_SOURCE" ON "tracker_items" ("source_ref" COLLATE binary, "project_id")
                             WHERE "source_ref" IS NOT NULL AND "role" = 'todo' ''')
        statements = []
        self.conn.set_trace_callback(statements.append)
        try:
            result = graph.migrate(self.conn, self.db, memory)
        finally:
            self.conn.set_trace_callback(None)
        self.assertEqual(result["status"], "existing")
        self.assertFalse(any("integrity_check" in s.lower() for s in statements), statements)
        self.assertEqual(self.backups(), [])

    def test_unrecognized_store_with_same_schema_number_is_left_alone(self):
        self.legacy(version=2)
        self.conn.execute("PRAGMA user_version=3")
        before = list(self.conn.iterdump())
        with self.assertRaisesRegex(memory.MemoryError, "Unrecognized schema 3"):
            graph.migrate(self.conn, self.db, memory)
        self.assertEqual(list(self.conn.iterdump()), before)
        self.assertEqual(self.backups(), [])

    def test_tracker_membership_and_origin_survive_generic_entry_updates(self):
        from richi import tracker
        self.legacy(version=3)
        graph.migrate(self.conn, self.db, memory)
        with memory.transaction(self.conn):
            receipt = tracker.command(self.conn, "capture", {"project": "demo", "text": "Check this graph",
                                      "source": "entry:task:demo", "request_id": "capture-1"})
        card = memory.entry_record(self.conn, receipt["todo_id"])
        payload = {k: v for k, v in card.items() if k not in ("created_at", "updated_at")}
        payload["expected_updated_at"] = card["updated_at"]
        for changes in ({"kind": "task"}, {"project_ids": []}, {"sources": []}):
            with self.assertRaisesRegex(memory.MemoryError, "must retain"), memory.transaction(self.conn):
                memory.entry_put(self.conn, dict(payload, **changes))
        with memory.transaction(self.conn):
            memory.entry_put(self.conn, dict(payload, title="Updated wording",
                             sources=payload["sources"] + [{"reference": "https://example.test/result"}]))
        self.assertEqual(memory.entry_record(self.conn, card["id"])["title"], "Updated wording")

    def test_refused_store_is_not_copied(self):
        self.legacy()
        self.conn.execute("PRAGMA user_version = 9")
        with self.assertRaisesRegex(memory.MemoryError, "unknown schema version"):
            graph.migrate(self.conn, self.db, memory)
        self.conn.execute("PRAGMA user_version = 2")
        self.conn.execute("DROP TABLE edge_history")
        with self.assertRaisesRegex(memory.MemoryError, "missing required tables"):
            graph.migrate(self.conn, self.db, memory)
        self.assertEqual(self.backups(), [])

    def test_migration_does_not_start_without_a_copy(self):
        self.legacy()
        (self.db.parent / "backups").write_text("not a directory", encoding="utf-8")
        before = list(self.conn.iterdump())
        with self.assertRaisesRegex(memory.MemoryError, "migration did not start and nothing changed"):
            graph.migrate(self.conn, self.db, memory)
        self.unchanged_at_schema_2(before)

    def test_failed_migration_keeps_the_store_and_names_the_copy(self):
        self.legacy()
        before = list(self.conn.iterdump())
        with mock.patch.object(graph, "_migrate_entities_v3", side_effect=sqlite3.OperationalError("synthetic failure")):
            with self.assertRaisesRegex(memory.MemoryError, "store is unchanged and its backup is retained at") as caught:
                graph.migrate(self.conn, self.db, memory)
        (copy,) = self.backups()
        self.assertIn(str(copy) + ": synthetic failure", str(caught.exception))
        self.unchanged_at_schema_2(before)
        with closing(sqlite3.connect(str(copy))) as saved:
            self.assertEqual(list(saved.iterdump()), before)

    def test_commit_blocked_by_reader_reports_busy_and_keeps_backup(self):
        self.legacy()
        real_connect = memory.connect

        def connect_without_wait(path, **kwargs):
            return real_connect(path, timeout=0, **kwargs)

        with closing(real_connect(self.db)) as reader, memory.transaction(reader, write=False):
            reader.execute("SELECT id FROM projects").fetchall()
            error = io.StringIO()
            with mock.patch.object(memory, "connect", connect_without_wait), redirect_stderr(error), \
                    mock.patch.dict(os.environ, cli_environment(self.db.parent), clear=True):
                self.assertEqual(memory.main(["--db", str(self.db), "migrate"]), 1)
            result = json.loads(error.getvalue())
            self.assertEqual(result.get("code"), "busy", result)
            backup, = self.backups()
            self.assertIn(str(backup), result["error"])
            self.assertEqual(reader.execute("PRAGMA user_version").fetchone()[0], 2)
        self.assertEqual(graph.migrate(self.conn, self.db, memory)["status"], "migrated")

    def test_long_database_name_still_gets_a_restorable_pre_migration_copy(self):
        self.legacy()
        self.conn.close()
        long_path = self.db.with_name("x" * 225 + ".sqlite3")
        self.db.rename(long_path)
        with closing(memory.connect(long_path)) as source:
            result = graph.migrate(source, long_path, memory)
        self.assertEqual(result["status"], "migrated")
        copy = Path(result["backup"])
        self.assertIn("-schema2-", copy.name)
        with closing(memory.connect(copy, readonly=True)) as saved:
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(saved.execute("SELECT id FROM projects").fetchone()[0], "demo")

    def check_migration_snapshot(self, journal):
        self.conn.execute("PRAGMA journal_mode = " + journal)
        self.legacy()
        make_copy = memory.backup

        def try_competing_writes(reader, database, output, label):
            result = make_copy(reader, database, output, label=label)
            with closing(memory.connect(self.db, timeout=0)) as other:
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("INSERT INTO metadata VALUES ('concurrent', 'write')")
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    graph.migrate(other, self.db, memory)
            return result

        with mock.patch.object(memory, "backup", side_effect=try_competing_writes):
            result = graph.migrate(self.conn, self.db, memory)
        with closing(memory.connect(self.db)) as other:
            self.assertEqual(graph.migrate(other, self.db, memory)["status"], "existing")
            other.execute("INSERT INTO metadata VALUES ('after', 'migration')")
        copy = Path(result["backup"])
        self.assertEqual(list(copy.parent.glob("*.sqlite3")), [copy])
        # The backup database is portable even if SQLite leaves WAL sidecars beside it.
        standalone = self.db.parent / "standalone.sqlite3"
        shutil.copyfile(copy, standalone)
        with closing(sqlite3.connect(str(standalone))) as saved:
            self.assertEqual(saved.execute("PRAGMA user_version").fetchone()[0], 2)
            self.assertEqual(saved.execute("SELECT id FROM projects").fetchall(), [("demo",)])
            self.assertIsNone(saved.execute("SELECT value FROM metadata WHERE key = 'after'").fetchone())

    def test_snapshot_and_migration_share_writer_lock_in_wal_mode(self):
        self.check_migration_snapshot("WAL")

    def test_snapshot_and_migration_share_writer_lock_in_rollback_mode(self):
        self.check_migration_snapshot("DELETE")

    def test_release_stays_installable_by_1_0_1_updaters(self):
        # 1.0.1 accepts only manifests declaring [1, 2] and requires the release's
        # memory.VERSION to equal map_schema 2; real support is SUPPORTED_VERSIONS.
        self.assertEqual((memory.VERSION, graph.MAP_SCHEMA_VERSION), (2, 2))
        self.assertEqual((installation.PROTOCOL1_DATABASE_SCHEMAS, installation.PROTOCOL1_MAP_SCHEMA), ([1, 2], 2))
        manifest = {"format_version": 1, "updater_protocol": 1, "python_min": [3, 9], "map_schema": 2}
        installation._compatible(dict(manifest, database_schemas=[1, 2]))
        for schemas in ([1, 2, 3], [2, 3], [1]):
            with self.assertRaises(ValueError):
                installation._compatible(dict(manifest, database_schemas=schemas))
        with self.assertRaises(ValueError):
            installation._compatible(dict(manifest, database_schemas=[1, 2], map_schema=3))

    def test_storage_schema_contract_holds_for_any_schema_bump(self):
        # Support is every schema from 1 to SCHEMA, migrate reaches SCHEMA, and
        # bootstrap's source inference (used for generations 1.0.1 installed)
        # agrees with the real package.
        self.assertEqual(memory.SUPPORTED_VERSIONS, set(range(1, memory.SCHEMA + 1)))
        self.assertEqual(graph.MIGRATION_TARGET, memory.SCHEMA)
        site = Path(memory.__file__).resolve().parents[1]
        self.assertEqual(richi_bootstrap.generation_schemas({"site": str(site)}), sorted(memory.SUPPORTED_VERSIONS))
        # The frozen compatibility field is never read by storage code.
        tree = ast.parse(Path(memory.__file__).read_text(encoding="utf-8"))
        reads = [node for node in ast.walk(tree) if isinstance(node, ast.Name) and node.id == "VERSION"
                 and isinstance(node.ctx, ast.Load)]
        self.assertEqual(reads, [])
        for module in Path(memory.__file__).resolve().parent.glob("*.py"):
            for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Attribute) and node.attr == "VERSION" and getattr(node.value, "id", "") in {"memory", "api"}:
                    self.fail(module.name + " reads memory.VERSION; use memory.SCHEMA")

if __name__ == "__main__":
    unittest.main()
