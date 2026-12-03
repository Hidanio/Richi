"""Short artifact references in evidence and historical memory events."""

from contextlib import closing
import json
import sqlite3
import unittest
from unittest.mock import patch

import test_artifact_storage
from richi import memory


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
                    db.execute("DELETE FROM metadata WHERE key=?", ("entry_event_revision:" + event_id,))
            self.store.sqlwrite("entry", dict(note, title="Later", sources=[]))
            latest = self.store.run_cli("entry", "get", event_id, "--history")
            if status == "unchanged":
                self.assertFalse(any(row["event_id"] == event_id for row in latest["history"]))
            for retry in (event, dict(event, sources=[opaque, full])):
                self.assertEqual(self.store.sqlwrite("entry", retry)["results"][0]["status"], "replayed")
            with self.assertRaisesRegex(memory.MemoryError, "different payload"):
                self.store.sqlwrite("entry", dict(event, title="Different"))
            self.assertEqual(self.store.run_cli("entry", "get", event_id, "--history"), latest)

    def test_equivalent_percent_escapes_in_new_and_historical_sources(self):
        path = self.store.root / "данные.txt"
        path.write_text("measured")
        version = self.store.art("put", path, "--id", "sample-file", "--type", "report", "--title", "Report",
                                 "--project", "search", "--base", "0", "--request-id", "unicode")
        file = version["files"][0]
        full = dict(type="artifact", reference=file["uri"], sha256=file["sha256"])
        lower = dict(full, reference=file["uri"].replace("%D0", "%d0"))
        self.assertNotEqual(lower, full)
        short = dict(full, reference=self.shorten(lower["reference"]))
        for family, fields in (
            ("entry", dict(kind="note", title="Run", summary="Results")),
            ("entity", dict(kind="document", title="Run", summary="Results")),
            ("edge", dict(kind="compares", from_ref="project:search", to_ref="project:other")),
        ):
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

    def test_type_file_hash_and_workspace_are_checked(self):
        file = self.version["files"][0]
        short_file = self.shorten(file["uri"])
        short_version = self.shorten(self.version["version_uri"])
        note = dict(id="note", kind="note", title="Evidence", summary="Synthetic")
        for source in (dict(type="artifact", reference=short_file),
                       dict(type="artifact", reference=short_file, sha256="0" * 64),
                       dict(type="artifact", reference=short_version, sha256=file["sha256"]),
                       dict(type="external", reference=short_version),
                       dict(reference=short_file, sha256=file["sha256"]),
                       dict(type="artifact", reference="ra:broken")):
            with self.subTest(source=source):
                self.store.assertCode("invalid_reference", self.store.sqlwrite, "entry", dict(note, sources=[source]))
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

    def test_legacy_references_keep_their_meaning_when_retained_or_replayed(self):
        note = dict(id="legacy", kind="note", title="Legacy", summary="Saved before artifact short links")
        opaque = dict(type="external", reference="ra:legacy-text")
        token = dict(type="external", reference=self.shorten(self.version["version_uri"]))
        historical = dict(note, event_id="saved", sources=[opaque, token])
        # Earlier releases accepted both of these external source strings unchanged.
        with patch("richi.artifacts.validate_sources"):
            self.store.sqlwrite("entry", historical)
        self.store.sqlwrite("entry", dict(note, summary="Edited", sources=[opaque, token]))
        self.assertEqual(self.store.run_cli("entry", "get", "legacy")["sources"], [opaque, token])
        self.store.sqlwrite("entry", dict(note, sources=[]))
        self.assertEqual(self.store.sqlwrite("entry", historical)["results"][0]["status"], "replayed")
        self.store.sqlwrite("entry", dict(note, sources=[opaque]))
        self.store.assertCode("invalid_reference", self.store.sqlwrite, "entry", dict(note, sources=[token]))
