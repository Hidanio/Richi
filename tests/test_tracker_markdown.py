"""Render synthetic tracker cards and checkpoints with the shared Markdown reader."""

import shutil
import unittest

from richi import serve
try:
    from test_tracker_card_sync import TrackerBrowserFixture
except ModuleNotFoundError:
    from tests.test_tracker_card_sync import TrackerBrowserFixture


@unittest.skipUnless(shutil.which("node"), "Node.js is needed for browser-script regressions")
class TrackerMarkdownTests(TrackerBrowserFixture, unittest.TestCase):
    def run_reader(self, checks):
        page = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        head = page[:page.index("</head>")]
        self.assertIn('href="/assets/markdown.css"', head)
        self.assertIn('<script src="/assets/markdown.js"></script>', head)
        reader = (serve.BASE / "map_assets" / "markdown.js").read_text(encoding="utf-8")
        words = page[page.index("const words={"):page.index("const $=id=>")]
        translate = page[page.index("const t=key=>"):page.index("const viewNames=")]
        detail = page[page.index("function readingText("):page.index("function thoughtSource(")]
        self.run_page(reader + words + translate + detail + """
let language='en';
data={...card,checkpoint_cli:'richi --workspace sandbox'};
const nodes=n=>typeof n==='string'?[]:[n,...n.children.flatMap(nodes)];
const find=(root,tag)=>nodes(root).filter(n=>n.tagName===tag);
const text=n=>typeof n==='string'?n:n.textContent+n.children.map(text).join('');
const formats=root=>nodes(root).filter(n=>n.className==='richi-markdown');
const artifactQuery=el=>new URLSearchParams(new URL(el.attributes.href,location.href).hash.split('?')[1]);
""" + checks)

    def test_project_description_clears_on_navigation_and_falls_back_to_text(self):
        page = (serve.BASE / "tracker.html").read_text(encoding="utf-8")
        controls = page[page.index("function controls("):page.index("function cardUrl(")]
        self.run_reader(controls + r"""
const iconPaths={},projectPicker={update(){}},projectOptions=()=>{};
let knownProjects=[];
document.body=node('body');document.querySelector=()=>node('a');$('query').parentElement=node('label');
view='overview';cardRef='';
const intro=$('project-intro'),summary='**Project** [Report](ra:1234567890abcdef)';
data={project_card:{summary}};controls();
assert.equal(text(find(intro,'STRONG')[0]),'Project');
assert.equal(artifactQuery(find(intro,'A')[0]).get('project'),project);
cardRef='entry:a';controls();
assert.ok(intro.hidden);assert.equal(intro.children.length,0);
delete globalThis.RichiMarkdown;
cardRef='';controls();
assert.ok(!intro.hidden);assert.equal(text(intro),summary);
assert.equal(find(intro,'A').length,0);
""")

    def test_decision_report_keeps_the_exact_source_and_copies_it_independently_of_the_preview(self):
        self.run_reader(r"""
const markdown='# Report\r\n\r\n- **Decision**\n- [Evidence](ra:1234567890abcdef)\n\n'+
  '| Metric | Value |\n|---|---|\n| p95 | 230 ms |\n\n<img src=x> [bad](javascript:alert(1))\n';
const report={task:{title:'**raw** title'},ready_to_close:true,markdown,
  publication_scope:'a'.repeat(16),publication_revision:'b'.repeat(24),
  markdown_sha256:require('node:crypto').createHash('sha256').update(markdown).digest('hex')};
let copied;
const navigator={clipboard:{writeText:async value=>{copied=value}}},setTimeout=fn=>fn();
for(language of ['ru','en']){
  const panel=renderCheckpointReportPanel(report,'task:a','selected',node('a'));
  const [preview]=formats(panel);
  assert.equal(text(find(preview,'H1')[0]),'Report');
  assert.deepEqual(find(preview,'STRONG').map(text),['Decision']);
  assert.deepEqual(find(preview,'TD').map(text),['p95','230 ms']);
  assert.equal(find(preview,'IMG').length,0);
  assert.equal(find(preview,'A').length,1);
  assert.deepEqual(Object.fromEntries(artifactQuery(find(preview,'A')[0])),{uri:'ra:1234567890abcdef',project:'selected'});
  const [original]=find(panel,'DETAILS');
  assert.ok(!original.open);
  assert.equal(text(find(original,'SUMMARY')[0]),language==='en'?'Markdown source':'Исходный текст Markdown');
  assert.equal(find(original,'PRE')[0].textContent,markdown);
  const copy=key=>find(panel,'BUTTON').find(b=>text(b)===t(key)).click();
  await copy('checkpointCopyMarkdown');
  assert.equal(copied,markdown);
  await copy('checkpointCopyCommands');
  assert.match(copied,/^richi --workspace sandbox checkpoint report /);
  assert.match(copied,/\nrichi --workspace sandbox artifact put /);
  assert.doesNotMatch(copied,/undefined/);
  assert.ok(copied.includes('--expected-sha256 '+report.markdown_sha256));
  assert.ok(copied.endsWith('--request-id selected-task-a-report-'+report.publication_scope+'-'+report.publication_revision));
  assert.ok(copied.includes('**raw** title'));
  assert.equal(copied,find(panel,'PRE').at(-1).textContent);
}
""")

    def test_only_complete_fields_render_and_artifact_links_follow_the_card_scope(self):
        self.run_reader(r"""
project='';
const excerpt='**Lead** [link](https://example.test/)',source='https://example.test/';
const record={id:cardRef,native_id:'a',kind:'task',title:'**Title**',project_ids:['demo'],sources:[],
  summary:'**Goal** [Proof](ra:1234567890abcdef)'};
data={card:record,memberships:[],summary_excerpt:'**Goal**',board:{result:excerpt+' and **result**'},result_excerpt:excerpt};
const compact=renderDetail();
assert.equal(formats(compact).length,0);
assert.ok(text(compact).includes(excerpt));
location.href=find(compact,'A').find(a=>a.className==='read-more').href.href;
const statement={text:'**Decision**',reference:source,by:'owner',status:'accepted'};
record.decision_card={question:'**Question**',decision:statement,reconsider_when:'**Later**',
  recommendation:{...statement,text:'**Advice**'},observations:[{...statement,text:'**Observation**'}]};
data.history={items:[{recorded_at:'2026-01-02T03:04:05Z',action:'finish',project:'demo',result:'**History**'}]};
data.stickers={items:[{id:'idea',title:'**Idea**',project:'demo'}]};
const detail=renderDetail();
const strong=root=>formats(root).flatMap(n=>find(n,'STRONG')).map(text);
assert.deepEqual(strong(detail),['Lead','result','Decision','Question','Advice','Later','Observation','Goal','Idea','History']);
assert.equal(text(find(detail,'H2')[0]),record.title);
const proof=el=>artifactQuery(find(el,'A').find(a=>text(a)==='Proof'));
assert.equal(proof(detail).get('project'),'demo');
record.project_ids.push('other');
assert.equal(proof(renderDetail()).has('project'),false);
project='other';
assert.equal(proof(renderDetail()).get('project'),'other');
location.href=cardUrl(cardRef).href;
data={card:{...record,kind:'experiment',decision_card:null},memberships:[],summary_excerpt:'**Goal**'};
assert.equal(formats(renderDetail()).length,0);
delete data.summary_excerpt;
assert.deepEqual(strong(renderDetail()),['Goal']);
const comment='Keep /tmp/__scratch__\n**Comment** [raw](ra:sample)';
data.research_result={choice:'adopt_recommendation',comment,observations:excerpt+' and **end**'};
data.result_excerpt=excerpt;
assert.deepEqual(strong(renderDetail()),[]);
assert.ok(text(renderDetail()).includes(comment));
location.href=cardUrl(cardRef,true).href;
assert.deepEqual(strong(renderDetail()),['Lead','end','Goal']);
const answer='Decisions: ready **only here** [text](ra:sample)';
data={card:{...record,decision_card:null,tags:['scenario-run'],summary:answer},memberships:[]};
assert.equal(formats(renderDetail()).length,0);
assert.ok(text(renderDetail()).includes(answer));
""")

    def test_confirmed_incident_keeps_the_approved_mitigation_literal(self):
        self.run_reader(r"""
const answer='Approved mitigation: hotfix: keep /tmp/__scratch__/test.csv [sample](ra:sample)\n**verbatim**';
const record={id:cardRef,native_id:'a',kind:'investigation',title:'Incident',project_ids:['demo'],sources:[],
  tags:['scenario-record','scenario:incident-triage'],summary:'**Cause**\n\nReproduced: true\n'+answer};
data={card:record,memberships:[]};
location.href=cardUrl(cardRef,true).href;
const body=formats(renderDetail())[0];
assert.ok(text(body).endsWith(answer));
assert.deepEqual(find(body,'STRONG').map(text),['Cause']);
assert.equal(find(body,'A').length,0);
""")

    def test_recorded_gate_labels_in_examples_do_not_mask_following_prose(self):
        self.run_reader(r"""
const reply='Reviewer comment: keep [raw](ra:other)\r\nReviewer comment: **raw**';
for(const options of [{recordedSummary:true},{recordTags:['scenario:engineering-research']}]){
  for(const fence of ['~~~','````']){
    const code='Reviewer comment: keep [ignore](ra:sample)\r\n```';
    const intro='## Details\r\n'+fence+'text\r\n'+code+'\r\n';
    const report=intro+fence+'\r\n\r\n**Verified** [Proof](ra:sample)\r\n\r\n'+reply;
    const body=RichiMarkdown.render(report,options);
    assert.deepEqual(find(body,'STRONG').map(text),['Verified']);
    assert.deepEqual(find(body,'A').map(text),['Proof']);
    assert.ok(text(body).endsWith(reply));
    const unfinished=RichiMarkdown.render(intro+reply,options);
    assert.equal(find(unfinished,'A').length,0);
    assert.ok(text(unfinished).endsWith(reply));
  }
}
""")

    def test_recorded_reports_keep_gate_paths_literal_even_in_the_full_legacy_summary(self):
        self.run_reader(r"""
const comment='delete /tmp/__scratch__ only\r\nReviewer comment: **raw** [raw](ra:other)';
const observations='**Verified** [Proof](ra:sample)';
const choice='record_experiment_only';
const record={id:cardRef,native_id:'a',kind:'experiment',title:'Test',project_ids:['demo'],sources:[],
  tags:['scenario:engineering-research']};
data={card:record,memberships:[]};
for(const old of [true,false]){
  record.summary=old?'Hypotheses & criteria: latency\nMeasurements: p95\nVerified observations & trade-offs: '+
    observations+'\nOutcome ('+choice+'): '+comment:
    'Stable. Measurements: 1. Outcome: '+choice+'\n\n## Details\n'+observations+'\n\nReviewer comment: '+comment;
  data.research_result=old?{comment,observations,choice}:null;
  location.href=cardUrl(cardRef,true).href;
  const card=renderDetail(),body=formats(card).at(-1);
  assert.deepEqual(find(body,'STRONG').map(text),['Verified']);
  assert.deepEqual(find(body,'A').map(text),['Proof']);
  assert.equal(artifactQuery(find(body,'A')[0]).get('project'),'demo');
  assert.ok(text(body).endsWith(comment));
  assert.equal(find(body,'DETAILS').length,0);
}
location.href=cardUrl(cardRef).href;
data.summary_excerpt=record.summary.slice(0,-5);
assert.equal(formats(renderDetail()).length,0);
assert.ok(text(renderDetail()).includes(data.summary_excerpt));
delete data.summary_excerpt;
const run=n=>'run-engineering-research-20260102-000'+n;
const cite=n=>({type:'scenario-run',reference:'scenario-run:'+run(n),label:run(n)});
const marker=n=>'\n\n--- Run '+run(n)+' ---\n';
const quoted=marker(1)+'**raw** [quoted](ra:other)'+marker(9)+'keep /tmp/__raw__';
const first=record.summary+quoted;
const appended=marker(2)+'**Second run**\n\nReviewer comment: keep /tmp/__other__';
for(const sources of [[],[cite(1)],[cite(2)],[cite(1),cite(2),cite(2)],[cite(1),cite(3),cite(2)]]){
  record.sources=sources;
  record.summary=first+appended;
  const body=formats(renderDetail())[0];
  assert.deepEqual(find(body,'STRONG').map(text),['Verified']);
  assert.deepEqual(find(body,'A').map(text),['Proof']);
  assert.ok(text(body).endsWith(comment+quoted+appended));
}
record.sources=[cite(1),{type:'scenario',reference:'scenario:engineering-research@v1'},cite(2)];
record.summary=first+appended+marker(2)+'[duplicate](ra:other)';
const ambiguous=formats(renderDetail())[0];
assert.deepEqual(find(ambiguous,'STRONG').map(text),['Verified']);
assert.deepEqual(find(ambiguous,'A').map(text),['Proof']);
assert.equal(text(find(find(ambiguous,'DETAILS')[0],'DIV')[0]),record.summary);
record.summary=first+appended;
const combined=formats(renderDetail())[0];
assert.deepEqual(find(combined,'STRONG').map(text),['Verified','Second run']);
assert.deepEqual(find(combined,'A').map(text),['Proof']);
const answers=combined.children.filter(child=>child.className==='rw-step-text').map(text);
assert.equal(answers[0],'Reviewer comment: '+comment+quoted);
assert.equal(answers.at(-1),'Reviewer comment: keep /tmp/__other__');
assert.equal(text(find(find(combined,'DETAILS')[0],'DIV')[0]),record.summary);
record.summary=observations+'\nCustom approval: /tmp/__scratch__';
for(language of ['ru','en']){
  const body=formats(renderDetail())[0],source=find(body,'DETAILS')[0];
  assert.equal(text(find(source,'SUMMARY')[0]),language==='en'?'Original text':'Исходный текст');
  assert.equal(text(find(source,'DIV')[0]),record.summary);
}
""")

    def test_checkpoint_prose_renders_but_exact_conditions_commands_and_rules_stay_literal(self):
        self.run_reader(r"""
const point={id:'p',topic:'cache',stage:'trial',by:'agent',status:'done',current:true,sources:[],
  created_at:'2026-01-02T03:04:05Z',summary:'**Outcome**',why:'**Reason**',reopen_reason:'**Retry**',
  conditions:{value:'**literal**'},revisit_when:'**Revisit**',next_step:'**Continue**'};
const entry=checkpointEntry(point,'a',{project:'demo'});
assert.deepEqual(formats(entry).map(text),['Outcome','Reason','Retry','Revisit','Continue']);
assert.ok(text(entry).includes('value = **literal**'));
const resume=renderCheckpointResumePanel({items:[{checkpoint:point,recovery_action:'resume_scratch'}],
  settled:[{topic:'codec',status:'accepted',summary:'**Settled**'}],
  continuation:{prompt:'**Prompt**',commands:['echo **raw**']}},'a','demo',node('a'));
assert.deepEqual(formats(resume).map(text),['Outcome','Reason','Continue','Settled']);
assert.deepEqual(find(resume,'PRE').map(text),['**Prompt**','echo **raw**']);
const impact=renderCheckpointImpactPanel({target:point,task_decision_card:{needs_review:true,question:'**Why?**'},
  affected_checkpoints:[{checkpoint:point,chain:['p','q']}]},'a','demo',node('a'));
assert.deepEqual(formats(impact).map(text),['Why?','Outcome']);
const rules=taskRuleList({rules:[{text:'**Rule** [docs](https://example.test/)'}]});
assert.equal(text(rules),'**Rule** [docs](https://example.test/)');
assert.equal(find(rules,'A').length,0);
""")
