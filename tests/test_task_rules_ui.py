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
    def test_page_includes_the_named_confirmation_dialog(self):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        markup = source.split("<script>", 1)[0]
        self.assertEqual(markup.count('id="task-rules-dialog"'), 1)
        self.assertIn('<dialog id="task-rules-dialog" aria-labelledby="task-rules-title">', markup)

    def run_rules(self, checks):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        words = source[source.index("const words={"):source.index("const $=id=>")]
        detail = source[source.index("function taskRuleList("):source.index("function measurementTable(")]
        setup = """
let language='en';
const verificationDate=value=>value;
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
const deleted=({review_token,...set})=>({...set,rules:[],version:0,deleted_version:set.version});
const taskPage=set=>({...card,workspace:'local',card:{kind:'task',title:'Task A',native_id:'a',id:cardRef,project_ids:['demo','other']},
  memberships:[{role:'task',project_id:'demo'},{role:'task',project_id:'other'}],task_rules:set});
editing=true;data=taskPage(active);
const section=()=>nodes(renderDetail()).find(n=>n.id==='task-rules');
const dialogButton=key=>buttonFor(modal,key);
const prepareWrite=set=>{
  const remove=set.board_stage==='done';
  buttonFor(section(),remove?'taskRulesRemove':'taskRuleAdd').click();
  if(!remove)nodes(modal).find(n=>n.tagName==='TEXTAREA').value='Private draft';
  return dialogButton(remove?'taskRulesDelete':'taskRuleAdd');
};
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
for(const bad of [{...done,rules:null},{...done,rules:[rules[0]]},{...done,rules:[rules[0],{}]}]){
  data.task_rules=bad;
  assert.ok(parts(section()).includes('taskRulesIncomplete'));
  assert.ok(!buttonFor(section(),'taskRulesRemove'));
}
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

    def test_rule_length_counts_code_points_and_preserves_input_in_both_languages(self):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        translate = source[source.index("const t=key=>"):source.index("const viewNames=")]
        self.run_rules(translate + """
for(language of ['ru','en']){
  data=taskPage(active);
  buttonFor(section(),t('taskRuleAdd')).click();
  const input=nodes(modal).find(n=>n.tagName==='TEXTAREA');
  assert.equal(input.maxLength,undefined);
  const text=' 🧭'.repeat(999)+'\\n🧭';
  input.value=text+'!';input.focus=()=>{};
  const before=requests.length;
  await dialogButton(t('taskRuleAdd')).click();
  assert.equal(requests.length,before);
  assert.equal(modal.open,true);
  assert.equal(input.value,text+'!');
  assert.ok(parts(modal).includes(words.taskRuleTooLong[language==='en'?1:0]));
  input.value=text;
  replies.push(respond({...active,version:3,rules:[...rules,{text}]}));
  await dialogButton(t('taskRuleAdd')).click();
  assert.equal(requests.length,before+1);
  assert.equal(JSON.parse(requests.at(-1).body).text,text);
  assert.equal(modal.open,false);
}
""")

    def test_conflicting_add_keeps_the_editor_until_explicit_dismissal(self):
        self.run_rules("""
replies.push(respond(taskPage(active)));await load();
const open=buttonFor(section(),'taskRuleAdd');
open.click();
const input=nodes(modal).find(n=>n.tagName==='TEXTAREA');
const draft='Keep this input until I close the dialog';
input.value=draft;
const add=dialogButton('taskRuleAdd');
replies.push(respond({code:'conflict'},409));
await add.click();
assert.ok(modal.open);
assert.ok(parts(modal).includes('taskRuleDraftConflict'));
assert.equal(nodes(modal).find(n=>n.tagName==='TEXTAREA').value,draft);
assert.ok(add.disabled);
assert.equal(storage.size,0);assert.equal(pending,null);
await add.click();
assert.deepEqual(requests.map(r=>r.method),['GET','POST']);
const latest={...active,version:3,rules:[...rules,{text:'Other tab'}]};
let refresh;replies.push(new Promise(resolve=>{refresh=resolve}));
dialogButton('cancel').click();
open.click();
refresh(respond(taskPage(latest)));
await new Promise(resolve=>setImmediate(resolve));
assert.equal(modal.open,false);assert.equal(modal.children.length,0);
assert.deepEqual(requests.map(r=>r.method),['GET','POST','GET']);
assert.ok(parts(section()).includes('Other tab'));
assert.ok(!parts(section()).includes(draft));
""")

    def test_same_card_navigation_read_cannot_interrupt_or_undo_confirmation(self):
        self.run_rules("""
