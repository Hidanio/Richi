"""Exercise the tracker page's real read/retry path with a disposable transport."""

import shutil
import subprocess
import unittest

from richi import serve


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class TrackerSyncTests(unittest.TestCase):
    def run_page(self, checks):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        loader = source[source.index("function drawRead("):source.index("function openEditor(")]
        poll = source[source.index("function refreshBoard("):source.index("window.addEventListener('focus',refreshBoard)")]
        script = """
const assert=require('node:assert/strict');
const document={hidden:false},location={href:'http://localhost/tracker'};
const elements=new Map(),$=id=>{
  if(!elements.has(id))elements.set(id,{open:false,value:'',setAttribute(){},append(){}});
  return elements.get(id);
};
const stages=['planned','in_progress','done'],pageSize=12;
const headers=()=>({}),isProjectView=()=>false,stored=()=>null,t=k=>k;
const node=()=>({}),button=()=>({}),backToList=()=>{};let draw=()=>{};
let view='backlog',cardRef='entry:a',project='demo',originTask='',sourceFilter='',offset=0,columnOffsets={};
let data=null,editing=false,reading=false,busy=false,readNumber=0,pending=null,pendingKey=null;
let readTarget='',lastReadAt=null,staleRead=false,pollRead=false;
const replies=[],requests=[];
global.fetch=async (url,options)=>{
  requests.push({url,method:options.method||'GET'});
  const reply=replies.shift();
  assert.ok(reply,'unexpected request');
  if(reply instanceof Error)throw reply;
  return reply;
};
const respond=(payload,status=200)=>({ok:status===200,status,json:async()=>payload});
const unavailable={ok:false,status:503,json:async()=>{throw new SyntaxError('plain error body')}};
const card={card:{kind:'task'},board:{revision:1},projects:[],editing:true,store_id:'demo'};
const board={columns:Object.fromEntries(stages.map(s=>[s,{items:[]}])),projects:[],editing:true,store_id:'demo'};
""" + loader + poll + "\n(async()=>{\n" + checks + "\n})().catch(error=>{console.error(error);process.exitCode=1;});"
        result = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_task_stays_readable_and_restores_writes_even_when_unchanged(self):
        self.run_page("""
replies.push(respond(card),unavailable,respond(card),new TypeError('network offline'),respond({...card,board:{revision:2}}));
await load();
const checked=lastReadAt;
await refreshBoard();
assert.equal(data,card);
assert.equal(lastReadAt,checked);
assert.equal(staleRead,true);
assert.equal(editing,false);
await submitIntent({action:'claim',project,task_id:'a',revision:1});
assert.equal(requests.length,2);
await refreshBoard();
assert.equal(staleRead,false);
assert.equal(editing,true);
await refreshBoard();
await refreshBoard();
assert.equal(data.board.revision,2);
assert.ok(requests.every(r=>r.method==='GET'&&r.url===requests[0].url));
""")

    def test_board_retries_initial_read_and_never_uses_another_projects_snapshot(self):
        self.run_page("""
view='board';cardRef='';
replies.push(unavailable,respond(board),new DOMException('timed out','AbortError'),unavailable,respond(board));
await load();assert.equal(data,null);
document.hidden=true;await refreshBoard();assert.equal(requests.length,1);document.hidden=false;
await refreshBoard();assert.equal(data,board);
await refreshBoard();assert.equal(staleRead,true);assert.equal(editing,false);
project='other';
await load();assert.equal(data,null);assert.equal(lastReadAt,null);assert.equal(staleRead,false);
await refreshBoard();assert.equal(data,board);assert.equal(editing,true);
assert.ok(requests[4].url.includes('project=other'));
""")

    def test_missing_card_and_incompatible_schema_clear_stale_views(self):
        self.run_page("""
for(const status of [404,409]){
  replies.push(respond(card),unavailable,respond({code:status===404?'not_found':'migration_required'},status));
  await load();await refreshBoard();assert.equal(staleRead,true);
  await refreshBoard();
  assert.equal(data,null);assert.equal(editing,false);assert.equal(staleRead,false);
  const count=requests.length;await refreshBoard();assert.equal(requests.length,count);
}
""")

    def test_quiet_refresh_keeps_the_same_action_or_a_safe_reading_target(self):
        self.run_page("""
const region={},column={dataset:{stage:'planned'}},first={dataset:{itemRef:'entry:a'}},other={dataset:{itemRef:'entry:b'}};
let focused;
const control=(tag,label)=>({tagName:tag,className:'',textContent:label,focus(){focused=this},
  matches(selector){return tag==='A'},closest(){return null}});
const old=control('BUTTON','Claim'),unchanged=control('BUTTON','Claim'),wrong=control('BUTTON','Claim');
const renamed=control('BUTTON','Return'),title=control('A','Preview task'),heading=control('H2','Planned');
old.closest=selector=>selector==='#items,#views'?region:selector==='[data-item-ref]'?first:column;
document.activeElement=old;
let items=[other,first],actions=[unchanged];
region.querySelectorAll=selector=>selector==='[data-stage]'?[column]:items;
first.querySelectorAll=()=>actions;first.querySelector=()=>title;
other.querySelectorAll=()=>[wrong];column.querySelector=()=>heading;
draw=()=>{document.activeElement=null;old.isConnected=false;};
drawRead(true);assert.equal(focused,unchanged);
document.activeElement=old;actions=[renamed];
drawRead(true);assert.equal(focused,title);
document.activeElement=old;items=[other];
drawRead(true);assert.equal(focused,heading);assert.equal(heading.tabIndex,-1);
""")
