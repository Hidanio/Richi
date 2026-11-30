"""Tracker HTTP contract on a disposable workspace, including the map's edit boundary."""

from contextlib import closing
import http.client
import json
from pathlib import Path
import shlex
import tempfile
import threading
import unittest
from urllib.parse import urlencode

from richi import map_access, memory, serve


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
        _, detail = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": "entry:" + todo, "project": "alpha"}))
        history = detail["history"]["items"]
        self.assertEqual([event["action"] for event in history], ["promote", "restore", "defer", "capture"])
        self.assertTrue(all(event["recorded_at"] for event in history))
        _, other_scope = self.fetch("GET", "/api/tracker/card?" + urlencode({"ref": "entry:" + todo, "project": "beta"}))
        self.assertFalse(other_scope.get("history", {}).get("items"))
        self.assertEqual(other_scope["memberships"], [])
        direct = self.write("add", "add-1", project="beta", text="Artifact storage", outcome="Retrieve one artifact")
        self.assertEqual({c["id"] for c in self.listing("backlog")}, {first["task_id"], direct["id"]})
        self.assertEqual([c["id"] for c in self.listing("promoted", task_id=first["task_id"])], [todo])
        other = self.write("capture", "capture-2", text="Source from another run")["id"]
        self.write("promote", "attach-1", todo_id=other, task_id="task:source")
        [old] = self.listing("tasks", project="alpha", query="task:source")
        self.assertEqual((old["title"], old["work_state"]), ("Existing task", "done"))

    def test_read_only_origin_validation_and_query_shape(self):
        _, page = self.fetch("GET", "/tracker?project=alpha")
        self.assertIn('id="capture"', page)
        self.assertIn('id="lookup"', page)
        self.assertIn("Expected outcome", page)
        _, main = self.fetch("GET", "/")
        self.assertIn('href="/tracker"', main)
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