for(const timing of ['before','during','after']){
  replies.push(respond(taskPage(done)));await load();
  location.href='http://localhost/tracker?ref=entry%3Aa#'+timing;navigationChanged();
  let complete;replies.push(new Promise(resolve=>{complete=resolve}));
  const read=load();
  buttonFor(section(),'taskRulesRemove').click();
  if(timing==='before'){complete(respond(taskPage(done)));await read;}
  const empty=deleted(done);
  let save;replies.push(new Promise(resolve=>{save=resolve}));
  const write=dialogButton('taskRulesDelete').click();
  if(timing==='during'){complete(respond(taskPage(done)));await read;}
  save(respond(empty));await write;
  if(timing==='after'){complete(respond(taskPage(done)));await read;}
  assert.equal(modal.open,false);assert.equal(reading,false);
  assert.equal(data.task_rules.version,0);
  assert.ok(!parts(section()).includes(rules[0].text));
  assert.ok(!buttonFor(section(),'taskRulesRemove'));
}
assert.deepEqual(requests.map(r=>r.method),Array(3).fill(['GET','GET','POST']).flat());
""")

    def test_incomplete_success_cannot_acknowledge_changes_or_reuse_consent(self):
        self.run_rules("""
const added={...active,version:3,rules:[...rules,{text:'Private draft'}]};
for(const [set,responses] of [
  [done,[done,{...done,review_token:null},{...deleted(done),deleted_version:undefined},
         {...deleted(done),rules:[rules[0]]},
         {...deleted(done),deleted_version:1},{...deleted(done),review_token:'token-1'},
         {...deleted(done),revision:4},{...deleted(done),task_id:'other'}]],
  [active,[active,{...added,project:'other'},{...added,board_stage:'done'},{...added,rules},
           {...added,rules:[...rules,{text:'Wrong draft'}]},{...added,rules:[null,...added.rules.slice(1)]},
           {...added,rules:[{text:rules[0].text},...added.rules.slice(1)]},
           {...added,rules:[{text:'Wrong rule'},...added.rules.slice(1)]}]]
]){
  for(const payload of responses){
    data=taskPage(set);
    const submit=prepareWrite(set),start=requests.length;
    replies.push(respond(payload),respond(taskPage(set)));
    await submit.click();await submit.click();
    assert.deepEqual(requests.slice(start).map(r=>r.method),['POST','GET']);
    assert.equal(modal.open,false);assert.equal(modal.children.length,0);
    assert.equal($('feedback').textContent,'taskRulesUnknown');
    assert.equal(data.task_rules,set);
    assert.equal(storage.size,0);assert.equal(pending,null);
  }
}
""")

    def test_validation_preserves_the_draft_and_permission_loss_removes_rule_text(self):
        self.run_rules("""
