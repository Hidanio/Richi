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

from richi import map_access, notifications, serve


class SanitizerHTTPTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        database = Path(folder.name).resolve() / "synthetic.db"
        database.touch()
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

    def test_report_links_open_the_map_on_first_load_and_refresh(self):
        for query in ("disk_group=review&disk_page=6", "disk_page=2&disk_group=keep", "section=scope",
                      "section=growth", "task_files=3"):
            status, html = self.request("GET", "/?" + query)
            self.assertEqual(status, 200, query)
            self.assertIn(b'id="disk-items"', html)
        for query in ("disk_group=other", "disk_page=-1", "disk_group=keep&disk_group=review", "unknown=0"):
            self.assertNotEqual(self.request("GET", "/?" + query)[0], 200, query)

    def test_removal_requires_edit_key_same_origin_store_and_an_explicit_confirmation(self):
        item = {"path": "/synthetic/cache", "checked_at": "one"}
        with patch("richi.sanitizer.removal", return_value={"fingerprint": "a" * 64}) as removal, \
                patch("richi.artifact_workspace.operation_lock"), patch("richi.artifact_workspace.check_pending"):
            for action, body in (("prepare-delete", item), ("delete", dict(item, fingerprint="a" * 64))):
                path = "/api/sanitizer/" + action
                self.assertEqual(self.request("POST", path, body, store=self.store)[0], 403)
                self.assertEqual(self.request("POST", path, body, self.secret, "https://example.test", self.store)[0], 403)
                self.assertEqual(self.request("POST", path, body, self.secret, store="other")[0], 409)
            self.assertEqual(self.request("POST", "/api/sanitizer/delete", item, self.secret, store=self.store)[0], 400)
            removal.assert_not_called()
            self.assertEqual(self.request("POST", "/api/sanitizer/prepare-delete", item, self.secret, store=self.store)[0], 200)
            removal.assert_called_once_with(self.settings, **item)

    def test_reads_persisted_alert_and_only_explicit_same_origin_actions_touch_scheduler_or_disk(self):
        status = {"enabled": True, "alert": {"id": "notice", "prompt": "Review the experiment"}}
        thresholds = {"enabled": True, "min_free_bytes": 1000000000, "leftover_bytes": 0}
        with patch("richi.sanitizer.status", return_value=dict(status)) as read, \
                patch("richi.sanitizer.configure", return_value=dict(status)) as configure, \
                patch("richi.sanitizer.check", return_value=dict(status)) as check, \
                patch("richi.artifact_workspace.operation_lock"), patch("richi.artifact_workspace.check_pending"):
            self.assertEqual(self.request("GET", "/api/sanitizer", store=self.store), (200, dict(status, task_files=[], editing=False)))
            read.assert_called_once_with(self.settings)
            self.assertTrue(self.request("GET", "/api/sanitizer", key=self.secret, store=self.store)[1]["editing"])
            self.assertFalse(self.request("GET", "/api/sanitizer", key="stale", store=self.store)[1]["editing"])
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
                                          store=self.store), (200, dict(status, task_files=[], editing=True)))
            configure.assert_called_once_with(self.settings, **thresholds)
            self.assertEqual(self.request("POST", "/api/sanitizer/check", {}, self.secret, store=self.store), (200, dict(status, task_files=[], editing=True)))
            check.assert_called_once_with(self.settings, discover=True, record=notifications.record_sanitizer)
            with patch("richi.sanitizer_tasks.recent", return_value=[{"receipt": 7}]) as cards:
                for action, body in (("configure", thresholds), ("check", {})):
                    response = self.request("POST", "/api/sanitizer/" + action, dict(body, task_files="7"),
                                            self.secret, store=self.store)
                    self.assertEqual(response[1]["task_files"], [{"receipt": 7}])
                    self.assertEqual(cards.call_args.args[1], 7)
                self.assertEqual(self.request("POST", "/api/sanitizer/check", {"task_files": "0"},
                                              self.secret, store=self.store)[0], 400)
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
        functions = (html[html.index("  const settingsSection="):html.index("  let writingSelection=")]
                     + html[html.index("  let sanitizerStore="):html.index("  function auditPreference(key){")])
        script = """
const assert=require('node:assert/strict');
const history={state:null,replaceState(_,title,url){location.href=url.href;location.search=url.search;}};const elems=new Map(),storage=new Map(),calls=[],CHANGE_TIMEOUT=25000;
function make(tag,cls,text=''){return {textContent:text,hidden:false,children:[],listeners:{},
  querySelectorAll(){return []},addEventListener(name,fn){this.listeners[name]=fn},setAttribute(){},removeAttribute(){},focus(){},select(){},
  append(...children){this.children.push(...children)},replaceChildren(){this.children=[]}}}
const $=id=>{if(!elems.has(id))elems.set(id,make('div'));return elems.get(id)};
const document=make('document');document.createTextNode=text=>text;
const sessionStorage={getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v)};
const clip={writeText:async prompt=>{calls.push(prompt)}};
Object.defineProperty(globalThis,'navigator',{value:{clipboard:clip},configurable:true});
const list=v=>Array.isArray(v)?v:[],location={hash:'#settings/sanitizer',href:'http://localhost/#settings/sanitizer',search:''};
const state={mapStore:['-w','demo']},shellQuote=String;
const setTimeout=()=>1,clearTimeout=()=>{},editKeyProblem=()=>'',inPunisher=()=>location.hash==='#settings/punisher';
const RULE_HEADER='X-Richi-Map-Secret';let ruleSecret='synthetic-key',ruleKeyVersion=1,mapStoreChanged=false;
const diskScan={checked_at:'2026-01-01T10:00:00Z',item_count:3,items_omitted:1,candidate_bytes:400,bytes_allocated:600,
  duplicate_files:{groups:[{file_bytes:100000000,copies:2,paths:['/tmp/sample/a','/tmp/sample/b']}],groups_omitted:0},
  partial:true,directories_checked:48,max_search_depth:12,errors:['one unreadable directory'],roots:['/cache'],prompt:'Check each chosen path before approval.',
  items:[{path:'/cache/<fixture>"',kind:'cache',recommendation:'candidate',bytes_allocated:400,reason:'regenerates'},
         {path:'/repo/working',kind:'worktree',recommendation:'keep',bytes_allocated:200,reason:'modified files'}]};
const data={enabled:true,editing:true,min_free_bytes:2e9,leftover_bytes:9e8,
  alert:{id:'a',reasons:['low_disk'],prompt:'Inspect these synthetic paths'},
  last_check:{checked_at:'2026-01-01T10:00:00Z',free_bytes:2,known_bytes:500,item_count:1,
    items:[{path:'/tmp/<fixture>',status:'review',bytes_allocated:500,reason:'external path'}],
    errors:[],items_omitted:0}};
let nextStatus=null;async function readMapData(path,headers){calls.push([path,headers]);return nextStatus||data}
async function sendMapChange(path,change,headers){calls.push([path,change,headers]);return data}
function runPunisher(){calls.push('punisher')}function loadIndexes(){calls.push('indexes')}
""" + functions + """
(async()=>{
  showSettingsSection();
  connectSanitizer({maintenance_store_key:'store',capabilities:['sanitizer']});
  await Promise.resolve();
  assert.equal($('sanitizer-section').hidden,false);assert.equal($('punisher-section').hidden,true);
  assert.equal($('sanitizer-notice').hidden,false);assert.match($('sanitizer-notice-text').textContent,/Свободного места/);
  assert.deepEqual(calls,[['/api/sanitizer',{'X-Richi-Sanitizer-Store':'store',[RULE_HEADER]:'synthetic-key'}]]);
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
  $('sanitizer-free').valueAsNumber=1.25;$('sanitizer-leftover').valueAsNumber=0;$('sanitizer-growth').valueAsNumber=1;
  $('sanitizer-form').listeners.submit({preventDefault(){}});await Promise.resolve();
  assert.deepEqual(calls.pop(),['/api/sanitizer/configure',{enabled:true,min_free_bytes:1250000000,leftover_bytes:0,growth_bytes:1000000000},
    {'X-Richi-Sanitizer-Store':'store'}]);
  $('sanitizer-check').listeners.click();await Promise.resolve();
  assert.equal(calls.pop()[0],'/api/sanitizer/check');
  renderSanitizer({...data,enabled:false});assert.equal($('sanitizer-notice').hidden,true);
  assert.equal($('sanitizer-handoff').hidden,false);
  renderSanitizer({...data,alert:null});assert.equal($('sanitizer-handoff').hidden,true);
  assert.equal($('sanitizer-prompt').value,'');
  renderSanitizer({...data,last_check:null,alert:null,disk_scan:diskScan});
  assert.equal($('disk-refresh-hint').hidden,false);
  assert.equal($('disk-data').hidden,false);assert.equal($('disk-empty').hidden,true);
  assert.equal($('disk-duplicates').hidden,false);
  assert.equal($('disk-duplicate-groups').children[0].children[1].children[1].textContent,'/tmp/sample/b');
  assert.equal($('disk-count-candidate').textContent,1);
  assert.equal($('disk-count-keep').textContent,1);
  assert.equal($('disk-items').children[0].children.length,1);
  assert.match($('disk-coverage').textContent,/частичная/);
  assert.match($('disk-scan-limits').textContent,/48.*12/);
  const heading=()=>$('disk-items').children[0].children[0].children[0].children[0];
  assert.equal(heading().children.length,2);
  assert.match($('disk-action-help').textContent,/без корзины/);
  $('disk-bulk').open=true;$('disk-bulk').listeners.toggle();
  const input=heading().children[0];assert.equal(input.type,'checkbox');
  await $('disk-copy').listeners.click();assert.equal(calls.pop(),diskScan.prompt);
  input.checked=true;input.listeners.change();
  renderSanitizer({...data,alert:null,disk_scan:diskScan});assert.equal($('disk-selection').textContent,'Выбрано путей: 1');
  await $('disk-copy').listeners.click();const selected=calls.pop();
  assert.ok(selected.includes(JSON.stringify([diskScan.items[0].path],null,2)));
  assert.ok(!selected.includes(diskScan.items[1].path));
  renderSanitizer({...data,disk_scan:{...diskScan,checked_at:'2026-01-01T11:00:00Z'}});
  assert.equal($('disk-selection').textContent,'Выбрано путей: 0');
  renderSanitizer({...data,disk_scan:{...diskScan,items:[],checked_at:'2026-01-01T12:00:00Z'}});
  assert.equal($('disk-duplicates').hidden,false);assert.match($('disk-items').children[0].textContent,/нет путей/);assert.equal($('disk-refresh-hint').hidden,true);
  const many=Array.from({length:12},(_,i)=>({...diskScan.items[0],path:'/cache/'+i}));
  renderSanitizer({...data,disk_scan:{...diskScan,items:many,checked_at:'later'}});
  assert.equal($('disk-range').textContent,'1–5 из 12');
  $('disk-next').listeners.click();assert.equal($('disk-range').textContent,'6–10 из 12');
  $('disk-next').listeners.click();assert.equal($('disk-range').textContent,'11–12 из 12');
  assert.equal($('disk-next').disabled,true);
  assert.match(location.search,/disk_page=3/);
  renderSanitizer({...data,disk_scan:{...diskScan,items:many,checked_at:'reopened'}});
  assert.equal($('disk-range').textContent,'11–12 из 12');
  $('disk-filter-keep').listeners.click();assert.equal($('disk-range').textContent,'0 путей');
  assert.equal($('disk-prev').disabled,true);
  assert.match($('disk-action-help').textContent,/потерять|признаки текущей работы/);
  $('disk-filter-candidate').listeners.click();
  const target={...diskScan.items[0],directory_id:[1,2],can_delete:true};
  const scan={...diskScan,items:[target],checked_at:'one-click'};
  renderSanitizer({...data,disk_scan:scan});
  const firstRow=$('disk-items').children[0].children[0];
  const remove=firstRow.children[1].children[0];
  const copy=firstRow.children[1].children[1];
  await copy.listeners.click();assert.ok(calls.pop().includes(JSON.stringify(target.path)));
  const approved={path:target.path,checked_at:scan.checked_at};
  let staged=[];
  sendMapChange=async(path,body,headers)=>{
    staged.push([path,body]);assert.equal(headers['X-Richi-Sanitizer-Store'],'store');
    if(path.endsWith('/prepare-delete'))return {...approved,fingerprint:'abc'};
    return {...data,disk_scan:{...scan,removed_paths:[target.path]}};
  };
  await remove.listeners.click({detail:1});
  assert.deepEqual(staged,[['/api/sanitizer/prepare-delete',approved],['/api/sanitizer/delete',{...approved,fingerprint:'abc'}]]);
  assert.ok($('disk-result').textContent.includes(target.path));
  assert.equal($('disk-count-candidate').textContent,0);
  renderSanitizer({...data,disk_scan:{...scan,checked_at:'replaced'}});
  staged=[];sendMapChange=async path=>{staged.push(path);throw Error('Каталог изменился');};
  await $('disk-items').children[0].children[0].children[1].children[0].listeners.click({detail:1});
  assert.deepEqual(staged,['/api/sanitizer/prepare-delete']);
  assert.equal($('disk-count-candidate').textContent,1);
  renderSanitizer({...data,disk_scan:null});assert.equal($('disk-data').hidden,true);
  location.hash='#settings/punisher';showSettingsSection();assert.equal(calls.pop(),'punisher');
  location.hash='#settings';showSettingsSection();assert.equal(calls.pop(),'indexes');
  ruleSecret='';renderSanitizer(data);assert.equal($('sanitizer-controls').disabled,true);
  assert.equal($('sanitizer-check').disabled,true);
  assert.equal($('sanitizer-access').children.at(-1).textContent,'richi -w demo map');
  let done;nextStatus=new Promise(resolve=>{done=resolve});
  const old=loadSanitizer();ruleSecret='redeemed';ruleKeyVersion++;nextStatus=null;
  done({...data,editing:false});await old;await Promise.resolve();
  assert.equal(calls.at(-1)[1][RULE_HEADER],'redeemed');assert.equal($('sanitizer-check').disabled,false);
  nextStatus={...data,editing:false};await loadSanitizer();assert.equal($('sanitizer-check').disabled,true);
  assert.equal(ruleSecret,'redeemed');
})().catch(err=>{console.error(err);process.exitCode=1});
"""
        result = subprocess.run([shutil.which("node"), "-e", script], text=True, capture_output=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
