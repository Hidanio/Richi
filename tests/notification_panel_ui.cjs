// Exercise the shipped panel and its click handlers with snapshots from the HTTP tests.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const panel = fs.readFileSync(process.argv[2], 'utf8');
const [oldSchema, earlySeven] = JSON.parse(fs.readFileSync(0, 'utf8'));

class Element {
  constructor(tag) {
    this.tag = tag;
    this.children = [];
    this.handlers = {};
    this.dataset = {};
    this.textContent = '';
  }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children = children; }
  addEventListener(event, handler) { this.handlers[event] = handler; }
  setAttribute() {}
  focus() {}
  showModal() { this.open = true; }
  close() { this.open = false; }
  contains(node) { return this.all().includes(node); }
  get childElementCount() { return this.children.length; }
  all() { return [this, ...this.children.flatMap(n => n.all())]; }
  querySelectorAll(selector) {
    assert.equal(selector, '[data-notice-key]');
    return this.all().filter(n => n.dataset.noticeKey);
  }
  texts() { return this.all().map(n => n.textContent).filter(Boolean); }
}

async function openPage(snapshot) {
  const mount = new Element('header'), body = new Element('body'), html = new Element('html');
  body.append(mount);
  html.lang = 'ru';
  const document = {
    body, documentElement: html, querySelector: () => mount, createElement: tag => new Element(tag),
    createTextNode(value) { const n = new Element('#text'); n.textContent = value; return n; },
    addEventListener() {}
  };
  const writes = [], clipboard = [], updates = [];
  const listeners = {};
  const fetch = async (url, opts) => {
    if (url === '/api/notifications/read') {
      writes.push(JSON.parse(opts.body));
      for (const row of snapshot.active) if (writes.at(-1).ids.includes(row.id)) row.read_at = '2026-01-02T00:00:00Z';
      snapshot.unread_count = snapshot.active.filter(row => !row.read_at).length;
    } else assert.equal(url, '/api/notifications');
    return {ok:true, json:async () => snapshot};
  };
  const context = {
    document, window:{addEventListener(type, fn) { listeners[type] = fn; }, dispatchEvent(event) { if (event.type === "richi-notifications-updated") updates.push(event.detail); }}, AbortController, fetch,
    CustomEvent:class {constructor(type, options) {this.type=type; this.detail=options?.detail;}}, MutationObserver:class {observe() {}}, setTimeout() {}, clearTimeout() {},
    navigator:{clipboard:{writeText:async text => clipboard.push(text)}}
  };
  vm.runInNewContext(panel, context);
  const settle = () => new Promise(resolve => setImmediate(resolve));
  await settle();
  const control = key => body.all().find(n => n.dataset.noticeKey === key);
  async function click(key) {
    const node = control(key);
    assert.ok(node && !node.hidden, 'Missing control ' + key);
    await node.handlers.click();
    await settle();
  }
  async function refresh(nextSnapshot) {
    snapshot = nextSnapshot;
    await listeners.focus();
    await settle();
  }
  return {body, control, click, writes, clipboard, updates, refresh};
}

async function checkMigration(snapshot, scope) {
  const commands = snapshot.active.find(row => row.action === 'migration').details.commands;
  const page = await openPage(snapshot);
  await page.click('hint');
  const commandBlock = page.control('command');
  assert.ok(commandBlock, 'Migration commands should be visible before the map is stopped');
  assert.equal(commandBlock.textContent, commands.join('\n'));
  await page.click('copy');
  assert.deepEqual(page.clipboard, [commands.join('\n')]);
  const words = page.body.texts().join('\n');
  if (scope === 'task_corrections') {
    assert.match(words, /исправлять связи файлов с задачами/);
    assert.match(words, /Можно сохранить первый файл/);
    assert.ok(page.control('command-publish'));
  } else {
    assert.match(words, /открыть каталог и сохранить первый файл/);
    assert.doesNotMatch(words, /Можно сохранить первый файл/);
  }
}

async function checkHistory() {
  const stamp = '2026-01-01T10:00:00Z';
  const growth = (path, before, after) => ({
    path, before_bytes:before, after_bytes:after, delta_bytes:after-before, elapsed_seconds:90, checked_at:stamp
  });
  const archived = {
    id:'resolved', source:'sanitizer', kind:'directory_growth', action:'sanitizer', title:'Рост каталогов',
    message:'Первый каталог вырос', details:{growth:[growth('/saved/one', 100, 300), growth('/saved/two', 200, 400)]},
    read_at:null, created_at:stamp, resolved_at:stamp
  };
  const current = {...archived, id:'current', resolved_at:null, details:{alert_id:'current-alert',growth:[growth('/current', 10, 30)]}};
  const page = await openPage({...oldSchema, active:[current], history:[archived], unread_count:1});
  await page.click('bell');
  await page.click('tab:history');
  await page.click('open:resolved');
  const words = page.body.texts().join('\n');
  for (const [path, before, after] of [['/saved/one',100,300], ['/saved/two',200,400]]) {
    assert.ok(words.includes(path));
    assert.match(words, new RegExp(before + '.*→.*' + after));
  }
  assert.ok(words.includes(new Date(stamp).toLocaleString('ru')));
  assert.match(words, /за 2 мин/);
  assert.match(words, /Завершено/);
  assert.doesNotMatch(words, /\/current/);
  assert.deepEqual(page.writes, []);
  await page.click('back');
  assert.ok(page.control('open:resolved'));
  assert.equal(page.updates.at(-1).readSanitizerAlert, '');
  await page.click('tab:active');
  await page.click('read:current');
  assert.equal(page.updates.at(-1).readSanitizerAlert, 'current-alert');
  const reopened = await openPage({...oldSchema, active:[current], history:[archived], unread_count:0});
  assert.equal(reopened.updates.at(-1).readSanitizerAlert, 'current-alert');
  await reopened.refresh({...oldSchema, receipts_available:false, active:[], history:[]});
  assert.equal(reopened.updates.at(-1), null);
  await reopened.refresh({...oldSchema, active:[current], history:[archived], unread_count:0});
  assert.equal(reopened.updates.at(-1).readSanitizerAlert, 'current-alert');
}

async function checkPunisherOverlap() {
  const stamp = '2026-01-01T10:00:00Z';
  const item = {
    id: 'pun-overlap', source: 'punisher', kind: 'punisher_findings', action: 'punisher',
    title: 'Хранитель: 1 проблема', message: 'Git-расхождения: 1.',
    details: {
      actionable: 1,
      freshness_summary: {
        should_notify: true, git_drift: 1, stale: 0, quarantine_expired: 0,
        structural_actionable: 1, unverified_git_drift_overlap: 1,
      },
      checked_at: stamp,
    },
    read_at: null, created_at: stamp, resolved_at: null,
  };
  const page = await openPage({...oldSchema, active: [item], history: [], unread_count: 1});
  await page.click('bell');
  await page.click('open:pun-overlap');
  const words = page.body.texts().join('\n');
  assert.match(words, /Git-расхождения: 1/);
  assert.doesNotMatch(words, /структура:/);
}

(async () => {
  await checkMigration(oldSchema);
  await checkMigration(earlySeven, 'task_corrections');
  await checkHistory();
  await checkPunisherOverlap();
})().catch(error => { console.error(error); process.exitCode = 1; });
