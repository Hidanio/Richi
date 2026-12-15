"""Tracker HTTP contract on a disposable workspace, including the map's edit boundary."""

from contextlib import closing
import hashlib
import http.client
import json
from pathlib import Path
import shlex
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from artifact_legacy_fixture import previous_artifact_layout
from richi import checkpoints, map_access, memory, project_page, serve, tracker


class ReadingPreviewTests(unittest.TestCase):
    def test_limitations_keep_labelled_results_and_do_not_match_parts_of_claims(self):
        lead = "No failures.\n\n## Details\n\n"
        for body in ("failures.", "Production: all requests timed out.",
                     "Only staging.\n\nProduction: all requests timed out.",
                     "Staging only.\n\n### Production\nEvery request timed out."):
            with self.subTest(body=body):
                payload = {}
                project_page._set_preview(payload, lead + "## Limitations\n" + body + "\n\n## Plan\nRevert.")
                self.assertEqual(payload["preview_caveat"], body)
        project_page._set_preview(payload, lead + "Ограничения: Только стенд.\nПрод: все запросы упали.\nИсточники: файл")
        self.assertEqual(payload["preview_caveat"], "Только стенд.\nПрод: все запросы упали.")

    def test_incomplete_claim_does_not_hide_risks_or_corrupt_slice_patterns(self):
        payload = {}
        for marker in (" […] ", " [...] ", "\n[..]\n"):
            project_page._set_preview(payload, "P95 dropped 20%." + marker + "18% timed out. Do not ship.\n\n## Details\nLog")
            self.assertEqual(payload["preview"], "")
            self.assertTrue(payload["preview_incomplete"])
        lead = "Rust pattern [..] matches every slice, even an empty one."
        project_page._set_preview(payload, lead + "\n\n## Details\nExample […] omitted.")
        self.assertEqual(payload["preview"], lead)
        self.assertNotIn("preview_incomplete", payload)

    def test_authored_conclusion_can_use_the_full_preview_window(self):
        for heading in ("## Details", "## Подробности"):
            for lead in ("x" * 810, "x" * 887 + " Do not ship.", "\n".join(["line"] * 10)):
                with self.subTest(heading=heading, length=len(lead)):
                    text = lead + "\n\n" + heading + "\n\nEvidence"
                    self.assertEqual(project_page._reading_preview(text), lead)
        for lead in ("x" * 901, "\n".join(["line"] * 11), "Ready. " * 130 + "Do not ship.",
                     "Ready.\n\n## Details\nA.\n\n--- Run second ---\nDo not ship."):
            payload = {}
            project_page._set_preview(payload, lead + "\n\n## Details\nEvidence")
            self.assertEqual(payload["preview"], "")
            self.assertTrue(payload["preview_incomplete"])

    def test_repeated_code_examples_do_not_mask_a_real_caveat(self):
        lead = "Latency improved.\n\n## Details\n"
        for mark, other in (("`", "~"), ("~", "`")):
            with self.subTest(fence=mark):
                example = ("  " + mark * 4 + "text\r\n" + other * 3 + "\n" + mark * 3 + "\n"
                           + "Caveat: sample\n" * 16000 + mark * 5 + "  \r\n")
                payload = {}
                project_page._set_preview(payload, lead + example)
                self.assertNotIn("preview_caveat", payload)
                text = lead + example + "## Ограничения\r\n\r\nCold cache.\r\n\r\nOne host.\r\n## Plan\r\nRepeat."
                project_page._set_preview(payload, text)
                self.assertEqual(payload["preview_caveat"], "Cold cache.\r\n\r\nOne host.")

    def test_many_visible_labels_leave_the_missing_caveat_intact(self):
        text = ("One sample.\n\n## Details\n" + "Caveat: One sample.\n" * 12000
                + "**Caveat:** Cold cache.\n\nNext paragraph.")
        payload = {}
        project_page._set_preview(payload, text)
        self.assertEqual(payload["preview_caveat"], "Cold cache.")
        project_page._set_preview(payload, text + "\nLimitations: Only one host.")
        self.assertEqual(payload["preview_caveat"], "")


class TrackerMapTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory(prefix="richi-tracker-map-test-")
        self.addCleanup(root.cleanup)
        self.database = Path(root.name).resolve() / "store.db"
        with closing(memory.connect(self.database, create=True)) as conn:
            memory.initialize(conn, self.database)
            with memory.transaction(conn):
                for project in ("alpha", "beta"):
                    memory.project_put(conn, {"id": project, "name": project.title()})
                memory.entry_put(conn, {"kind": "task", "id": "task:source", "title": "Existing task",
                                        "summary": "Existing result", "work_state": "done",
                                        "project_ids": ["alpha"], "knowledge_state": "confirmed"})
        self.start_server(workspace="sandbox")
        _, answer = self.fetch("POST", "/api/session", {"ticket": map_access.issue_ticket(self.database)})
        self.key = answer["secret"]

    def start_server(self, **options):
        server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.database, **options))
        self.port = server.server_address[1]
        self.origin = "http://127.0.0.1:%d" % self.port
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

    def fetch(self, method, path, body=None, key=None, origin=None):
        headers = {"Origin": origin if origin is not None else self.origin}
        if key:
            headers[map_access.HEADER] = key
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)) as client:
            client.request(method, path, body=encoded, headers=headers)
            response = client.getresponse()
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw) if response.getheader("Content-Type").startswith("application/json") else raw

    def write(self, action, request_id, **params):
        body = dict(params, action=action, request_id=request_id)
        body.setdefault("project", "alpha")
        status, result = self.fetch("POST", "/api/tracker", body, key=self.key)
        self.assertEqual(status, 200, result)
        return result

    def listing(self, view, **filters):
        status, result = self.fetch("GET", "/api/tracker?" + urlencode(dict(filters, view=view)))
        self.assertEqual(status, 200, result)
        return result["items"]

    def test_checkpoint_terminal_commands_pin_the_store_even_when_the_cli_uses_another(self):
        for store in (["--workspace", "sandbox"],
                      ["--config", "/path with spaces/it's here", "--db", "/tmp/example $db"]):
            self.start_server(store=store, workspace="sandbox")
            status, card = self.fetch("GET", "/api/tracker/card?ref=entry:task:source&project=alpha&checkpoint_resume=1")
            self.assertEqual(status, 200)
            self.assertEqual(shlex.split(card["checkpoint_cli"]), ["richi", *store])
            continuation = card["checkpoints"]["resume"]["continuation"]
            self.assertTrue(continuation["commands"])
            for cmd in continuation["commands"]:
                self.assertEqual(shlex.split(cmd)[:1 + len(store)], ["richi", *store])
            self.assertNotIn(store[0], continuation["prompt"])

    def test_decisions_are_read_only_scoped_and_paginated_separately_from_board_history(self):
        point = dict(topic="cache", stage="trial", status="rejected", by="agent", summary="Skip cache",
                     why="Peak RSS grew", sources=[{"reference": "run.log", "locator": "line 3", "measurements": [
                         {"metric": "memory", "value": "3*4*5", "unit": "B", "sample": "__trial__"}]}])
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {"id": "shared", "kind": "task", "title": "Shared task",
                                    "summary": "Check both options", "project_ids": ["alpha", "beta"]})
            for index in range(7):
                item = dict(point, id=str(index), base=str(index - 1) if index else None)
                checkpoints.put(conn, "shared", "alpha", item, memory)
            for index in range(5):
                item = dict(point, topic="test" + str(index), id="t" + str(index), base=None)
                checkpoints.put(conn, "shared", "alpha", item, memory)
            checkpoints.put(conn, "shared", "beta", dict(point, id="0", base=None, summary="Beta only"), memory)
            checkpoints.put(conn, "task:source", "alpha", dict(point, id="only", base=None), memory)
        for project, expected in (("alpha", []), ("beta", ["entry:shared"])):
            status, lookup = self.fetch("GET", "/api/project?" + urlencode(dict(project=project, query="Beta only")))
            self.assertEqual(status, 200, lookup)
            self.assertEqual([item["ref"] for item in lookup["items"]], expected)
        url = "/api/tracker/card?ref=entry:shared"
        status, card = self.fetch("GET", url)
        self.assertEqual(status, 200, card)
        self.assertFalse(card["editing"])
        self.assertEqual(card["checkpoints"], {"project": None, "history": False, "topic": None})
        _, chooser = self.fetch("GET", url + "&checkpoints=history&checkpoint_topic=cache")
        self.assertEqual(chooser["checkpoints"], {"project": None, "history": True, "topic": "cache"})
        _, single = self.fetch("GET", "/api/tracker/card?ref=entry:task:source")
        self.assertEqual(single["checkpoints"]["items"][0]["id"], "only")
        _, beta = self.fetch("GET", url + "&project=beta")
        self.assertEqual([p["summary"] for p in beta["checkpoints"]["items"]], ["Beta only"])
        for mode, ids in (("current", ["6"]), ("history", [str(i) for i in reversed(range(7))])):
            path = url + "&project=alpha&checkpoints=" + mode
            seen = []
            for offset in range(0, len(ids) + 5, 5):
                status, card = self.fetch("GET", path + "&checkpoint_offset=" + str(offset))
                self.assertEqual(status, 200, card)
                self.assertFalse(card["history"]["items"])
                page = card["checkpoints"]
                self.assertEqual(page["history"], mode == "history")
                self.assertEqual(page["previous_offset"], offset - 5 if offset else None)
                self.assertEqual(page["has_more"], offset + 5 < len(ids) + 5)
                self.assertEqual(page["next_offset"], offset + 5 if page["has_more"] else None)
                self.assertLessEqual(len(page["items"]), 5)
                seen.extend(p["id"] for p in page["items"])
            self.assertEqual(seen, ["t4", "t3", "t2", "t1", "t0"] + ids)
        path = url + "&project=alpha&checkpoints=history&checkpoint_topic=cache"
        _, page1 = self.fetch("GET", path)
        _, page2 = self.fetch("GET", path + "&checkpoint_offset=5")
        self.assertEqual(page1["checkpoints"]["topic"], "cache")
        self.assertEqual([p["id"] for p in page1["checkpoints"]["items"]], ["6", "5", "4", "3", "2"])
        self.assertEqual([p["id"] for p in page2["checkpoints"]["items"]], ["1", "0"])
        self.assertFalse(page2["checkpoints"]["has_more"])
        for invalid in ("checkpoint_offset=-1", "checkpoint_offset=0&checkpoint_offset=2", "checkpoint_topic=x",
                        "checkpoints=history&checkpoint_topic=",
                        "checkpoint_offset=9999999999999999999999", "checkpoints=write",
                        "checkpoint_before=0", "checkpoint_after=1",
                        "checkpoint_resume=2", "checkpoint_resume_topic=cache",
                        "checkpoint_report=yes"):
            self.assertEqual(self.fetch("GET", url + "&" + invalid)[0], 400)
        status, enriched = self.fetch(
            "GET",
            url + "&project=alpha&checkpoint_resume=1&checkpoint_resume_topic=cache"
            "&checkpoint_before=0&checkpoint_after=6&checkpoint_impact=0&checkpoint_report=1",
        )
        self.assertEqual(status, 200)
        cp = enriched["checkpoints"]
        self.assertEqual(cp["resume"]["topic"], "cache")
        self.assertEqual(cp["resume"]["items"][0]["checkpoint"]["id"], "6")
        self.assertEqual(cp["diff"]["lineage"], "ancestor")
        self.assertEqual(cp["impact"]["target"]["id"], "0")
        report = cp["report"]
        self.assertEqual(report["markdown_sha256"], hashlib.sha256(report["markdown"].encode()).hexdigest())
        self.assertIn("Skip cache", report["before_measurements"])
        self.assertEqual(len(report["measurement_columns"]), 5)
        self.assertEqual(report["measurements"][0]["display_source"], "run.log (line 3)")
        self.assertIn("run.log", report["preview_markdown"])
        self.assertIn("3*4*5 B", report["markdown"])

        def publication():
            return self.fetch("GET", url + "&project=alpha&checkpoint_report=1")[1]["checkpoints"]["report"]

        self.assertEqual(publication()["publication_revision"], report["publication_revision"])
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            checkpoints.put(conn, "shared", "alpha", dict(point, id="7", base="6"), memory)
        newer = publication()
        self.assertEqual(newer["publication_scope"], report["publication_scope"])
        self.assertNotEqual(newer["publication_revision"], report["publication_revision"])
        self.assertNotEqual(newer["markdown_sha256"], report["markdown_sha256"])
        self.assertEqual(self.fetch("GET", "/api/tracker/card?ref=entry:task:source&project=beta")[0], 404)

    def test_checkpoint_tree_lists_one_lane_and_jumps_across_projects_and_pages_safely(self):
        task = "task:timeline"
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {"id": task, "kind": "task", "title": "Trial",
                                    "summary": "Test two paths", "project_ids": ["alpha", "beta"]})

            def put(cid, topic, *, base=None, project="alpha", status="done", summary=None, **extra):
                checkpoints.put(conn, task, project, dict(
                    id=cid, topic=topic, base=base, stage="test", status=status, by="tester",
                    summary=summary or topic, why="Measure", sources=[{"reference": "trial.log"}], **extra), memory)

            put("a", "initial")
            put("a", "unrelated", project="beta")
            put("b", "plan", depends_on=["a"])
            put("t1", "cache", branch_from="b", depends_on=["b"])
            put("c", "next")
            put("s", "sibling", branch_from="b", status="in_progress")
            put("t2", "cache", base="t1", status="in_progress", summary="x" * 500, depends_on=["b"])
            put("nested", "nested", branch_from="t1")
            put("replacement", "plan", base="b")
            for i in range(101):
                put("r" + str(i), "long", base="r" + str(i - 1) if i else None, branch_from="s",
                    status="in_progress" if not i else "done")
            for i in range(21):
                put("m" + str(i), "main trial", base="m" + str(i - 1) if i else None)

        url = "/api/tracker/card?ref=entry:" + task

        def page(**params):
            query = urlencode({"project": "alpha", "checkpoints": "tree", **params})
            status, card = self.fetch("GET", url + "&" + query)
            self.assertEqual(status, 200, card)
            return card["checkpoints"]

        for mode in ("tree", "summary", "diagram"):
            status, chooser = self.fetch("GET", url + "&checkpoints=" + mode)
            self.assertEqual(status, 200)
            self.assertIsNone(chooser["checkpoints"]["project"])
            self.assertTrue(chooser["checkpoints"][mode])
            for key in ("items", "latest", "total", "lane"):
                self.assertNotIn(key, chooser["checkpoints"])
        self.assertEqual(page(checkpoints="summary"), dict(
            project="alpha", summary=True, total=130, branch_count=4, active_count=2, attention_count=1,
            latest=dict(id="t2", topic="cache", stage="test", status="in_progress", summary="x" * 179 + "…")))
        beta = page(project="beta", checkpoints="summary")
        self.assertEqual((beta["total"], beta["active_count"], beta["latest"]["topic"]), (1, 0, "unrelated"))
        diagram = page(checkpoints="diagram")
        self.assertEqual((diagram["total"], diagram["next_offset"]), (130, None))
        self.assertEqual([p["number"] for p in diagram["items"]], list(range(1, 131)))
        self.assertEqual(diagram["items"][5], dict(
            id="t2", number=6, topic="cache", stage="test", status="in_progress",
            summary="x" * 179 + "…", branch_from="b", current=True, needs_recheck=True))
        self.assertEqual(diagram["items"][6]["branch_from"], "t1")
        self.assertFalse(diagram["items"][2]["current"])
        self.assertNotIn("branch_from", diagram["items"][7])
        self.assertEqual([p["topic"] for p in page(project="beta", checkpoints="diagram")["items"]], ["unrelated"])
        self.assertEqual([p["topic"] for p in page(project="beta", checkpoint_lane="a")["items"]], ["unrelated"])
        for bad in ("checkpoints=tree&checkpoint_topic=initial", "checkpoints=tree&checkpoint_lane=",
                    "checkpoints=history&checkpoint_lane=s", "checkpoint_lane=t1", "checkpoints=tree&checkpoint_lane=z",
                    "checkpoints=tree&checkpoint_lane=s&checkpoint_lane=b", "checkpoints=summary&checkpoint_offset=0",
                    "checkpoints=summary&checkpoint_impact=b", "checkpoints=summary&checkpoint_report=1",
                    "checkpoints=diagram&checkpoint_impact=b", "checkpoints=diagram&checkpoint_lane=t1",
                    "checkpoints=diagram&checkpoint_pick=b", "checkpoints=diagram&checkpoint_report=1",
                    "checkpoints=diagram&checkpoint_offset=-1", "checkpoints=diagram&checkpoint_offset=1&checkpoint_offset=2",
                    "project=beta&checkpoints=tree&checkpoint_pick=b",
                    "project=beta&checkpoints=tree&checkpoint_lane=t1", "project=beta&checkpoints=tree&checkpoint_impact=b"):
            with self.subTest(query=bad):
                query = bad if bad.startswith("project=") else "project=alpha&" + bad
                status, denied = self.fetch("GET", url + "&" + query)
                self.assertEqual(status, 400)
                self.assertNotIn("checkpoints", denied)

        main = page()
        self.assertIsNone(main["lane"])
        self.assertEqual(main["revision_count"], diagram["total"])
        self.assertEqual((main["total"], main["latest_id"], main["branch_count"]), (25, "m20", 4))
        self.assertEqual((main["offset"], main["previous_offset"], main["next_offset"]), (0, None, 20))
        self.assertEqual([p["id"] for p in main["items"]], ["m" + str(i) for i in range(1, 21)])
        older = page(checkpoint_lane="a", checkpoint_offset=main["next_offset"])
        self.assertEqual((older["previous_offset"], older["has_more"], older["latest_id"]), (0, False, "m20"))
        self.assertEqual([p["id"] for p in older["items"]], ["a", "b", "c", "replacement", "m0"])
        self.assertEqual([p["number"] for p in older["items"]], [1, 2, 4, 8, 110])
        # A newer preview for the first sibling cannot move its branch to a later revision or reorder it.
        self.assertEqual(older["items"][1]["branches"], [
            dict(id="t2", topic="cache", count=2, child_count=1, status="in_progress", summary="x" * 179 + "…", needs_recheck=True),
            dict(id="s", topic="sibling", count=1, child_count=1, status="in_progress", summary="sibling", needs_recheck=False),
        ])
        self.assertFalse(older["items"][3]["branches"])
        self.assertEqual(page(checkpoint_pick="b"), older)
        side = page(checkpoint_lane="t1")
        self.assertEqual(side["revision_count"], diagram["total"])
        self.assertEqual(side["lane"], dict(id="t2", topic="cache", origin_id="b", origin_number=2))
        self.assertEqual([p["number"] for p in side["items"]], [3, 6])
        self.assertEqual(side["items"][0]["branches"][0]["id"], "nested")
        self.assertEqual(page(checkpoint_lane="nested")["lane"]["origin_number"], 3)
        latest = page(checkpoint_lane="r0")
        self.assertEqual((latest["total"], latest["latest_id"], latest["next_offset"]), (101, "r100", 20))
        self.assertEqual([p["id"] for p in latest["items"]], ["r" + str(i) for i in range(81, 101)])
        jump = page(checkpoint_lane="t2", checkpoint_offset=20, checkpoint_impact="r0")
        self.assertEqual((jump["offset"], jump["previous_offset"], jump["next_offset"]), (100, 80, None))
        self.assertEqual(jump["lane"], dict(id="r100", topic="long", origin_id="s", origin_number=5))
        self.assertEqual([p["id"] for p in jump["items"]], ["r0"])
        selected = page(checkpoint_lane="nested", checkpoint_offset=0, checkpoint_impact="b")
        self.assertIsNone(selected["lane"])
        self.assertEqual(selected["offset"], 20)
        self.assertEqual(selected["items"][1]["current"], False)
        # A branch is not itself a logical dependency. The sibling never used b as evidence.
        self.assertEqual([r["chain"] for r in selected["impact"]["affected_checkpoints"]], [["b", "t2"], ["b", "t1"]])

    def test_diagram_invalidates_historical_evidence_outside_the_open_lane(self):
        url = "/api/tracker/card?ref=entry:task:source&project=alpha&checkpoints="
        proof = dict(id="proof", kind="note", title="Trial log", summary="Initial", project_ids=["alpha"])
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, proof)
            for cid, topic, ref, fields in (
                ("root", "main", "main.log", {}),
                ("b1", "trial", "entry:proof", {"branch_from": "root"}),
                ("b2", "trial", "trial.log", {"base": "b1"}),
            ):
                point = dict(id=cid, topic=topic, base=None, stage="test", status="done", by="tester",
                             summary=cid, why="Measure", sources=[{"reference": ref}])
                checkpoints.put(conn, "task:source", "alpha", dict(point, **fields), memory)

        def token():
            return self.fetch("GET", url + "tree")[1]["checkpoints"]["diagram_validity"]

        def stale():
            return [p["id"] for p in self.fetch("GET", url + "diagram")[1]["checkpoints"]["items"]
                    if p["needs_recheck"]]

        before = token()
        self.assertEqual(stale(), [])
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, dict(proof, id="other", project_ids=["beta"]))
        self.assertEqual(token(), before)
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, dict(proof, summary="Revised"))
        after = token()
        self.assertNotEqual(after, before)
        self.assertEqual(stale(), ["b1"])
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, dict(proof, project_ids=["beta"]))
        self.assertNotEqual(token(), after)

    def test_checkpoint_diagram_pagination_is_stable_across_appends(self):
        task = "task:source"
        url = "/api/tracker/card?ref=entry:" + task + "&checkpoints=diagram"
        self.assertEqual(self.fetch("GET", url + "&project=beta")[0], 404)
        self.assertEqual(self.fetch("GET", "/api/tracker/card?ref=project:alpha&checkpoints=diagram")[0], 400)
        status, empty = self.fetch("GET", url)
        self.assertEqual(status, 200)
        self.assertEqual(set(empty), {"checkpoints", "store_id", "workspace"})
        self.assertEqual(empty["checkpoints"], dict(diagram=True, project="alpha", total=0, items=[], next_offset=None))
        point = dict(stage="test", status="done", by="tester", summary="Result", why="Evidence",
                     sources=[{"reference": "trial.log"}])
        with closing(memory.connect(self.database)) as conn:
            with memory.transaction(conn):
                checkpoints.put(conn, task, "alpha", dict(point, id="root", topic="start", base=None), memory)
                checkpoints.put(conn, task, "alpha", dict(point, id="1", topic="trial", base=None,
                                                           branch_from="root"), memory)
                for i in range(2, 251):
                    checkpoints.put(conn, task, "alpha", dict(point, id=str(i), topic="trial", base=str(i - 1)), memory)
            status, card = self.fetch("GET", url)
            self.assertEqual(status, 200)
            first = card["checkpoints"]
            self.assertEqual((first["total"], first["next_offset"], len(first["items"])), (251, 250, 250))
            self.assertEqual(first["items"][-1]["id"], "249")
            with memory.transaction(conn):
                checkpoints.put(conn, task, "alpha", dict(point, id="last", topic="trial", base="250"), memory)
        status, card = self.fetch("GET", url + "&checkpoint_offset=" + str(first["next_offset"]))
        self.assertEqual(status, 200)
        last = card["checkpoints"]
        self.assertEqual((last["total"], last["next_offset"]), (252, None))
        self.assertEqual([(p["id"], p["number"], p["branch_from"], p["current"]) for p in last["items"]],
                         [("250", 251, "root", False), ("last", 252, "root", True)])

    def test_empty_checkpoint_summary_and_tree(self):
        url = "/api/tracker/card?ref=entry:task:source&checkpoints="
        status, card = self.fetch("GET", url + "summary")
        self.assertEqual(status, 200)
        self.assertEqual(card["checkpoints"], dict(project="alpha", summary=True, total=0, branch_count=0,
                                                  active_count=0, attention_count=0, latest=None))
        status, card = self.fetch("GET", url + "tree")
        self.assertEqual(status, 200)
        page = card["checkpoints"]
        self.assertEqual((page["items"], page["total"], page["lane"], page["latest_id"]), ([], 0, None, None))

    def test_capture_promote_or_attach_and_restore(self):
        capture = dict(text="Investigate vector memory", source="entry:task:source")
        receipt = self.write("capture", "capture-1", **capture)
        self.assertEqual(self.write("capture", "capture-1", **capture), receipt)
        todo = receipt["id"]
        [card] = self.listing("todos", project="alpha")
        self.assertEqual((card["id"], card["source_ref"]), (todo, "entry:task:source"))
        self.assertEqual(self.listing("todos", project="beta"), [])
        self.write("defer", "defer-1", todo_id=todo)
        self.assertEqual([c["id"] for c in self.listing("deferred")], [todo])
        self.write("restore", "restore-1", todo_id=todo)
        first = self.write("promote", "promote-1", todo_id=todo, outcome="Measure peak RSS")
        self.assertEqual(self.write("promote", "promote-1", todo_id=todo, outcome="Measure peak RSS"), first)
        for action, args in [("defer", {}), ("restore", {}), ("promote", {"task_id": "task:source"})]:
            status, conflict = self.fetch("POST", "/api/tracker", dict(args, project="alpha", action=action,
                                          todo_id=todo, request_id="stale-" + action), key=self.key)
            self.assertEqual((status, conflict["code"], conflict["task_id"]), (409, "conflict", first["task_id"]))
        _, detail = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": "entry:" + todo, "project": "alpha"}))
        history = detail["history"]["items"]
        self.assertEqual([event["action"] for event in history], ["promote", "restore", "defer", "capture"])
        self.assertTrue(all(event["recorded_at"] for event in history))
        self.assertEqual(self.fetch("GET", "/api/tracker/card?" + urlencode(
            {"ref": "entry:" + todo, "project": "beta"}))[0], 404)
        direct = self.write("add", "add-1", project="beta", text="Artifact storage", outcome="Retrieve one artifact")
        self.assertEqual({c["id"] for c in self.listing("backlog")}, {first["task_id"], direct["id"]})
        _, detail = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": "entry:" + direct["id"]}))
        for view in ("backlog", "tasks", "all"):
            for query in (detail["card"]["id"], direct["id"]):
                self.assertEqual([row["id"] for row in self.listing(view, project="beta", query=query)], [direct["id"]])
        self.assertEqual([c["id"] for c in self.listing("promoted", task_id=first["task_id"])], [todo])
        other = self.write("capture", "capture-2", text="Source from another run")["id"]
        self.write("promote", "attach-1", todo_id=other, task_id="task:source")
        [old] = self.listing("tasks", project="alpha", query="task:source")
        self.assertEqual((old["title"], old["work_state"]), ("Existing task", "done"))

    def test_archived_research_displays_its_recorded_choice_without_changing_full_text(self):
        body = ("Hypotheses & criteria: prepare\nMeasurements: collect\n"
                "Verified observations & trade-offs: p95 fell by 3 ms.\nOutcome (record_experiment_only): No rollout.")
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            for entry_id, tags in (("archived", ["scenario:engineering-research"]), ("plain", [])):
                memory.entry_put(conn, {"id": entry_id, "kind": "experiment", "title": "Trial", "summary": body,
                                        "project_ids": ["alpha"], "tags": tags})
        for entry_id in ("archived", "plain"):
            status, card = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": "entry:" + entry_id, "project": "alpha"}))
            self.assertEqual(status, 200)
            self.assertEqual(card["card"]["summary"], body)
            if entry_id == "archived":
                self.assertEqual(card["research_result"], {"choice": "record_experiment_only", "comment": "No rollout.",
                                                          "observations": "p95 fell by 3 ms."})
            else:
                self.assertNotIn("research_result", card)

    def test_long_card_previews_keep_measured_outcomes_with_their_limits(self):
        lead = ("One worker failed with two standbys available.\n\n"
                "The two recovery times were 1.57 s and 36.9 s.\n"
                "Different roles and request rates prevent a general recovery-time guarantee.")
        stage = "The change remains a candidate for a controlled trial. " * 7
        metric = "For the baseline serving pool and the candidate pool, " + "under the recorded workload, " * 5 + "the observed pauses were 1.57 s and 36.9 s."
        population = "The baseline served customers while the candidate received copied requests."
        comparison = stage.strip() + "\n\n" + metric + " " + population
        cases = {"comparison": (lead + "\n\n" + "x" * 800, lead),
                 "authored": (population + "\n\n## Подробности\n\n" + comparison, population),
                 "second-paragraph": (comparison + " " + "Detailed inputs and worker configuration " * 18 + ".", comparison),
                 "long-identifier": ("x" * 810, "x" * 700),
                 "already-partial": ("Measured sample.\n[…]\nOld note.", "")}
        source = {"reference": "https://example.test/run", "locator": "row 3", "measurements": [
            {"metric": "Recovery", "value": value, "unit": "s", "sample": sample}
            for value, sample in (("36.9", "Two available standbys"), ("4.3", "One available standby"),
                                  ("20.3", "Three available standbys"))]}
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            for entry_id, (summary, _) in cases.items():
                memory.entry_put(conn, {"id": entry_id, "kind": "task", "title": entry_id,
                                        "summary": summary, "sources": [source], "project_ids": ["alpha"]})
        _, catalog = self.fetch("GET", "/api/project?project=alpha&view=knowledge")
        catalog = {row["ref"]: row for row in catalog["items"]}
        for entry_id, (summary, preview) in cases.items():
            ref = "entry:" + entry_id
            with self.subTest(entry=entry_id):
                _, detail = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": ref, "project": "alpha"}))
                self.assertEqual(detail["card"]["summary"], summary)
                self.assertEqual(detail["card"]["sources"][0]["measurements_omitted"], 3)
                self.assertEqual(detail["card"]["sources"][0]["measurement_preview"], source["measurements"][:2])
                self.assertNotIn("measurements", detail["card"]["sources"][0])
                status, opened = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": ref, "project": "alpha", "full": 1}))
                self.assertEqual(status, 200)
                self.assertEqual(opened["card"]["sources"], [source])
                self.assertEqual(detail["summary_excerpt"], preview)
                for listing in (catalog[ref], self.listing("tasks", project="alpha", query=entry_id)[0]):
                    self.assertEqual(listing["preview"], preview)
                    if entry_id == "already-partial":
                        self.assertTrue(detail["preview_incomplete"])
                        self.assertTrue(listing["preview_incomplete"])
                    [citation] = listing["measurement_sources"]
                    self.assertEqual(citation["measurement_preview"], source["measurements"][:2])
                    self.assertNotIn("measurements", citation)
                    self.assertEqual(citation["locator"], source["locator"])

    def test_explicit_caveat_outside_the_lead_remains_complete_in_web_views(self):
        lead = "Queue latency was 1.57 ms. " + "The sample contained two batches. " * 25
        limits = "Only requests under 2.50 MiB were included. This excludes retries."
        records = {"english": lead + "\n\n## Limitations\n\n" + limits + "\n\n## Plan\nMore data.",
                   "russian": lead + "\n\nОграничения: " + limits + "\nИсточники: trace 1",
                   "visible": "Latency fell.\n\nОграничение: " + limits + "\n\n" + lead,
                   "prose": lead + "We discussed limitations: nothing else was measured.",
                   "code": lead + "\n```\nLimitations: placeholder text\n```",
                   "long-limit": lead + "\n\nCaveats: " + "Unbounded qualification. " * 40}
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            for identity, summary in records.items():
                memory.entry_put(conn, {"id": identity, "kind": "task", "title": identity,
                                        "summary": summary, "project_ids": ["alpha"]})
        _, catalog = self.fetch("GET", "/api/project?project=alpha&view=knowledge")
        for identity, summary in records.items():
            ref = "entry:" + identity
            with self.subTest(identity=identity):
                _, card = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": ref, "project": "alpha"}))
                self.assertEqual(card["card"]["summary"], summary)
                item = next(row for row in catalog["items"] if row["ref"] == ref)
                tracker_row = next(row for row in self.listing("tasks", project="alpha") if row["id"] == identity)
                for projection in (card, item, tracker_row):
                    if identity in {"english", "russian"}:
                        self.assertEqual(projection["preview_caveat"], limits)
                    elif identity == "long-limit":
                        self.assertEqual(projection["preview_caveat"], "")
                    else:
                        self.assertNotIn("preview_caveat", projection)

    def test_project_knowledge_scope_and_navigation(self):
        source = [{"reference": "https://example.test/usage"}]
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            for kind in ("tool", "concept"):
                memory.graph.put(conn, dict(kind=kind, id=kind, title="Поиск", summary="Material",
                                            knowledge_state="confirmed", sources=source), "entity", memory)
            for kind, start, end in (("uses_tool", "entry:task:source", "entity:tool"),
                                      ("used_in", "entity:concept", "project:alpha")):
                memory.graph.put(conn, dict(id=kind, kind=kind, from_ref=start, to_ref=end,
                                            knowledge_state="confirmed", sources=source), "edge", memory)
            memory.entry_put(conn, dict(id="trial", kind="experiment", title="Поиск по названию", summary="Trial",
                                        project_ids=["alpha"], knowledge_state="hypothesis"))
        self.assertEqual(self.fetch("GET", "/project?project=alpha")[0], 200)
        status, overview = self.fetch("GET", "/api/project?project=alpha&limit=1")
        self.assertEqual(status, 200, overview)
        self.assertTrue(overview["has_more"])
        self.assertEqual(overview["counts"], {"materials": 2, "concepts": 1, "tools": 1})
        self.assertEqual(overview["work"], {"todos": 0, "backlog": 0, "board": 0})
        for category in ("tools", "concepts"):
            _, catalog = self.fetch("GET", "/api/project?" + urlencode(dict(
                project="alpha", view="knowledge", category=category, query="ПОИСК")))
            [result] = catalog["items"]
            ref = result["ref"]
            self.assertEqual(self.fetch("GET", "/api/tracker/card?" + urlencode(dict(ref=ref, project="alpha")))[0], 200)
            self.assertEqual(self.fetch("GET", "/api/tracker/card?" + urlencode(dict(ref=ref, project="beta")))[0], 404)
        _, target = self.fetch("GET", "/api/project?project=alpha&kind=experiment&hypothesis=1")
        self.assertEqual([row["ref"] for row in target["items"]], ["entry:trial"])
        _, empty = self.fetch("GET", "/api/project?project=beta&view=knowledge")
        self.assertEqual(empty["items"], [])
        self.assertEqual(self.fetch("GET", "/api/project?project=absent")[0], 404)
        self.assertEqual(self.fetch("GET", "/api/project?project=alpha&category=other")[0], 400)

    def test_stickers_keep_origin_and_destination_through_board_transitions(self):
        task = self.write("add", "work", text="Investigate", outcome="Record results")["id"]
        ref = "entry:" + task
        stickers = []
        for i in range(6):
            todo = self.write("capture", "sticker-" + str(i), text="Idea " + str(i), source=ref)["id"]
            stickers.append(todo)
        promoted = self.write("promote", "promote-sticker", todo_id=todo, outcome="Follow-up")["task_id"]
        self.write("capture", "elsewhere", project="beta", text="Related from another project", source=ref)
        self.write("plan", "plan-work", task_id=task)
        assignment = self.write("claim", "take-work", task_id=task, revision=1)
        _, board = self.fetch("GET", "/api/tracker/board?project=alpha")
        [active] = board["columns"]["in_progress"]["items"]
        self.assertEqual((active["id"], active["thought_count"], active["owner"]), (task, 6, "human:local"))
        self.assertEqual([item["id"] for item in board["queue"]["items"]], [promoted])
        _, task_card = self.fetch("GET", "/api/tracker/card?" + urlencode(dict(project="alpha", ref=ref)))
        self.assertTrue(task_card["stickers"]["has_more"])
        self.assertEqual(len(task_card["stickers"]["items"]), 5)
        omitted = (set(stickers) - {s["id"] for s in task_card["stickers"]["items"]}).pop()
        _, deep_link = self.fetch("GET", "/api/tracker/card?" + urlencode(dict(project="alpha", ref=ref, thought=omitted)))
        self.assertEqual(deep_link["stickers"]["focused"]["id"], omitted)
        notes = self.listing("all", project="alpha", source_ref=ref)
        self.assertEqual(len(notes), 6)
        self.assertEqual(len(self.listing("all", source_ref=ref)), 7)
        _, detail = self.fetch("GET", "/api/tracker/card?" + urlencode(dict(ref="entry:" + todo, project="alpha")))
        [origin] = detail["memberships"]
        self.assertEqual((origin["source_ref"], origin["source_title"], origin["source_stage"], origin["source_owner"],
                          origin["source_in_project"], origin["task_id"]),
                         (ref, "Investigate", "in_progress", "human:local", True, promoted))
        self.assertFalse(self.listing("todos", project="beta")[0]["source_in_project"])
        _, overview = self.fetch("GET", "/api/project?project=alpha")
        self.assertEqual(overview["work"], {"backlog": 1, "board": 1, "todos": 5})
        self.write("finish", "finish-work", task_id=task, revision=assignment["revision"],
                   claim_id=assignment["claim_id"], result="Recorded findings")
        _, knowledge = self.fetch("GET", "/api/project?project=alpha&view=knowledge&kind=task")
        finished = next(item for item in knowledge["items"] if item["ref"] == ref)
        self.assertEqual((finished["board_stage"], finished["knowledge_state"]), ("done", "hypothesis"))

    def test_board_directory_uses_detected_and_custom_agents(self):
        agents = [dict(id=id_, name=id_.title(), builtin=builtin, detected=detected, connection=None)
                  for id_, builtin, detected in (("installed", True, True), ("missing", True, False),
                                                 ("private-assistant", False, False))]
        with patch.object(serve.agent_commands, "listing",
                          return_value=dict(agents=agents, problem=None, connections_problem=None)):
            status, directory = self.fetch("GET", "/api/tracker/agents")
        self.assertEqual(status, 200, directory)
        self.assertEqual([agent["id"] for agent in directory["agents"]], ["installed", "private-assistant"])
        self.assertFalse(directory["incomplete"])

    def test_read_only_origin_validation_and_query_shape(self):
        _, page = self.fetch("GET", "/tracker?project=alpha")
        self.assertIn('id="capture"', page)
        self.assertIn('id="lookup"', page)
        self.assertIn("Expected outcome", page)
        _, main = self.fetch("GET", "/")
        self.assertIn('href="/tracker"', main)
        self.assertIn('href="/board"', main)
        public = self.fetch("GET", "/api/tracker?view=backlog")[1]
        self.assertFalse(public["editing"])
        self.assertEqual([p["id"] for p in public["projects"]], ["alpha", "beta"])
        entitled = self.fetch("GET", "/api/tracker", key=self.key)[1]
        self.assertTrue(entitled["editing"])
        self.assertEqual(entitled["store_id"], public["store_id"])
        body = dict(action="capture", project="alpha", text="One idea", request_id="must-not-apply")
        for key, origin in ((None, self.origin), (self.key, "http://other.invalid"), (self.key, "")):
            with self.subTest(key=bool(key), origin=origin):
                self.assertEqual(self.fetch("POST", "/api/tracker", body, key, origin)[0], 403)
        for invalid in ("limit=-1", "view=unknown", "project=alpha&project=beta", "bogus=1"):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.fetch("GET", "/api/tracker?" + invalid)[0], 400)
        self.assertEqual(self.listing("todos"), [])

    def test_reading_an_older_store_requests_explicit_migration(self):
        with closing(memory.connect(self.database)) as conn:
            conn.execute("PRAGMA user_version = 3")
        status, result = self.fetch("GET", "/api/tracker")
        self.assertEqual((status, result["code"]), (409, "migration_required"))
        self.assertEqual(shlex.split(result["migration_command"]),
                         ["richi", "--workspace", "default", "--db", str(self.database), "migrate"])
        self.start_server(workspace="sandbox", store=["--workspace", "sandbox"])
        _, named = self.fetch("GET", "/api/tracker")
        self.assertEqual(named["migration_command"], "richi --workspace sandbox migrate")
        with closing(memory.connect(self.database, readonly=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 3)
        status, card = self.fetch("GET", "/api/tracker/card?ref=entry%3Atask%3Asource")
        self.assertEqual((status, card["card"]["native_id"]), (200, "task:source"))
        self.assertNotIn("history", card)

    def test_artifact_draft_keeps_project_overview_and_task_card_until_migration(self):
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            previous_artifact_layout(conn, 4)
        status, page = self.fetch("GET", "/api/project?project=alpha")
        self.assertEqual(status, 200)
        self.assertEqual(page["project_card"]["native_id"], "alpha")
        self.assertNotIn("work", page)
        status, card = self.fetch("GET", "/api/tracker/card?ref=entry:task:source&project=alpha")
        self.assertEqual((status, card["card"]["native_id"]), (200, "task:source"))
        self.assertNotIn("history", card)
        self.assertFalse(card["board_available"])
        status, data = self.fetch("GET", "/api/tracker?project=alpha")
        self.assertEqual((status, data["code"]), (409, "migration_required"))

    def test_v4_tracker_stays_editable_and_board_requires_explicit_migration(self):
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            conn.execute("DROP TABLE tracker_board")
            conn.execute("PRAGMA user_version=4")
        self.start_server(workspace="sandbox", store=["--workspace", "sandbox"])
        captured = self.write("capture", "v4-capture", text="Keep working in this store")["id"]
        self.assertEqual([r["id"] for r in self.listing("todos")], [captured])
        _, public = self.fetch("GET", "/api/tracker?view=backlog")
        self.assertFalse(public["board_available"])
        self.assertEqual(self.fetch("GET", "/board?project=alpha")[0], 200)
        status, error = self.fetch("GET", "/api/tracker/board?project=alpha")
        self.assertEqual((status, error["code"], error["migration_command"]),
                         (409, "migration_required", "richi --workspace sandbox migrate"))
        with closing(memory.connect(self.database, readonly=True)) as conn:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 4)

    def test_editable_task_card_reviews_only_its_project_and_confirms_disabled_rules(self):
        task = self.write("add", "add", text="Review", outcome="Record findings")["id"]
        params = dict(project="alpha", task_id=task)
        path = "/api/tracker/card?" + urlencode({"ref": "entry:" + task})
        scoped = path + "&project=alpha"
        self.write("plan", "plan", **params)
        self.assertEqual(self.fetch("GET", scoped, key=self.key)[1]["task_rules"]["version"], 0)
        add = dict(params, action="task-rule-add", text="Only synthetic results", revision=1, expected_version=0)
        self.assertEqual(self.fetch("POST", "/api/tracker", add)[0], 403)
        self.assertEqual(self.fetch("POST", "/api/tracker", dict(add, actor="chat:a"), self.key)[0], 400)
        self.assertEqual(self.fetch("POST", "/api/tracker", dict(add, project="beta"), self.key)[0], 404)
        self.assertEqual(self.fetch("POST", "/api/tracker", add, self.key)[1]["version"], 1)
        self.assertEqual(self.fetch("POST", "/api/tracker", add, self.key)[0], 409)
        claim = self.write("claim", "claim", revision=1, **params)
        active = self.fetch("GET", scoped, key=self.key)[1]["task_rules"]
        self.assertEqual(active["rules"][0]["text"], add["text"])
        self.assertNotIn("review_token", active)
        self.assertNotIn("task_rules", self.fetch("GET", scoped)[1])
        self.assertNotIn("task_rules", self.fetch("GET", path, key=self.key)[1])
        result = self.write("finish", "finish", revision=2, claim_id=claim["claim_id"], result="Done", **params)
        self.assertTrue(result["task_rules_disabled"])
        self.assertNotIn(add["text"], json.dumps(result))
        review = self.fetch("GET", scoped, key=self.key)[1]["task_rules"]
        self.assertEqual(review["board_stage"], "done")
        self.assertEqual(review["rules"], active["rules"])
        delete = dict(params, action="task-rules-delete", revision=3, expected_version=review["version"],
                      review_token=review["review_token"])
        self.assertEqual(self.fetch("POST", "/api/tracker", delete)[0], 403)
        self.assertEqual(self.fetch("POST", "/api/tracker", dict(delete, request_id="illegal-retry"), self.key)[0], 400)
        self.assertEqual(self.fetch("POST", "/api/tracker", dict(delete, review_token="bad"), self.key)[0], 409)
        status, deleted = self.fetch("POST", "/api/tracker", delete, self.key)
        self.assertEqual((status, deleted["version"], deleted["deleted_version"], deleted["rules"]), (200, 0, 1, []))
        self.assertNotIn("review_token", deleted)
        self.assertEqual(self.fetch("POST", "/api/tracker", delete, self.key)[0], 409)
        self.assertNotIn(add["text"], json.dumps(self.fetch("GET", scoped, key=self.key)[1]))

    def test_invalid_task_rule_bytes_leave_the_card_readable_and_block_mutations(self):
        task = self.write("add", "add", text="Review", outcome="Record findings")["id"]
        params = dict(project="alpha", task_id=task)
        self.write("plan", "plan", **params)
        path = "/api/tracker/card?" + urlencode({"ref": "entry:" + task, "project": "alpha"})
        add = dict(params, action="task-rule-add", text="Only synthetic results", revision=1, expected_version=0)
        self.assertEqual(self.fetch("POST", "/api/tracker", add, self.key)[0], 200)
        with closing(memory.connect(self.database)) as conn:
            for value in ("CAST(value AS BLOB)", "CAST(x'ff' AS TEXT)"):
                with self.subTest(value=value):
                    with memory.transaction(conn):
                        conn.execute("UPDATE metadata SET value=" + value + " WHERE key LIKE 'task-rules:%'")
                    status, card = self.fetch("GET", path, key=self.key)
                    self.assertEqual(status, 200)
                    self.assertEqual(card["board"]["board_stage"], "planned")
                    self.assertIn("complete task rule set", card["task_rules_problem"])
                    self.assertNotIn("task_rules", card)
                    self.assertNotIn("task_rules_problem", self.fetch("GET", path)[1])
                    self.assertEqual(self.fetch("POST", "/api/tracker", dict(add, expected_version=1), self.key)[0], 400)

    def test_invalid_store_identity_blocks_deletion_without_hiding_the_finished_card(self):
        task = self.write("add", "add", text="Review", outcome="Record findings")["id"]
        params = dict(project="alpha", task_id=task)
        self.write("plan", "plan", **params)
        add = dict(params, action="task-rule-add", text="Keep private", revision=1, expected_version=0)
        self.assertEqual(self.fetch("POST", "/api/tracker", add, self.key)[0], 200)
        claim = self.write("claim", "claim", revision=1, **params)
        self.write("finish", "finish", revision=2, claim_id=claim["claim_id"], result="Done", **params)
        path = "/api/tracker/card?" + urlencode({"ref": "entry:" + task, "project": "alpha"})
        token = self.fetch("GET", path, key=self.key)[1]["task_rules"]["review_token"]
        delete = dict(params, action="task-rules-delete", revision=3, expected_version=1, review_token=token)
        with closing(memory.connect(self.database)) as conn:
            for name in ("artifact_store_uuid", "artifact_generation"):
                original = conn.execute("SELECT value FROM metadata WHERE key=?", (name,)).fetchone()[0]
                for value in ("CAST(value AS BLOB)", "CAST(x'ff' AS TEXT)"):
                    with self.subTest(name=name, value=value):
                        with memory.transaction(conn):
                            conn.execute("UPDATE metadata SET value=" + value + " WHERE key=?", (name,))
                        status, card = self.fetch("GET", path, key=self.key)
                        self.assertEqual(status, 200)
                        self.assertEqual(card["board"]["board_stage"], "done")
                        self.assertIn("store identity", card["task_rules_problem"])
                        self.assertNotIn("task_rules", card)
                        self.assertNotIn(add["text"], json.dumps(card))
                        self.assertEqual(self.fetch("POST", "/api/tracker", delete, self.key)[0], 400)
                        with memory.transaction(conn):
                            conn.execute("UPDATE metadata SET value=? WHERE key=?", (original, name))
                        self.assertEqual(self.fetch("GET", path, key=self.key)[1]["task_rules"]["review_token"], token)

    def test_invalid_unicode_timestamp_cannot_break_the_finished_task_card(self):
        task = self.write("add", "add", text="Review", outcome="Record findings")["id"]
        params = dict(project="alpha", task_id=task)
        self.write("plan", "plan", **params)
        add = dict(params, action="task-rule-add", text="Keep private", revision=1, expected_version=0)
        self.assertEqual(self.fetch("POST", "/api/tracker", add, self.key)[0], 200)
        claim = self.write("claim", "claim", revision=1, **params)
        self.write("finish", "finish", revision=2, claim_id=claim["claim_id"], result="Done", **params)
        path = "/api/tracker/card?" + urlencode({"ref": "entry:" + task, "project": "alpha"})
        token = self.fetch("GET", path, key=self.key)[1]["task_rules"]["review_token"]
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            key, raw = conn.execute("SELECT key, value FROM metadata WHERE key LIKE 'task-rules:%'").fetchone()
            damaged = json.loads(raw)
            # Some ISO parsers allow any character between date and time.
            damaged["rules"][0]["created_at"] = "2026-01-02\ud80012:00:00Z"
            conn.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps(damaged), key))
        status, card = self.fetch("GET", path, key=self.key)
        self.assertEqual(status, 200)
        self.assertEqual(card["board"]["board_stage"], "done")
        self.assertIn("complete task rule set", card["task_rules_problem"])
        self.assertNotIn("task_rules", card)
        self.assertNotIn(add["text"], json.dumps(card))
        delete = dict(params, action="task-rules-delete", revision=3, expected_version=1, review_token=token)
        self.assertEqual(self.fetch("POST", "/api/tracker", delete, self.key)[0], 400)

    def test_human_recovery_fences_a_claim_and_history_is_public(self):
        task_id = self.write("add", "add-board", text="Measure vector recall", outcome="One report")["id"]
        params = {"project": "alpha", "task_id": task_id}
        self.write("plan", "plan", **params)
        claim = dict(action="claim", revision=1, request_id="claim", **params)
        self.assertEqual(self.fetch("POST", "/api/tracker", claim)[0], 403)
        self.assertEqual(self.fetch("POST", "/api/tracker", claim, self.key, "http://other.invalid")[0], 403)
        self.assertEqual(self.fetch("POST", "/api/tracker", dict(claim, actor="chat:agent"), self.key)[0], 400)
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            agent = tracker.command(conn, "claim", dict(params, revision=1, actor="chat:agent", request_id="agent"))
        status, collision = self.fetch("POST", "/api/tracker", claim, self.key)
        self.assertEqual((status, collision["code"], collision["owner"], collision["board_stage"], collision["revision"]),
                         (409, "conflict", "chat:agent", "in_progress", 2))
        self.assertNotIn(agent["claim_id"], json.dumps(collision))
        returned = self.write("requeue", "return", revision=2, **params)
        self.assertEqual((returned["actor"], returned["board_stage"]), ("human:local", "planned"))
        human = self.write("claim", "human", revision=3, **params)
        self.assertEqual(human["owner"], "human:local")
        self.assertNotEqual(human["claim_id"], agent["claim_id"])
        status, collision = self.fetch("POST", "/api/tracker", dict(params, action="finish", revision=4,
            request_id="wrong-claim", claim_id=agent["claim_id"], result="Old result"), self.key)
        self.assertEqual((status, collision["owner"], collision["revision"]), (409, "human:local", 4))
        self.write("finish", "finish", revision=4, claim_id=human["claim_id"], result="Measured outcome", **params)
        self.assertEqual(self.write("claim", "human", revision=3, **params), human)
        for path in ("/api/tracker/board", "/api/tracker?view=all",
                     "/api/tracker/card?" + urlencode({"ref": "entry:" + task_id})):
            status, public = self.fetch("GET", path)
            self.assertEqual(status, 200, public)
            self.assertNotIn("claim_id", json.dumps(public))
            self.assertNotIn(human["claim_id"], json.dumps(public))
            self.assertNotIn(agent["claim_id"], json.dumps(public))
        self.assertEqual(public["board"]["result"], "Measured outcome")
        self.assertEqual([e["action"] for e in public["history"]["items"]],
                         ["finish", "claim", "requeue", "claim", "plan", "add"])

    def test_board_paginates_each_column_and_uses_enrolled_project_for_actions(self):
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            memory.entry_put(conn, {"kind": "task", "id": "shared", "title": "Shared task", "summary": "Input",
                                    "project_ids": ["alpha", "beta"], "knowledge_state": "confirmed"})
        todo = self.write("capture", "enroll", project="beta", text="Source thought")["id"]
        self.write("promote", "attach", project="beta", todo_id=todo, task_id="shared")
        self.assertEqual(self.listing("all", query="Shared task")[0]["project"], "beta")
        self.write("plan", "plan-shared", project="beta", task_id="shared")
        self.write("claim", "claim-shared", project="beta", task_id="shared", revision=1)
        for project, enrolled in (("alpha", False), ("beta", True)):
            _, detail = self.fetch("GET", "/api/tracker/card?" + urlencode({"project": project, "ref": "entry:shared"}))
            self.assertEqual(detail["board"]["owner"], "human:local")
            self.assertEqual(bool(detail["memberships"]), enrolled)
            self.assertEqual(bool(self.listing("in_progress", project=project)), enrolled)
        self.assertEqual(self.fetch("GET", "/api/tracker/card?project=alpha&ref=project:beta")[0], 404)
        self.assertEqual(self.fetch("GET", "/api/tracker/card?ref=project:beta")[0], 200)
        for n in range(2):
            task = self.write("add", "add" + str(n), text="Planned task " + str(n), outcome="Output")["id"]
            self.write("plan", "plan" + str(n), task_id=task)
        _, first = self.fetch("GET", "/api/tracker/board?limit=1&query=task")
        _, second = self.fetch("GET", "/api/tracker/board?limit=1&query=task&planned_offset=1")
        first, second = first["columns"], second["columns"]
        self.assertEqual(first["planned"]["next_offset"], 1)
        self.assertNotEqual(first["planned"]["items"][0]["id"], second["planned"]["items"][0]["id"])
        self.assertEqual(first["in_progress"], second["in_progress"])
        self.assertEqual(first["in_progress"]["items"][0]["id"], "shared")
        self.assertEqual(first["done"]["items"], [])
        self.assertEqual(self.fetch("GET", "/api/tracker/board?planned_offset=-1")[0], 400)

    def test_exact_cards_and_origins_across_two_project_memberships(self):
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            for task in ("ABC-1", "ABC-10"):
                memory.entry_put(conn, {"id": task, "kind": "task", "title": task, "summary": "Unverified work",
                                        "knowledge_state": "hypothesis", "project_ids": ["alpha", "beta"]})
        refs = {}
        for task, project in (("ABC-1", "alpha"), ("ABC-1", "beta"), ("ABC-10", "alpha")):
            key = project + "-" + task
            todo = self.write("capture", "idea-" + key, text=key, project=project)["id"]
            self.write("promote", "link-" + key, project=project, todo_id=todo, task_id=task)
            refs[key] = todo
        self.assertEqual({r["id"] for r in self.listing("promoted", task_id="ABC-1")},
                         {refs["alpha-ABC-1"], refs["beta-ABC-1"]})
        self.assertEqual([r["id"] for r in self.listing("promoted", project="alpha", task_id="ABC-1")],
                         [refs["alpha-ABC-1"]])
        for ref in ("entry:ABC-1", "entry:" + refs["alpha-ABC-1"], "project:alpha"):
            status, data = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": ref}))
            self.assertEqual(status, 200, data)
            self.assertEqual(data["card"]["id"], ref)
        self.assertEqual(self.fetch("GET", "/api/tracker/card?ref=entry:ABC")[0], 404)
        for scope, expected in (({}, {"alpha", "beta"}), ({"project": "alpha"}, {"alpha"})):
            query = urlencode(dict(scope, ref="entry:ABC-1"))
            _, card = self.fetch("GET", "/api/tracker/card?" + query)
            self.assertEqual({e["project"] for e in card["history"]["items"]}, expected)
