"""Exercise the task rule dialogs with the tracker's real read and write paths."""

import shutil
import unittest

from richi import serve
try:
    from test_tracker_card_sync import TrackerBrowserFixture
except ModuleNotFoundError:
    from tests.test_tracker_card_sync import TrackerBrowserFixture


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class TaskRulesUiTests(TrackerBrowserFixture, unittest.TestCase):
    def run_rules(self, checks):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        words = source[source.index("const words={"):source.index("const $=id=>")]
        detail = source[source.index("function taskRuleList("):source.index("function measurementTable(")]
        setup = """
const language='en',verificationDate=value=>value;
const boardFacts=()=>{},boardActions=()=>{},appendCaveat=()=>{},renderTaskScenarioRuns=()=>null;
const message=(text)=>{$('feedback').textContent=text};
const modal=$('task-rules-dialog');
modal.showModal=()=>{modal.open=true};
modal.close=()=>{modal.open=false;modal.onclose()};
Object.defineProperty(modal,'firstElementChild',{get(){return modal.children[0]}});
const nodes=n=>typeof n==='string'?[]:[n,...n.children.flatMap(nodes)];
const buttonFor=(el,label)=>nodes(el).find(n=>n.tagName==='BUTTON'&&n.textContent===label);
const parts=n=>nodes(n).map(el=>el.textContent).join(' ');
const rules=[{text:'Use only test data.\\n<img src=x>',source:'human:local',created_at:'2026-01-02'},
             {text:'⚠ '.repeat(800)+'end of second rule'}];
const active={project,task_id:'a',board_stage:'in_progress',revision:2,version:2,rules};
const done={...active,board_stage:'done',revision:3,review_token:'token-1'};
const taskPage=set=>({...card,workspace:'local',card:{kind:'task',title:'Task A',native_id:'a',id:cardRef,project_ids:['demo','other']},
  memberships:[{role:'task',project_id:'demo'},{role:'task',project_id:'other'}],task_rules:set});
editing=true;data=taskPage(active);
const section=()=>nodes(renderDetail()).find(n=>n.id==='task-rules');
const dialogButton=key=>buttonFor(modal,key);
"""
        self.run_page(words + detail + setup + checks)

    def test_select_scope_before_displaying_local_text(self):
        self.run_rules("""
for(const key of Object.keys(words).filter(k=>k.startsWith('taskRule'))){
  assert.ok(words[key][0]&&words[key][1],key);
}
editing=false;
assert.equal(section(),undefined);
editing=true;project='';
const picker=section();
assert.ok(!parts(picker).includes(rules[0].text));
assert.deepEqual(nodes(picker).filter(n=>n.tagName==='A').map(a=>a.href.searchParams.get('project')),['demo','other']);
project='other';
assert.equal(section(),undefined);
project='demo';data.task_rules_problem='Cannot read task rules';
assert.ok(parts(section()).includes(data.task_rules_problem));
assert.ok(!buttonFor(section(),'taskRuleAdd'));
delete data.task_rules_problem;
data.task_rules={...active,task_id:'b'};
assert.equal(section(),undefined);
""")

    def test_add_uses_the_rendered_version_without_persisting_the_text(self):
        self.run_rules("""
for(const stage of ['planned','in_progress']){
  data=taskPage({...active,board_stage:stage});
  const before=section();
  assert.ok(parts(before).includes(rules[0].text));
  assert.ok(!buttonFor(before,'taskRulesRemove'));
  buttonFor(before,'taskRuleAdd').click();
  const input=nodes(modal).find(n=>n.tagName==='TEXTAREA');
  assert.equal(input.maxLength,2000);
  input.value='  ';input.focus=()=>{};
  await dialogButton('taskRuleAdd').click();assert.ok(parts(modal).includes('taskRuleRequired'));
  const text='New instruction for this task';
  input.value=text;
  const updated={...active,board_stage:stage,version:3,rules:[...rules,{text}]};
  replies.push(respond(updated));
  await dialogButton('taskRuleAdd').click();
  assert.equal(modal.open,false);
  assert.deepEqual(JSON.parse(requests.at(-1).body),{action:'task-rule-add',task_id:'a',project,revision:2,expected_version:2,text});
  assert.ok(parts(section()).includes(text));
  assert.equal(storage.size,0);
}
assert.equal(requests.length,2);
""")

    def test_deletion_requires_the_visible_disabled_set_and_fresh_consent(self):
        self.run_rules("""
data=taskPage(done);pollRead=true;
assert.ok(parts(section()).includes('taskRulesDisabled'));
assert.ok(!buttonFor(section(),'taskRuleAdd'));
const open=()=>buttonFor(section(),'taskRulesRemove').click();
open();await refreshBoard();
for(const text of ['Task A','local','demo','a','taskRulesRevision 3','taskRulesVersion 2',rules[0].text,rules[1].text]){
  assert.ok(parts(modal).includes(text),text);
}
assert.ok(!nodes(modal).some(n=>n.tagName==='IMG'||n.tagName==='TEXTAREA'));
const stale=dialogButton('taskRulesDelete');
dialogButton('taskRulesKeep').click();
assert.equal(modal.open,false);assert.equal(modal.children.length,0);
open();await stale.click();
assert.equal(requests.length,0);
const updated={...done,review_token:'token-2',version:3,rules:[...rules,{text:'Third instruction'}]};
replies.push(respond({code:'conflict'},409),respond(taskPage(updated)));
const confirm=dialogButton('taskRulesDelete');
await confirm.click();
assert.equal(modal.open,false);
assert.deepEqual(requests.map(r=>r.method),['POST','GET']);
assert.deepEqual(JSON.parse(requests[0].body),{action:'task-rules-delete',task_id:'a',project,revision:3,expected_version:2,review_token:'token-1'});
assert.equal($('feedback').textContent,'taskRulesChanged');
open();assert.ok(parts(modal).includes('Third instruction'));await confirm.click();
assert.equal(requests.length,2);
replies.push(respond({...done,version:4,rules:[],review_token:null}));
await dialogButton('taskRulesDelete').click();
assert.deepEqual(JSON.parse(requests[2].body),{action:'task-rules-delete',task_id:'a',project,revision:3,expected_version:3,review_token:'token-2'});
assert.ok(!buttonFor(section(),'taskRulesRemove'));
assert.ok(parts(section()).includes('taskRulesEmpty'));
assert.equal(storage.size,0);
""")

    def test_history_dismisses_confirmation_and_delayed_success_cannot_replace_another_task(self):
        self.run_rules("""
data=taskPage(done);
buttonFor(section(),'taskRulesRemove').click();
const stale=dialogButton('taskRulesDelete');
navigationChanged();await stale.click();
assert.equal(modal.open,false);assert.equal(requests.length,0);
buttonFor(section(),'taskRulesRemove').click();
let complete;replies.push(new Promise(resolve=>{complete=resolve}));
const submit=dialogButton('taskRulesDelete');
const pendingWrite=submit.click();await submit.click();
assert.equal(requests.length,1);
navigationChanged();project='other';cardRef='entry:b';
const destination=taskPage({...active,project,task_id:'b'});data=destination;
complete(respond({...done,rules:[]}));await pendingWrite;
assert.equal(data,destination);assert.equal(busy,false);
""")

    def test_late_poll_cannot_restore_deleted_text_and_a_lost_reply_only_reloads(self):
        self.run_rules("""
data=taskPage(done);replies.push(respond(data));await load();
let complete;replies.push(new Promise(resolve=>{complete=resolve}));
const poll=refreshBoard();
buttonFor(section(),'taskRulesRemove').click();
const empty={...done,review_token:null,version:0,rules:[]};
replies.push(respond(empty));await dialogButton('taskRulesDelete').click();
complete(respond(taskPage(done)));await poll;
assert.ok(!parts(section()).includes(rules[0].text));
assert.ok(!buttonFor(section(),'taskRulesRemove'));
data=taskPage(active);
buttonFor(section(),'taskRuleAdd').click();
nodes(modal).find(n=>n.tagName==='TEXTAREA').value='Do not retry';
replies.push(new TypeError('Lost response'),respond(taskPage(active)));
await dialogButton('taskRuleAdd').click();
assert.equal($('feedback').textContent,'taskRulesUnknown');
assert.equal(modal.open,false);assert.equal(pending,null);
assert.deepEqual(requests.map(r=>r.method),['GET','GET','POST','POST','GET']);
""")

    def test_finish_links_to_review_without_deleting_the_rules(self):
        self.run_rules("""
if(!global.crypto)global.crypto=require('crypto').webcrypto;
global.assignmentKey=()=> 'assignment';global.message=message;
view='board';cardRef='';pendingKey='richi-tracker-pending:demo';
replies.push(respond({action:'finish',project,id:'a',task_id:'a',task_rules_disabled:true}),respond(board));
await submitIntent({action:'finish',project,task_id:'a',revision:2,claim_id:'c',result:'Done'});
assert.deepEqual(requests.map(r=>r.method),['POST','GET']);
const review=$('feedback').children.at(-1);
assert.equal(review.textContent,'taskRulesReview');
const route=new URL(review.href,location.href);
assert.equal(route.searchParams.get('project'),project);assert.equal(route.searchParams.get('ref'),'entry:a');
assert.equal(route.hash,'#task-rules');
""")
