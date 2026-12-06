"""Exercise the tracker page's real read/retry path with a disposable transport."""

import shutil
import subprocess
import unittest

from richi import serve


class TrackerBrowserFixture:
    def run_page(self, checks):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        route = source[source.index("function setUrl("):source.index("function projectOptions(")]
        links = source[source.index("function cardUrl("):source.index("function filterPicker(")]
        loader = source[source.index("function switchView("):source.index("function openEditor(")]
        poll = source[source.index("function refreshBoard("):source.index("window.addEventListener('focus',refreshBoard)")]
        script = """
const assert=require('node:assert/strict');
const document={hidden:false},location={href:'http://localhost/tracker'};
const params=new URLSearchParams(),projectViews=['overview','knowledge'],priorUrls=[];
const history={pushState(_state,_title,url){priorUrls.push(location.href);location.href=url.href},
  replaceState(_state,_title,url){location.href=url.href}};
const node=(tag,text='')=>({tagName:tag.toUpperCase(),textContent:text,children:[],dataset:{},
  classList:{toggle(){},add(){}},append(...children){this.children.push(...children)},
  replaceChildren(...children){this.children=children;this.textContent=''},setAttribute(){}});
const elements=new Map(),$=id=>{
  if(!elements.has(id))elements.set(id,{...node('div'),open:false,value:'',close(){this.open=false}});
  return elements.get(id);
};
const stages=['planned','in_progress','done'],pageSize=12;
const headers=()=>({}),isProjectView=()=>false,t=k=>k;
const storage=new Map(),stored=key=>storage.get(key)??null;
let persist=(key,value)=>{if(value===null)storage.delete(key);else storage.set(key,value);return true;};
const button=(text,click)=>({...node('button',text),click});let draw=()=>{};
let view='backlog',cardRef='entry:a',project='demo',originTask='',sourceFilter='',offset=0,columnOffsets={};
let data=null,editing=false,reading=false,busy=false,readNumber=0,pending=null,pendingKey=null;
let readTarget='',lastReadAt=null,staleRead=false,pollRead=false;
let readError=null,navigationVersion=0;
let activeDraftKey='',draftDestination='';
const pageDrafts=new Map();
let activeItem=null,lookupNumber=0,transitionIntent=null;
const replies=[],requests=[];
global.fetch=async (url,options)=>{
  requests.push({url,method:options.method||'GET',body:options.body});
  const reply=replies.shift();
  assert.ok(reply,'unexpected request');
  if(reply instanceof Error)throw reply;
  return reply;
};
const respond=(payload,status=200)=>({ok:status===200,status,json:async()=>payload});
const unavailable={ok:false,status:503,json:async()=>{throw new SyntaxError('plain error body')}};
const card={card:{kind:'task'},board:{revision:1},projects:[],editing:true,store_id:'demo'};
const board={columns:Object.fromEntries(stages.map(s=>[s,{items:[]}])),projects:[],editing:true,store_id:'demo'};
""" + route + links + loader + poll + "\n(async()=>{\n" + checks + "\n})().catch(error=>{console.error(error);process.exitCode=1;});"
        result = subprocess.run([shutil.which("node"), "-e", script], capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class TrackerSyncTests(TrackerBrowserFixture, unittest.TestCase):
    def test_calendar_verification_dates_stay_on_the_same_day(self):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        formatter = source[source.index("function verificationDate("):source.index("let agentsPayload=")]
        self.run_page(formatter + """
const language='en-US';
for(const zone of ['America/Los_Angeles','Europe/Moscow']){
  process.env.TZ=zone;
  assert.equal(verificationDate('2026-12-01'),'Dec 1, 2026');
  assert.equal(verificationDate('2026-12-01T00:00:00Z'),zone==='Europe/Moscow'?'Dec 1, 2026':'Nov 30, 2026');
}
assert.equal(verificationDate('unknown'),'unknown');
""")

    def test_selecting_all_from_a_sticker_list_removes_the_source_filter(self):
        self.run_page("""
view='all';cardRef='';sourceFilter='entry:origin';setUrl();
const filteredUrl=location.href;
replies.push(respond({items:[],projects:[],store_id:'demo'}));
switchView('all',project,'');await new Promise(setImmediate);
assert.equal(priorUrls.at(-1),filteredUrl);
for(const url of [location.href,requests[0].url]){
  const query=new URL(url,location.href).searchParams;
  assert.equal(query.get('view'),'all');assert.equal(query.get('project'),project);
  assert.equal(query.has('source_ref'),false);
}
""")

    def test_planning_from_a_sticker_filtered_card_preserves_only_the_list_history(self):
        self.run_page("""
global.persist=global.message=global.pageUrl=global.link=()=>{};
if(!global.crypto)global.crypto=require('crypto').webcrypto;
view='all';sourceFilter='entry:origin';offset=25;setUrl();
replies.push(respond({items:[{}],projects:[],store_id:'demo'}));
backToList();await new Promise(setImmediate);
assert.equal(new URL(requests[0].url,location.href).searchParams.get('source_ref'),'entry:origin');
assert.equal(new URL(location.href).searchParams.get('offset'),'25');
cardRef='entry:a';setUrl(true);const fromCard=location.href;
replies.push(respond(card),respond({action:'plan',id:'a',task_id:'a',project}),respond(board));
await load();await submitIntent({action:'plan',project,task_id:'a'});
assert.equal(requests[2].method,'POST');assert.equal(data,board);
assert.equal(priorUrls.at(-1),fromCard);assert.equal(new URL(fromCard).searchParams.get('source_ref'),'entry:origin');
const boardUrl=location.href;assert.equal(new URL(boardUrl).searchParams.has('source_ref'),false);
assert.equal(new URL(requests[3].url,location.href).searchParams.has('source_ref'),false);
// A previously saved board URL is repaired in place.
const depth=priorUrls.length;sourceFilter='entry:origin';location.href+='&source_ref=entry%3Aorigin';
replies.push(respond(board));await load();
assert.equal(location.href,boardUrl);assert.equal(priorUrls.length,depth);assert.equal(requests[4].url,requests[3].url);
""")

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