const add=prepareWrite(active);
replies.push(respond({error:'Too many rules'},400));
await add.click();
assert.ok(modal.open);assert.ok(parts(modal).includes('Too many rules'));
assert.equal(nodes(modal).find(n=>n.tagName==='TEXTAREA').value,'Private draft');
dialogButton('cancel').click();
data=taskPage(done);
const remove=prepareWrite(done);
replies.push(respond({error:'Private token-1'},400),respond(taskPage(done)));
await remove.click();await remove.click();
assert.equal(modal.open,false);assert.equal(modal.children.length,0);
assert.equal($('feedback').textContent,'taskRulesRejected');
for(const set of [done,active]){
  data=taskPage(set);editing=true;
  const submit=prepareWrite(set);
  replies.push(respond({code:'not_editing'},403),respond({...taskPage(undefined),editing:false}));
  await submit.click();await submit.click();
  assert.equal($('feedback').textContent,'taskRulesForbidden');
  assert.equal(editing,false);assert.equal(modal.open,false);
  assert.equal(modal.children.length,0);assert.equal(section(),undefined);
  assert.equal(storage.size,0);assert.equal(pending,null);
}
assert.deepEqual(requests.map(r=>r.method),['POST','POST','GET','POST','GET','POST','GET']);
""")

    def test_failed_write_after_navigation_reports_only_the_original_scope_and_never_retries(self):
        self.run_rules("""
for(const set of [active,done]){
  for(const [status,reason] of [[400,'taskRulesRejected'],[403,'taskRulesForbidden'],[409,'taskRulesChanged'],[503,'taskRulesUnknown']]){
    for(const target of ['list','card','hash']){
      const start=requests.length;
      project='demo';cardRef='entry:a';location.href='http://localhost/tracker?project=demo&ref=entry%3Aa';
      replies.push(respond(taskPage(set)));await load();
      $('feedback').textContent='';
      const submit=prepareWrite(set);
      let save;replies.push(new Promise(resolve=>{save=resolve}));
      const write=submit.click();
      if(target==='hash')location.href+='#task-rules';
      else{
        project='other';cardRef=target==='list'?'':'entry:b';
        location.href='http://localhost/tracker?project=other'+(cardRef?'&ref=entry%3Ab':'');
      }
      navigationChanged();
      const destination=target==='list'?{projects:[],editing:true,store_id:'demo',items:[]}:
        target==='card'?{...card,card:{kind:'task',native_id:'b'}}:taskPage(set);
      replies.push(respond(destination));await load();
      if(target==='hash')replies.push(respond(taskPage(set)));
      save(status===503?unavailable:respond({error:'Private draft token-1',code:'conflict'},status));
      await write;await submit.click();
      assert.equal(modal.open,false);assert.equal(modal.children.length,0);
      assert.equal($('feedback').textContent,'demo · a · '+reason);
      if(target!=='hash')assert.equal(data,destination);
      assert.deepEqual(requests.slice(start).map(r=>r.method),
        target==='hash'?['GET','POST','GET','GET']:['GET','POST','GET']);
      assert.equal(storage.size,0);assert.equal(pending,null);
    }
  }
}
""")

    def test_same_card_navigation_during_write_cannot_replace_the_pending_result(self):
        self.run_rules("""
replies.push(respond(taskPage(done)));await load();
buttonFor(section(),'taskRulesRemove').click();
let save;replies.push(new Promise(resolve=>{save=resolve}));
const write=dialogButton('taskRulesDelete').click();
location.href+='#task-rules';navigationChanged();
assert.equal(modal.open,false);
replies.push(respond(taskPage(done)));await load();
save(respond(deleted(done)));await write;
assert.equal(data.task_rules.version,0);
assert.ok(!buttonFor(section(),'taskRulesRemove'));
assert.deepEqual(requests.map(r=>r.method),['GET','POST','GET']);
""")

    def test_returning_to_the_same_task_during_a_write_rechecks_the_current_url(self):
        self.run_rules("""
