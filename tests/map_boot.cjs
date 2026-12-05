'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

function element() {
  return {
    addEventListener() {}, setAttribute() {}, append() {}, replaceChildren() {},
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
  document, window: {addEventListener() {}}, URL, URLSearchParams, AbortController,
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
  const pending = unpack();
  deliver();
  const inserted = await pending;
  assert.equal(inserted[0], 'block__one');
  assert.equal(vm.runInContext('scenariosState.editing.undoStack.length', context), 1);
}
checkUnpack().catch(err => {console.error(err); process.exitCode = 1;});
