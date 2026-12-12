"""Disk monitoring through the map's read and edit boundaries."""

import io
import json
from email.message import Message
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import ANY, patch

from richi import map_access, notifications, sanitizer_schedule, serve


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
        location = {}
        page.send_response = lambda code: answer.append((code, location))
        page.send_header = lambda name, value: location.update({name: value})
        page.end_headers = lambda: None
        page.send_data = lambda code, data, *args: answer.append((code, data))
        (page.get if method == "GET" else page.post)()
        return answer[0]

    def test_report_links_open_the_map_on_first_load_and_refresh(self):
        for query in ("disk_group=review&disk_page=6", "disk_page=2&disk_group=keep", "section=scope",
                      "section=growth", "task_files=3"):
            status, html = self.request("GET", "/?" + query)
            self.assertEqual(status, 200, query)
            self.assertIn(b'id="disk-items"', html)
        for separator in ("%5C&", "\\&"):
            status, headers = self.request("GET", "/?disk_group=review" + separator + "disk_page=6")
            self.assertEqual(status, 303)
            self.assertEqual(headers["Location"], "/?disk_group=review&disk_page=6")
        for query in ("disk_group=other", "disk_page=-1", "disk_group=keep&disk_group=review", "unknown=0"):
            self.assertNotEqual(self.request("GET", "/?" + query)[0], 200, query)

    def test_running_scan_exposes_live_counts_without_waiting_for_the_scan_lock(self):
        entered, finish = threading.Event(), threading.Event()

        def run(settings, **opts):
            opts["progress"]("local", directories=37, found=5)
            entered.set()
            if not finish.wait(5):
                raise AssertionError("Progress read waited behind the scan")
            opts["progress"]("measure", directories=41, found=6, done=6, total=6)
            return {"disk_scan": {"partial": True}}

        def progress():
            return self.request("GET", "/api/sanitizer/progress", store=self.store)[1]

        self.assertEqual(progress()["state"], "idle")
        response = []
        with patch("richi.sanitizer.check", side_effect=run), \
                patch("richi.artifact_workspace.operation_lock", return_value=threading.Lock()), \
                patch("richi.artifact_workspace.check_pending"):
            worker = threading.Thread(target=lambda: response.append(self.request(
                "POST", "/api/sanitizer/check", {"scope": "local"}, self.secret, store=self.store)))
            worker.start()
            try:
                self.assertTrue(entered.wait(3))
                current = progress()
                self.assertEqual((current["state"], current["phase"], current["directories"], current["found"]),
                                 ("running", "local", 37, 5))
                self.assertEqual(self.request("GET", "/api/sanitizer/progress", store="other")[0], 409)
                self.assertEqual(self.request("POST", "/api/sanitizer/check", {}, self.secret, store=self.store)[0], 503)
            finally:
                finish.set()
                worker.join(5)
        self.assertEqual(response[0][0], 200)
        result = progress()
        self.assertEqual((result["run_id"], result["state"], result["done"], result["partial"]),
                         (current["run_id"], "complete", 6, True))

    def test_scan_failure_releases_progress_for_the_next_request(self):
        with patch("richi.sanitizer.check", side_effect=[OSError("disk unavailable"), {"disk_scan": {}}]), \
                patch("richi.artifact_workspace.operation_lock", return_value=threading.Lock()), \
                patch("richi.artifact_workspace.check_pending"):
            first = self.request("POST", "/api/sanitizer/check", {}, self.secret, store=self.store)
            failed = self.request("GET", "/api/sanitizer/progress", store=self.store)[1]
            self.assertEqual((first[0], failed["state"]), (503, "failed"))
            second = self.request("POST", "/api/sanitizer/check", {"scope": "agents"}, self.secret, store=self.store)
            complete = self.request("GET", "/api/sanitizer/progress", store=self.store)[1]
            self.assertEqual((second[0], complete["state"], complete["scope"]), (200, "complete", "agents"))
            self.assertNotEqual(complete["run_id"], failed["run_id"])

    def test_removal_requires_edit_key_same_origin_store_and_an_explicit_confirmation(self):
        item = {"path": "/synthetic/cache", "checked_at": "one"}
        with patch("richi.sanitizer.removal", return_value={"fingerprint": "a" * 64}) as removal, \
                patch("richi.artifact_workspace.operation_lock"), patch("richi.artifact_workspace.check_pending"):
            for action, body in (("trash", item), ("prepare-delete", item), ("delete", dict(item, fingerprint="a" * 64))):
                path = "/api/sanitizer/" + action
                self.assertEqual(self.request("POST", path, body, store=self.store)[0], 403)
                self.assertEqual(self.request("POST", path, body, self.secret, "https://example.test", self.store)[0], 403)
                self.assertEqual(self.request("POST", path, body, self.secret, store="other")[0], 409)
            self.assertEqual(self.request("POST", "/api/sanitizer/delete", item, self.secret, store=self.store)[0], 400)
            removal.assert_not_called()
            self.assertEqual(self.request("POST", "/api/sanitizer/prepare-delete", item, self.secret, store=self.store)[0], 200)
            removal.assert_called_once_with(self.settings, trash=False, **item)

    def test_interval_survives_edits_from_older_maps_and_invalid_requests(self):
        settings = {"enabled": False, "min_free_bytes": 1000, "leftover_bytes": 0}

        def save(**fields):
            return self.request("POST", "/api/sanitizer/configure", dict(settings, **fields),
                                self.secret, store=self.store)

        with patch("richi.artifact_workspace.operation_lock"), patch("richi.artifact_workspace.check_pending"), \
                patch("richi.sanitizer_schedule.set_enabled") as schedule:
            self.assertEqual(save(interval_hours=3)[0], 200)
            self.assertEqual(save(interval_hours=5, growth_bytes=42)[0], 200)
            for fields in ({}, {"growth_bytes": 42}):
                code, saved = save(**fields)
                self.assertEqual((code, saved["interval_hours"], saved["growth_bytes"]), (200, 5, 42))
            for hours in (None, True, False, 0, -1, 1.5, "5", sanitizer_schedule.MAX_INTERVAL_HOURS + 1):
                with self.subTest(hours=hours):
                    code, response = save(interval_hours=hours, growth_bytes=1)
                    self.assertEqual((code, response["code"]), (400, "invalid_request"))
            status = self.request("GET", "/api/sanitizer", store=self.store)[1]
            self.assertEqual((status["interval_hours"], status["growth_bytes"]), (5, 42))
            schedule.assert_not_called()

    def test_partial_settings_keep_large_thresholds_and_reject_nulls(self):
        def save(body):
            return self.request("POST", "/api/sanitizer/configure", body, self.secret, store=self.store)

        with patch("richi.artifact_workspace.operation_lock"), patch("richi.artifact_workspace.check_pending"), \
                patch("richi.sanitizer_schedule.set_enabled") as schedule:
            large = 2**53 + 1
            self.assertEqual(save({"min_free_bytes": large})[0], 200)
            code, saved = save({"interval_hours": 5})
            self.assertEqual((code, saved["min_free_bytes"], saved["interval_hours"]), (200, large, 5))
            code, saved = save({"growth_bytes": 0})
            self.assertEqual((code, saved["growth_bytes"], saved["interval_hours"]), (200, 0, 5))
            for key in ("enabled", "interval_hours", "leftover_bytes", "min_free_bytes", "growth_bytes"):
                with self.subTest(key=key):
                    self.assertEqual(save({key: None})[0], 400)
            self.assertEqual(save({"retry_schedule": True})[1]["interval_hours"], 5)
            for body in ({}, {"task_files": "7"}, {"x": 1}, {"enabled": 1}, {"growth_bytes": False},
                         {"retry_schedule": 1}, {"retry_schedule": None}):
                self.assertEqual(save(body)[0], 400)
            schedule.assert_not_called()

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
            check.assert_called_once_with(self.settings, discover=True, record=notifications.record_sanitizer, progress=ANY)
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
        rules_js = (serve.BASE / "map_assets" / "rules.js").read_text(encoding="utf-8")
        for text in ('id="maintenance-label">Обслуживание', 'href="#settings/punisher">Память и свежесть',
                     'href="#settings/sanitizer">Санитайзер — место на диске'):
            self.assertIn(text, html)
        self.assertRegex(html, f'id="sanitizer-interval"[^>]+max="{sanitizer_schedule.MAX_INTERVAL_HOURS}"')
        functions = (rules_js[rules_js.index("  const settingsSection="):rules_js.index("  let writingSelection=")]
                     + rules_js[rules_js.index("  let sanitizerStore="):rules_js.index("  function auditPreference(key){")])
        script = """
const assert=require('node:assert/strict');
const history={state:null,replaceState(_,title,url){location.href=url.href;location.search=url.search;}};const elems=new Map(),storage=new Map(),calls=[],CHANGE_TIMEOUT=25000;
function make(tag,cls,text=''){return {textContent:text,hidden:false,children:[],listeners:{},
  get valueAsNumber(){return Number(this.value)},set valueAsNumber(value){this.value=value},
  querySelectorAll(){return []},addEventListener(name,fn){this.listeners[name]=fn},setAttribute(){},removeAttribute(){},focus(){},select(){},
  append(...children){this.children.push(...children)},replaceChildren(){this.children=[]}}}
const $=id=>{if(!elems.has(id))elems.set(id,make('div'));return elems.get(id)};
const window=make('window'), document=make('document');document.createTextNode=text=>text;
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
let nextStatus=null;async function readMapData(path,headers){if(path.endsWith("/progress"))return {state:"idle"};calls.push([path,headers]);return nextStatus||data}
async function sendMapChange(path,change,headers){calls.push([path,change,headers]);return {...data,...change}}
function runPunisher(){calls.push('punisher')}function loadIndexes(){calls.push('indexes')}
""" + functions + """
(async()=>{
  displayProgress({scope:'local',phase:'local',directories:22,found:3});
  assert.match($('disk-progress-title').textContent,/Локальные диски/);assert.match($('disk-progress-counts').textContent,/22.*3/);
  displayProgress({scope:'local',phase:'measure',done:4,total:12});
  assert.equal($('disk-progress-bar').max,12);assert.equal($('disk-progress-bar').value,4);
  showSettingsSection();
  connectSanitizer({maintenance_store_key:'store',capabilities:['sanitizer','notifications']});
  await Promise.resolve();
  assert.equal($('sanitizer-section').hidden,false);assert.equal($('punisher-section').hidden,true);
  assert.equal($('sanitizer-notice').hidden,true); // Wait for this workspace's read receipts on first load.
  const receipt=detail=>window.listeners['richi-notifications-updated']({detail});
  receipt({readSanitizerAlert:data.alert.id});
  assert.equal($('sanitizer-notice').hidden,true);
  receipt(); // A refresh failure keeps the last confirmed receipt.
  assert.equal($('sanitizer-notice').hidden,true);
  renderSanitizer({...data,alert:{...data.alert,id:'another-episode'}});
  assert.equal($('sanitizer-notice').hidden,false);
  receipt({readSanitizerAlert:''});renderSanitizer(data);
  assert.equal($('sanitizer-notice').hidden,false);assert.match($('sanitizer-notice-text').textContent,/Свободного места/);
  assert.deepEqual(calls,[['/api/sanitizer',{'X-Richi-Sanitizer-Store':'store',[RULE_HEADER]:'synthetic-key'}]]);
  assert.equal($('sanitizer-results').children[0].children[0].textContent,'/tmp/<fixture>');
  renderSanitizer({...data,last_check:{...data.last_check,items:[
    {...data.last_check.items[0],bytes_allocated:0,size_complete:false},
    {...data.last_check.items[0],bytes_allocated:1200,size_complete:false}]}});
  const rows=$('sanitizer-results').children;
  assert.match(rows[0].children[1],/объём не измерен/);assert.match(rows[1].children[1],/измерено .*частично/);
  assert.equal($('sanitizer-free').value,2);assert.equal($('sanitizer-leftover').value,0.9);
  const interval=$('sanitizer-interval');interval.max='596523';
  assert.equal(interval.value,1);
  assert.match($('growth-items').children[0].textContent,/2 ч/);
  renderSanitizer({...data,interval_hours:5,growth:{window_seconds:7200,items:[]}});
  assert.equal(interval.value,5);assert.match($('monitor-state').textContent,/5 ч/);
  assert.match($('growth-items').children[0].textContent,/2 ч.*6 ч/);
  assert.match($('growth-items').children[1].textContent,/6 ч/);
  await $('sanitizer-copy').listeners.click();assert.equal(calls.pop(),data.alert.prompt);
  $('sanitizer-dismiss').listeners.click();renderSanitizer(data);assert.equal($('sanitizer-notice').hidden,true);
  renderSanitizer({...data,alert:{...data.alert,id:'next'}});assert.equal($('sanitizer-notice').hidden,false);
  $('sanitizer-leftover').value=0;interval.value=5;
  renderSanitizer(data);assert.equal($('sanitizer-leftover').value,0);assert.equal(interval.value,5);
  $('sanitizer-free').valueAsNumber=1.25;$('sanitizer-leftover').valueAsNumber=0;$('sanitizer-growth').valueAsNumber=1;
  const before=calls.length;
  for(const hours of [NaN,0,-1,1.5,596524]){
    interval.valueAsNumber=hours;
    $('sanitizer-form').listeners.submit({preventDefault(){}});
    assert.equal(calls.length,before);assert.match($('sanitizer-feedback').textContent,/число часов/);
  }
  interval.valueAsNumber=5;
  $('sanitizer-form').listeners.submit({preventDefault(){}});await Promise.resolve();
  assert.deepEqual(calls.pop(),['/api/sanitizer/configure',{interval_hours:5,min_free_bytes:1250000000,leftover_bytes:0},
    {'X-Richi-Sanitizer-Store':'store'}]);
  assert.equal(interval.value,5);
  const submit=()=>$('sanitizer-form').listeners.submit({preventDefault(){}});
  renderSanitizer({...data,interval_hours:1});
  interval.value=5;
  renderSanitizer({...data,interval_hours:3});
  assert.equal(interval.value,5);
  interval.value=1;
  submit();await Promise.resolve();
  assert.deepEqual(calls.pop()[1],{interval_hours:1});
  $('sanitizer-growth').value=2;
  renderSanitizer({...data,interval_hours:8});
  assert.equal(interval.value,8);assert.equal($('sanitizer-growth').value,2);
  submit();await Promise.resolve();
  assert.deepEqual(calls.pop()[1],{growth_bytes:2e9});
  interval.value=6;
  renderSanitizer({...data,min_free_bytes:2**54,enabled:false});
  assert.equal($('sanitizer-free').value,2**54/1e9);assert.equal($('sanitizer-enabled').checked,false);
  submit();await Promise.resolve();
  assert.deepEqual(calls.pop()[1],{interval_hours:6});
  interval.value=9;interval.value=6;
  submit();assert.equal(calls.length,before);
  $('sanitizer-enabled').checked=false;
  submit();await Promise.resolve();
  assert.deepEqual(calls.pop()[1],{enabled:false});
  for(const enabled of [false,true]){
    renderSanitizer({...data,enabled,schedule_pending:true});
    assert.match($('monitor-state').textContent,/не подтверждено/);
    submit();await Promise.resolve();
    assert.deepEqual(calls.pop()[1],{retry_schedule:true});
    assert.doesNotMatch($('monitor-state').textContent,/не подтверждено/);
  }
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
  const reviewTarget={...target,recommendation:'review',can_delete:false,can_trash:true};
  const reviewScan={...scan,items:[reviewTarget],checked_at:'review-trash'};
  renderSanitizer({...data,disk_scan:reviewScan});$('disk-filter-review').listeners.click();
  const reviewActions=$('disk-items').children[0].children[0].children[1].children;
  assert.equal(reviewActions[0].textContent,'В корзину');assert.equal(reviewActions[1].textContent,'Скопировать запрос агенту');
  staged=[];sendMapChange=async(path,body)=>{staged.push([path,body]);return {...data,disk_scan:{...reviewScan,trashed_paths:[target.path]}};};
  await reviewActions[0].listeners.click({detail:1});
  assert.deepEqual(staged,[['/api/sanitizer/trash',{path:target.path,checked_at:'review-trash'}]]);
  assert.match($('disk-result').textContent,/Перемещено в корзину/);assert.equal($('disk-count-review').textContent,0);
  const recovery={path:'/example/worktree',restore_hint:'Check the matching lock before using git worktree unlock'};
  renderSanitizer({...data,disk_scan:{...scan,checked_at:'next-check',items:[]},worktree_recovery:[recovery]});
  assert.equal($('disk-trash-log').hidden,false);assert.equal($('disk-trash-git-help').hidden,false);
  const saved=$('disk-trash-paths').children[0].children;
  assert.deepEqual(saved.map(item=>item.textContent),[recovery.path,recovery.restore_hint]);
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
