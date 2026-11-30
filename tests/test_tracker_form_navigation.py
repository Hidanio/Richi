"""Writes stay attached to their original project while the person navigates."""

import shutil
import unittest

from richi import serve
import test_tracker_card_sync as fixture


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class TrackerFormNavigationTests(fixture.TrackerBrowserFixture, unittest.TestCase):
    def run_form(self, checks):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        draw_items = source[source.index("function draw(){"):source.index("function switchView(")]
        offsets = source[source.index("function pageOffset("):source.index("let offset=pageOffset(")]
        submit_form = source[source.index("$('editor').onsubmit="):source.index("$('capture').onsubmit=")]
        history_handler = source[source.index("window.addEventListener('popstate'"):source.index("function refreshBoard(")]
        setup = """
const controls=()=>{},events={},window={addEventListener(key,handler){events[key]=handler}};
global.message=text=>{$('feedback').textContent=text};global.persist=()=>{};
if(!global.crypto)global.crypto=require('crypto').webcrypto;
const page={projects:[],items:[],editing:true,store_id:'sandbox'};
const uiTurn=()=>new Promise(setImmediate);
""" + offsets + "draw=" + draw_items + ";\n" + submit_form + history_handler
        self.run_page(setup + checks)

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
  cardRef='';view='todos';project='b';data=page;editing=true;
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
cardRef='';view='todos';project='a';data=page;editing=true;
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
