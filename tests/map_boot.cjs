'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function element(tag = 'div') {
  return {
    tag, children: [], events: {}, attrs: {}, focus() {}, add() {}, close() {}, showModal() {},
    get textContent() {return this.children.map(node => node.textContent ?? node).join('');},
    set textContent(value) {this.children = [String(value)];},
    get childElementCount() {return this.children.length;},
    get firstElementChild() {return this.children.find(child => typeof child === 'object');},
    cloneNode() {return Object.assign(element(this.tag), {className:this.className});},
    addEventListener(name, fn) {this.events[name] = fn;},
    setAttribute(key, value) {this.attrs[key] = value;},
    removeAttribute(key) {delete this.attrs[key];},
    contains(child) {return descendants(this).includes(child);},
    append(...items) {
      for (const item of items) {
        if (typeof item === 'object') {
          if (item.parent) item.parent.children = item.parent.children.filter(child => child !== item);
          item.parent = this;
        }
        this.children.push(item);
      }
    },
    replaceChildren(...items) {this.children = items;},
    classList: {toggle() {}, add() {}, remove() {}}, dataset: {}, style: {},
    querySelector: () => null, querySelectorAll: () => [],
  };
}

function descendants(root) {
  return typeof root === 'object' ? [root, ...root.children.flatMap(descendants)] : [];
}

const elements = new Map();
const requests = [];
const document = {
  readyState: 'loading', body: element(), documentElement: {lang: 'ru', style: {setProperty() {}}},
  querySelector: () => null, querySelectorAll: () => [], addEventListener() {},
  createElement: element, createElementNS: element,
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, element());
    return elements.get(id);
  },
};

const context = vm.createContext({
  document, window: {addEventListener() {}}, URL, URLSearchParams, AbortController, Option: class {},
  ResizeObserver: class {observe() {}}, history: {state: null},
  location: new URL('http://127.0.0.1/'), setTimeout() {}, clearTimeout() {},
  fetch(url) {
    requests.push(String(url));
    return new Promise(() => {});
  },
});
for (const filename of process.argv.slice(2)) {
  vm.runInContext(fs.readFileSync(filename, 'utf8'), context, {filename});
}
assert.ok(requests.some(url => url.startsWith('/api/graph?')), 'map boot requested the graph');

