"""Short artifact links through the CLI against disposable workspace stores."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import test_artifact_storage
from richi import artifact_objects, artifact_shortlinks, memory


class ArtifactShortLinkTests(unittest.TestCase):
    def setUp(self):
        self.store = test_artifact_storage.ArtifactTests()
        self.addCleanup(self.store.doCleanups)
        self.store.setUp()
        self.art = self.store.art

    def shorten(self, uri, *options):
        return self.art("shorten", uri, *options)["short_uri"]

    def write_long_file(self, path, data):
        # A long TMPDIR can put the full fixture path beyond macOS PATH_MAX.
        with artifact_objects.directory_fd(path.parent, create=True) as parent:
            fd = os.open(path.name, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600, dir_fd=parent)
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)

    def test_exact_versions_and_long_unicode_paths(self):
        # The quoted URI exceeds the smallest JSON budget, the short link fits.
        path = self.store.source
        for i in range(3):
            path = path / ("измерение" * 13 + str(i))
        sample = path / ("результат" * 12 + " #?.txt")
        self.write_long_file(sample, b"before")
        first = self.store.publish()
        first_file = next(file for file in first["files"] if file["path"].endswith(sample.name))
        uri = first_file["uri"]
        self.assertGreater(len(uri), 2000)
        version1 = self.shorten(first["version_uri"])
        short = self.shorten(uri, "--max-chars", 2000)
        self.assertRegex(short, r"^ra:[0-9A-Za-z_-]{16}$")
        self.assertEqual(self.shorten(short), short)
        self.assertEqual(self.shorten(uri.replace("%D0", "%d0")), short)
        self.store.assertCode("budget_too_small", self.art, "expand", short, "--max-chars", 2000)
        self.assertEqual(self.art("expand", short)["uri"], uri)
        self.assertEqual(self.art("expand", uri)["uri"], uri)

        self.write_long_file(sample, b"after")
        second = self.art("put", self.store.source, "--id", "bench", "--base", first["version_uid"],
                          "--request-id", "second", "--project", "search")
        second_file = next(file for file in second["files"] if file["path"] == first_file["path"])
        version2 = self.shorten(second["version_uri"])
        short2 = self.shorten(second_file["uri"])
        self.assertEqual(len({version1, version2, short, short2}), 4)
        self.assertEqual(self.art("cat", short)["text"], "before")
        self.assertEqual(self.art("cat", short2)["text"], "after")
        self.assertEqual(self.art("show", version1)["version_uri"], first["version_uri"])
        full_diff = self.art("diff", first["version_uri"], second["version_uri"])
        self.assertEqual(self.art("diff", version1, version2), full_diff)
        self.store.assertCode("invalid_reference", self.art, "diff", short, version2)
        self.assertEqual(self.art("verify", short)["checked"], 1)
        destination = self.store.root / "sample-copy"
        self.art("export", short, destination)
        self.assertEqual(destination.read_text(), "before")

    def test_binary_preview_keeps_short_link_in_export_command(self):
        directory = self.store.source
        for i in range(4):
            directory = directory / ("ж" * 100 + str(i))
        binary = directory / "run.bin"
        payload = b"\0\xff"
        self.write_long_file(binary, payload)
        version = self.store.publish()
        uri = next(file["uri"] for file in version["files"] if file["path"].endswith("run.bin"))
        self.assertGreater(len(uri), 2000)
        link = self.shorten(uri)
        preview = self.art("cat", link, "--max-chars", 2000)
        self.assertTrue(preview["binary"])
        command = preview["read_more"]["args"]
        self.assertEqual(command, ["artifact", "export", link, "NEW_PATH"])
        dest = self.store.root / "download.bin"
        self.store.run_cli(*command[:-1], dest)
        self.assertEqual(dest.read_bytes(), payload)

    def test_visibility_independent_of_link_creation(self):
        version = self.store.publish()
        uri = version["files"][0]["uri"]
        self.store.assertCode("not_found", self.art, "shorten", uri, "--project", "other")
        with closing(memory.connect(self.store.db, readonly=True)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM metadata WHERE key GLOB ?",
                                          (artifact_shortlinks.KEY_PREFIX + "*",)).fetchone()[0], 0)
        short = self.shorten(uri, "--project", "search")
        scoped = ("--project-path", self.store.root / "other", "artifact")
        for action in ("shorten", "expand", "cat"):
            self.store.assertCode("not_found", self.store.run_cli, *scoped, action, short)
        with self.assertRaises(memory.MemoryError) as foreign_err:
            self.store.run_cli(*scoped, "expand", short)
        with self.assertRaises(memory.MemoryError) as absent_err:
            self.store.run_cli(*scoped, "expand", "ra:" + "0" * 16)
        self.assertEqual((foreign_err.exception.code, str(foreign_err.exception)),
                         (absent_err.exception.code, str(absent_err.exception)))
        self.store.assertCode("project_mismatch", self.store.run_cli, *scoped, "expand", short, "--project", "search")
        self.art("link", "bench", "--project", "other")
        self.assertEqual(self.store.run_cli(*scoped, "expand", short)["uri"], uri)
        self.assertEqual(self.shorten(uri, "--project", "other"), short)
        foreign = self.store.root / "foreign.sqlite3"
        self.store.run_cli("init", db=foreign)
        self.store.assertCode("not_found", lambda: self.store.run_cli("artifact", "expand", short, db=foreign))
        self.store.assertCode("invalid_reference", self.art, "expand", "ra:broken")

    def test_collisions_keep_existing_links_and_parallel_retries_reuse_them(self):
        version = self.store.publish()
        uris = [f["uri"] for f in version["files"]]
        # Force two distinct digests to share just the initially issued prefix.
        digests = {uri: "X" * 16 + suffix * 27 for uri, suffix in zip(uris, "AB")}
        with patch.object(artifact_shortlinks, "_fingerprint", side_effect=digests.__getitem__):
            first = self.shorten(uris[0])
            with ThreadPoolExecutor(max_workers=4) as clients:
                links = list(clients.map(self.shorten, [uris[1]] * 4))
            second = links[0]
            self.assertEqual(links, [second] * 4)
            self.assertEqual((len(first), len(second)), (19, 23))
            for uri, short in zip(uris, (first, second)):
                self.assertEqual(self.art("expand", short)["uri"], uri)
                self.assertEqual(self.shorten(uri), short)

    def test_corrupt_binding_and_full_hash_collision_never_replace_a_link(self):
        first, second = [file["uri"] for file in self.store.publish()["files"]]
        with patch.object(artifact_shortlinks, "_fingerprint", return_value="A" * 43):
            protected = self.shorten(first)
            self.store.assertCode("short_link_conflict", self.art, "shorten", second)
            self.assertEqual(self.art("expand", protected)["uri"], first)
        short = self.shorten(second)
        with closing(memory.connect(self.store.db)) as conn:
            conn.execute("UPDATE metadata SET value=? WHERE key=?",
                         (first, artifact_shortlinks.KEY_PREFIX + short[3:]))
            conn.commit()
        self.store.assertCode("integrity_error", self.art, "expand", short)
        self.store.assertCode("integrity_error", self.art, "shorten", second)

        sample = self.store.root / "данные.txt"
        sample.write_text("encoded")
        unicode_uri = self.art("put", sample, "--id", "unicode", "--type", "report", "--title", "Unicode",
                               "--project", "search", "--base", "0", "--request-id", "unicode")["files"][0]["uri"]
        lower = unicode_uri.replace("%D0", "%d0")
        alien = first.replace(first.split("/")[3], "00000000-0000-4000-8000-000000000099")
        for corrupt_target in (lower, "richi://artifact/not-a-valid-uri", alien):
            token = artifact_shortlinks._fingerprint(corrupt_target)[:16]
            with closing(memory.connect(self.store.db)) as conn:
                conn.execute("DELETE FROM metadata WHERE key GLOB ?", (artifact_shortlinks.KEY_PREFIX + "*",))
                conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                             (artifact_shortlinks.KEY_PREFIX + token, corrupt_target))
                conn.commit()
            bad_bundle = self.store.root / "bad-bundle"
            self.store.assertCode("integrity_error", self.art, "expand", "ra:" + token)
            self.store.assertCode("integrity_error", self.art, "backup", "--output", bad_bundle)
            self.assertFalse(bad_bundle.exists())

        store_uuid = first.split("/")[3]
        dangling_version = f"richi://artifact/{store_uuid}/bench/versions/00000000-0000-4000-8000-000000000077"
        dangling_file = first.rsplit("/", 1)[0] + "/missing.txt"
        for dangling in (dangling_version, dangling_file):
            dangling_token = artifact_shortlinks._fingerprint(dangling)[:16]
            with closing(memory.connect(self.store.db)) as conn:
                conn.execute("DELETE FROM metadata WHERE key GLOB ?", (artifact_shortlinks.KEY_PREFIX + "*",))
                conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                             (artifact_shortlinks.KEY_PREFIX + dangling_token, dangling))
                conn.commit()
            dangling_bundle = self.store.root / "dangling-bundle"
            self.store.assertCode("not_found", self.art, "expand", "ra:" + dangling_token, "--project", "other")
            self.store.assertCode("integrity_error", self.art, "expand", "ra:" + dangling_token)
            self.store.assertCode("integrity_error", self.art, "backup", "--output", dangling_bundle)
            self.assertFalse(dangling_bundle.exists())

        for bad_token in ("bad!", artifact_shortlinks._fingerprint(first)[:15]):
            with closing(memory.connect(self.store.db)) as conn:
                conn.execute("DELETE FROM metadata WHERE key GLOB ?", (artifact_shortlinks.KEY_PREFIX + "*",))
                conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                             (artifact_shortlinks.KEY_PREFIX + bad_token, first))
                conn.commit()
            bad_key_bundle = self.store.root / "bad-key-bundle"
            self.store.assertCode("integrity_error", self.art, "backup", "--output", bad_key_bundle)
            self.assertFalse(bad_key_bundle.exists())

    def test_task_use_and_publication_retries_share_the_canonical_reference(self):
        benchmark = self.store.publish()
        target = benchmark["files"][0]["uri"]
        file_link = self.shorten(target)
        version_link = self.shorten(benchmark["version_uri"])
        role = ("--project", "search", "--task", "task:compare", "--role", "used")
        self.art("link", version_link, *role)
        generation = self.art("show", version_link, "--section", "tasks", "--project", "search")["generation"]
        correction = (*role, "--expected-generation", generation, "--reason", "wrong measurement")
        self.art("unlink", version_link, *correction, "--expected-revision", 0)
        self.assertEqual(self.art("reinstate", version_link, *correction, "--expected-revision", 1)["revision"], 2)

        report = self.store.root / "report.md"
        report.write_text("Summary")
        put = ("put", report, "--id", "report", "--type", "report", "--title", "Report",
               "--base", "0", "--request-id", "report-1")
        self.store.assertCode("not_found", self.art, *put, "--project", "other", "--uses", "report.md", file_link)
        published = self.art(*put, "--project", "search", "--uses", "report.md", file_link)
        replay = self.art(*put, "--project", "search", "--uses", "report.md", target)
        self.assertEqual(published["version_uri"], replay["version_uri"])
        rows = self.art("show", published["files"][0]["uri"], "--section", "outgoing")
        self.assertEqual(rows["outgoing"][0]["target_uri"], target)

    def test_foreign_short_links_return_not_found_across_project_scoped_commands(self):
        benchmark = self.store.publish()
        target = benchmark["files"][0]["uri"]
        file_link = self.shorten(target)
        version_link = self.shorten(benchmark["version_uri"])

        self.store.sqlwrite("entry", dict(id="task:other-work", kind="task", project_ids=["other"],
                                          title="Other project task", summary="Scoped work"))
        other_input = self.store.root / "other-bench.json"
        other_input.write_text('{"p95_ms":9.1}')
        other_v1 = self.art("put", other_input, "--id", "other-bench", "--type", "benchmark", "--title", "Other",
                            "--project", "other", "--base", "0", "--request-id", "other-b1")
        other_file_link = self.shorten(other_v1["files"][0]["uri"], "--project", "other")
        other_generation = self.art("show", other_v1["version_uri"], "--section", "tasks",
                                    "--project", "other")["generation"]

        report = self.store.root / "other-report.md"
        report.write_text("Other summary")
        # Unscoped put inferring project "other" from --task or existing card --id must reject "search" short links.
        self.store.assertCode("not_found", self.art, "put", report, "--id", "other-report", "--type", "report",
                              "--title", "Other report", "--base", "0", "--task", "task:other-work",
                              "--request-id", "other-r0", "--uses", "other-report.md", file_link)
        self.store.assertCode("not_found", self.art, "put", report, "--id", "other-bench",
                              "--base", other_v1["version_uid"], "--request-id", "other-b2",
                              "--uses", "other-report.md", file_link)

        # Valid publication in "other" via inferred project, scoped/unscoped replays, and cross-project request_conflict.
        unscoped_put = ("put", report, "--id", "other-report", "--type", "report", "--title", "Other report",
                        "--base", "0", "--task", "task:other-work", "--request-id", "other-r1",
                        "--uses", "other-report.md", other_file_link)
        created = self.art(*unscoped_put)
        self.assertEqual(created["status"], "created")
        self.assertEqual(self.store.run_cli("--project-path", self.store.root / "other", "artifact",
                                            *unscoped_put)["status"], "replayed")
        self.store.assertCode("not_found", self.store.run_cli, "--project-path", self.store.root / "repo",
                              "artifact", *unscoped_put)
        self.art("link", "other-report", "--project", "search")
        self.assertEqual(self.art(*unscoped_put)["status"], "replayed")
        self.store.assertCode("request_conflict", self.art, "put", report, "--id", "other-conflict",
                              "--type", "report", "--title", "Conflict", "--base", "0",
                              "--task", "task:other-work", "--request-id", "run1",
                              "--uses", "other-report.md", other_file_link)

        # Foreign file/version short links in diff, link, unlink, reinstate return not_found without leaking target shape.
        self.store.assertCode("invalid_reference", self.art, "link", version_link, "--project", "other")
        self.store.assertCode("not_found", self.art, "diff", file_link, other_v1["version_uri"], "--project", "other")
        self.store.assertCode("not_found", self.art, "link", version_link, "--project", "other",
                              "--task", "task:other-work", "--role", "used")
        self.store.assertCode("not_found", self.art, "link", file_link, "--project", "other",
                              "--task", "task:other-work", "--role", "used")
        self.store.assertCode("invalid_reference", self.art, "link", other_file_link, "--project", "other",
                              "--task", "task:other-work", "--role", "used")
        self.store.assertCode("invalid_reference", self.art, "link", target, "--project", "search",
                              "--task", "task:compare", "--role", "used")
        self.store.assertCode("project_mismatch", self.art, "link", benchmark["version_uri"], "--project", "other",
                              "--task", "task:other-work", "--role", "used")
        self.store.assertCode("not_found", self.store.run_cli, "--project-path", self.store.root / "other",
                              "artifact", "link", benchmark["version_uri"], "--project", "other",
                              "--task", "task:other-work", "--role", "used")
        for action, rev in (("unlink", 0), ("reinstate", 1)):
            self.store.assertCode("not_found", self.art, action, file_link, "--project", "other",
                                  "--task", "task:other-work", "--role", "used",
                                  "--expected-revision", rev, "--expected-generation", other_generation,
                                  "--reason", "foreign check")

    def test_restore_keeps_registered_links_and_can_recreate_later_ones(self):
        version = self.store.publish()
        saved = self.shorten(version["version_uri"])
        bundle = self.store.root / "bundle"
        self.art("backup", "--output", bundle)
        uri = version["files"][0]["uri"]
        later = self.shorten(uri)
        with closing(memory.connect(self.store.db)) as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
        self.store.db.unlink()
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(self.store.db) + suffix).unlink(missing_ok=True)
        self.assertEqual(self.art("restore", bundle)["status"], "restored")
        self.assertEqual(self.art("expand", saved)["uri"], version["version_uri"])
        self.store.assertCode("not_found", self.art, "expand", later)
        self.assertEqual(self.shorten(uri), later)
        self.assertEqual(self.art("expand", later)["uri"], uri)


if __name__ == "__main__":
    unittest.main()
