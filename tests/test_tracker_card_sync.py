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
    def test_timeline_nests_branches_and_reads_dependents_only_when_opened(self):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        render = source[source.index("function checkpointEntry("):source.index("function renderDetail(")]
        timeline = (serve.BASE / "map_assets" / "checkpoint_timeline.js").read_text(encoding="utf-8")
        self.run_page(timeline + render + r"""
const language='en',readingText=text=>node('p',text),record={native_id:'a',project_ids:['demo']};
location.href='http://localhost/tracker?project=demo&ref=entry%3Aa';
replies.push(respond(card));await load();
assert.equal(new URL(requests.pop().url,location.href).searchParams.get('checkpoints'),'tree');
const point={id:'a',topic:'root',stage:'trial',by:'agent',status:'done',current:true,number:1,
  created_at:'2026-01-02T03:04:05Z',summary:'Measured',why:'Compare',sources:[]};
const child={...point,id:'cache',number:2,topic:'cache',branch_from:'a',origin_number:1,status:'rejected'};
const nested={...child,id:'trial',number:3,topic:'trial',branch_from:'cache',origin_number:2};
const page={tree:true,project:'demo',total:3,offset:0,branch_count:2,items:[point,child,nested]};
const section=checkpointSection(record,page);
const find=(el,tag)=>typeof el==='string'?[]:[...(el.tagName===tag?[el]:[]),...el.children.flatMap(n=>find(n,tag))];
const text=el=>typeof el==='string'?el:el.textContent+' '+el.children.map(text).join(' ');
const lines=find(section,'OL');
assert.equal(lines.length,3);
assert.equal(find(lines[1],'OL').length,2);
const origin=find(lines[1],'A')[0].href;
assert.equal(origin.searchParams.get('checkpoint_impact'),'a');
assert.equal(origin.searchParams.get('checkpoints'),'tree');
const row=lines[0].children[0].children[0];
assert.equal(row.tagName,'DETAILS');
assert.equal(row.open,false);
assert.equal(requests.length,0);
const result={target:point,related_records:[],affected_checkpoints:[
  {checkpoint:child,chain:['a','cache']},
  {checkpoint:{...nested,current:false},chain:['old','cache','trial']}]};
replies.push(respond({checkpoints:{impact:result}}));
row.open=true;row.ontoggle();await new Promise(setImmediate);
const q=new URL(requests[0].url,location.href).searchParams;
assert.equal(q.get('checkpoint_impact'),'a');assert.equal(q.get('ref'),'entry:a');assert.equal(q.get('project'),'demo');
for(const expected of ['checkpointDirect','checkpointIndirect','checkpointPrevious','checkpointEarlier','old → cache → trial'])
  assert.ok(text(row).includes(expected),expected);
const redraw=checkpointSection(record,page);
assert.equal(find(redraw,'DETAILS')[0].open,true);
assert.equal(find(checkpointSection(record,{...page,project:'other'}),'DETAILS')[0].open,false);
row.open=false;row.ontoggle();
assert.equal(find(checkpointSection(record,page),'DETAILS')[0].open,false);
const later=checkpointSection(record,{...page,offset:20,previous_offset:0,items:[nested]});
assert.equal(find(later,'A').find(a=>a.textContent==='prev').href.searchParams.get('checkpoint_offset'),'0');
location.href=origin.href;
const selected={...page,impact:result};
const direct=find(checkpointSection(record,selected),'DETAILS')[0];
assert.equal(direct.open,true);
direct.ontoggle();assert.equal(requests.length,1);
data={...card,checkpoints:selected};pollRead=true;replies.push(respond(data));
await refreshBoard();
assert.equal(requests.length,2);
direct.open=false;direct.ontoggle();
assert.equal(new URL(location.href).searchParams.has('checkpoint_impact'),false);
assert.equal(new URL(location.href).searchParams.get('checkpoint_offset'),'0');
replies.push(respond({checkpoints:{impact:{...result,affected_checkpoints:[]}}}));
direct.open=true;direct.ontoggle();await new Promise(setImmediate);
assert.ok(text(direct).includes('checkpointNoDependents'));
assert.equal(requests.length,3);
""")

    def test_decision_history_keeps_its_page_on_refresh_and_resets_on_other_cards(self):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        helpers = source[source.index("function readingText("):source.index("function decisionSection(")]
        render = source[source.index("function checkpointEntry("):source.index("function renderDetail(")]
        table = source[source.index("function measurementTable("):source.index("function listMeasurements(")]
        self.run_page(helpers + render + table + r"""
const language='en',record={native_id:'a',project_ids:['demo','other']};
location.href='http://localhost/tracker?project=demo&view=backlog&ref=entry%3Aa&offset=25&full=1&checkpoints=history&checkpoint_offset=5';
const point={id:'p2',base:'p1',topic:'cache',stage:'trial',by:'agent',status:'rejected',current:false,
  created_at:'2026-01-02T03:04:05Z',summary:'<img src=x>',why:'Memory use grew',conditions:{workers:'8'},
  needs_recheck:true,recheck_reasons:['entry_changed:trial:one'],depends_on:['baseline'],experiment:'trial:one',
  sources:[{reference:'javascript:alert(1)'},{reference:'https://example.test',locator:'log 12',revision:'run 4',
    measurements:[{metric:'p95',value:'230',unit:'ms',sample:'1000 requests'}]}]};
const page={history:true,project:'demo',items:[point],previous_offset:0,has_more:true,next_offset:10};
const section=checkpointSection(record,page);
const parts=n=>typeof n==='string'?[n]:[n.textContent,...n.children.flatMap(parts)];
const links=n=>typeof n==='string'?[]:n.tagName==='A'?[n]:n.children.flatMap(links);
const urls=Object.fromEntries(links(section).map(a=>[a.textContent,new URL(a.href)]));
for(const text of ['<img src=x>','Memory use grew','8','entry_changed · trial:one','log 12','javascript:alert(1)','230 ms','run 4']){
  assert.ok(parts(section).join(' ').includes(text),text);
}
assert.ok(!Object.values(urls).some(url=>url.protocol==='javascript:'));
assert.equal(urls.next.searchParams.get('checkpoint_offset'),'10');
assert.equal(urls.next.searchParams.get('offset'),'25');
assert.equal(urls.next.searchParams.get('full'),'1');
assert.equal(urls.prev.searchParams.has('checkpoint_offset'),false);
assert.equal(urls.checkpointCurrent.searchParams.get('checkpoints'),'current');
assert.equal(urls.checkpointTree.searchParams.get('checkpoints'),'tree');
assert.equal(urls.checkpointCurrent.hash,'#checkpoints');
assert.equal(urls.checkpointTopic.searchParams.get('checkpoint_topic'),'cache');
assert.equal(urls.checkpointTopic.searchParams.has('checkpoint_offset'),false);
const filtered=checkpointSection(record,{...page,topic:'cache'});
assert.equal(links(filtered).find(a=>a.textContent==='next').href.searchParams.get('checkpoint_topic'),'cache');
assert.equal(links(filtered).find(a=>a.textContent==='checkpointHistory').href.searchParams.has('checkpoint_topic'),false);
assert.equal(urls['experiment · trial:one'].searchParams.has('checkpoints'),false);
assert.equal(urls['experiment · trial:one'].searchParams.has('checkpoint_offset'),false);
location.href+='&checkpoint_topic=cache';
setUrl();replies.push(respond(card),respond(card));await load();await refreshBoard();
for(const request of requests){
  const q=new URL(request.url,location.href).searchParams;
  assert.equal(q.get('checkpoints'),'history');assert.equal(q.get('checkpoint_offset'),'5');
  assert.equal(q.get('checkpoint_topic'),'cache');
}
project='';
location.href='http://localhost/tracker?ref=entry%3Aa';
const scoped=links(checkpointSection(record,page)).find(a=>a.textContent==='experiment · trial:one');
assert.equal(scoped.href.searchParams.get('project'),'demo');
const select=checkpointSection(record,{project:null,history:true,topic:'cache'});
assert.deepEqual(links(select).map(a=>a.href.searchParams.get('project')),record.project_ids);
assert.ok(links(select).every(a=>a.href.searchParams.get('checkpoint_topic')==='cache'));
assert.ok(links(checkpointSection(record,page)).filter(a=>a.textContent==='checkpointTopic')
    .every(a=>a.href.searchParams.get('project')==='demo'));
const richPage={
  ...page,
  resumable_count:1,
  resume:{
    topic:'cache',
    items:[{
      topic:'cache',
      checkpoint:point,
      recovery_action:'resume_scratch',
      scratch:{experiment:'a'.repeat(32),status:'intact',scratch_dir:'/tmp/richi-exp',live_items:[{kind:'temp',path:'/tmp/richi-exp/out.bin',status:'ready'}]},
      verified_sources:[{reference:'javascript:evil()',status:'external'},{reference:'https://example.test/v1',short_uri:'ra:1234567890abcdef',status:'verified',in_project:true}]
    }],
    settled:[{topic:'codec',status:'accepted',summary:'Use zstd'}],
    continuation:{prompt:'<script>alert(1)</script>',commands:['richi entry get a']}
  },
  diff:{
    before:{id:'p1',topic:'cache',status:'rejected'},
    after:point,
    lineage:'direct_revision',
    identical:false,
    field_changes:{why:{before:'Old reason',after:'Memory use grew'}},
    condition_changes:{workers:{change:'changed',before:'2',after:'8'}},
    measurement_changes:[{metric:'p95',unit:'ms',change:'changed',delta:'-85',
      before:{value:'315',sample:'1000 req'},after:{value:'230',sample:'1000 req'}}],
    source_changes:{added:[{reference:'https://example.test/v2'}],removed:[],
      modified:[{reference:'https://example.test/v1',before:[{locator:'row 1'}],after:[{locator:'row 2'}]}]},
    dependency_changes:{added:['dep-new'],removed:['dep-old']}
  },
  impact:{
    target:point,
    task_decision_card:{needs_review:true,question:'Keep write-through?'},
    remediation_order:[{topic:'cache',checkpoint_id:'p2'},{topic:'rollout',checkpoint_id:'r1'}],
    affected_checkpoints:[{checkpoint:{...point,id:'r1',topic:'rollout',current:true,status:'accepted'},
      chain:['p2','r1'],active_risk:true,topic_migrated:false}],
    related_records:[{ref:'entry:note:1',title:'Consumer note',relation:'cites_experiment'}]
  },
  report:{
    ready_to_close:false,
    task:{title:"Task 'quote' $HOME"},
    markdown:'# Report\n<b>literal</b>'
  }
};
const renderedPanels=checkpointSection(record,richPage);
const panelText=parts(renderedPanels).join(' ');
for(const expected of ['<script>alert(1)</script>','recovery_resume_scratch','scratch_intact',
  'lineage_direct_revision','-85 ms','row 1','row 2','dep-new','dep-old','Keep write-through?','p2 → r1','<b>literal</b>']){
  assert.ok(panelText.includes(expected),expected);
}
assert.ok(!links(renderedPanels).some(a=>new URL(a.href,'http://localhost').protocol==='javascript:'));
const buttons=n=>typeof n==='string'?[]:n.tagName==='BUTTON'?[n]:n.children.flatMap(buttons);
const pickBtn=buttons(renderedPanels).find(b=>b.textContent==='checkpointPickCompare');
assert.ok(pickBtn,'pick button present');
pickBtn.click();
const secondPage=checkpointSection(record,{...page,items:[{...point,id:'p99'}]});
assert.ok(links(secondPage).some(a=>a.textContent==='checkpointCompareWith (p2)'),'compare persists across page reloads');
const dottedReport=checkpointSection(record,{project:'svc.api:prod',history:false,items:[],report:richPage.report});
const dottedText=parts(dottedReport).join(' ');
assert.ok(dottedText.includes('--id svc-api-prod-a-report'),'slugified artifact id');
assert.ok(dottedText.includes('checkpointCopyTemplate'),'cold-start CLI template CTA');
location.href='http://localhost/tracker?project=demo&view=backlog&ref=entry%3Aa&checkpoint_resume=1&checkpoint_resume_topic=cache&checkpoint_before=p1&checkpoint_after=p2&checkpoint_impact=p1&checkpoint_report=1';
setUrl();
const preserved=new URL(location.href).searchParams;
assert.equal(preserved.get('checkpoint_resume'),'1');
assert.equal(preserved.get('checkpoint_resume_topic'),'cache');
assert.equal(preserved.get('checkpoint_before'),'p1');
assert.equal(preserved.get('checkpoint_after'),'p2');
assert.equal(preserved.get('checkpoint_impact'),'p1');
assert.equal(preserved.get('checkpoint_report'),'1');
requests.length=0;
replies.push(respond(card));
await load();
assert.equal(requests.length,1);
await refreshBoard();
assert.equal(requests.length,1,'quiet 5s poll paused while inspection subpanel is open');
for(const key of ['checkpoint_resume','checkpoint_before','checkpoint_impact','checkpoint_report']){
  assert.equal(cardUrl('entry:other').searchParams.has(key),false);
}
""")

    def test_short_board_preview_preserves_the_full_card_text(self):
        source = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        helpers = source[source.index("function previewText("):source.index("function boardFacts(")]
        render = source[source.index("function renderDetail("):source.index("function thoughtSource(")]
        self.run_page(helpers + render + r"""
const summary='Observation and evidence. '.repeat(60);
assert.ok(previewText(summary).length <= 241);
assert.equal(previewText('One line'), 'One line');
assert.equal(previewText('One\nTwo\nThree\nFour'), 'One\nTwo\nThree…');
const measured='Recovery took 1.57 s and 36.9 s. The roles differed. These two samples do not establish an RTO.';
const full=measured+'\n\n'+summary;
cardRef='entry:trial';location.href='http://localhost/tracker?project=demo&view=backlog&offset=25&ref=entry%3Atrial';
data={card:{id:cardRef,project_ids:['demo'],kind:'experiment',summary:full,sources:[]},memberships:[],summary_excerpt:measured};
const start=renderDetail().children[2].children[0];
assert.equal(start.children[0].textContent,measured);
const more=start.children[1];
assert.equal(more.tagName,'A');assert.equal(more.textContent,'readMore');
data.preview_caveat='Only requests under 2.50 MiB were included.';
const caveat=renderDetail().children[2].children[0].children[1];
assert.equal(caveat.children[0].textContent,'caveats · ');
assert.equal(caveat.children[1],data.preview_caveat);
assert.equal(more.href.searchParams.get('full'),'1');assert.equal(more.href.searchParams.get('ref'),cardRef);
assert.equal(more.href.searchParams.get('offset'),'25');
location.href=more.href.href;setUrl();
assert.equal(new URL(location.href).searchParams.get('full'),'1');
const opened=renderDetail().children[2].children[0];
assert.equal(opened.children.length,1);assert.equal(opened.children[0].textContent,full);
delete data.preview_caveat;
assert.equal(cardUrl('entry:other').searchParams.has('full'),false);
location.href=cardUrl(cardRef).href;
data.long_text=true;data.summary_excerpt=full;
assert.equal(renderDetail().children[2].children[0].children.at(-1).href.searchParams.get('full'),'1');
location.href=more.href.href;delete data.long_text;
const sample={reference:'https://example.test/trace',locator:'row 3',measurements:[
  {metric:'Recovery',value:'36.9',unit:'s',sample:'Two available standbys'}]};
const table=measurementTable(sample,sample.measurements,'');
assert.equal(table.children[0].children[0].href,sample.reference);
assert.deepEqual(table.children[2].children[0].children.map(td=>td.textContent),['Recovery','36.9 s','Two available standbys']);
data.card.sources=[sample,{reference:sample.reference,locator:'row 4'}];
const withSources=renderDetail().children[2];
const origins=withSources.children[1].children[0];
assert.deepEqual(origins.children.slice(1).map(c=>c.children[1].textContent),['row 3','row 4']);
location.href=cardUrl(cardRef).href;
data.card.summary='Recovery was measured on the failover run.';delete data.summary_excerpt;
data.card.sources=[{reference:sample.reference,locator:sample.locator,measurements_omitted:3,measurement_preview:sample.measurements}];
const previewWithEvidence=renderDetail().children[2].children[0];
const measuredZone=previewWithEvidence.children[1];
assert.equal(measuredZone.children[0].textContent,'measurements · 1 / 3');
assert.equal(measuredZone.children[1].children[1].tagName,'THEAD');
assert.deepEqual(measuredZone.children[1].children[2].children[0].children.map(td=>td.textContent),['Recovery','36.9 s','Two available standbys']);
assert.equal(previewWithEvidence.children.at(-1).href.searchParams.get('full'),'1');
const card={question:'Which mode?',decision:{status:'pending'},observations:[]};
assert.equal(decisionSection(card,new Map(),'demo').children[1].textContent,'decisionPending');
const finding={text:'Measured on staging',reference:'https://example.test/trace'};
card.observations.push(finding);
card.decision={status:'rejected',by:'Owner',...finding};
const section=decisionSection(card,new Map(),'demo');
assert.equal(section.children[1].textContent,'decisionRejected');
assert.equal(section.children[2].textContent,finding.text);
assert.equal(section.children[3].children[1].href,finding.reference);
assert.equal(section.children.at(-1).tagName,'DETAILS');
data.card.decision_card=card;data.card.sources=[];
const current=renderDetail().children[2].children[0];
assert.equal(current.children[0].textContent,data.card.summary);
assert.equal(current.children[1].textContent,'decision · decisionRejected');
location.href=current.children.at(-1).href.href;
const decisionFull=renderDetail().children[2].children[0];
assert.equal(decisionFull.children[0].children[2].textContent,finding.text);
assert.equal(decisionFull.children.at(-1).textContent,data.card.summary);
""")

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
const summary=control('SUMMARY','Point');summary.dataset={checkpoint:'a'};
old.dataset={checkpoint:'a'};document.activeElement=old;actions=[summary];
drawRead(true);assert.equal(focused,summary);delete old.dataset;
document.activeElement=old;actions=[renamed];
drawRead(true);assert.equal(focused,title);
document.activeElement=old;items=[other];
drawRead(true);assert.equal(focused,heading);assert.equal(heading.tabIndex,-1);
""")