async function checkUnpack() {
  const draft = {id: 'p', title: 'Parent', steps: [{id: 'block', type: 'scenario',
    title: 'Block', params: {scenario: 'child'}}]};
  const result = {...draft, steps: [{id: 'block__one', type: 'instruction', title: 'Check',
    needs: [], params: {text: 'Check'}}]};
  context.parentDraft = draft;
  vm.runInContext("scenariosState.editing={draft:parentDraft,undoStack:[],scope:'global'}", context);
  const unpack = () => vm.runInContext(
    "unpackEditorBlock(scenariosState.editing,parentDraft,'block',{id:'child'},()=>true)", context);
  let deliver;
  context.fetch = async (url, opts) => {
    assert.equal(url, '/api/scenarios/inline');
    assert.equal(JSON.parse(opts.body).step, 'block');
    await new Promise(resolve => {deliver = resolve;});
    return {ok: true, json: async () => ({draft: result})};
  };

  const stale = unpack();
  draft.title = 'Newer edit';
  deliver();
  await assert.rejects(stale, /Черновик изменился/);
  assert.equal(vm.runInContext('scenariosState.editing.undoStack.length', context), 0);
  for (const [field, value] of [['scope', 'project'], ['project_id', 'beta']]) {
    const changed = unpack();
    vm.runInContext('scenariosState.editing.' + field + '=' + JSON.stringify(value), context);
    deliver();
    await assert.rejects(changed, /Черновик изменился/);
  }
  const pending = unpack();
  deliver();
  const inserted = await pending;
  assert.equal(inserted[0], 'block__one');
  assert.equal(vm.runInContext('scenariosState.editing.undoStack.length', context), 1);
}
function checkBlockSelection() {
  const box = element();
  context.panel = {dialog: element(), body: element(), foot: element()};
  context.box = box;
  context.rows = ['global', 'project', 'foreign', 'builtin'].map(name => ({
    id: 'check', scope: name === 'foreign' ? 'project' : name, builtin: name === 'builtin',
    project_id: name === 'project' ? 'alpha' : name === 'foreign' ? 'beta' : null,
    definition: {id: 'check', title: name, steps: []},
  }));
  vm.runInContext(`
    scenariosState.data={scenarios:rows.slice(0,3),builtin_templates:rows.slice(3)};
    const editor={draft:{id:'parent',title:'Parent',steps:[]},scope:'project',project_id:'alpha',undoStack:[]};
    scenariosState.editing=editor;
    ruleDialog=()=>panel;
    ruleField=(label,control)=>control;
    renderScenarios=()=>{};
    openInsertBlockDialog(editor);
  `, context);

  const cards = descendants(context.panel.body).filter(el => el.className === 'scn-block-pick-row');
  assert.equal(cards.length, 3, 'foreign-project block must stay hidden');
  for (const scope of ['global', 'project', 'builtin']) {
    const card = cards.find(card => descendants(card).some(el => el.textContent === scope));
    descendants(card).find(el => el.textContent === 'Вставить блоком').events.click();
    assert.equal(vm.runInContext('editor.draft.steps.at(-1).params.scope', context), scope);
  }

  vm.runInContext(`
    const selectedStep=editor.draft.steps[0];
    delete selectedStep.params.scope;
    renderScenarioBlockInspector(editor,selectedStep,{box,def:editor.draft,bindTextUndo:()=>()=>{}});
  `, context);
  const choices = descendants(box).filter(el => el.className === 'scn-skill-item');
  assert.equal(choices.length, 3);
  const pressed = choices.filter(btn => btn.attrs['aria-pressed'] === 'true');
  assert.equal(pressed.length, 1);
  assert.ok(descendants(pressed[0]).some(el => el.textContent === '✓ project'));
  const builtin = choices.find(btn => descendants(btn).some(el => el.textContent === 'builtin'));
  builtin.events.click();
  assert.equal(vm.runInContext('selectedStep.params.scope', context), 'builtin');
}
async function checkTaskDecisionPreview() {
  const task = {id:'entry:task:shared', kind:'task', project_ids:['alpha','beta']};
  context.task = task;
  const panel = context.decisionPanel = Object.assign(element(), {isConnected:true});
  context.fetch = async url => {
    const query = new URL(url, context.location).searchParams;
    assert.equal(query.get('ref'), task.id);
    assert.equal(query.get('project'), 'beta');
    const item = {topic:'cache', status:'rejected', summary:'**<b>Keep current version</b>**', why:'[RSS grew](ra:sample)',
      needs_recheck:true, by:'Reviewer', stage:'trial', created_at:'2026-01-02T03:04:05Z'};
    return {ok:true, json:async () => ({store_id:'alpha-store',checkpoints:{task:'task:shared',project:'beta',items:[item]}})};
  };
  vm.runInContext("state.graphStoreId=null", context);
  await vm.runInContext("taskDecisionPreview(decisionPanel,task.id,nodeProjectScope(task,'beta'))", context);
  assert.equal(panel.children.length, 0);
  vm.runInContext("state.graphStoreId='different-store'", context);
  await vm.runInContext("taskDecisionPreview(decisionPanel,task.id,nodeProjectScope(task,'beta'))", context);
  assert.equal(panel.children.length, 0);
  vm.runInContext("state.graphStoreId='alpha-store'", context);
  await vm.runInContext("taskDecisionPreview(decisionPanel,task.id,nodeProjectScope(task,'beta'))", context);
  const labels = panel.children.map(el => el.textContent);
  assert.ok(labels.includes('cache · Отклонено'));
  assert.ok(labels.some(label => label.includes('Reviewer · trial')));
  assert.ok(labels.includes('Нужно перепроверить'));
  assert.ok(labels.includes('<b>Keep current version</b>'));
  assert.ok(descendants(panel).some(el => el.tag === 'strong' && el.textContent === '<b>Keep current version</b>'));
  assert.ok(!descendants(panel).some(el => el.tag === 'b'));
  assert.equal(descendants(panel).find(el => el.textContent === 'RSS grew' && el.tag === 'a').attrs.href,
    '#storage?uri=ra%3Asample&project=beta');
  const resumeTarget = new URL(panel.children.at(-2).href, context.location);
  assert.equal(panel.children.at(-2).textContent, 'Продолжить исследование →');
  assert.equal(resumeTarget.searchParams.get('project'), 'beta');
  assert.equal(resumeTarget.searchParams.get('checkpoint_resume'), '1');
  assert.equal(resumeTarget.hash, '#checkpoints');
  const target = new URL(panel.children.at(-1).href, context.location);
  assert.equal(target.searchParams.get('project'), 'beta');
  assert.equal(target.hash, '#checkpoints');
}