const taskUrl='http://localhost/tracker?project=demo&ref=entry%3Aa&checkpoint_report=1';
location.href=taskUrl;
replies.push(respond(taskPage(done)));await load();
buttonFor(section(),'taskRulesRemove').click();
let save;replies.push(new Promise(resolve=>{save=resolve}));
const write=dialogButton('taskRulesDelete').click();
navigationChanged();cardRef='';location.href='http://localhost/tracker?project=demo';
replies.push(respond({projects:[],editing:true,store_id:'demo',items:[]}));await load();
navigationChanged();cardRef='entry:a';location.href=taskUrl;
let release;replies.push(new Promise(resolve=>{release=resolve}));
const earlierRead=load();
const empty=deleted(done);
replies.push(respond(taskPage(empty)));
save(respond(empty));await write;
release(respond(taskPage(done)));await earlierRead;
assert.equal(data.task_rules.version,0);
assert.ok(!buttonFor(section(),'taskRulesRemove'));
assert.deepEqual(requests.map(r=>r.method),['GET','POST','GET','GET','GET']);
assert.equal(requests.at(-1).url,requests[0].url);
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
replies.push(respond(deleted(updated)));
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
complete(respond(deleted(done)));await pendingWrite;
assert.equal(data,destination);assert.equal(busy,false);
""")

    def test_late_poll_cannot_restore_deleted_text_and_a_lost_reply_only_reloads(self):
        self.run_rules("""
data=taskPage(done);replies.push(respond(data));await load();
let complete;replies.push(new Promise(resolve=>{complete=resolve}));
const poll=refreshBoard();
buttonFor(section(),'taskRulesRemove').click();
const empty=deleted(done);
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

    def test_finish_links_to_the_affected_scopes_without_deleting_rules(self):
        self.run_rules("""
if(!global.crypto)global.crypto=require('crypto').webcrypto;
global.assignmentKey=()=> 'assignment';
global.message=text=>{$('feedback').replaceChildren();message(text)};
pendingKey='richi-tracker-pending:demo';
const local={task_rules_disabled:true},others={other_task_rules_disabled:true};
const finish={action:'finish',project,task_id:'a',revision:2,claim_id:'c',result:'Done'};
for(const [flags,notice,scopes] of [
  [{},'',[]],
  [local,'taskRulesFinishedHere',['demo']],
  [others,'taskRulesFinishedElsewhere',[null]],
  [{...local,...others},'taskRulesFinishedBoth',['demo',null]],
]){
  view=flags===others?'backlog':'board';
  cardRef=view==='board'?'':'entry:a';
  const before=requests.length;
  replies.push(respond({action:'finish',project,id:'a',task_id:'a',...flags}),respond(cardRef?taskPage(done):board));
  await submitIntent(finish);
  assert.deepEqual(requests.slice(before).map(r=>r.method),['POST','GET']);
  const feedback=$('feedback');
  assert.equal((feedback.children[0]||'').trim(),notice?'· '+notice:'');
  const links=nodes(feedback).filter(n=>n.tagName==='A');
  assert.deepEqual(links.map(a=>a.textContent),scopes.map(s=>s?'taskRulesReview':'taskRulesReviewOthers'));
  assert.deepEqual(links.map(a=>{
    const url=new URL(a.href,location.href);
    assert.equal(url.hash,'#task-rules');
    assert.equal(url.searchParams.get('ref'),'entry:a');
    return url.searchParams.get('project');
  }),scopes);
  assert.equal(modal.open,false);
}
""")

    def test_finish_retry_links_to_the_original_task_from_another_project(self):
        self.run_rules("""
global.assignmentKey=()=> 'assignment';global.message=message;
pending={action:'finish',project,task_id:'a',revision:2,claim_id:'c',result:'Done',request_id:'retry'};
project='other';cardRef='entry:b';view='all';sourceFilter='entry:source';
replies.push(respond({action:'finish',project:'demo',id:'a',task_id:'a',task_rules_disabled:true,other_task_rules_disabled:true}),respond(card));
await submitIntent(pending,true);
assert.ok($('feedback').textContent.startsWith('staleAck'));
const links=nodes($('feedback')).filter(n=>n.tagName==='A');
assert.deepEqual(links.map(a=>new URL(a.href,location.href).searchParams.get('project')),['demo',null]);
const chooser=new URL(links[1].href,location.href);
assert.equal(chooser.searchParams.get('ref'),'entry:a');
assert.equal(chooser.searchParams.has('source_ref'),false);
assert.equal(chooser.hash,'#task-rules');
assert.deepEqual(requests.map(r=>r.method),['POST','GET']);
""")
