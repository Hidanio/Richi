"""Writes stay attached to their original project while the person navigates."""

import shutil
import unittest

from richi import serve
try:
    import test_tracker_card_sync as fixture
except ModuleNotFoundError:
    from tests import test_tracker_card_sync as fixture


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class TrackerFormNavigationTests(fixture.TrackerBrowserFixture, unittest.TestCase):
    def run_form(self, checks):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        draw_items = source[source.index("function draw(){"):source.index("function switchView(")]
        offsets = source[source.index("function pageOffset("):source.index("let offset=pageOffset(")]
        submit_form = source[source.index("$('editor').onsubmit="):source.index("$('add').onclick=")]
        history_handler = source[source.index("window.addEventListener('popstate'"):source.index("function refreshBoard(")]
        setup = """
const controls=()=>{},events={},window={addEventListener(key,handler){events[key]=handler}};
global.message=text=>{$('feedback').textContent=text};
if(!global.crypto)global.crypto=require('crypto').webcrypto;
const page={projects:[],items:[],editing:true,store_id:'sandbox'};
const uiTurn=()=>new Promise(setImmediate);
""" + offsets + "draw=" + draw_items + ";\n" + submit_form + history_handler
        self.run_page(setup + checks)

    def test_storage_routes_preserve_task_scope_and_exact_source_uri(self):
        page = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        detail = page[page.index("const expandedTaskRuns="):page.index("function thoughtSource(")]
        self.run_page(detail + """
const boardFacts=()=>{},backToList=()=>{};
const route=ref=>new URLSearchParams(new URL(ref,location.href).hash.split('?')[1]);
const findLink=(el,label)=>el.tagName==='A' && el.textContent===label ? el :
  (el.children||[]).map(child=>findLink(child,label)).find(Boolean);
const task=route(storageUrl('alpha',{task:'task:review'}));
assert.equal(task.get('project'),'alpha');
assert.equal(task.get('task'),'task:review');
for(const uri of ['ra:123','richi://artifact/store/bench/versions/v2/dir/report%20one.csv']){
  const ref=sourceLink(uri,'Report',{inProject:false});
  assert.equal(ref.tagName,'A');
  assert.equal(route(ref.href).get('uri'),uri);
  assert.equal(route(ref.href).has('project'),false);
  project='demo';
  assert.equal(route(sourceLink(uri,'Project report').href).get('project'),'demo');
  data={card:{id:'entry:review',kind:'task',native_id:'review',project_ids:['demo'],
              sources:[{reference:uri,label:'Current report'}]},memberships:[]};
  const detail=renderDetail();
  assert.deepEqual(Object.fromEntries(route(findLink(detail,'taskArtifacts').href)),{project:'demo',task:'review'});
  const start=findLink(detail,'scnStartForTask');
  assert.ok(start.href.startsWith('/#scenarios?'));
  assert.equal(route(start.href).get('for_task'),'review');
  assert.equal(route(start.href).get('project'),'demo');
  const citation=()=>route(findLink(renderDetail(),'Current report').href);
  assert.deepEqual(Object.fromEntries(citation()),{project:'demo',task:'review',uri});
  data.card.sources[0].in_project=true;
  assert.deepEqual(Object.fromEntries(citation()),{project:'demo',task:'review',uri});
  data.card.sources[0].in_project=false;
  assert.deepEqual(Object.fromEntries(citation()),{task:'review',uri});
  project='';
  assert.deepEqual(Object.fromEntries(citation()),{task:'review',uri});
  data.card.kind='note';
  assert.deepEqual(Object.fromEntries(citation()),{uri});
}
""")

    def test_project_overview_uses_the_cited_files_project_membership(self):
        page = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        overview = page[page.index("function overview()"):page.index("function verificationDate(")]
        self.run_page(overview + """
const icon=()=>node('i'),knowledgeList=()=>node('div'),catalogKinds={};
const uri='richi://artifact/store/report/versions/historical/results.csv';
const anchor=el=>el?.tagName==='A' && el.textContent==='Results' ? el :
  (el?.children||[]).map(anchor).find(Boolean);
for(const [source,scope] of [[{},'demo'],[{in_project:true},'demo'],[{in_project:false},null]]){
  data={project_card:{id:'demo',sources:[{...source,reference:uri,label:'Results'}]},counts:{},items:[]};
  const link=anchor(overview()), params=new URLSearchParams(new URL(link.href,location.href).hash.slice(9));
  assert.equal(params.get('uri'),uri);
  assert.equal(params.get('project'),scope);
}
""")

    def test_return_from_card_restores_the_original_capture_form(self):
        self.run_form("""
location.href='http://localhost/tracker?project=a&view=todos&source=entry%3Aorigin#capture';
replies.push(respond(page));events.popstate();await uiTurn();
$('idea').value='Task-specific draft';$('capture').oninput();
const destination=cardUrl('entry:other');
assert.equal(destination.searchParams.get('source'),'entry:origin');
assert.equal(new URL(sourceLink('entry:outside','Outside',{inProject:false}).href).searchParams.has('source'),false);
draw=()=>{};location.href=destination.href;replies.push(respond(card));events.popstate();await uiTurn();
replies.push(respond(page));backToList();await uiTurn();
assert.equal(cardRef,'');assert.equal($('idea').value,'Task-specific draft');assert.equal($('source').value,'entry:origin');
replies.push(respond(page));switchView('todos','b','');await uiTurn();
assert.equal($('source').value,'');assert.equal($('idea').value,'');
""")

    def test_stale_todo_action_refreshes_the_list_and_links_to_the_promoted_task(self):
        self.run_form("""
view='todos';cardRef='';project='a';replies.push(respond(page));await load();
replies.push(respond({code:'conflict',error:'To-do already links to task t',task_id:'t'},409),respond(page));
await submitIntent({action:'defer',project,todo_id:'stale'});
assert.deepEqual(requests.map(r=>r.method),['GET','POST','GET']);assert.equal(pending,null);
assert.equal($('feedback').textContent.trim(),'reused');
const target=new URL($('feedback').children.at(-1).href,location.href);
assert.equal(target.searchParams.get('project'),project);assert.equal(target.searchParams.get('ref'),'entry:t');
replies.push(respond({code:'conflict',error:'Request ID conflict'},409));
await submitIntent({action:'defer',project,todo_id:'other'});
assert.equal($('feedback').textContent,'Request ID conflict');assert.equal(requests.length,4);
""")

    def test_history_dismisses_edit_and_confirmation_and_an_old_form_cannot_write(self):
        self.run_form("""
cardRef='';project='b';view='backlog';editing=true;
$('dialog').open=true;$('target-project').value='b';$('task-title').value='Only for B';
location.href='http://localhost/tracker?project=a&view=backlog';
replies.push(respond(page));events.popstate();await uiTurn();
assert.equal(project,'a');assert.equal($('dialog').open,false);
$('editor').onsubmit({preventDefault(){}});
assert.ok(requests.every(r=>r.method==='GET'));
$('transition').open=true;transitionIntent={project:'a',task_id:'taskA'};
location.href='http://localhost/tracker?project=b&view=backlog';
replies.push(respond(page));events.popstate();await uiTurn();
assert.equal($('transition').open,false);assert.equal(transitionIntent,null);
""")

    def test_acknowledgement_after_back_preserves_destination_and_draft(self):
        self.run_form("""
for(const action of ['capture','add']){
  cardRef='';view='todos';project='b';data=page;editing=true;pendingKey='richi-tracker-pending:sandbox';
  let ack;replies.push(new Promise(resolve=>{ack=resolve}));
  const writing=submitIntent({action,project:'b',text:'From B'});
  location.href='http://localhost/tracker?project=a&view=todos';
  replies.push(respond(page));events.popstate();await uiTurn();
  $('idea').value='New draft in A';
  ack(respond({action,project:'b',id:'savedB'}));await writing;
  assert.equal(project,'a');assert.equal(view,'todos');
  assert.equal($('idea').value,'New draft in A');
  assert.ok($('feedback').textContent.includes('b · savedB'));
}
assert.deepEqual(requests.map(r=>r.method),['POST','GET','POST','GET']);
""")

    def test_confirmed_write_and_failed_read_remain_visible_and_retry_only_reads(self):
        self.run_form("""
cardRef='';view='todos';project='a';data=page;editing=true;pendingKey='richi-tracker-pending:sandbox';
replies.push(respond({action:'capture',project,id:'savedA'}),unavailable);
await submitIntent({action:'capture',project,text:'Thought in A'});
assert.ok($('feedback').textContent.includes('savedA'));
assert.equal(data,null);assert.equal(editing,false);
assert.ok($('items').children.some(el=>el.textContent.includes('503')));
const retry=$('items').children.find(el=>el.textContent==='retryRead');assert.ok(retry);
replies.push(respond(page));await retry.click();
assert.equal(readError,null);assert.equal(editing,true);
assert.deepEqual(requests.map(r=>r.method),['POST','GET','GET']);
""")

    def test_replaying_an_uncertain_capture_preserves_another_projects_source(self):
        self.run_form("""
cardRef='';view='todos';project='a';
replies.push(respond(page),new TypeError('lost acknowledgement'));
await load();await submitIntent({action:'capture',project,text:'Original thought',source:'entry:taskA'});
assert.ok(pending?.request_id);
location.href='http://localhost/tracker?project=b&view=todos&source=entry%3AtaskB';
replies.push(respond(page));events.popstate();await uiTurn();
$('idea').value='Draft about B';
replies.push(respond({action:'capture',project:'a',id:'savedA'}),respond(page));
await submitIntent(pending,true);
assert.equal(project,'b');assert.equal($('idea').value,'Draft about B');
assert.equal($('source').value,'entry:taskB');assert.equal(params.get('source'),'entry:taskB');
assert.equal(pending,null);
const sent=requests.filter(r=>r.method==='POST').map(r=>JSON.parse(r.body));
assert.equal(sent.length,2);assert.deepEqual(sent[0],sent[1]);
""")

    def test_back_forward_restore_only_the_draft_for_this_store_project_and_origin(self):
        self.run_form("""
async function visit(scope,source,store='sandbox'){
  const q=new URLSearchParams({view:'todos',project:scope});if(source)q.set('source',source);
  location.href='http://localhost/tracker?'+q;
  replies.push(respond({...page,store_id:store}));events.popstate();await uiTurn();
}
await visit('a','entry:one');$('idea').value='For A';$('source').value='edited source A';$('capture').oninput();
await visit('b','');assert.equal($('idea').value,'');assert.equal($('source').value,'');
$('idea').value='For B';$('capture').oninput();
await visit('a','entry:one');assert.equal($('idea').value,'For A');assert.equal($('source').value,'edited source A');
await visit('a','entry:two');assert.equal($('idea').value,'');assert.equal($('source').value,'entry:two');
await visit('b','','other store');assert.equal($('idea').value,'');
await visit('b','');assert.equal($('idea').value,'For B');assert.equal($('source').value,'');
// A cached document can return after another page in this tab saved the draft.
storage.delete(activeDraftKey);replies.push(respond(page));events.pageshow({persisted:true});await uiTurn();
assert.equal($('idea').value,'');
""")

    def test_workspace_destination_is_editable_without_displacing_a_project_draft(self):
        self.run_form("""
cardRef='';project='';view='todos';replies.push(respond(page));await load();
$('idea').value='Workspace draft';$('capture').oninput();
$('capture-project').value='b';$('capture-project').onchange();
assert.equal($('idea').value,'Workspace draft');assert.equal(draftDestination,'b');
project='b';replies.push(respond(page));await load();assert.equal($('idea').value,'');
project='';replies.push(respond(page));await load();assert.equal($('idea').value,'Workspace draft');assert.equal(draftDestination,'b');
""")

    def test_late_capture_receipt_clears_its_offscreen_origin_without_touching_another_draft(self):
        self.run_form("""
cardRef='';view='todos';project='a';params.set('source','entry:origin');
replies.push(respond(page));await load();
$('idea').value='Alpha thought';$('capture').oninput();const firstKey=activeDraftKey;
let ack;replies.push(new Promise(resolve=>{ack=resolve}));
const write=submitIntent({action:'capture',project,text:$('idea').value,source:$('source').value});
location.href='http://localhost/tracker?project=b&view=todos';
replies.push(respond(page));events.popstate();await uiTurn();
$('idea').value='Beta draft';$('capture').oninput();
ack(respond({action:'capture',project:'a',id:'saved'}));await write;
assert.equal(stored(firstKey),null);assert.equal($('idea').value,'Beta draft');
location.href='http://localhost/tracker?project=a&view=todos&source=entry%3Aorigin';
replies.push(respond(page));events.popstate();await uiTurn();
assert.equal($('idea').value,'');assert.equal($('source').value,'entry:origin');
assert.equal(requests.filter(r=>r.method==='POST').length,1);
assert.equal(JSON.parse(requests.find(r=>r.method==='POST').body).captureContext,undefined);
""")

    def test_saving_a_task_thought_preserves_the_general_draft_during_read_failure_and_read_only_mode(self):
        self.run_form("""
project='a';cardRef='';view='todos';
replies.push(respond(page));await load();
$('idea').value='General idea';$('capture').oninput();const general=activeDraftKey;
location.href='http://localhost/tracker?project=a&view=todos&source=entry%3Aorigin';
replies.push(respond(page));events.popstate();await uiTurn();
$('idea').value='Task-specific idea';$('capture').oninput();const specific=activeDraftKey;
replies.push(respond({action:'capture',project,id:'saved'}),unavailable);
await submitIntent({action:'capture',project,text:$('idea').value,source:$('source').value});
assert.equal(stored(specific),null);assert.equal(readDraft(general).text,'General idea');
replies.push(respond({...page,editing:false}));await load();
assert.equal($('idea').value,'');$('capture').oninput();assert.equal(readDraft(general).text,'General idea');
replies.push(respond(page));await load();
assert.equal($('idea').value,'General idea');assert.equal($('source').value,'');
""")

    def test_failed_storage_keeps_the_latest_text_and_deletion_in_this_document(self):
        self.run_form("""
cardRef='';view='todos';project='a';replies.push(respond(page));await load();
$('idea').value='Older';$('capture').oninput();const first=activeDraftKey;
const durable=persist;persist=(key,value)=>key===first?false:durable(key,value);
$('idea').value='Most recent';$('capture').oninput();
assert.equal(JSON.parse(stored(first)).text,'Older');assert.equal($('draft-warning').hidden,false);
location.href='http://localhost/tracker?project=b&view=todos';
replies.push(respond(page));events.popstate();await uiTurn();
$('idea').value='For B';$('capture').oninput();const second=activeDraftKey;
location.href='http://localhost/tracker?project=a&view=todos';
replies.push(respond(page));events.popstate();await uiTurn();assert.equal($('idea').value,'Most recent');
replies.push(respond(page));events.pageshow({persisted:true});await uiTurn();assert.equal($('idea').value,'Most recent');
replies.push(respond({action:'capture',project,id:'saved'}),respond(page));
await submitIntent({action:'capture',project,text:$('idea').value});
assert.equal(readDraft(first),null);assert.equal(readDraft(second).text,'For B');
replies.push(respond(page));events.pageshow({persisted:true});await uiTurn();assert.equal($('idea').value,'');
// A newer persisted draft from another document wins when this document is restored.
durable(first,JSON.stringify({project:'a',text:'From another page',source:''}));
replies.push(respond(page));events.pageshow({persisted:true});await uiTurn();
assert.equal($('idea').value,'From another page');assert.equal($('draft-warning').hidden,true);
""")

    def test_form_never_sends_a_new_write_without_saving_its_request_id(self):
        self.run_form("""
cardRef='';view='todos';project='a';replies.push(respond(page));await load();
const durable=persist;persist=(key,value)=>key===pendingKey&&value!==null?false:durable(key,value);
$('idea').value='Keep this draft';$('capture').oninput();$('capture').onsubmit({preventDefault(){}});await uiTurn();
assert.ok(requests.every(r=>r.method==='GET'));assert.equal(stored(pendingKey),null);
assert.equal(pending,null);assert.equal(busy,false);assert.equal(editing,true);
assert.equal($('feedback').textContent,'pendingUnavailable');assert.equal(readDraft(activeDraftKey).text,'Keep this draft');
$('dialog').open=true;$('target-project').value='a';$('task-title').value='Task';$('outcome').value='Expected result';
$('editor').onsubmit({preventDefault(){}});await uiTurn();
assert.equal($('form-error').textContent,'pendingUnavailable');assert.equal($('dialog').open,true);
assert.equal($('outcome').value,'Expected result');assert.ok(requests.every(r=>r.method==='GET'));
$('dialog').close();persist=durable;
replies.push(respond({action:'capture',project,id:'saved'}),respond(page));
$('capture').onsubmit({preventDefault(){}});await uiTurn();
assert.equal(requests.filter(r=>r.method==='POST').length,1);assert.equal(pending,null);
""")

    def test_a_persisted_request_replays_unchanged_under_quota_after_reload(self):
        self.run_form("""
cardRef='';view='todos';project='a';replies.push(respond(page));await load();
$('idea').value='Record only once';$('capture').oninput();replies.push(new TypeError('lost reply'));
$('capture').onsubmit({preventDefault(){}});await uiTurn();
const old=JSON.parse(stored(pendingKey));assert.ok(old.request_id);
const durable=persist;let requestIdWrites=0;
persist=(key,value)=>{if(key===pendingKey&&value!==null){requestIdWrites++;return false;}return durable(key,value);};
pending=null;pendingKey=null;replies.push(respond(page));await load();assert.equal(pending.request_id,old.request_id);
replies.push(respond({action:'capture',project,id:'saved-original'}),respond(page));
await submitIntent(pending,true);
const sent=requests.filter(r=>r.method==='POST').map(r=>JSON.parse(r.body));
assert.equal(requestIdWrites,0);assert.equal(sent.length,2);assert.deepEqual(sent[0],sent[1]);
assert.equal(pending,null);assert.ok($('feedback').textContent.includes('saved-original'));
""")
