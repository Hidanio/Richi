"""Disk monitoring through the map's read and edit boundaries."""

import io
import json
from email.message import Message
from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from richi import map_access, serve


class SanitizerHTTPTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        database = Path(folder.name).resolve() / "synthetic.db"
        self.settings = SimpleNamespace(database=database, workspace="test")
        self.handler = serve.handler_for(database, workspace="test", settings=self.settings, store=[])
        self.origin = "http://127.0.0.1:19876"
        self.secret = map_access.redeem(database, map_access.issue_ticket(database))
        self.store = self.request("GET", "/api/health")[1]["maintenance_store_key"]

    def request(self, method, path, body=None, key="", origin=None, store=None):
        page = object.__new__(self.handler)
        page.path = path
        page.server = SimpleNamespace(server_address=("127.0.0.1", 19876))
        page.headers = Message()
        page.headers["Host"] = "127.0.0.1:19876"
        page.headers["Origin"] = self.origin if origin is None else origin
        page.headers[map_access.HEADER] = key
        if store is not None:
            page.headers["X-Richi-Sanitizer-Store"] = store
        raw = json.dumps(body).encode()
        page.headers["Content-Type"] = "application/json"
        page.headers["Content-Length"] = str(len(raw))
        page.rfile = io.BytesIO(raw)
        answer = []
        page.send_data = lambda code, data, *args: answer.append((code, data))
        (page.get if method == "GET" else page.post)()
        return answer[0]

    def test_reads_persisted_alert_and_only_explicit_same_origin_actions_touch_scheduler_or_disk(self):
        status = {"enabled": True, "alert": {"id": "notice", "prompt": "Review the experiment"}}
        thresholds = {"enabled": True, "min_free_bytes": 1000000000, "leftover_bytes": 0}
        with patch("richi.sanitizer.status", return_value=status) as read, \
                patch("richi.sanitizer.configure", return_value=status) as configure, \
                patch("richi.sanitizer.check", return_value=status) as check, \
                patch("richi.artifact_workspace.operation_lock"), patch("richi.artifact_workspace.check_pending"):
            self.assertEqual(self.request("GET", "/api/sanitizer", store=self.store), (200, status))
            read.assert_called_once_with(self.settings)
            self.assertEqual(self.request("GET", "/api/sanitizer", store="old")[0], 409)
            for action, body in (("configure", thresholds), ("check", {})):
                path = "/api/sanitizer/" + action
                self.assertEqual(self.request("POST", path, body, store=self.store)[0], 403)
                self.assertEqual(self.request("POST", path, body, self.secret, "https://example.test", self.store)[0], 403)
                self.assertEqual(self.request("POST", path, body, self.secret, store="old")[0], 409)
            for body in (dict(thresholds, enabled=1), dict(thresholds, leftover_bytes=False),
                         dict(thresholds, min_free_bytes=-1), dict(thresholds, path="/tmp"), {}):
                self.assertEqual(self.request("POST", "/api/sanitizer/configure", body, self.secret, store=self.store)[0], 400)
            self.assertEqual(self.request("POST", "/api/sanitizer/check", {"notify": True}, self.secret,
                                          store=self.store)[0], 400)
            configure.assert_not_called()
            check.assert_not_called()
            self.assertEqual(self.request("POST", "/api/sanitizer/configure", thresholds, self.secret,
                                          store=self.store), (200, status))
            configure.assert_called_once_with(self.settings, **thresholds)
            self.assertEqual(self.request("POST", "/api/sanitizer/check", {}, self.secret, store=self.store), (200, status))
            check.assert_called_once_with(self.settings, notify=False)
            check.side_effect = OSError("Temporary storage unavailable")
            self.assertEqual(self.request("POST", "/api/sanitizer/check", {}, self.secret,
                                          store=self.store)[1]["code"], "unavailable")


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class SanitizerBrowserTests(unittest.TestCase):
    def test_maintenance_navigation_saved_alert_copy_dismiss_and_individual_thresholds(self):
        html = (serve.BASE / "map.html").read_text(encoding="utf-8")
        for text in ('id="maintenance-label">Обслуживание', 'href="#settings/punisher">Punisher — качество памяти',
                     'href="#settings/sanitizer">Санитайзер — место на диске'):
            self.assertIn(text, html)
        functions = html[html.index("  function settingsSection(){"):html.index("  function auditPreference(key){")]
        script = """
const assert=require('node:assert/strict');
const elems=new Map(),storage=new Map(),calls=[],CHANGE_TIMEOUT=25000;
function make(tag,cls,text=''){return {textContent:text,hidden:false,children:[],listeners:{},
  addEventListener(name,fn){this.listeners[name]=fn},setAttribute(){},removeAttribute(){},focus(){},select(){},
  append(...children){this.children.push(...children)},replaceChildren(){this.children=[]}}}
const $=id=>{if(!elems.has(id))elems.set(id,make('div'));return elems.get(id)};
const document=make('document');document.createTextNode=text=>text;
const sessionStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
const clip={writeText:async prompt=>{calls.push(prompt)}};
Object.defineProperty(globalThis,'navigator',{value:{clipboard:clip},configurable:true});
const list=v=>Array.isArray(v)?v:[],location={hash:'#settings/sanitizer'};
const setTimeout=()=>1,clearTimeout=()=>{},editKeyProblem=()=>'',inPunisher=()=>location.hash==='#settings/punisher';
let ruleSecret='synthetic-key',mapStoreChanged=false;
const data={enabled:true,min_free_bytes:2e9,leftover_bytes:9e8,
  alert:{id:'a',reasons:['low_disk'],prompt:'Inspect these synthetic paths'},
  last_check:{checked_at:'2026-01-01T10:00:00Z',free_bytes:2,known_bytes:500,item_count:1,
    items:[{path:'/tmp/<fixture>',status:'review',bytes_allocated:500,reason:'external path'}],
    errors:[],items_omitted:0}};
async function readMapData(path,headers){calls.push([path,headers]);return data}
async function sendMapChange(path,change,headers){calls.push([path,change,headers]);return data}
function runPunisher(){calls.push('punisher')}function loadIndexes(){calls.push('indexes')}
""" + functions + """
(async()=>{
  showSettingsSection();
  connectSanitizer({maintenance_store_key:'store',capabilities:['sanitizer']});
  await Promise.resolve();
  assert.equal($('sanitizer-section').hidden,false);assert.equal($('punisher-section').hidden,true);
  assert.equal($('sanitizer-notice').hidden,false);assert.match($('sanitizer-notice-text').textContent,/Свободного места/);
  assert.deepEqual(calls,[['/api/sanitizer',{'X-Richi-Sanitizer-Store':'store'}]]);
  assert.equal($('sanitizer-results').children[0].children[0].textContent,'/tmp/<fixture>');
  renderSanitizer({...data,last_check:{...data.last_check,items:[
    {...data.last_check.items[0],bytes_allocated:0,size_complete:false},
    {...data.last_check.items[0],bytes_allocated:1200,size_complete:false}]}});
  const rows=$('sanitizer-results').children;
  assert.match(rows[0].children[1],/объём не измерен/);assert.match(rows[1].children[1],/измерено .*частично/);
  assert.equal($('sanitizer-free').value,2);assert.equal($('sanitizer-leftover').value,0.9);
  await $('sanitizer-copy').listeners.click();assert.equal(calls.pop(),data.alert.prompt);
  $('sanitizer-dismiss').listeners.click();renderSanitizer(data);assert.equal($('sanitizer-notice').hidden,true);
  renderSanitizer({...data,alert:{...data.alert,id:'next'}});assert.equal($('sanitizer-notice').hidden,false);
  $('sanitizer-form').listeners.input();$('sanitizer-leftover').value=0;
  renderSanitizer(data);assert.equal($('sanitizer-leftover').value,0);
  $('sanitizer-free').valueAsNumber=1.25;$('sanitizer-leftover').valueAsNumber=0;
  $('sanitizer-form').listeners.submit({preventDefault(){}});await Promise.resolve();
  assert.deepEqual(calls.pop(),['/api/sanitizer/configure',{enabled:true,min_free_bytes:1250000000,leftover_bytes:0},
    {'X-Richi-Sanitizer-Store':'store'}]);
  $('sanitizer-check').listeners.click();await Promise.resolve();
  assert.equal(calls.pop()[0],'/api/sanitizer/check');
  renderSanitizer({...data,enabled:false});assert.equal($('sanitizer-notice').hidden,true);
  assert.equal($('sanitizer-handoff').hidden,false);
  renderSanitizer({...data,alert:null});assert.equal($('sanitizer-handoff').hidden,true);
  assert.equal($('sanitizer-prompt').value,'');
  location.hash='#settings/punisher';showSettingsSection();assert.equal(calls.pop(),'punisher');
  location.hash='#settings';showSettingsSection();assert.equal(calls.pop(),'indexes');
  ruleSecret='';renderSanitizer(data);assert.equal($('sanitizer-controls').disabled,true);
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", script], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