function checkMarkdownCards() {
  const detail = document.getElementById('detail');
  context.note = {id:'entry:note:cache', kind:'note', title:'**Literal title**', project_ids:['alpha','beta'],
    summary:'## Cache\n\n| key | value |\n| --- | --- |\n| size | **42** |\n\n[Report](ra:sample)'};
  vm.runInContext("state.focus='project:beta';renderNodeDetail(note);", context);
  const card = descendants(detail);
  assert.equal(card.find(node => node.tag === 'h2').textContent, context.note.title);
  assert.equal(card.find(node => node.tag === 'strong').textContent, '42');
  assert.ok(card.some(node => node.tag === 'table'));
  assert.equal(card.find(node => node.tag === 'a' && node.textContent === 'Report').attrs.href,
    '#storage?uri=ra%3Asample&project=beta');

  vm.runInContext("state.focus='project:other';renderNodeDetail(note);", context);
  assert.equal(descendants(detail).find(node => node.tag === 'a' && node.textContent === 'Report').attrs.href,
    '#storage?uri=ra%3Asample');
  vm.runInContext("renderEdgeDetail({origin:'explicit', description:'See *tests*'})", context);
  assert.equal(descendants(detail).find(node => node.tag === 'em').textContent, 'tests');

  vm.runInContext(`
    const concept = {id:'entity:cache', kind:'concept', project_ids:[], summary:'[Scope](ra:sample)'};
    state.nodeMap.set('project:beta', {id:'project:beta', kind:'project'});
    const scope = {from_ref:concept.id, to_ref:'project:beta', origin:'explicit', kind:'used_in',
      knowledge_state:'confirmed', sources:[{reference:'manual'}]};
    state.adjacency.set(concept.id,[scope,{...scope},{...scope,knowledge_state:'hypothesis'}]);
    renderNodeDetail(concept);
  `, context);
  assert.equal(descendants(detail).find(node => node.tag === 'a' && node.textContent === 'Scope').attrs.href,
    '#storage?uri=ra%3Asample&project=beta');

  vm.runInContext(`
    const graphTool = {id:'entity:tool',kind:'tool',project_ids:[],summary:'[Result](ra:sample)'};
    const usage = {id:'entry:usage',kind:'note',knowledge_state:'confirmed',project_ids:['beta']};
    const usageEdge = {...scope,kind:'uses_tool',from_ref:usage.id,to_ref:graphTool.id};
    const directEdge = {...scope,from_ref:graphTool.id,to_ref:'project:alpha'};
    state.nodeMap.set(usage.id,usage);
    state.nodeMap.set('project:alpha',{id:'project:alpha',kind:'project'});
    state.adjacency.set(graphTool.id,[directEdge,usageEdge]);
    state.focus='project:beta';
    renderNodeDetail(graphTool);
  `, context);
  assert.equal(descendants(detail).find(node => node.tag==='a' && node.textContent==='Result').attrs.href,
    '#storage?uri=ra%3Asample&project=beta');
  const toolScope = (setup, current='') => vm.runInContext(
    setup + ';nodeProjectScope(graphTool,' + JSON.stringify(current) + ')', context);
  assert.equal(toolScope(''), '');
  assert.equal(toolScope('state.adjacency.set(graphTool.id,[usageEdge])'), 'beta');
  assert.equal(toolScope("usage.knowledge_state='hypothesis'"), '');
  assert.equal(toolScope("usage.knowledge_state='confirmed';state.adjacency.set(graphTool.id,[{...usageEdge,sources:[]}])"), '');
  assert.equal(toolScope("state.adjacency.set(graphTool.id,[{...usageEdge,knowledge_state:'superseded'}])"), '');
  assert.equal(toolScope('state.adjacency.set(graphTool.id,[directEdge]);state.truncated=true','beta'), 'beta');
  assert.equal(toolScope(''), '');
  assert.equal(toolScope("state.truncated=false;state.focus='project:other'"), 'alpha');

  context.toolPanel = element();
  context.tool = {projects:[{id:'alpha'}],summary:'Intro\n\n~~~\nstart\n\nend\n~~~\n\n[Guide](ra:usage)'};
  vm.runInContext("renderToolDescription(toolPanel,tool)", context);
  const content = descendants(context.toolPanel);
  assert.equal(content.find(node => node.tag === 'code').textContent, 'start\n\nend');
  const fold = content.find(node => node.tag === 'details');
  assert.equal(descendants(fold).find(node => node.tag === 'a').attrs.href, '#storage?uri=ra%3Ausage&project=alpha');

  const block = vm.runInContext("renderBlockCard({id:'trial',scope:'project',project_id:'alpha',definition:{description:'*Trial*'}})", context);
  assert.equal(descendants(block).find(node => node.tag === 'em').textContent, 'Trial');
  context.note.tags = ['scenario-run'];
  vm.runInContext("renderNodeDetail(note);", context);
  assert.ok(descendants(detail).some(node => node.textContent === context.note.summary));
  assert.ok(!descendants(detail).some(node => node.tag === 'table'));
  const comment = 'keep /tmp/__scratch__ only\n[raw](ra:other)';
  context.note.kind = 'experiment';
  context.note.tags = ['scenario:engineering-research'];
  for (const label of ['Reviewer comment:', 'Outcome (adopt_recommendation):', 'Confirmed via gate:', 'Mitigation selected:']) {
    context.note.summary = '**Verified**\n\n' + label + ' ' + comment;
    vm.runInContext("renderNodeDetail(note);", context);
    const body = descendants(detail).find(node => node.className === 'richi-markdown');
    assert.ok(body.textContent.endsWith(comment));
    assert.deepEqual(descendants(body).filter(node => node.tag === 'strong').map(node => node.textContent), ['Verified']);
    assert.ok(!descendants(body).some(node => node.tag === 'a' || node.tag === 'details'));
  }
  const run = n => 'run-engineering-research-20260203-000'+n;
  const cite = n => ({type:'scenario-run',reference:'scenario-run:'+run(n),label:run(n)});
  context.note.sources = [cite(1),cite(2)];
  const reply = comment+'\n\n--- Run '+run(1)+' ---\n[raw](ra:other) __literal__';
  context.note.summary = '**First**\n\nReviewer comment: '+reply+'\n\n--- Run '+run(2)+' ---\n**Second**';
  vm.runInContext("renderNodeDetail(note);", context);
  const combined = descendants(detail).find(node => node.className === 'richi-markdown');
  assert.deepEqual(descendants(combined).filter(node => node.tag === 'strong').map(node => node.textContent),
    ['First','Second']);
  assert.equal(descendants(combined).find(node => node.className === 'rw-step-text').textContent,
    'Reviewer comment: '+reply);
  assert.ok(!descendants(combined).some(node => node.tag === 'a'));
  context.note.tags = [];
  vm.runInContext("renderNodeDetail(note);", context);
  assert.ok(descendants(detail).some(node => node.tag === 'a' && node.textContent === 'raw'));
  context.entry = {id:'sample',definition:{title:'Sample',when_to_use:'~~~sh\n[cmd](ra:sample)\n~~~',steps:[]}};
  const sample = vm.runInContext("renderScenarioCard(entry)", context);
  assert.ok(descendants(sample).some(node => node.tag === 'code' && node.textContent === '[cmd](ra:sample)'));
}
async function checkHookSettings() {
  const section = document.getElementById('hooks-list');
  const status = document.getElementById('hooks-status');
  const permissions = document.getElementById('hooks-permissions');
  const find = (root, tag) => descendants(root).find(node => node.tag === tag);
  const option = (index, value) => descendants(section.children[index])
    .find(node => node.tag === 'input' && node.value === value);
  const select = (index, value) => {
    const input = option(index, value);
    input.checked = true;
    input.events.change();
  };
  const submit = index => find(section.children[index], 'form').events.submit({preventDefault() {}});
  const pending = index => descendants(section.children[index]).find(node=>node.className==='hook-pending');
  section.querySelector = selector => {
    assert.equal(selector,'.hook-row[open]');
    return section.children.find(row=>row.open);
  };
  const payload = {
    editing:false,
    agents:[{agent:'claude',name:'Claude Code',status:'configured',mode:'remind'},
            {agent:'codex',name:'Codex',status:'configured',mode:'off'},
            {agent:'cursor',name:'Cursor',status:'not_configured',mode:null}]
  };
  const changes = [];
  let refuse = false;
  context.fetch = async (url, opts) => {
    assert.equal(url, '/api/checkpoint-hooks');
    if(opts.method === 'POST'){
      const change = JSON.parse(opts.body);
      changes.push(change);
      if(refuse)return {ok:false,status:409,json:async()=>({code:'stale'})};
      payload.agents.find(item=>item.agent===change.agent).mode=change.mode;
    }
    return {ok:true, json:async()=>JSON.parse(JSON.stringify(payload))};
  };
  context.location.hash = '#settings/hooks';
  const refresh = () => vm.runInContext('loadHookSettings()', context);
  assert.equal(vm.runInContext('settingsSection()', context), 'hooks');
  await refresh();
  for(const row of section.children){
    assert.equal(row.tag,'details');
    assert.equal(row.open,false);
    assert.equal(row.attrs.name,'checkpoint-agents');
    assert.equal(row.firstElementChild.tag,'summary');
  }
  assert.ok(find(section, 'fieldset').disabled);
  assert.ok(!find(section, 'button'));
  assert.ok(!find(section.children[2], 'form'));
  assert.match(section.children[2].textContent,/richi setup --agent cursor/);
  assert.match(permissions.textContent,/Если агент запросит разрешение/);
  assert.doesNotMatch(permissions.textContent,/Codex/);
  vm.runInContext("storeRuleSecret('synthetic-key')", context);
  payload.editing = true;
  await refresh();
  select(1, 'remind');
  assert.equal(pending(1).hidden,false);
  assert.match(section.children[1].textContent,/после сохранения.*\/hooks/i);
  assert.doesNotMatch(permissions.textContent,/Codex/);
  section.children[0].open=true;
  select(0, 'once');
  assert.match(option(0,'remind').parent.textContent,/Дополнительного вызова модели нет/);
  assert.match(option(0,'once').parent.textContent,/платный вызов модели.*10 минут.*чата.*рабочем пространстве/);
  assert.match(find(section.children[0],'summary').textContent,/Только подсказка агенту/);
  assert.equal(changes.length, 0);
  submit(0);
  submit(0);
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(changes,[{agent:'claude',mode:'once',expected:'remind'}]);
  assert.match(status.textContent,/сохранён/);
  assert.equal(option(1,'remind').checked,true);
  assert.equal(section.children[0].open,true);
  assert.equal(section.children[1].open,false);
  assert.equal(pending(0).hidden,true);
  assert.equal(pending(1).hidden,false);
  assert.match(find(section.children[0],'summary').textContent,/Подсказка и проверка в конце/);
  select(0,'off');
  assert.equal(status.textContent,'');
  assert.equal(pending(0).hidden,false);
  select(0,'once');
  assert.equal(pending(0).hidden,true);
  section.children[0].open=false;
  section.children[1].open=true;
  refuse = true;
  payload.agents[1].mode = 'once';
  submit(1);
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(status.textContent,/другом окне/);
  assert.match(permissions.textContent,/Codex.*\/hooks.*Settings → Hooks.*Richi.*новый чат/);
  assert.match(permissions.textContent,/Если другой агент запросит разрешение/);
  assert.equal(option(1,'once').checked,true);
  assert.equal(section.children[1].open,true);
  assert.equal(pending(1).hidden,true);
  assert.equal(changes.length,2);
  const fetchSettings = context.fetch;
  select(0, 'off');
  context.fetch = async () => ({ok:false,status:503,json:async()=>({code:'busy'})});
  submit(0);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(status.textContent.match(/другая настройка/g).length,1);
  assert.equal(permissions.textContent,'');
  context.fetch = fetchSettings;
  await document.getElementById('hooks-retry').events.click();
  assert.ok(option(0,'off').checked);
  assert.equal(find(section.children[0],'button').disabled,false);
  context.fetch = async (url, opts) => opts.method==='POST'
    ? {ok:false,status:409,json:async()=>({code:'conflict'})} : fetchSettings(url,opts);
  submit(0);
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(status.textContent,/richi setup --agent claude --checkpoint-hooks off --dry-run/);
  context.fetch = fetchSettings;
  refuse = false;
  select(0,'off');
  submit(0);
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(permissions.textContent,/Codex/);
  assert.doesNotMatch(permissions.textContent,/другой агент/);
  select(1,'off');
  assert.match(permissions.textContent,/Codex/);
  submit(1);
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(permissions.textContent,'');
  assert.match(status.textContent,/новый чат/);
  select(1,'remind');
  submit(1);
  section.children[1].open=false;
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(status.textContent,/Codex сохранён/);
  assert.match(section.children[1].textContent,/разрешения Richi в \/hooks или Settings → Hooks.*новый чат/);
  assert.doesNotMatch(section.children[1].textContent,/После сохранения/);
  assert.equal(section.children[1].open,false);
  assert.match(permissions.textContent,/Codex.*\/hooks.*подтвердите доверие.*новый чат/);
  await refresh();
  assert.match(permissions.textContent,/Codex.*\/hooks/);
  payload.agents[1].status='conflict';
  await refresh();
  assert.equal(permissions.textContent,'');
  payload.agents.forEach(item=>{item.status='recovery_required';item.mode=null;});
  await refresh();
  assert.match(status.textContent,/richi status/);
  assert.equal(permissions.textContent,'');
  assert.equal(section.children.length,0);
  assert.equal(document.getElementById('hooks-retry').hidden,false);
  context.fetch = async () => ({ok:false,status:503,json:async()=>({code:'unsupported'})});
  await refresh();
  assert.equal(section.children.length,0);
  assert.match(status.textContent,/Обновите/);
}
checkUnpack().then(checkBlockSelection).then(checkTaskDecisionPreview).then(checkMarkdownCards).then(checkHookSettings)
  .catch(err => {console.error(err); process.exitCode = 1;});
