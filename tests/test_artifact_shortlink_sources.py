"""Short artifact references in evidence and historical memory events."""

from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_artifact_storage
from richi import memory


SOURCE_RECORDS = (
    ("entry", dict(kind="note", title="Run", summary="Results")),
    ("entity", dict(kind="document", title="Run", summary="Results")),
    ("edge", dict(kind="compares", from_ref="project:search", to_ref="project:other")),
)


class ArtifactShortLinkSources(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.version = self.store.publish()

    def shorten(self, uri):
        return self.store.art("shorten", uri)["short_uri"]

    def test_record_and_history_store_full_sources_and_event_replays_work_in_both_directions(self):
        file = self.version["files"][0]
        full = dict(type="artifact", reference=file["uri"], sha256=file["sha256"], label="Run file")
        short = dict(full, reference=self.shorten(file["uri"]))
        for event, first, retry in (("from-full", full, short), ("from-short", short, full)):
            note = dict(id=event, kind="note", title="Run", summary="Compare", event_id=event)
            self.store.sqlwrite("entry", dict(note, sources=[first]))
            self.assertEqual(self.store.sqlwrite("entry", dict(note, sources=[retry]))["results"][0]["status"],
                             "replayed")
            with self.assertRaisesRegex(memory.MemoryError, "different payload"):
                self.store.sqlwrite("entry", dict(note, sources=[retry], summary="Other"))
            saved = self.store.run_cli("entry", "get", event, "--history")
            self.assertEqual(saved["sources"], [full])
            self.assertEqual([change["after"]["sources"] for change in saved["history"]], [[full]])

        for family, payload in (
            ("entity", dict(id="sample", kind="document", title="Run", summary="Compare")),
            ("edge", dict(id="compared", kind="compares", from_ref="project:search", to_ref="project:other")),
        ):
            self.store.sqlwrite(family, dict(payload, sources=[short]))
            self.assertEqual(self.store.sqlwrite(family, dict(payload, sources=[full]))["results"][0]["status"],
                             "unchanged")
            saved = self.store.run_cli(family, "get", payload["id"], "--history")
            self.assertEqual((saved["sources"], saved["history"][0]["after"]["sources"]), ([full], [full]))

    def test_managed_artifact_card_keeps_its_source_on_title_edit(self):
        card = self.store.run_cli("entity", "get", "artifact:bench")
        full = card["sources"][0]["reference"]
        card["expected_updated_at"] = card.pop("updated_at")
        del card["created_at"]
        card["sources"][0]["reference"] = self.shorten(full)
        self.store.sqlwrite("entity", dict(card, title="Bench run"))
        saved = self.store.run_cli("entity", "get", "artifact:bench")
        self.assertEqual((saved["title"], saved["sources"][0]["reference"]), ("Bench run", full))

    def test_mixed_historical_event_replays_after_sources_are_replaced(self):
        opaque = dict(type="external", reference="ra:" + "Q" * 16)
        full = dict(type="artifact", reference=self.version["version_uri"])
        short = dict(full, reference=self.shorten(full["reference"]))
        for event_id, status in (("noop", "unchanged"), ("legacy-noop", "unchanged"), ("edit", "updated")):
            note = dict(id=event_id, kind="note", title="Run", summary="Compare")
            with patch("richi.artifacts.validate_sources"):
                old = [opaque, full] if status == "unchanged" else [opaque]
                self.store.sqlwrite("entry", dict(note, sources=old))
            event = dict(note, event_id=event_id, sources=[opaque, short])
            self.assertEqual(self.store.sqlwrite("entry", event)["results"][0]["status"], status)
            if event_id == "legacy-noop":
                # The previous runtime recorded the hash of unchanged deliveries without a revision pointer.
                with closing(sqlite3.connect(self.store.db)) as db, db:
                    self.assertEqual(db.execute("DELETE FROM metadata WHERE key=?",
                                                ("entry_event_revision:" + event_id,)).rowcount, 1)
            self.store.sqlwrite("entry", dict(note, title="Later", sources=[]))
            latest = self.store.run_cli("entry", "get", event_id, "--history")
            if status == "unchanged":
                self.assertFalse(any(row["event_id"] == event_id for row in latest["history"]))
            for retry in (event, dict(event, sources=[opaque, full])):
                self.assertEqual(self.store.sqlwrite("entry", retry)["results"][0]["status"], "replayed")
            with self.assertRaisesRegex(memory.MemoryError, "different payload"):
                self.store.sqlwrite("entry", dict(event, title="Different"))
            self.assertEqual(self.store.run_cli("entry", "get", event_id, "--history"), latest)

    def encoded_file_sources(self):
        path = self.store.root / "данные.txt"
        path.write_text("measured")
        version = self.store.art("put", path, "--id", "sample-file", "--type", "report", "--title", "Report",
                                 "--project", "search", "--base", "0", "--request-id", "unicode")
        file = version["files"][0]
        full = dict(type="artifact", reference=file["uri"], sha256=file["sha256"])
        lower = dict(full, reference=file["uri"].replace("%D0", "%d0"))
        self.assertNotEqual(lower, full)
        return full, lower

    def test_equivalent_percent_escapes_in_new_and_historical_sources(self):
        full, lower = self.encoded_file_sources()
        short = dict(full, reference=self.shorten(lower["reference"]))
        for family, fields in SOURCE_RECORDS:
            for first in ("lower", "short", "legacy"):
                with self.subTest(family=family, first=first):
                    payload = dict(fields, id=family + "-" + first)
                    if family == "entry":
                        payload["event_id"] = payload["id"]
                    if first == "legacy":
                        with patch("richi.artifacts.validate_sources"):
                            self.store.sqlwrite(family, dict(payload, sources=[lower]))
                    else:
                        self.store.sqlwrite(family, dict(payload, sources=[short if first == "short" else lower]))
                    saved = self.store.run_cli(family, "get", payload["id"], "--history")
                    self.assertEqual(saved["sources"], [lower if first == "legacy" else full])
                    for form in (short, full, lower):
                        result = self.store.sqlwrite(family, dict(payload, sources=[form]))
                        self.assertEqual(result["results"][0]["status"], "replayed" if family == "entry" else "unchanged")
                    self.assertEqual(self.store.run_cli(family, "get", payload["id"], "--history"), saved)

        # A previous release could store two spellings of the same citation side by side.
        pair = dict(id="old-pair", kind="note", title="Run", summary="Compare", event_id="old-pair")
        with patch("richi.artifacts.validate_sources"):
            self.store.sqlwrite("entry", dict(pair, sources=[lower, full]))
        for form in (short, full, lower):
            self.assertEqual(self.store.sqlwrite("entry", dict(pair, sources=[form, form]))["results"][0]["status"],
                             "replayed")
        saved = self.store.run_cli("entry", "get", pair["id"], "--history")
        self.assertEqual(saved["sources"], [lower, full])
        self.assertEqual(len(saved["history"]), 1)

    def test_historical_spelling_belongs_to_one_matching_citation(self):
        canonical, historic = self.encoded_file_sources()
        uri = canonical["reference"]
        alias = self.shorten(uri)
        point = dict(metric="latency", value="5", unit="ms", sample="trial")
        a = dict(canonical, label="sample", measurements=[point])
        b = dict(historic, label="sample", measurements=[dict(point, value="7")])
        c = dict(a, label="new run")
        for family, fields in SOURCE_RECORDS:
            with self.subTest(family=family):
                payload = dict(fields, id="citations")

                def save(sources, **delivery):
                    self.store.sqlwrite(family, dict(payload, sources=sources, **delivery))
                    return self.store.run_cli(family, "get", payload["id"])["sources"]

                with patch("richi.artifacts.validate_sources"):
                    save([a, b])  # Accepted spellings from an older writer.
                reordered = [dict(b, reference=alias), dict(a, reference=alias)]
                delivery = {"event_id": "reordered"} if family == "entry" else {}
                self.assertEqual(save(reordered, **delivery), [b, a])
                self.assertEqual(save([b]), [b])
                if delivery:
                    before = self.store.run_cli("entry", "get", payload["id"], "--history")
                    result = self.store.sqlwrite("entry", dict(payload, sources=[b, a], **delivery))
                    self.assertEqual(result["results"][0]["status"], "replayed")
                    self.assertEqual(self.store.run_cli("entry", "get", payload["id"], "--history"), before)
                self.assertEqual(save([dict(c, reference=alias), dict(b, reference=alias)]), [c, b])
                self.assertEqual(save([b, dict(b, reference=alias)]), [b, dict(b, reference=uri)])
                self.assertEqual(save([dict(b, reference=uri)]), [dict(b, reference=uri)])
                # A new canonical occurrence and the historical spelling must be stable on retry.
                with patch("richi.artifacts.validate_sources"):
                    save([b])
                expanded = dict(b, reference=uri)
                requested = [expanded, dict(b, reference=alias)]
                self.assertEqual(save(requested), [expanded, b])
                before = self.store.run_cli(family, "get", payload["id"], "--history")
                self.assertEqual(save(requested), [expanded, b])
                self.assertEqual(self.store.run_cli(family, "get", payload["id"], "--history"), before)

    def test_historical_short_reference_exempts_only_its_original_occurrences(self):
        version_uri = self.version["version_uri"]
        known = dict(type="artifact", reference=self.shorten(version_uri))
        unknown = dict(type="artifact", reference="ra:" + "Z" * 16)
        for family, fields in SOURCE_RECORDS:
            with self.subTest(family=family):
                payload = dict(fields, id="old-short")
                with patch("richi.artifacts.validate_sources"):
                    self.store.sqlwrite(family, dict(payload, sources=[known, unknown]))
                added = dict(payload, sources=[known, unknown, known])
                self.store.sqlwrite(family, added)
                saved = self.store.run_cli(family, "get", payload["id"], "--history")
                self.assertEqual(saved["sources"], [known, unknown, dict(known, reference=version_uri)])
                self.store.assertCode("not_found", self.store.sqlwrite, family,
                                      dict(added, sources=added["sources"] + [unknown]))
                self.assertEqual(self.store.run_cli(family, "get", payload["id"], "--history"), saved)

    def test_equivalent_retry_keeps_the_position_of_a_historical_opaque_token(self):
        uri = self.version["version_uri"]
        full = dict(type="artifact", reference=uri)
        short = dict(type="artifact", reference=self.shorten(uri))
        for suffix, pair in (("first", [short, full]), ("last", [full, short])):
            note = dict(id="mixed-" + suffix, kind="note", title="Run", summary="Saved")
            recorded = dict(note, sources=pair, event_id="original-" + suffix)
            noop = dict(recorded, event_id="unchanged-" + suffix)
            with patch("richi.artifacts.validate_sources"):
                self.store.sqlwrite("entry", recorded)
            self.store.sqlwrite("entry", noop)
            with closing(memory.connect(self.store.db)) as db, memory.transaction(db):
                self.assertEqual(db.execute("DELETE FROM metadata WHERE key=?",
                                            ("entry_event_revision:" + noop["event_id"],)).rowcount, 1)
            self.store.sqlwrite("entry", dict(note, sources=[]))
            current = self.store.run_cli("entry", "get", note["id"], "--history")
            for delivery in (recorded, noop):
                result = self.store.sqlwrite("entry", dict(delivery, sources=[short, short]))
                self.assertEqual(result["results"][0]["status"], "replayed")
            self.assertEqual(self.store.run_cli("entry", "get", note["id"], "--history"), current)

    def test_explicit_reorder_of_equivalent_spellings_and_positional_event_retry(self):
        upper, lower = self.encoded_file_sources()
        note = {"type": "external", "reference": "protocol"}
        before, after = [lower, note, upper], [upper, note, lower]
        for family, fields in SOURCE_RECORDS:
            with self.subTest(family=family):
                payload = dict(fields, id="ordered-citations")
                delivery = {"event_id": "before-order"} if family == "entry" else {}
                with patch("richi.artifacts.validate_sources"):
                    self.store.sqlwrite(family, dict(payload, sources=before, **delivery))
                result = self.store.sqlwrite(family, dict(payload, sources=after))
                self.assertEqual(result["results"][0]["status"], "updated")
                saved = self.store.run_cli(family, "get", payload["id"], "--history")
                self.assertEqual(saved["sources"], after)
                self.assertEqual(len(saved["history"]), 2)
                if delivery:
                    result = self.store.sqlwrite(family, dict(payload, sources=after, **delivery))
                    self.assertEqual(result["results"][0]["status"], "replayed")
                    self.assertEqual(self.store.run_cli(family, "get", payload["id"], "--history"), saved)

    def test_type_file_hash_and_workspace_are_checked(self):
        file = self.version["files"][0]
        short_file = self.shorten(file["uri"])
        short_version = self.shorten(self.version["version_uri"])
        note = dict(id="note", kind="note", title="Evidence", summary="Synthetic")
        for source in (dict(type="artifact", reference=short_file),
                       dict(type="artifact", reference=short_file, sha256="0" * 64),
                       dict(type="artifact", reference=short_version, sha256=file["sha256"]),
                       dict(type="external", reference=short_version),
                       dict(type="external", reference="ra:" + "Z" * 16),
                       dict(reference=short_file, sha256=file["sha256"]),
                       dict(type="artifact", reference="ra:broken")):
            with self.subTest(source=source):
                self.store.assertCode("invalid_reference", self.store.sqlwrite, "entry", dict(note, sources=[source]))
        with self.assertRaisesRegex(memory.MemoryError, "managed by artifact put"):
            self.store.sqlwrite("entity", dict(id="artifact:ghost", kind="artifact", title="Ghost",
                                               summary="None", sources=[dict(type="artifact", reference="ra:broken")]))
        scoped_bad = self.store.root / "scoped_bad.json"
        scoped_bad.write_text(json.dumps(dict(note, project_ids=["other"],
                                              sources=[dict(type="external", reference=short_version)])))
        self.store.assertCode("invalid_reference", self.store.run_cli, "--project-path", self.store.root / "other",
                              "entry", "put", "--json", scoped_bad)
        foreign = self.store.root / "foreign.sqlite3"
        self.store.run_cli("init", db=foreign)
        record = self.store.root / "foreign.json"
        record.write_text(json.dumps(dict(note, sources=[dict(type="artifact", reference=short_version)])))
        self.store.assertCode("not_found", lambda: self.store.run_cli("entry", "put", "--json", record, db=foreign))

    def test_scoped_writes_only_expand_visible_aliases_including_retries(self):
        project = self.store.root / "other"
        request = self.store.root / "scoped.json"
        full = dict(type="artifact", reference=self.version["version_uri"])
        short = dict(full, reference=self.shorten(full["reference"]))
        payloads = (("entry", dict(id="note", kind="note", title="Run", summary="Compare",
                                   project_ids=["other"], event_id="scoped")),
                    ("entity", dict(id="sample", kind="document", title="Run", summary="Compare")),
                    ("edge", dict(id="compared", kind="compares", from_ref="project:search", to_ref="project:other")))

        def put(family, payload, source):
            request.write_text(json.dumps(dict(payload, sources=[source])))
            return self.store.run_cli("--project-path", project, family, "put", "--json", request)["results"][0]

        for family, payload in payloads:
            self.store.assertCode("not_found", put, family, payload, short)
            self.assertEqual(put(family, payload, full)["status"], "created")
            saved = self.store.run_cli(family, "get", payload["id"])
            self.store.assertCode("not_found", put, family, dict(payload, expected_updated_at=saved["updated_at"]), short)

        self.store.art("link", "bench", "--project", "other")
        for family, payload in payloads:
            self.assertEqual(put(family, payload, short)["status"], "replayed" if family == "entry" else "unchanged")

        # Managed artifact:* cards also enforce the caller's selected project when expanding short links.
        search_only = self.store.art("put", self.store.metrics, "--id", "search-only", "--type", "benchmark",
                                     "--title", "Search only", "--project", "search", "--base", "0",
                                     "--request-id", "search-only")
        foreign_short = self.shorten(search_only["version_uri"])
        other_pub = self.store.art("put", self.store.metrics, "--id", "other-card", "--type", "benchmark",
                                   "--title", "Other card", "--project", "other", "--base", "0",
                                   "--request-id", "other-card")
        other_card = self.store.run_cli("entity", "get", "artifact:other-card")
        other_card["expected_updated_at"] = other_card.pop("updated_at")
        del other_card["created_at"]
        self.store.assertCode("not_found", put, "entity", other_card,
                              dict(type="artifact", reference=foreign_short))
        self.assertEqual(put("entity", other_card,
                             dict(type="artifact", reference=other_pub["version_uri"]))["status"], "unchanged")

    def test_unchanged_delivery_records_latest_history_revision_across_multiple_edits(self):
        upper, lower = self.encoded_file_sources()
        short = dict(upper, reference=self.shorten(upper["reference"]))
        note = dict(id="multi-rev", kind="note", title="Run", summary="Compare")
        self.store.sqlwrite("entry", dict(note, sources=[]))
        with patch("richi.artifacts.validate_sources"):
            self.store.sqlwrite("entry", dict(note, sources=[lower]))
        noop = dict(note, event_id="multi-rev-noop", sources=[short])
        self.assertEqual(self.store.sqlwrite("entry", noop)["results"][0]["status"], "unchanged")
        self.store.sqlwrite("entry", dict(note, title="Cleared", sources=[]))
        saved = self.store.run_cli("entry", "get", note["id"], "--history")
        self.assertEqual(len(saved["history"]), 3)
        with closing(memory.connect(self.store.db, readonly=True)) as db:
            ptr = db.execute("SELECT value FROM metadata WHERE key='entry_event_revision:multi-rev-noop'").fetchone()
            self.assertEqual(int(ptr[0]), saved["history"][1]["id"])
        self.assertEqual(self.store.sqlwrite("entry", noop)["results"][0]["status"], "replayed")
        self.assertEqual(self.store.run_cli("entry", "get", note["id"], "--history"), saved)
        with closing(memory.connect(self.store.db)) as db, db:
            latest = db.execute("SELECT after_json FROM entry_history WHERE entry_id=? ORDER BY id DESC LIMIT 1",
                                (note["id"],)).fetchone()[0]
            db.executemany(
                "INSERT INTO entry_history(entry_id, changed_at, before_json, after_json, event_id) "
                "VALUES (?, '2026-01-01T00:00:00Z', NULL, ?, NULL)",
                [(note["id"], latest)] * 1000,
            )
        conn = memory.connect_workspace(self.store.db, readonly=False)
        conn.execute("SELECT id FROM projects LIMIT 1").fetchone()
        conn.set_progress_handler(lambda: 1, 1500)
        with patch.object(memory, "connect_workspace", return_value=conn):
            self.assertEqual(self.store.sqlwrite("entry", noop)["results"][0]["status"], "replayed")

    def test_legacy_references_keep_their_meaning_when_retained_or_replayed(self):
        note = dict(id="legacy", kind="note", title="Legacy", summary="Saved before artifact short links")
        opaque = dict(type="external", reference="ra:legacy-text")
        token = dict(type="external", reference=self.shorten(self.version["version_uri"]))
        escaped_legacy = dict(type="artifact", reference="richi://artifact/legacy-pre-v6/%d0%b4")
        historical = dict(note, event_id="saved", sources=[opaque, token, escaped_legacy])
        # Earlier releases accepted these source strings unchanged.
        with patch("richi.artifacts.validate_sources"):
            self.store.sqlwrite("entry", historical)
        self.store.sqlwrite("entry", dict(note, summary="Edited", sources=[opaque, token, escaped_legacy]))
        self.assertEqual(self.store.run_cli("entry", "get", "legacy")["sources"], [opaque, token, escaped_legacy])
        self.store.sqlwrite("entry", dict(note, sources=[]))
        self.assertEqual(self.store.sqlwrite("entry", historical)["results"][0]["status"], "replayed")
        self.store.sqlwrite("entry", dict(note, sources=[opaque]))
        self.store.assertCode("invalid_reference", self.store.sqlwrite, "entry", dict(note, sources=[token]))

        legacy_db = self.store.root / "schema3.sqlite3"
        with closing(memory.connect(legacy_db, create=True)) as conn:
            memory.execute_script(conn, (memory.BASE / "schema.sql").read_text())
            memory.execute_script(conn, (memory.BASE / "graph_schema.sql").read_text().replace(", 'artifact'", ""))
            conn.execute("INSERT INTO metadata VALUES('search_backend','scan')")
            conn.execute("PRAGMA user_version=3")
            memory.project_put(conn, dict(id="p", name="P"))
        bad_schema3 = self.store.root / "bad_schema3.json"
        bad_schema3.write_text(json.dumps(dict(note, project_ids=["p"],
                                               sources=[dict(type="external", reference="ra:" + "Z" * 16)])))
        self.store.assertCode("invalid_reference",
                              lambda: self.store.run_cli("entry", "put", "--json", bad_schema3, db=legacy_db))
        with closing(memory.connect(legacy_db)) as conn, conn:
            conn.execute("PRAGMA user_version=5")
        for ref in ("ra:" + "Z" * 16,
                    "richi://artifact/00000000-0000-4000-8000-000000000001/demo/versions/00000000-0000-4000-8000-000000000002"):
            bad_schema3.write_text(json.dumps(dict(note, project_ids=["p"],
                                                   sources=[dict(type="artifact", reference=ref)])))
            self.store.assertCode("migration_required",
                                  lambda: self.store.run_cli("entry", "put", "--json", bad_schema3, db=legacy_db))
