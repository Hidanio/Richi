'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function element() {
  return {
    children: [], events: {}, attrs: {}, focus() {}, add() {}, close() {}, showModal() {},
    get childElementCount() {return this.children.length;},
    addEventListener(name, fn) {this.events[name] = fn;},
    setAttribute(key, value) {this.attrs[key] = value;},
    append(...items) {this.children.push(...items);},
    replaceChildren(...items) {this.children = items;},
    classList: {toggle() {}, add() {}, remove() {}}, dataset: {}, style: {},
    querySelector: () => null, querySelectorAll: () => [],
  };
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

  function descendants(root) {
    return [root, ...root.children.flatMap(descendants)];
  }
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
  const panel = context.decisionPanel = {...element(), isConnected:true};
  context.fetch = async url => {
    const query = new URL(url, context.location).searchParams;
    assert.equal(query.get('ref'), task.id);
    assert.equal(query.get('project'), 'beta');
    const item = {topic:'cache', status:'rejected', summary:'<b>Keep current version</b>', why:'RSS grew',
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
  const resumeTarget = new URL(panel.children.at(-2).href, context.location);
  assert.equal(panel.children.at(-2).textContent, 'Продолжить исследование →');
  assert.equal(resumeTarget.searchParams.get('project'), 'beta');
  assert.equal(resumeTarget.searchParams.get('checkpoint_resume'), '1');
  assert.equal(resumeTarget.hash, '#checkpoints');
  const target = new URL(panel.children.at(-1).href, context.location);
  assert.equal(target.searchParams.get('project'), 'beta');
  assert.equal(target.hash, '#checkpoints');
}
checkUnpack().then(checkBlockSelection).then(checkTaskDecisionPreview).catch(err => {console.error(err); process.exitCode = 1;});
