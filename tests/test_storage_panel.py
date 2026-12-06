"""Browser behavior of the Storage tab, including navigation, previews and comparisons."""

import json
import os
import re
import shlex
import shutil
import subprocess
import unittest

from richi import memory, serve


STORAGE_JS = serve.BASE / "storage-panel.js"
MAP_HTML = serve.BASE / "map.html"
PURE_BEGIN = "  // storage-pure: begin."
PURE_END = "  // storage-pure: end."


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS logic tests")
class StoragePanelLogicTests(unittest.TestCase):
    def evaluate_pure(self, script):
        source = STORAGE_JS.read_text(encoding="utf-8")
        pure = source[source.index(PURE_BEGIN):source.index(PURE_END)]
        prelude = "const assert = require('node:assert/strict');\n"
        proc = subprocess.run(
            [shutil.which("node"), "-e", prelude + pure + "\n" + script],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout) if proc.stdout.strip() else None

    def test_json_formatting_preserves_source_tokens(self):
        self.evaluate_pure(r"""
            const raw = '{"id":9007199254740993,"estimate":1e400,"sample":7.8,"id":-0,"text":"1e400, \\"0\\"","nested":[{},[]]}';
            const pretty = '{\n  "id": 9007199254740993,\n  "estimate": 1e400,\n  "sample": 7.8,\n  "id": -0,\n  "text": "1e400, \\"0\\"",\n  "nested": [\n    {},\n    []\n  ]\n}';
            assert.equal(formatJsonPreview(raw), pretty);
            assert.equal(formatJsonPreview('{"id":9007199254740993,'), '{"id":9007199254740993,');
        """)

    def test_delimited_preview_keeps_only_complete_records_at_a_byte_limit(self):
        self.evaluate_pure(r'''
            for (const delimiter of [',', '\t']) {
              const header = 'cohort' + delimiter + 'p95_ms\r\n';
              const complete = '"one\n""two"""' + delimiter + '9.4';
              const expected = [['one\n"two"', '9.4']];
              const prefix = header + complete + '\r\n';
              const read = (text, truncated) => parseDelimitedTable(text, delimiter, truncated);
              for (const tail of ['boundary' + delimiter + '7', '"unfinished ""field\n', 'x' + delimiter]) {
                assert.deepEqual(read(prefix + tail, true).rows, expected);
              }
              for (const ending of ['\n', '\r', '\r\n']) {
                assert.deepEqual(read(header + complete + ending, true).rows, expected);
              }
              assert.deepEqual(read(header + complete, false).rows, expected);
              assert.deepEqual(read('cohort' + delimiter + 'p9', true).headers, []);
              const samples = 'p95_ms\r\n0\r\n""\r\n\r\n7\r\n""';
              const observations = [['0'], [''], ['7'], ['']];
              assert.deepEqual(read(samples, false).rows, observations);
              assert.deepEqual(read(samples + '\r\n', true).rows, observations);
              assert.deepEqual(read(samples, true).rows, observations.slice(0, -1));
            }
        ''')

    def test_partial_csv_number_is_readable_only_as_raw_source(self):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const file = {path: 'quantiles.csv', uri: v2 + '/quantiles.csv'};
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/content' && searchParams.get('uri') === file.uri) {
              return {ok: true, json: async () => ({binary:false, text: 'cohort,p95_ms\nfirst,9.4\nboundary,7', truncated: true})};
            }
            const response = await previous(url, init);
            if (pathname === '/api/artifacts/show' && searchParams.get('uri') === v2 && !searchParams.has('section')) {
              const details = await response.json();
              return {ok: true, json: async () => ({...details, files: [file], entry_path: file.path})};
            }
            return response;
          };
          await RichiStorage.activate('#storage?uri=' + encodeURIComponent(v2) + '&file=quantiles.csv');
          let copied;
          Object.defineProperty(globalThis, 'navigator', {configurable:true, value:{
            clipboard:{writeText:async text => { copied = text; }},
          }});
          const copyPrefix = () => findNode(mount, n => n.tag === 'button' && n.textContent === 'Копировать фрагмент исходника');
          const table = findNode(mount, n => n.tag === 'table' && n.className === 'st-data-table');
          assert.match(table.textContent, /9\.4/);
          assert.doesNotMatch(table.textContent, /boundary/);
          assert.match(mount.textContent, /только целые строки/);
          await copyPrefix().dispatchAsync('click');
          assert.equal(copied, 'cohort,p95_ms\nfirst,9.4\nboundary,7');
          await findNode(mount, n => n.tag === 'button' && n.textContent === 'Исходник').dispatchAsync('click');
          assert.match(mount.textContent, /boundary,7/);
          assert.ok(copyPrefix());
        """)

    def test_hash_routing_and_cli_commands_parse_cleanly(self):
        commands = self.evaluate_pure(
            r"""
            assert.equal(parseStorageHash('#rules'), null);
            const route = parseStorageHash('#storage?tab=diff&project=richi&before=ra%3A1&after=ra%3A2');
            assert.equal(route.tab, 'diff');
            assert.equal(route.project, 'richi');
            assert.equal(route.before, 'ra:1');
            assert.equal(route.after, 'ra:2');
            const built = buildStorageHash({ tab: 'admin', project: 'richi', role: 'used', type: 'report', file: 'a/b.csv' });
            assert.equal(built, '#storage?tab=admin&project=richi');
            const builtCat = buildStorageHash({ tab: 'catalog', project: 'richi', task: 'task:1', role: 'used', type: 'report', file: 'dir/a (1).csv' });
            const parsedCat = parseStorageHash(builtCat);
            assert.equal(parsedCat.role, 'used');
            assert.equal(parsedCat.type, 'report');
            assert.equal(parsedCat.file, 'dir/a (1).csv');

            // RFC 3986 path encoding must escape ! ' ( ) * so special filenames work in canonical URIs
            const encSpecial = encodeCanonicalPath("dir/report (final) 'v1'!*.md");
            assert.equal(encSpecial, 'dir/report%20%28final%29%20%27v1%27%21%2A.md');
            assert.equal(
              buildCanonicalFileUri('richi://artifact/u1/artifact:c1/v1', "dir/report (final) 'v1'!*.md"),
              'richi://artifact/u1/artifact:c1/v1/dir/report%20%28final%29%20%27v1%27%21%2A.md'
            );

            // CSV parser handles mid-cell quotes cleanly and flags >300 data rows as rowsTruncated
            const midQuoteCsv = parseDelimitedTable('label,val\nfoo "bar" baz,10\n"quoted, ""ok"" end",20\n', ',');
            assert.deepEqual(midQuoteCsv.rows, [['foo "bar" baz', '10'], ['quoted, "ok" end', '20']]);
            assert.equal(midQuoteCsv.rowsTruncated, false);
            const bigCsvLines = ['c1,c2'];
            for (let i = 0; i < 305; i++) bigCsvLines.push(`r${i},${i}`);
            const bigCsv = parseDelimitedTable(bigCsvLines.join('\n'), ',');
            assert.equal(bigCsv.rows.length, 300);
            assert.equal(bigCsv.rowsTruncated, true);

            assert.equal(detectFileKind('report.html', false), 'html');
            assert.equal(detectFileKind('report.html', true), 'binary');
            console.log(JSON.stringify({
              backup: buildBundleCommand("env 'RICHI_DATA_DIR=/tmp/my space' richi --config '/tmp/my space/cfg.json' --db '/tmp/my space/db.sqlite'", 'backup'),
              restore: buildBundleCommand('richi --workspace richi', 'restore'),
              exportCmd: buildBundleCommand('richi --workspace richi', 'export', 'ra:16PpOhEDADu0S3zb'),
              migrate: buildBundleCommand('richi --workspace richi', 'migrate'),
              promptTextWs: buildAgentArtifactPrompt("team's ws", 'Замеры', 2, 'ra:16PpOhEDADu0S3zb', 'm.json', {
                agentWorkspace: "team's ws",
                isBinary: false,
                hasFile: true,
              }),
              promptCustomDb: buildAgentArtifactPrompt('alpha', 'Замеры', 2, 'richi://artifact/u/artifact:b/v/m.json', 'm.json', {
                agentWorkspace: null,
                isBinary: false,
                hasFile: true,
              }),
              promptBinary: buildAgentArtifactPrompt('richi', 'Дамп', 1, 'richi://artifact/u/artifact:b/v/dump.bin', 'dump.bin', {
                agentWorkspace: 'richi',
                isBinary: true,
                hasFile: true,
              }),
              promptNoFiles: buildAgentArtifactPrompt('richi', 'Пустой', 1, 'richi://artifact/u/artifact:b/v', '', {
                agentWorkspace: 'richi',
                isBinary: false,
                hasFile: false,
              }),
            }));
            """
        )
        parser = memory.parser()
        backup_tokens = shlex.split(commands["backup"])
        self.assertEqual(backup_tokens[:2], ["env", "RICHI_DATA_DIR=/tmp/my space"])
        parsed_backup = parser.parse_args(backup_tokens[3:])
        self.assertEqual((parsed_backup.command, parsed_backup.action, parsed_backup.config),
                         ("artifact", "backup", "/tmp/my space/cfg.json"))
        parsed_restore = parser.parse_args(shlex.split(commands["restore"])[1:])
        self.assertEqual((parsed_restore.command, parsed_restore.action), ("artifact", "restore"))
        parsed_export = parser.parse_args(shlex.split(commands["exportCmd"])[1:])
        self.assertEqual((parsed_export.command, parsed_export.action, parsed_export.uri),
                         ("artifact", "export", "ra:16PpOhEDADu0S3zb"))
        parsed_migrate = parser.parse_args(shlex.split(commands["migrate"])[1:])
        self.assertEqual(parsed_migrate.command, "migrate")

        # Validate agent prompt commands never leak --db/--config and pick cat vs export vs show accurately.
        for key_name, expected_action in (
            ("promptTextWs", "cat"),
            ("promptCustomDb", "cat"),
            ("promptBinary", "export"),
            ("promptNoFiles", "show"),
        ):
            prompt_text = commands[key_name]
            self.assertNotIn("--db", prompt_text)
            self.assertNotIn("--config", prompt_text)
            cmd_line = prompt_text.split("командой: ", 1)[1].strip()
            parsed_p = parser.parse_args(shlex.split(cmd_line)[1:])
            self.assertEqual((parsed_p.command, parsed_p.action), ("artifact", expected_action))
        self.assertIn("--workspace 'team'\"'\"'s ws'", commands["promptTextWs"])
        self.assertNotIn("--workspace", commands["promptCustomDb"])

    def test_map_html_wires_storage_tab_and_sandboxed_html_preview(self):
        html = MAP_HTML.read_text(encoding="utf-8")
        self.assertIn('id="storage-tab"', html)
        self.assertIn('id="storage-panel"', html)
        self.assertIn('href="/storage-panel.css"', html)
        self.assertIn('src="/storage-panel.js"', html)
        rules_js = (serve.BASE / "map_assets" / "rules.js").read_text(encoding="utf-8")
        self.assertRegex(rules_js, r"const viewModes=\[[^\]]*'storage'")

        js = STORAGE_JS.read_text(encoding="utf-8")
        # HTML preview iframe must use strict empty sandbox without allow-same-origin or allow-scripts.
        self.assertIn("sandbox: ''", js)
        self.assertNotIn("allow-same-origin", js)

    def test_keyed_vdom_preserves_input_identity_and_reorders_keyed_rows(self):
        self.evaluate_pure(
            r"""
            class FakeNode {
              constructor(tag) {
                this.tag = tag;
                this.parentNode = null;
                this.childNodes = [];
                this.attrs = {};
                this.style = { props: {}, setProperty(k, v) { this.props[k] = v; } };
                this.className = '';
                this.value = '';
                this.listeners = {};
              }
              appendChild(node) { return this.insertBefore(node, null); }
              insertBefore(node, ref) {
                if (node.parentNode) node.parentNode.removeChild(node);
                node.parentNode = this;
                if (ref === null) {
                  this.childNodes.push(node);
                } else {
                  const idx = this.childNodes.indexOf(ref);
                  assert.notEqual(idx, -1);
                  this.childNodes.splice(idx, 0, node);
                }
                return node;
              }
              removeChild(node) {
                const idx = this.childNodes.indexOf(node);
                if (idx >= 0) {
                  this.childNodes.splice(idx, 1);
                  node.parentNode = null;
                }
                return node;
              }
              replaceChild(next, old) {
                const idx = this.childNodes.indexOf(old);
                assert.notEqual(idx, -1);
                if (next.parentNode) next.parentNode.removeChild(next);
                next.parentNode = this;
                old.parentNode = null;
                this.childNodes[idx] = next;
                return old;
              }
              setAttribute(k, v) { this.attrs[k] = String(v); }
              removeAttribute(k) { delete this.attrs[k]; if (k === 'style') this.style = { props: {}, setProperty(p, v) { this.props[p] = v; } }; }
              addEventListener(evt, fn) {
                if (!this.listeners[evt]) this.listeners[evt] = [];
                this.listeners[evt].push(fn);
              }
              removeEventListener(evt, fn) {
                if (!this.listeners[evt]) return;
                this.listeners[evt] = this.listeners[evt].filter((f) => f !== fn);
              }
              dispatch(evt, evObj = {}) {
                for (const fn of [...(this.listeners[evt] || [])]) fn(evObj);
              }
            }
            globalThis.document = {
              createElement: (tag) => new FakeNode(tag),
              createTextNode: (text) => { const n = new FakeNode('#text'); n.nodeValue = text; return n; },
            };

            const host = new FakeNode('section');
            let clicked = '';
            const renderTree = (query, items) => h('div', { className: 'shell' },
              h('input', { key: 'search-box', value: query }),
              h('ul', { key: 'list' }, items.map((id) =>
                h('li', { key: id, onClick: () => { clicked = id; } }, id)
              ))
            );

            let vtree = patchNode(host, null, renderTree('met', ['bench', 'report']));
            const inputEl = vtree.el.childNodes[0];
            const benchEl = vtree.el.childNodes[1].childNodes[0];
            const reportEl = vtree.el.childNodes[1].childNodes[1];

            vtree = patchNode(host, vtree, renderTree('metrics', ['report', 'methodology', 'bench']));
            assert.equal(vtree.el.childNodes[0], inputEl, 'Search input DOM node must stay preserved for focus');
            assert.equal(inputEl.value, 'metrics');
            assert.equal(vtree.el.childNodes[1].childNodes[0], reportEl, 'Keyed report row reused');
            assert.equal(vtree.el.childNodes[1].childNodes[2], benchEl, 'Keyed bench row moved without recreation');

            let clickCount = 0;
            benchEl.dispatch('click', {});
            assert.equal(clicked, 'bench');
            assert.equal(benchEl.listeners.click.length, 1, 'Must register exactly 1 click listener');

            // Re-patching event handlers multiple times must NOT accumulate duplicate listeners on the DOM element
            const btnHost = new FakeNode('div');
            let btnTree = null;
            for (let i = 0; i < 5; i++) {
              btnTree = patchNode(btnHost, btnTree, h('button', { key: 'b', onClick: () => { clickCount += 1; } }, `Run ${i}`));
            }
            assert.equal(btnTree.el.listeners.click.length, 1, 'Wrapper listener must be attached only once across re-renders');
            btnTree.el.dispatch('click', {});
            assert.equal(clickCount, 1, 'Single click after 5 re-renders must invoke handler once, not 5 times');
            btnTree = patchNode(btnHost, btnTree, h('button', { key: 'b', onClick: null }, 'Disabled'));
            btnTree.el.dispatch('click', {});
            assert.equal(clickCount, 1, 'Cleared handler must not fire');
            btnTree = patchNode(btnHost, btnTree, h('button', { key: 'b', onClick: () => { clickCount += 10; } }, 'Re-enabled'));
            assert.equal(btnTree.el.listeners.click.length, 1, 'Re-attaching handler after null must NOT add a 2nd wrapper listener');
            btnTree.el.dispatch('click', {});
            assert.equal(clickCount, 11);

            // Select element value must apply AFTER option children exist so empty '' value selects 'Любой тип' instead of blank
            class FakeSelect extends FakeNode {
              constructor() { super('select'); this._val = '__unset__'; }
              get value() { return this._val; }
              set value(v) {
                const match = this.childNodes.find((opt) => (opt.attrs.value ?? '') === v);
                this._val = match ? v : '__blank_no_options_yet__';
              }
            }
            globalThis.document.createElement = (tag) => (tag === 'select' ? new FakeSelect() : new FakeNode(tag));
            const selHost = new FakeNode('div');
            let selTree = patchNode(selHost, null, h('select', { value: '' },
              h('option', { value: '' }, 'Любой тип'),
              h('option', { value: 'report' }, 'report')
            ));
            assert.equal(selTree.el.value, '', 'Initial <select value=""> must resolve after options mount');
            selTree = patchNode(selHost, selTree, h('select', { value: 'benchmark' },
              h('option', { value: '' }, 'Любой тип'),
              h('option', { value: 'benchmark' }, 'benchmark')
            ));
            assert.equal(selTree.el.value, 'benchmark', 'Patched <select> must resolve newly added option value');

            // Multiple sibling text nodes must have key: null so re-renders never duplicate text nodes
            const txtHost = new FakeNode('div');
            let txtTree = patchNode(txtHost, null, h('span', null, h('i', null, '▾'), '📌', 'Общее'));
            assert.equal(txtTree.el.childNodes.length, 3);
            txtTree = patchNode(txtHost, txtTree, h('span', null, h('i', null, '▸'), '📌', 'Общее'));
            txtTree = patchNode(txtHost, txtTree, h('span', null, h('i', null, '▾'), '📌', 'Общее (1)'));
            assert.equal(txtTree.el.childNodes.length, 3, 'Sibling text nodes must update in place without duplicating');
            assert.equal(txtTree.el.childNodes[1].nodeValue, '📌');
            assert.equal(txtTree.el.childNodes[2].nodeValue, 'Общее (1)');

            // Nested file tree & CSV parser helpers
            const nested = buildNestedFileTree([
              { path: 'runs/candidate/metrics.json', size_bytes: 94 },
              { path: 'runs/baseline/metrics.json', size_bytes: 90 },
              { path: 'summary.html', size_bytes: 400 },
            ]);
            assert.equal(nested.length, 2);
            assert.equal(nested[0].kind, 'dir');
            assert.equal(nested[0].name, 'runs');
            assert.equal(nested[0].fileCount, 2);
            assert.equal(nested[1].kind, 'file');
            assert.equal(nested[1].name, 'summary.html');

            const csv = parseDelimitedTable('engine,p95_ms\n"fts5,opt",7.8\n', ',');
            assert.deepEqual(csv.headers, ['engine', 'p95_ms']);
            assert.deepEqual(csv.rows, [['fts5,opt', '7.8']]);
            assert.deepEqual(detectNumericColumns(csv.headers, csv.rows), [false, true]);

            // Custom CSS property (--depth) must apply via style.setProperty
            const varHost = new FakeNode('div');
            const varNode = patchNode(varHost, null, h('div', { style: { '--depth': 3, color: 'red' } }));
            assert.equal(varNode.el.style.props['--depth'], '3');
            assert.equal(varNode.el.style.color, 'red');

            // Coupled split-pane clamping guarantees Inspector >= 340/360px and auto-compacts < 1160px
            const halfScreen = clampSplitWidths({ containerWidth: 920, prefScope: 248, prefTree: 344, filtersCollapsed: false, userPinnedFilters: false });
            assert.equal(halfScreen.effectiveCollapsed, true, '< 1160px auto-collapses Col 1 into 2-column mode');
            assert.equal(halfScreen.treeWidth, 344);
            assert.ok(920 - halfScreen.treeWidth - 1 >= 340, 'Inspector gets >= 575px at 920px');

            const phone = clampSplitWidths({ containerWidth: 360, prefScope: 248, prefTree: 344, filtersCollapsed: false, userPinnedFilters: true });
            assert.equal(phone.effectiveCollapsed, true, 'Phone must expose the filter drawer even after a desktop pin');

            const elastic = clampSplitWidths({ containerWidth: 1200, prefScope: 260, prefTree: 620, filtersCollapsed: false, userPinnedFilters: true });
            assert.equal(elastic.scopeWidth, 218, 'Scope elastically shrinks to protect 360px Inspector');
            assert.equal(elastic.treeWidth, 620);
            assert.ok(1200 - elastic.scopeWidth - elastic.treeWidth - 2 >= 360);
            """
        )

    def run_storage_panel_script(self, scenario, before_load=""):
        script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');

        class FakeEl {
          constructor(tag) {
            this.tag = tag;
            this.tagName = tag.toUpperCase();
            this.parentNode = null;
            this.childNodes = [];
            this.attrs = {};
            this.style = { props: {}, setProperty(k, v) { this.props[k] = String(v); } };
            this.className = '';
            this.hidden = false;
            this.clientWidth = 1280;
            this.listeners = {};
            this._val = '';
          }
          get value() { return this._val; }
          set value(v) { this._val = String(v ?? ''); }
          get textContent() {
            if (this.tag === '#text') return this.nodeValue || '';
            return this.childNodes.map((c) => c.textContent).join('');
          }
          set textContent(v) {
            this.childNodes = [];
            if (v) {
              const t = new FakeEl('#text');
              t.nodeValue = String(v);
              this.appendChild(t);
            }
          }
          appendChild(n) { return this.insertBefore(n, null); }
          insertBefore(n, ref) {
            if (n.parentNode) n.parentNode.removeChild(n);
            n.parentNode = this;
            if (ref === null) this.childNodes.push(n);
            else {
              const i = this.childNodes.indexOf(ref);
              this.childNodes.splice(i >= 0 ? i : this.childNodes.length, 0, n);
            }
            return n;
          }
          removeChild(n) {
            const i = this.childNodes.indexOf(n);
            if (i >= 0) { this.childNodes.splice(i, 1); n.parentNode = null; }
            return n;
          }
          replaceChild(next, old) {
            const i = this.childNodes.indexOf(old);
            if (next.parentNode) next.parentNode.removeChild(next);
            next.parentNode = this;
            old.parentNode = null;
            this.childNodes[i] = next;
            return old;
          }
          setAttribute(k, v) { this.attrs[k] = String(v); }
          removeAttribute(k) { delete this.attrs[k]; }
          addEventListener(e, fn) {
            if (!this.listeners[e]) this.listeners[e] = [];
            this.listeners[e].push(fn);
          }
          removeEventListener(e, fn) {
            if (!this.listeners[e]) return;
            this.listeners[e] = this.listeners[e].filter((f) => f !== fn);
          }
          async dispatchAsync(e, evObj = {}) {
            for (const fn of [...(this.listeners[e] || [])]) await fn(evObj);
          }
          focus() { document.activeElement = this; }
          showModal() { this.open = true; this.returnFocus = document.activeElement; findNode(this, (n) => 'autofocus' in n.attrs)?.focus(); }
          close() { this.open = false; this.returnFocus?.focus(); }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          closest() { return null; }
        }

        const mount = new FakeEl('section');
        const dataNote = new FakeEl('span');
        globalThis.document = {
          body: new FakeEl('body'),
          createElement: (t) => new FakeEl(t),
          createTextNode: (txt) => { const n = new FakeEl('#text'); n.nodeValue = String(txt); return n; },
          getElementById: (id) => (id === 'storage-panel' ? mount : id === 'data-note' ? dataNote : findNode(mount, (n) => n.attrs.id === id)),
          addEventListener: () => {},
        };
        globalThis.location = { hash: '#storage' };
        globalThis.history = { state: null, pushState: (_s, _t, h) => { location.hash = h; }, replaceState: (_s, _t, h) => { location.hash = h; } };
        let secretTok = 'secret-tok';
        globalThis.localStorage = { getItem: () => null, setItem: () => {} };
        globalThis.sessionStorage = {
          getItem: () => secretTok,
          removeItem: () => { secretTok = null; },
        };

        const v1 = 'richi://artifact/store1/bench/versions/uid1';
        const v2 = 'richi://artifact/store1/bench/versions/uid2';
        const oldText = '{"p95": 8.4, "id": 9007199254740992}\n';
        const newText = '{"p95": 7.9, "id": 9007199254740993}\n';
        const reportV1 = 'richi://artifact/store1/report/versions/report1';
        const reportV2 = 'richi://artifact/store1/report/versions/report2';
        const oldReportText = '{"p95": 41.0}\n';
        const newReportText = '{"p95": 42.0}\n';
        const recordedPosts = [];
        let rejectEditNext = false;
        let delayV1Resolve = null;
        let rejectOtherTree = true;
        let versionPageReads = 0;
        let diffRetries = 0;
        let holdDiffPage = null;

        globalThis.fetch = async (url, init = {}) => {
          const method = init.method || 'GET';
          const hdrs = init.headers || {};
          const u = new URL(url, 'http://127.0.0.1');
          const p = u.pathname;
          const s = u.searchParams;
          if (s.get('project') === 'other') {
            if (p === '/api/storage/tree' && rejectOtherTree) {
              rejectOtherTree = false;
              return { ok: false, status: 503, json: async () => ({ error: 'Дерево временно недоступно' }) };
            }
            const empty = p === '/api/storage/tree' ? { cards: [] } : s.get('count') ? { count: 0 } : { rows: [] };
            return { ok: true, status: 200, json: async () => empty };
          }
          if (p === '/api/artifacts/list' && s.get('id') === 'missing') {
            return { ok: true, status: 200, json: async () => ({ rows: [] }) };
          }
          if (p === '/api/artifacts/suggest') {
            return { ok: true, status: 200, json: async () => ({ suggestions: [
              { kind: 'file', artifact_id: 'bench', label: 'metrics.json', file_uri: v2 + '/metrics.json' },
              { kind: 'file', artifact_id: 'bench', label: 'report.html', file_uri: v2 + '/report.html' },
            ] }) };
          }
          if (method === 'POST') {
            const parsedBody = init.body ? JSON.parse(init.body) : {};
            recordedPosts.push({ path: p, headers: hdrs, body: parsedBody });
            if (rejectEditNext) {
              rejectEditNext = false;
              return { ok: false, status: 403, json: async () => ({ code: 'not_editing', error: 'Key expired' }) };
            }
            if (p === '/api/artifacts/tag') return { ok: true, status: 200, json: async () => ({ status: 'ok', tags: ['p95', ...(parsedBody.add || [])] }) };
            if (p === '/api/artifacts/link') return { ok: true, status: 200, json: async () => ({ status: 'ok', revision: 1 }) };
            if (p === '/api/artifacts/reinstate') return { ok: true, status: 200, json: async () => ({ status: 'ok', revision: 2, state: 'reinstated' }) };
            if (p === '/api/storage/verify') {
              return {
                ok: false,
                status: 409,
                json: async () => ({
                  code: 'integrity_error',
                  error: 'Corrupt object detected',
                  status: 'failed',
                  checked: 7,
                  corrupt: 1,
                  missing: 0,
                  orphan_count: 2,
                  unique_bytes: 2048,
                  stored_bytes: 1500,
                  compressed_objects: 1,
                  examples: [{ kind: 'corrupt', sha256: 'deadbeef1234' }],
                }),
              };
            }
          }
          let body = { status: 'ok' };
          if (p === '/api/storage/overview') {
            body = {
              status: 'ok', editing: Boolean(secretTok), writable: Boolean(secretTok),
              task_corrections_available: Boolean(secretTok), verify_available: Boolean(secretTok),
              repack_available: Boolean(secretTok), optimize_available: Boolean(secretTok),
              store_key: 'store-key-alpha',
              workspace: 'alpha', agent_workspace: 'alpha', cli_prefix: 'richi --workspace alpha',
              store_status: 'ready', schema_version: 7, generation: 'gen-1',
              projects: [{ id: 'search', name: 'Search' }, { id: 'other', name: 'Other' }],
              tasks: [{ id: 'task:regression', title: 'Check regression', project_id: 'search', projects: ['search'], artifact_count: 1 }],
              recent_tasks: [{ id: 'task:regression', title: 'Check regression', project_id: 'search', projects: ['search'], artifact_count: 1 }],
              task_totals: { total: 2, with_artifacts: 1 },
              artifact_types: ['benchmark'], tags: ['p95'],
              counts: { cards: 1, versions: 2 },
              storage_stats: s.get('deep') ? {
                artifact_objects: { logical_bytes: 4096, unique_bytes: 2048, unique_objects: 2 },
                database_files: { main: { bytes: 8192 }, wal: { bytes: 0 } },
                files: { areas: { artifact_objects: { bytes: 1500 } } },
              } : null,
            };
          } else if (p === '/api/storage/tasks') {
            assert.equal(s.has('with_artifacts'), false, 'A task without artifacts must be eligible for its first link');
            body = { tasks: s.get('q') === 'other match'
              ? [{id:'task:other', title:'Other match', project_id:'other', projects:['other'], artifact_count:0}]
              : [] };
          } else if (p === '/api/artifacts/list') {
            body = s.get('count')
              ? { status: 'ok', count: 1 }
              : { status: 'ok', rows: [{ artifact_id: 'bench', title: 'Замеры', version: 2, project_id: 'search', matched_version_uri: v2, latest_version_uri: v2 }], has_more: false, next_after: null };
          } else if (p === '/api/storage/tree') {
            // Card has v1 without producer (general) and v2 produced by task:regression -> appears in BOTH sections without key collision!
            body = {
              status: 'ok',
              cards: [{
                artifact_id: 'bench', title: 'Замеры', projects: ['search'], latest_version: 2, latest_version_uri: v2, has_forks: true,
                versions: [
                  { version: 1, version_uri: v1, file_count: 1, files: [{ path: 'metrics.json', size_bytes: 120 }], tasks: [{ task_id: 'task:regression', project_id: 'search', role: 'used' }] },
                  { version: 2, version_uri: v2, file_count: 2, files: [{ path: 'metrics.json', size_bytes: 184 }, { path: 'report.html', size_bytes: 310 }], tasks: [{ task_id: 'task:regression', project_id: 'search', role: 'produced' }] },
                ],
              }],
            };
          } else if (p === '/api/artifacts/show') {
            const reqUri = s.get('uri');
            if (reqUri === v1 && delayV1Resolve) {
              await new Promise((resolve, reject) => {
                init.signal?.addEventListener('abort', () => {
                  const ab = new Error('Aborted');
                  ab.name = 'AbortError';
                  reject(ab);
                });
                delayV1Resolve = resolve;
              });
            }
            const sec = s.get('section');
            const isV1 = reqUri === v1 || reqUri.startsWith(v1 + '/');
            const files = isV1
              ? [{ path: 'metrics.json', size_bytes: 120, mime: 'application/json', uri: v1 + '/metrics.json' }]
              : [
                  { path: 'metrics.json', size_bytes: 184, mime: 'application/json', uri: v2 + '/metrics.json' },
                  { path: 'report.html', size_bytes: 310, mime: 'text/html', uri: v2 + '/report.html' },
                ];
            if (!sec) {
              body = {
                status: 'ok', artifact_id: 'bench', project_id: 'search', version: isV1 ? 1 : 2, version_uri: isV1 ? v1 : v2, entry_path: 'metrics.json',
                card: { artifact_id: 'bench', title: 'Замеры', projects: ['search','other'], tags: ['p95'], updated_at: '2026-12-05T06:00:00Z' },
                files, file: files.find((file) => file.uri === reqUri),
              };
            } else if (sec === 'files') {
              body = { files, has_more: false };
            } else if (sec === 'versions') {
              if (s.get('after') === 'version-page-2') {
                versionPageReads++;
                body = { status: 'ok', versions: [{ version: 2, version_uri: v2 }], has_more: false };
              } else {
                body = { status: 'ok', versions: [{ version: 1, version_uri: v1 }], has_more: true, next_after: 'version-page-2' };
              }
            }
            else if (sec === 'tasks') body = { status: 'ok', generation: 'gen-1', tasks: [] };
            else if (sec === 'task-history') body = { status: 'ok', generation: 'gen-1', 'task-history': [{ project_id: 'search', task_id: 'task:regression', task_title: 'Check regression', role: 'used', revision: 1, state: 'revoked', reason: 'Outdated warmup', at: '2026-12-05T06:00:00Z' }] };
            else body = { status: 'ok', outgoing: [], incoming: [] };
          } else if (p === '/api/artifacts/content') {
            const targetUri = s.get('uri') || '';
            assert.ok(!targetUri.startsWith('ra:'), 'Content endpoint must receive canonical URI, never shortlink/path');
            if (targetUri.endsWith('/report.html')) {
              body = { status: 'ok', binary: false, size_bytes: 310, text: '<h1>Отчёт HTML</h1><script>evil()</script>', truncated: false };
            } else {
              const metrics = new Map([
                [v1 + '/metrics.json', oldText], [v2 + '/metrics.json', newText],
                [reportV1 + '/metrics.json', oldReportText], [reportV2 + '/metrics.json', newReportText],
              ]);
              assert.ok(metrics.has(targetUri), 'Unexpected content URI: ' + targetUri);
              body = { status: 'ok', binary: false, size_bytes: 184, text: metrics.get(targetUri), truncated: false };
            }
          } else if (p === '/api/artifacts/diff') {
            const cursor = s.get('after');
            const reports = { 'ra:111': reportV1, 'ra:222': reportV2 };
            const before = s.get('before'), after = s.get('after_version');
            const reversed = before === 'ra:222' || before === v2;
            if (cursor) {
              assert.equal(cursor, 'more-uses');
              assert.equal(before, reversed ? 'ra:222' : 'ra:111');
              assert.equal(after, reversed ? 'ra:111' : 'ra:222');
              if (!diffRetries++) return { ok: false, status: 503, json: async () => ({ error: 'Busy' }) };
              if (holdDiffPage) await holdDiffPage;
            }
            const oldFile = { sha256: 'a', size_bytes: 120 }, newFile = { sha256: 'b', size_bytes: 184 };
            body = {
              status: 'ok', artifact_id: reports[before] ? 'report' : 'bench',
              before_uri: reports[before] || before, after_uri: reports[after] || after,
              has_more: !cursor, next_after: cursor ? null : 'more-uses',
              files: cursor ? [] : [{ path: 'metrics.json', change: 'changed', before: reversed ? newFile : oldFile, after: reversed ? oldFile : newFile }],
              uses: (cursor ? [2] : [1]).map((version) => ({
                relation: 'uses', change: version === (reversed ? 2 : 1) ? 'removed' : 'added', source_path: 'report.md',
                path: 'metrics.json', artifact_id: 'bench', target_uri: (version === 1 ? v1 : v2) + '/metrics.json',
                card_title: 'Замеры', version,
              })),
            };
          }
          return { ok: true, status: 200, json: async () => body };
        };

        const findNode = (node, pred) => {
          if (pred(node)) return node;
          for (const c of node.childNodes) { const hit = findNode(c, pred); if (hit) return hit; }
          return null;
        };

        """ + before_load + r"""
        const bundleCode = fs.readFileSync(process.env.STORAGE_JS_PATH, 'utf8');
        eval(bundleCode);

        const assertNoDuplicateListeners = (node) => {
          for (const [evt, arr] of Object.entries(node.listeners || {})) {
            assert.ok(arr.length <= 1, `Element <${node.tag}> accumulated ${arr.length} '${evt}' listeners`);
          }
          for (const c of node.childNodes) assertNoDuplicateListeners(c);
        };
        """
        script += "\n(async () => {\n" + scenario + "\n})().then(() => console.log('storage scenario completed'))"
        script += ".catch(err => { console.error(err); process.exit(1); });"
        proc = subprocess.run(
            [shutil.which("node"), "-e", script],
            env={**os.environ, "STORAGE_JS_PATH": str(STORAGE_JS)},
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("storage scenario completed", proc.stdout.splitlines(), "Node exited before the scenario completed")

    def test_all_materials_count_matches_its_destination(self):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const counts = [];
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: q } = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/list' && q.has('count')) {
              counts.push(Object.fromEntries(q));
              if (q.get('tag') === 'unavailable') {
                return { ok: false, status: 503, json: async () => ({ error: 'Busy' }) };
              }
              const count = q.get('project') === 'other' ? 0 : q.has('tag') ? 3 : 8;
              return { ok: true, json: async () => ({ count }) };
            }
            return previous(url, init);
          };
          const all = () => findNode(mount, n => n.tag === 'button' && n.textContent.includes('Все материалы'));
          const badge = () => findNode(all(), n => n.className.includes('st-count-pill'))?.textContent;
          await RichiStorage.activate('#storage?project=search&task=task%3Aregression&role=used&type=benchmark&tag=p95');
          assert.deepEqual(counts.at(-1), {project: 'search', type: 'benchmark', tag: 'p95', count: '1'});
          assert.equal(badge(), '3');
          await all().dispatchAsync('click');
          assert.deepEqual(counts.at(-1), counts.at(-2));
          assert.equal(badge(), '3');
          await RichiStorage.activate('#storage?project=other&scope=general');
          assert.deepEqual(counts.at(-1), {project: 'other', count: '1'});
          assert.equal(badge(), '0');
          await RichiStorage.activate('#storage');
          assert.deepEqual(counts.at(-1), {count: '1'});
          assert.equal(badge(), '8');
          await RichiStorage.activate('#storage?tag=unavailable');
          assert.equal(badge(), undefined);
        """)

    def test_version_graph_names_both_files_on_each_edge(self):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const outgoing = ['one.md', 'two.md'].map(src_path => ({
            src_path, target_uri: v1 + '/metrics.json', artifact_id: 'north', card_title: 'Daily', version: 1, path: 'metrics.json',
          }));
          outgoing.push({...outgoing[0], artifact_id:'south', target_uri:v1.replace('/bench/', '/south/') + '/metrics.json'});
          const incoming = ['one.md', 'two.md'].map(dst_path => ({
            dst_path, source_uri: v2 + '/report.html', artifact_id:'review', card_title: 'Follow-up', version: 2, path: 'report.html',
          }));
          const ok = data => ({ok: true, json: async () => data});
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: q } = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/show' && ['incoming', 'outgoing'].includes(q.get('section'))) {
              const section = q.get('section');
              const rows = section === 'outgoing' ? outgoing : incoming;
              return ok({[section]: q.get('uri') === v2 ? rows : [rows[0]]});
            }
            return previous(url, init);
          };
          const route = '#storage?project=search&uri=' + encodeURIComponent(v2);
          await RichiStorage.activate(route + '&detail=forks');
          const current = findNode(mount, n => n.className.includes('st-fork-node is-current'));
          for (const path of ['one.md', 'two.md']) {
            for (const remote of ['← Источник: Daily (north) (v1) / metrics.json', '→ Цитируется в: Follow-up (review) (v2) / report.html']) {
              const label = path + ' · ' + remote;
              const edge = findNode(current, n => n.tag === 'button' && n.textContent === label);
              assert.equal(edge?.attrs.title, label);
            }
          }
          const secondCard = 'one.md · ← Источник: Daily (south) (v1) / metrics.json';
          assert.ok(findNode(current, n => n.tag === 'button' && n.textContent === secondCard));
          await RichiStorage.activate(route);
          assert.ok(findNode(mount, n => n.tag === 'button' && n.textContent === '← Источник: Daily (north) (v1) / metrics.json'));
        """)

    def test_graph_task_actions_select_the_membership_project_and_role(self):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const requests = [];
          const memberships = [
            {task_id: 'task:shared', task_title: 'Shared review', role: 'used', project_id: 'search'},
            {task_id: 'task:shared', task_title: 'Shared review', role: 'used', project_id: 'other'},
            {task_id: 'task:producer', task_title: 'Publish', role: 'produced', project_id: 'search'},
          ];
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams: q} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/list' && !q.has('count')) requests.push(q);
            if (pathname !== '/api/storage/tree') return previous(url, init);
            const response = await previous('/api/storage/tree', init);
            const tree = await response.json();
            tree.cards[0].versions[0].tasks = memberships.filter(m => !q.has('project') || m.project_id === q.get('project'));
            return {...response, json: async () => tree};
          };
          const graphRoute = '#storage?uri=' + encodeURIComponent(v1) + '&detail=forks';
          const graph = () => findNode(mount, n => n.className.includes('st-fork-node is-current'));
          const button = name => findNode(graph(), n => n.tag === 'button' && n.textContent === name);
          async function select(label, membership) {
            const action = button(label);
            assert.ok(action, label);
            assert.equal(action.attrs.title, membership.task_id + ' · ' + membership.project_id);
            requests.length = 0;
            await action.dispatchAsync('click');
            const route = new URLSearchParams(location.hash.split('?')[1]);
            assert.ok(requests.length);
            for (const q of [requests.at(-1), route]) {
              assert.equal(q.get('project'), membership.project_id);
              assert.equal(q.get('task'), membership.task_id);
              assert.equal(q.get('role'), membership.role);
            }
          }
          for (const row of memberships.slice(0, 2)) {
            await RichiStorage.activate(graphRoute);
            assert.ok(button('⑂ исп.: Shared review · search'));
            assert.ok(button('⑂ исп.: Shared review · other'));
            await select('⑂ исп.: Shared review · ' + row.project_id, row);
          }
          await RichiStorage.activate(graphRoute + '&project=search&task=task%3Aproducer&role=produced');
          assert.equal(button('⑂ исп.: Shared review · other'), null);
          await select('⑂ исп.: Shared review', memberships[0]);
          await RichiStorage.activate(graphRoute + '&project=search&task=task%3Ashared&role=used');
          await select('✦ создано: Publish', memberships[2]);
        """)

    def test_diff_names_the_source_card_and_report_file_for_each_comparison(self):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const cases = [
            {id: 'bench', report: 'index.md', input: [v1, v2], bytes: [oldText, newText]},
            {id: 'report', report: 'index.md', input: [reportV1, reportV2], bytes: [oldReportText, newReportText]},
            {id: 'bench', report: 'summary.md', input: [v1, v2], bytes: [oldText, newText]},
          ];
          const changes = cases.flatMap(c => c.input.map((uri, i) => ({
            source_path: c.report, artifact_id: c.id, card_title: 'Metrics', path: 'metrics.json',
            target_uri: uri + '/metrics.json', version: i + 1, change: i ? 'added' : 'removed',
          })));
          // Two unrelated report files supply only one side each.
          changes.push({...changes[0], source_path: 'one-sided.md'}, {...changes[1], source_path: 'different.md'});
          globalThis.fetch = async (url, init) => {
            if (new URL(url, 'http://localhost').pathname !== '/api/artifacts/diff') return previous(url, init);
            return {ok: true, json: async () => ({artifact_id: 'daily',
              before_uri: 'richi://artifact/store1/daily/versions/day1', after_uri: 'richi://artifact/store1/daily/versions/day2',
              card_title: 'Daily report', before_version: 1, after_version: 2, files: [], uses: changes})};
          };
          const all = n => [n, ...n.childNodes.flatMap(all)];
          for (const [width, secret] of [[1280, null], [360, 'secret-tok']]) {
            mount.clientWidth = width;
            secretTok = secret;
            await RichiStorage.activate('#storage?tab=diff&project=search&before=ra%3A111&after=ra%3A222');
            const actions = all(mount).filter(n => n.className === 'small st-source-compare');
            assert.equal(actions.length, cases.length);
            for (const c of cases) {
              const title = 'metrics.json · Metrics (' + c.id + ') · для ' + c.report;
              const button = actions.find(n => n.textContent === 'Сравнить ' + title + ' · v1 → v2');
              assert.ok(button, title);
              await button.dispatchAsync('click');
              const preview = document.getElementById('st-diff-preview');
              assert.equal(findNode(preview, n => n.tag === 'h3').textContent, title);
              assert.deepEqual(all(preview).filter(n => n.tag === 'pre').map(n => n.textContent), c.bytes);
            }
          }
        """)

    def test_selected_graph_reads_missing_sections_lazily_and_opens_exact_file(self):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const reads = [];
          const ok = (body) => ({ ok: true, status: 200, json: async () => body });
          let inTree = false;
          let busy = true;
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: s } = new URL(url, 'http://localhost');
            const uri = s.get('uri'), section = s.get('section');
            if (pathname === '/api/storage/tree') return ok({
              cards: inTree ? [{ artifact_id: 'bench', title: 'Bench', latest_version_uri: v2,
                versions: [v1, v2].map((version_uri, i) => ({ version: i + 1, version_uri, tasks: [],
                    files: [], outgoing: [], incoming: [] })) }] : [],
              truncated: !inTree, files_truncated: false, links_truncated: { outgoing: true, incoming: false }
            });
            if (pathname === '/api/artifacts/show' && [v1, v2].includes(uri) &&
                ['tasks', 'incoming', 'outgoing'].includes(section)) {
              assert.equal(s.get('project'), 'search');
              reads.push([uri, section, s.get('after')]);
              if (section === 'tasks') return ok({ tasks: [{ task_title: 'Used selected edition',
                task_id: 'edition', role: 'used', project_id: 'search' }] });
              if (section === 'incoming') return ok({ incoming: [] });
              if (busy) {
                busy = false;
                return { ok: false, status: 503, json: async () => ({ error: 'Graph read busy' }) };
              }
              return s.get('after') ? ok({ outgoing: [{ target_uri: v1 + '/metrics.json', version: 1,
                card_title: 'Earlier result', path: 'metrics.json' }] })
                : ok({ outgoing: [{ external_project: true }], has_more: true, next_after: 'graph-cursor' });
            }
            return previous(url, init);
          };
          const button = (root, text) => findNode(root, n => n.tag === 'button' && n.textContent.includes(text));
          const current = () => findNode(mount, n => n.className.includes('st-fork-node is-current'));
          const route = '#storage?project=search&uri=' + encodeURIComponent(v2);
          await globalThis.RichiStorage.activate(route);
          assert.deepEqual(reads, []);
          await button(mount, 'Развилки и связи').dispatchAsync('click');
          assert.equal(reads.length, 3);
          assert.ok(reads.every(r => r[0] === v2));
          assert.match(current().textContent, /Used selected edition/);
          assert.match(current().textContent, /Производных ссылок нет/);
          assert.match(current().textContent, /Graph read busy/);
          assert.doesNotMatch(current().textContent, /Первичный материал/);
          await button(current(), 'Повторить').dispatchAsync('click');
          const external = button(current(), 'внешний проект');
          assert.ok(external && ('disabled' in external.attrs || external.disabled));
          await button(current(), 'Показать ещё').dispatchAsync('click');
          await button(current(), 'Earlier result').dispatchAsync('click');
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'), v1);
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('file'), 'metrics.json');
          assert.equal(findNode(mount, n => n.className === 'st-fork-timeline'), null);

          inTree = true;
          reads.length = 0;
          await globalThis.RichiStorage.activate(route + '&type=benchmark');
          await button(mount, 'Развилки и связи').dispatchAsync('click');
          assert.deepEqual(reads, [[v2, 'outgoing', null]]);
          assert.doesNotMatch(current().textContent, /Первичный материал/);
          assert.match(current().textContent, /Общее \(без привязанных задач\)/);
          assert.match(current().textContent, /Производных ссылок нет/);
          await button(current(), 'Показать ещё').dispatchAsync('click');
          assert.ok(button(current(), 'Earlier result'));
        """)

    def test_full_storage_panel_renders_diff_task_history_and_admin_contracts(self):
        self.run_storage_panel_script(r"""
          // 1. Admin tab renders uniqueBytes AND preserves full stats when verify returns 409 integrity_error
          location.hash = '#storage?tab=admin';
          await globalThis.RichiStorage.activate(location.hash);
          assert.match(mount.textContent, /Уникальных SHA-256: 2/);
          assert.match(mount.textContent, /2,05\s*КБ/);
          const verifyBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Проверить целостность'));
          await verifyBtn.dispatchAsync('click', {});
          assert.match(mount.textContent, /Повреждено: 1 · Отсутствует: 0 · Сирот: 2/);
          assert.match(mount.textContent, /deadbeef1234/);
          assert.equal(recordedPosts[0].headers['X-Richi-Map-Secret'], 'secret-tok');
          assert.equal(recordedPosts[0].headers['X-Richi-Storage-Store'], 'store-key-alpha');

          // 2. Shortlink diff (`ra:before` / `ra:after`) uses canonical before_uri/after_uri when loading file preview
          location.hash = '#storage?tab=diff&before=ra%3A111&after=ra%3A222';
          await globalThis.RichiStorage.activate(location.hash);
          assert.match(mount.textContent, /report\.md/, 'Diff uses table must display source_path');
          assert.match(mount.textContent, /120 Б → 184 Б/, 'Diff files table must display nested before/after size_bytes');
          const fileButton = () => findNode(mount, (n) => n.tag === 'button' && n.textContent === 'metrics.json');
          const assertSide = (label, text) => {
            const preview = document.getElementById('st-diff-preview');
            const heading = findNode(preview, n => n.tag === 'h4' && n.textContent === label);
            assert.ok(heading, 'Missing visible diff heading: ' + label);
            const content = findNode(heading.parentNode, n => n.tag === 'pre');
            assert.ok(content, 'Missing file text under ' + label);
            assert.equal(content.textContent, text, 'File text under ' + label);
            assert.equal(content.attrs['aria-label'], label);
          };
          const previewBtn = fileButton();
          assert.equal(previewBtn.parentNode, previewBtn.parentNode.parentNode.childNodes[0], 'The file action is in the first column');
          await previewBtn.dispatchAsync('click', {});
          assertSide('До', oldReportText);
          assertSide('После', newReportText);

          const loadMore = () => findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Показать ещё');
          const scrollPane = findNode(mount, (n) => n.className === 'st-diff-wrap');
          scrollPane.scrollTop = 320;
          await loadMore().dispatchAsync('click');
          assert.match(mount.textContent, /Не удалось загрузить продолжение/);
          assert.equal(document.getElementById('st-diff-preview')?.textContent.includes('"p95"'), true);
          const retryPage = findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Повторить загрузку');
          await retryPage.dispatchAsync('click');
          assert.equal(loadMore(), null);
          assert.equal(findNode(mount, (n) => n.className === 'st-diff-wrap'), scrollPane);
          assert.equal(scrollPane.scrollTop, 320);
          assert.equal(fileButton(), previewBtn);
          const compareSource = findNode(mount, (n) => n.tag === 'button' && n.textContent.startsWith('Сравнить metrics.json'));
          await compareSource.dispatchAsync('click', {});
          assertSide('До · v1', oldText);
          assertSide('После · v2', newText);
          // Start a fresh comparison with its first page, then race its continuation against a swap.
          await globalThis.RichiStorage.activate('#storage?tab=diff&before=ra%3A111&after=ra%3A222');
          let releasePage;
          holdDiffPage = new Promise((resolve) => { releasePage = resolve; });
          const pendingPage = loadMore().dispatchAsync('click');
          const swap = findNode(mount, (n) => n.attrs['aria-label'] === 'Поменять версии местами');
          await swap.dispatchAsync('click', {});
          releasePage();
          await pendingPage;
          assert.equal(findNode(mount, (n) => n.tag === 'button' && n.textContent.startsWith('Сравнить metrics.json')), null,
            'A late page for the original version pair must not reappear after swapping versions');
          assert.equal(document.getElementById('st-diff-after').value, 'ra:111');
          assert.equal(document.getElementById('st-diff-preview'), null);
          await findNode(mount, n => n.className === 'st-diff-controls').dispatchAsync('submit', { preventDefault() {} });
          await new Promise(resolve => setImmediate(resolve));
          await fileButton().dispatchAsync('click', {});
          assertSide('До', newReportText);
          assertSide('После', oldReportText);
          await loadMore().dispatchAsync('click');
          await findNode(mount, n => n.tag === 'button' && n.textContent.startsWith('Сравнить metrics.json')).dispatchAsync('click');
          assertSide('До · v2', newText);
          assertSide('После · v1', oldText);

          await globalThis.RichiStorage.activate('#storage?tab=diff');
          assert.equal(document.getElementById('st-diff-before').value, '');
          assert.equal(document.getElementById('st-diff-after').value, '');
          assert.doesNotMatch(mount.textContent, /120 Б → 184 Б/);

          // 3. Multi-project filter reset on hash navigation (#storage?project=search&task=task:regression -> #storage)
          location.hash = `#storage?project=search&task=task%3Aregression&uri=${encodeURIComponent(v2 + '/report.html')}`;
          await globalThis.RichiStorage.activate(location.hash);
          const iframeEl = findNode(mount, (n) => n.tag === 'iframe');
          assert.ok(iframeEl, 'HTML file must render sandboxed iframe');
          assert.ok(versionPageReads > 0, 'Version selector follows server cursors before naming the latest version');
          const versionSelect = findNode(mount, (n) => n.attrs['aria-label'] === 'Выбор версии артефакта');
          assert.deepEqual(versionSelect.childNodes.map((n) => n.textContent), ['v1 (историч.)', 'v2 (актуальная)']);
          assert.equal(iframeEl.attrs.sandbox, '');
          assert.match(iframeEl.srcdoc, /default-src 'none'/);

          location.hash = '#storage';
          await globalThis.RichiStorage.activate(location.hash);
          const projSelect = findNode(mount, (n) => n.attrs.id === 'st-project-select');
          assert.equal(projSelect.value, '', 'Navigating back to #storage in multi-project workspace must clear project filter');

          assert.equal(location.hash, '#storage', 'Automatic desktop preview must keep the explorer history entry');
          assert.equal(findNode(mount, (n) => n.tag === 'iframe'), null, 'Returning to the explorer restores the default file');

          // A failed tree after switching projects cannot retain the previous project’s file or controls.
          projSelect.value = 'other';
          await projSelect.dispatchAsync('change', { target: projSelect });
          assert.equal(location.hash, '#storage?project=other');
          assert.match(mount.textContent, /Дерево временно недоступно/);
          assert.equal(findNode(mount, (n) => n.className === 'st-file-switcher'), null);
          const retryTree = findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Повторить');
          await retryTree.dispatchAsync('click');
          assert.match(mount.textContent, /В этом разделе нет материалов/);

          // Missing explicit targets must not open another file.
          await globalThis.RichiStorage.activate('#storage?id=missing');
          assert.match(mount.textContent, /Карточка «missing» не найдена/);
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}&file=missing.csv`);
          assert.match(mount.textContent, /нет файла «missing.csv»/);
          assert.equal(findNode(mount, (n) => n.className === 'st-file-switcher'), null);

          // Clearing the query cancels the pending autocomplete. ArrowUp from an unopened selection starts at the last result.
          await globalThis.RichiStorage.activate('#storage');
          const searchInput = document.getElementById('st-search-input');
          searchInput.value = 'report';
          await searchInput.dispatchAsync('input', { target: searchInput });
          await searchInput.dispatchAsync('keydown', { key: 'Escape' });
          await new Promise((r) => setTimeout(r, 120));
          assert.equal(searchInput.attrs['aria-expanded'], 'false');
          searchInput.value = 'report';
          await searchInput.dispatchAsync('input', { target: searchInput });
          await new Promise((r) => setTimeout(r, 120));
          await searchInput.dispatchAsync('keydown', { key: 'ArrowUp', preventDefault() {} });
          assert.equal(searchInput.attrs['aria-activedescendant'], 'st-suggestion-1');
          await searchInput.dispatchAsync('keydown', { key: 'Escape', preventDefault() {} });
          await searchInput.dispatchAsync('keydown', { key: 'Escape' });

          // 4. Out-of-order AbortController check: slow v1 followed by fast v2 must keep v2 active
          delayV1Resolve = true;
          const slowOpen = globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v1)}`);
          await new Promise((r) => setTimeout(r, 10));
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}`);
          await slowOpen.catch(() => {});
          assert.match(mount.textContent, /v2 \(актуальная\)/);

          // Desktop tree, reading mode, and mobile back must each expose one usable navigation path.
          const visibleGrid = () => findNode(mount, (n) => n.className.startsWith('st-catalog-grid'));
          const fileStrip = () => findNode(mount, (n) => n.className === 'st-bundle-strip');
          const buttonWithText = (t) => findNode(mount, (n) => n.tag === 'button' && n.textContent === t);
          assert.equal(fileStrip(), null, 'The tree already displays the files on desktop');
          await buttonWithText('⤢ Чтение').dispatchAsync('click');
          assert.ok(fileStrip(), 'Full-width reading exposes the file strip');
          mount.clientWidth = 360;
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}`);
          assert.match(visibleGrid().className, /is-single-pane/);
          assert.doesNotMatch(visibleGrid().className, /is-tree-collapsed/);
          assert.equal(buttonWithText('⤢ Чтение'), null);
          assert.ok(fileStrip());
          await buttonWithText('← Проводник').dispatchAsync('click');
          assert.doesNotMatch(visibleGrid().className, /is-mobile-detail|is-tree-collapsed/);
          assert.ok(findNode(mount, (n) => n.attrs.id === 'st-filter-toggle'));
          mount.clientWidth = 1280;
          await globalThis.RichiStorage.activate(`#storage?uri=${encodeURIComponent(v2)}`);
          assert.doesNotMatch(visibleGrid().className, /is-tree-collapsed/);
          assert.equal(fileStrip(), null);

          // 5. Tasks & Tags POST payloads (tag, reinstate) + 403 not_editing secret eviction + 0 listener leaks
          const tasksTabBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Задачи и теги'));
          await tasksTabBtn.dispatchAsync('click', {});
          assert.match(mount.textContent, /Восстановить \(reinstate\)/);
          assert.match(mount.textContent, /rev 1 \(отозвана\)/);

          const linkFilter = findNode(mount, (n) => n.attrs['aria-label'] === 'Поиск задачи для привязки');
          const linkForm = linkFilter.parentNode;
          await linkFilter.dispatchAsync('input', {target:{value:'no match'}});
          assert.match(linkForm.textContent, /Задач не найдено/);
          const linkButton = findNode(linkForm, (n) => n.tag === 'button' && n.attrs.type === 'submit');
          assert.ok('disabled' in linkButton.attrs || linkButton.disabled);
          await linkForm.dispatchAsync('submit', {preventDefault() {}});
          assert.equal(recordedPosts.filter((r) => r.path === '/api/artifacts/link').length, 0);
          await linkFilter.dispatchAsync('input', {target:{value:'other match'}});
          assert.equal(findNode(linkForm, (n) => n.tag === 'select').value, 'task:other');
          await linkForm.dispatchAsync('submit', {preventDefault() {}});
          const taskLink = recordedPosts.find((r) => r.path === '/api/artifacts/link');
          assert.equal(taskLink.body.project, 'other');
          assert.equal(taskLink.body.task, 'task:other');
          assert.equal(taskLink.body.target, v2);

          const reinstateBtn = findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Восстановить (reinstate)'));
          reinstateBtn.focus();
          await reinstateBtn.dispatchAsync('click', {});
          const reasonDialog = document.getElementById('st-reason-dialog');
          assert.equal(reasonDialog.open, true);
          assert.equal(document.activeElement.attrs.id, 'st-reason-input');
          await reasonDialog.dispatchAsync('cancel', { preventDefault() {} });
          assert.equal(document.activeElement, reinstateBtn);
          assert.equal(document.getElementById('st-reason-dialog'), null);
          await reinstateBtn.dispatchAsync('click', {});
          const reasonInp = findNode(mount, (n) => n.attrs.id === 'st-reason-input');
          reasonInp.value = 'Verified warmup parameters';
          await reasonInp.dispatchAsync('input', { target: reasonInp });
          assert.equal(globalThis.RichiStorage.hasUnsavedDraft(), true);
          const dialogForm = findNode(mount, (n) => n.tag === 'form' && n.className === 'st-dialog');
          await dialogForm.dispatchAsync('submit', { preventDefault() {} });

          const reinstatePost = recordedPosts.find((r) => r.path === '/api/artifacts/reinstate');
          assert.ok(reinstatePost, 'Reinstate form submit must POST /api/artifacts/reinstate');
          assert.equal(reinstatePost.body.expected_revision, 1);
          assert.equal(reinstatePost.body.expected_generation, 'gen-1');
          assert.equal(reinstatePost.body.reason, 'Verified warmup parameters');

          // Trigger 403 not_editing on tag delete -> clears sessionStorage secret and downgrades UI to read-only
          rejectEditNext = true;
          const delTagBtn = findNode(mount, (n) => n.tag === 'button' && n.attrs.title === 'Удалить тег #p95');
          await delTagBtn.dispatchAsync('click', {});
          assert.equal(secretTok, null, '403 not_editing must clear stale edit secret from sessionStorage');
          assert.match(mount.textContent, /Только чтение/);

          assertNoDuplicateListeners(mount);
        """)

    def test_diff_reentry_uses_project_and_keeps_manual_pair(self):
        self.run_storage_panel_script(r"""
        const baseFetch = globalThis.fetch;
        const requests = [];
        const heldSignals = [];
        let holdResponses = false, releaseResponses;
        const held = new Promise((resolve) => { releaseResponses = resolve; });
        const ok = (body) => ({ ok: true, status: 200, json: async () => body });
        globalThis.fetch = async (url, init) => {
          const { pathname, searchParams: q } = new URL(url, 'http://localhost');
          const project = q.get('project') || '';
          if (pathname === '/api/artifacts/content' && holdResponses) {
            heldSignals.push(init.signal);
            await held; // Simulates a transport that still delivers an aborted response.
            return ok({ binary:false, text:'Old preview from all projects' });
          }
          if (pathname !== '/api/artifacts/diff') return baseFetch(url, init);
          const cursor = q.get('after') || '';
          requests.push([project, q.get('before'), q.get('after_version'), cursor]);
          if (cursor && holdResponses) {
            heldSignals.push(init.signal);
            await held;
          }
          const reversed = q.get('before') === 'ra:222';
          return ok({
            artifact_id: 'bench', card_title: 'Index benchmark',
            before_uri: reversed ? v2 : v1, before_version: reversed ? 2 : 1,
            after_uri: reversed ? v1 : v2, after_version: reversed ? 1 : 2,
            files: cursor ? [] : [{path: 'metrics.json', change: 'changed', before: {}, after: {}}],
            uses: [{change: 'added', target_uri: v2, card_title: 'Workspace source title',
                    external_project: Boolean(project), source_path: cursor ? 'Old page from all projects' : 'report.md'}],
            has_more: !cursor, next_after: cursor ? null : 'next',
          });
        };
        const button = (label) => findNode(mount, n => n.tag === 'button' && n.textContent === label);
        const switchTab = async (label) => {
          await findNode(mount, n => n.attrs.role === 'tab' && n.textContent.startsWith(label)).dispatchAsync('click');
          await new Promise(setImmediate);
        };
        const projectSelect = () => document.getElementById('st-project-select');
        const changeProject = (project) => projectSelect().dispatchAsync('change', { target: {value: project} });
        const field = (side) => document.getElementById('st-diff-' + side);

        await RichiStorage.activate('#storage?tab=diff&project=search&before=ra%3A111&after=ra%3A222');
        assert.match(mount.textContent, /Внешний проект/);
        assert.doesNotMatch(mount.textContent, /Workspace source title/);
        const label = (side) => findNode(mount, n => n.tag === 'label' && n.attrs.for === 'st-diff-' + side).textContent;
        assert.match(label('before'), /Index benchmark — v1/);
        assert.match(label('after'), /Index benchmark — v2/);
        assert.deepEqual([field('before').value, field('after').value], ['ra:111', 'ra:222']);
        await button('⇄').dispatchAsync('click');
        assert.deepEqual([field('before').value, field('after').value], ['ra:222', 'ra:111']);
        assert.doesNotMatch(label('before'), /Index benchmark/);
        await findNode(mount, n => n.className === 'st-diff-controls').dispatchAsync('submit', {preventDefault() {}});
        await new Promise(setImmediate);
        assert.match(label('before'), /Index benchmark — v2/);
        assert.match(label('after'), /Index benchmark — v1/);
        await RichiStorage.activate('#storage?tab=diff');
        await RichiStorage.activate('#storage');
        requests.length = 0;
        await switchTab('Сравнение');
        await button('Ввести ссылки').dispatchAsync('click');
        await field('before').dispatchAsync('input', {target: {value: 'ra:111'}});
        await field('after').dispatchAsync('input', {target: {value: 'ra:222'}});
        await findNode(mount, n => n.className === 'st-diff-controls').dispatchAsync('submit', {preventDefault() {}});
        await new Promise(setImmediate);
        assert.match(mount.textContent, /Workspace source title/);
        await switchTab('Проводник');
        await switchTab('Сравнение');
        const manualRequests = () => requests.filter(row => row[1] === 'ra:111');
        assert.equal(manualRequests().length, 1, 'Same project can reuse its completed comparison');

        holdResponses = true;
        const preview = findNode(mount, n => n.attrs['aria-label'] === 'Сравнить содержимое файла metrics.json').dispatchAsync('click');
        const continuation = button('Показать ещё').dispatchAsync('click');
        assert.equal(heldSignals.length, 3);
        holdResponses = false;
        await switchTab('Проводник');
        await changeProject('search');
        await switchTab('Сравнение');
        assert.ok(heldSignals.every(signal => signal.aborted));
        releaseResponses();
        await Promise.all([preview, continuation]);
        assert.deepEqual([field('before').value, field('after').value], ['ra:111', 'ra:222']);
        assert.ok(button('Показать ещё'), 'New project starts on its first page');
        assert.equal(document.getElementById('st-diff-preview'), null);
        assert.match(mount.textContent, /Внешний проект/);
        assert.doesNotMatch(mount.textContent, /Workspace source title|Old (page|preview) from all projects/);
        await switchTab('Проводник');
        await changeProject('');
        await switchTab('Сравнение');
        assert.match(mount.textContent, /Workspace source title/);
        assert.deepEqual(manualRequests(), [
          ['', 'ra:111', 'ra:222', ''], ['', 'ra:111', 'ra:222', 'next'],
          ['search', 'ra:111', 'ra:222', ''], ['', 'ra:111', 'ra:222', ''],
        ]);
        """)

    def test_tree_card_opens_its_group_version_and_respects_explicit_choices(self):
        self.run_storage_panel_script(r"""
        const baseFetch = globalThis.fetch;
        let firstProducer = false;
        globalThis.fetch = async (url, init) => {
          const response = await baseFetch(url, init);
          const { pathname, searchParams: q } = new URL(url, 'http://localhost');
          if (pathname !== '/api/storage/tree') return response;
          const tree = await response.json();
          const [first, second] = tree.cards[0].versions;
          if (firstProducer) first.tasks.push({task_id: 'task:a', task_title: 'Task Alice', role: 'produced'});
          first.matched_in_scope = q.get('role') === 'used';
          second.matched_in_scope = !first.matched_in_scope;
          return { ...response, json: async () => tree };
        };
        const groupCard = (title) => {
          const head = findNode(mount, n => n.className === 'st-tree-section-head' && n.textContent.includes(title));
          assert.ok(head, title);
          const rows = head.parentNode.childNodes;
          return findNode(rows[rows.indexOf(head) + 1], n => n.className === 'st-tree-main');
        };
        const currentUri = () => new URLSearchParams(location.hash.split('?')[1]).get('uri');
        const openGroup = async (title, version, uri) => {
          const button = groupCard(title);
          assert.ok(button.textContent.includes('Открыть v' + version));
          await button.dispatchAsync('click');
          assert.equal(currentUri(), uri);
        };
        await RichiStorage.activate('#storage');
        await openGroup('Общее', 1, v1);
        await openGroup('task:regression', 2, v2);
        firstProducer = true;
        await RichiStorage.activate('#storage?project=search');
        await openGroup('Task Alice', 1, v1);
        await openGroup('task:regression', 2, v2);
        const firstGroup = groupCard('Task Alice').parentNode;
        const rows = firstGroup.parentNode.childNodes;
        const nextGroup = rows.findIndex((n, i) => i > rows.indexOf(firstGroup) && n.className === 'st-tree-section-head');
        const explicitRows = rows.slice(rows.indexOf(firstGroup) + 1, nextGroup < 0 ? undefined : nextGroup);
        const otherVersion = explicitRows.map(row => findNode(row, n => n.className === 'st-tree-main' &&
          n.textContent.includes('v2'))).find(Boolean);
        assert.ok(otherVersion, 'v2 remains available explicitly within the v1 creator group');
        await otherVersion.dispatchAsync('click');
        assert.equal(currentUri(), v2);
        await findNode(mount, n => n.tag === 'button' && n.textContent === 'По задачам').dispatchAsync('click');
        const flatCard = () => findNode(mount, n => n.className === 'st-tree-main' && n.textContent.includes('Замеры'));
        await flatCard().dispatchAsync('click');
        assert.equal(currentUri(), v2, 'Ungrouped header opens latest version');
        mount.clientWidth = 360;
        await RichiStorage.activate('#storage?project=search&task=task%3Aregression&role=used');
        const chip = findNode(mount, n => n.className === 'st-facet-chip' && n.attrs.title === 'Сбросить фильтр задачи');
        assert.match(chip.textContent, /Задача: Check regression/);
        await flatCard().dispatchAsync('click');
        assert.equal(currentUri(), v1, 'Explicit used filter selects its historical match');
        await RichiStorage.activate('#storage?project=search&task=task%3Aunknown');
        const unknownChip = findNode(mount, n => n.className === 'st-facet-chip' && n.attrs.title === 'Сбросить фильтр задачи');
        assert.match(unknownChip.textContent, /Задача: task:unknown/);
        """)

    def test_cold_diff_preview_resumes_after_retry_in_manual_order(self):
        self.run_storage_panel_script(r"""
          const requested = new URLSearchParams({tab:'diff',project:'search',task:'audit',input:'manual',
            before:'ra:222',after:'ra:111',preview:'metrics.json',source:'bench',via:'report.md'});
          await RichiStorage.activate('#storage?' + requested);
          const btn = text => findNode(mount,n=>n.tag==='button' && n.textContent===text);
          assert.ok(btn('Повторить загрузку'));
          await btn('Повторить загрузку').dispatchAsync('click');
          const field = side=>document.getElementById('st-diff-'+side);
          assert.deepEqual([field('before').tag,field('before').value,field('after').value],['input','ra:222','ra:111']);
          const preview = document.getElementById('st-diff-preview');
          const labels = ['До · v2', 'После · v1'];
          for (const [i,text] of [newText,oldText].entries()) {
            const heading = findNode(preview,n=>n.tag==='h4' && n.textContent===labels[i]);
            assert.equal(findNode(heading.parentNode,n=>n.tag==='pre').textContent,text);
          }
        """)

    def test_cold_diff_validates_source_pairs_after_the_last_page(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, pages = [], content = [];
          const ok = data => ({ok:true,json:async()=>data});
          globalThis.fetch = async (url, init) => {
            const u = new URL(url,'http://localhost'), q = u.searchParams;
            if (u.pathname === '/api/artifacts/content') content.push(q.get('uri'));
            if (u.pathname !== '/api/artifacts/diff') return fallback(url,init);
            const cursor = q.get('after');
            pages.push(cursor);
            return ok({artifact_id:'report',before_uri:reportV1,after_uri:reportV2,
              files:cursor ? [] : [{path:'metrics.json',change:'changed'}],
              uses:(cursor ? [3] : [1,2]).map(i=>({artifact_id:'bench',path:'metrics.json',source_path:'out.md',
                target_uri:v1 + '/' + i,change:i === 1 ? 'removed' : 'added',version:i})),
              has_more:!cursor,next_after:cursor ? null : 'more'});
          };
          const route = '#storage?tab=diff&before=ra%3A111&after=ra%3A222&preview=metrics.json';
          await RichiStorage.activate(route);
          assert.deepEqual(pages,[null]);
          assert.deepEqual(content,[reportV1+'/metrics.json',reportV2+'/metrics.json']);
          pages.length = content.length = 0;
          await RichiStorage.activate(route+'&source=bench&via=out.md');
          assert.deepEqual(pages,[null,'more']);
          assert.deepEqual(content,[]);
          assert.match(document.getElementById('st-diff-preview').textContent,/изменение недоступно/);
        """)

    def test_diff_source_opens_the_exact_file_from_the_lineage_view(self):
        self.run_storage_panel_script(r"""
        const tab = label => findNode(mount, n => n.attrs.role === 'tab' && n.textContent.startsWith(label));
        await RichiStorage.activate('#storage?project=search');
        await tab('Развилки и связи').dispatchAsync('click');
        const originalGraph = location.hash;
        await findNode(mount, n => n.tag === 'button' && n.textContent.startsWith('Сравнить v1')).dispatchAsync('click');
        await new Promise(resolve => setImmediate(resolve));
        const source = findNode(mount, n => n.className === 'st-prov-chip' && n.textContent.includes('metrics.json'));
        await source.dispatchAsync('click');
        await new Promise(resolve => setImmediate(resolve));
        const route = new URLSearchParams(location.hash.split('?')[1]);
        assert.equal(route.get('uri'), v1);
        assert.equal(route.get('project'), 'search');
        assert.equal(route.get('file'), 'metrics.json');
        assert.equal(tab('Просмотр файла').attrs['aria-selected'], 'true');
        assert.match(mount.textContent, /9007199254740992/);
        await RichiStorage.activate(originalGraph);
        assert.equal(tab('Развилки и связи').attrs['aria-selected'], 'true');
        assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'), v2);
        """)

    def test_file_preview_distinguishes_unreadable_responses_from_empty_files(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, route = '#storage?project=search&uri=' + encodeURIComponent(v2);
          let payload, copied;
          Object.defineProperty(globalThis, 'navigator', {configurable:true, value:{
            clipboard:{writeText:async text => { copied = text; }},
          }});
          globalThis.fetch = async (url, init) => {
            if (new URL(url, 'http://localhost').pathname === '/api/artifacts/content') {
              if (payload === 'offline') throw new TypeError('Failed to fetch');
              return {ok:true, status:200, json:async () => JSON.parse(payload)};
            }
            return fallback(url, init);
          };
          const viewer = () => findNode(mount, n => n.className === 'st-viewer-card');
          const copy = () => findNode(viewer(), n => n.tag === 'button' && n.textContent === 'Копировать');
          payload = 'offline';
          await RichiStorage.activate(route);
          assert.match(viewer().textContent, /Не удалось связаться с сервером карты.*«Обновить»/);
          assert.equal(copy(), null);
          payload = JSON.stringify({binary:false, text:'back online'});
          await RichiStorage.refresh();
          assert.ok(copy());
          await copy().dispatchAsync('click');
          assert.equal(copied,'back online');
          for (payload of ['{"text":', 'null', 'service unavailable', '{}', '{"binary":false}']) {
            await RichiStorage.activate(route);
            assert.match(viewer().textContent, /Ошибка чтения/);
            assert.equal(copy(), null);
          }
          for (const text of ['', ' \t\n', 'exact recovered bytes']) {
            payload = JSON.stringify({binary:false, text, size_bytes:text.length});
            await RichiStorage.activate(route);
            assert.doesNotMatch(viewer().textContent, /Ошибка чтения/);
            assert.ok(copy());
            await copy().dispatchAsync('click');
            assert.equal(copied, text);
          }
          payload = '{}';
          await RichiStorage.activate('#storage?tab=diff&before=ra%3A111&after=ra%3A222&preview=metrics.json');
          const comparison = document.getElementById('st-diff-preview');
          assert.match(comparison.textContent, /отсутствуют данные файла/);
          assert.doesNotMatch(comparison.textContent, /Файл отсутствует/);
        """)

    def test_agent_prompt_uses_verified_file_bytes(self):
        self.run_storage_panel_script(r"""
          secretTok = null;
          let copied, binary = false, unavailable = false;
          Object.defineProperty(globalThis, 'navigator', { configurable: true, value: {
            clipboard: { writeText: async value => { copied = value; } },
          } });
          const previous = fetch;
          globalThis.fetch = async (url, init) => {
            const u = new URL(url, 'http://localhost'), section = u.searchParams.get('section');
            if (u.pathname === '/api/artifacts/show' && !section) {
              const file = { path: 'analysis.sql', size_bytes: 10, uri: v2 + '/analysis.sql',
                mime: 'application/octet-stream' };
              return { ok: true, json: async () => ({ artifact_id: 'bench', version: 2, version_uri: v2,
                entry_path: file.path, files: [file], card: { title: 'Query', projects: ['search'] } }) };
            }
            if (u.pathname === '/api/artifacts/content') {
              if (unavailable) return { ok: false, status: 503, json: async () => ({error:'Temporarily unavailable'}) };
              return { ok: true, json: async () => ({ text: binary ? null : 'SELECT 42;', binary, size_bytes: 10 }) };
            }
            return previous(url, init);
          };
          const route = '#storage?project=search&uri=' + encodeURIComponent(v2);
          const prompt = () => findNode(mount, n => n.tag === 'button' && n.textContent === 'Промпт');
          await RichiStorage.activate(route);
          assert.match(mount.textContent, /SELECT 42;/);
          const copyRef = label => findNode(mount, n => n.tag === 'button' && n.textContent === label).dispatchAsync('click');
          await copyRef('URI версии');
          assert.equal(copied, v2);
          await copyRef('URI файла');
          assert.equal(copied, v2 + '/analysis.sql');
          await prompt().dispatchAsync('click');
          assert.match(copied, /artifact cat .*analysis\.sql/);
          binary = true;
          await RichiStorage.activate(route);
          await prompt().dispatchAsync('click');
          assert.match(copied, /artifact export .*analysis\.sql/);
          unavailable = true;
          await RichiStorage.activate(route);
          await prompt().dispatchAsync('click');
          assert.match(copied, /Проверь и прочитай файл/);
          assert.match(copied, /artifact cat .*analysis\.sql/);
          assert.doesNotMatch(copied, /проверенный|artifact export/);
        """)

    def test_shared_task_requires_a_project_before_linking_the_version(self):
        self.run_storage_panel_script(r"""
        const fallback = globalThis.fetch;
        globalThis.fetch = async (url, init) => {
          const response = await fallback(url, init);
          if (new URL(url, 'http://localhost').pathname !== '/api/storage/overview') return response;
          const overview = await response.json();
          return {...response, json:async () => ({...overview, tasks:[
            {id:'shared',title:'Shared task',projects:['search','other']},
          ]})};
        };
        const chooser = () => findNode(mount, n => n.attrs['aria-label'] === 'Проект для привязки');
        const submit = () => findNode(mount, n => n.tag === 'button' && n.textContent.startsWith('Привязать как'));
        const posts = () => recordedPosts.filter(p => p.path === '/api/artifacts/link');
        for (const project of ['', 'search']) {
          await RichiStorage.activate('#storage?uri=' + encodeURIComponent(v2) + '&project=' + project);
          await findNode(mount, n => n.attrs.role === 'tab' && n.textContent.startsWith('Задачи и теги')).dispatchAsync('click');
          if (!project) {
            assert.ok(chooser());
            assert.equal(submit().disabled, true);
            await submit().parentNode.dispatchAsync('submit', {preventDefault(){}});
            assert.equal(posts().length, 0);
            await chooser().dispatchAsync('change', {target:{value:'other'}});
          } else {
            assert.equal(chooser(), null);
          }
          assert.equal(submit().disabled, false);
          await submit().parentNode.dispatchAsync('submit', {preventDefault(){}});
          assert.deepEqual(posts().at(-1).body, {target:v2, project:project || 'other', task:'shared', role:'used'});
        }
        """)

    def test_saving_a_tag_preserves_the_next_draft(self):
        self.run_storage_panel_script(r"""
          const previous = fetch;
          let release;
          globalThis.fetch = async (url, init) => {
            if (url === '/api/artifacts/tag' && init.method === 'POST') {
              await new Promise(resolve => { release = resolve; });
            }
            return previous(url, init);
          };
          const button = label => findNode(mount, n => n.tag === 'button' && n.textContent.includes(label));
          const field = () => findNode(mount, n => n.tag === 'input' && n.attrs.placeholder?.includes('Новый тег'));
          await RichiStorage.activate('#storage?project=search&uri=' + encodeURIComponent(v2));
          await button('Задачи и теги').dispatchAsync('click');
          await field().dispatchAsync('input', {target: {value: 'first'}});
          await field().parentNode.dispatchAsync('submit', {preventDefault() {}});
          assert.equal(typeof release, 'function');
          await field().dispatchAsync('input', {target: {value: 'second'}});
          release();
          await new Promise(resolve => setImmediate(resolve));
          assert.ok(RichiStorage.hasUnsavedDraft());
          assert.equal(field().value, 'second');
          assert.deepEqual(recordedPosts.filter(x => x.path === '/api/artifacts/tag').map(x => x.body.add), [['first']]);
        """)

    def test_file_suggestion_opens_preview_and_tag_suggestion_applies_filter(self):
        self.run_storage_panel_script(r"""
        const baseFetch = globalThis.fetch;
        globalThis.fetch = async (url, init) => {
          const { pathname, searchParams } = new URL(url, 'http://localhost');
          if (pathname === '/api/artifacts/suggest' && searchParams.get('prefix') === 'p95') {
            return {ok: true, status: 200, json: async () => ({suggestions: [{kind: 'tag', label: 'p95'}]})};
          }
          return baseFetch(url, init);
        };
        const tab = label => findNode(mount, n => n.attrs.role === 'tab' && n.textContent.startsWith(label));
        const chooseSuggestion = async (query, label) => {
          await document.getElementById('st-search-input').dispatchAsync('input', {target: {value: query}});
          await new Promise(resolve => setTimeout(resolve, 150));
          const option = findNode(mount, n => n.attrs.role === 'option' && n.textContent.includes(label));
          assert.ok(option, label);
          await option.dispatchAsync('click');
        };
        await RichiStorage.activate('#storage');
        await tab('Задачи и теги').dispatchAsync('click');
        await chooseSuggestion('report.html', 'report.html');
        assert.equal(tab('Просмотр файла').attrs['aria-selected'], 'true');
        assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('file'), 'report.html');
        assert.match(findNode(mount, n => n.tag === 'iframe').srcdoc, /Отчёт HTML/);
        await tab('Задачи и теги').dispatchAsync('click');
        const leaf = findNode(mount, n => n.className === 'st-tree-main is-leaf' && n.attrs.title?.includes('report.html'));
        await leaf.dispatchAsync('click');
        assert.match(findNode(mount, n => n.tag === 'iframe').srcdoc, /Отчёт HTML/);
        await tab('Задачи и теги').dispatchAsync('click');
        await chooseSuggestion('#p95', 'p95');
        assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('tag'), 'p95');
        assert.equal(tab('Задачи и теги').attrs['aria-selected'], 'true');
        """)

    def test_file_suggestions_distinguish_directories_and_keep_keyboard_choice_in_view(self):
        self.run_storage_panel_script(r"""
          const base = fetch;
          const paths = ['north/summary.csv', 'south/summary.csv'];
          globalThis.fetch = async (url, init) => new URL(url, 'http://localhost').pathname === '/api/artifacts/suggest'
            ? {ok: true, json: async () => ({suggestions: paths.map(path => ({
                kind: 'file', label: 'summary.csv', path, title: 'Regions', version: 2,
                artifact_id: 'bench', file_uri: v2 + '/' + path, matched_version_uri: v2,
              }))})}
            : base(url, init);
          await RichiStorage.activate('#storage');
          const input = document.getElementById('st-search-input');
          await input.dispatchAsync('input', {target: {value: 'summary.csv'}});
          await new Promise(resolve => setTimeout(resolve, 150));
          const list = document.getElementById('st-search-options');
          const options = list.childNodes;
          assert.deepEqual(options.map(row => findNode(row, node => node.tag === 'strong').textContent), paths);
          list.scrollTop = 0;
          list.clientHeight = 75;
          options.forEach((row, index) => { row.offsetTop = 60 * index; row.offsetHeight = 60; });
          const press = key => input.dispatchAsync('keydown', {key, preventDefault() {}});
          await press('ArrowUp');
          assert.equal(input.attrs['aria-activedescendant'], options[1].attrs.id);
          assert.equal(list.scrollTop, 45);
          await press('ArrowDown');
          assert.equal(input.attrs['aria-activedescendant'], options[0].attrs.id);
          assert.equal(list.scrollTop, 0);
        """)

    def test_file_provenance_preserves_content_and_independent_cursors(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, calls = [];
          const btn = (label) => findNode(mount, (n) => n.tag === 'button' && n.attrs['aria-label'] === label);
          const disclosure = () => findNode(mount, (n) => n.className === 'st-file-links');
          const chip = (title) => findNode(mount, (n) => n.className === 'st-prov-chip' && n.textContent.includes(title));
          const show = () => RichiStorage.activate('#storage?project=search&uri=' + encodeURIComponent(v2));
          const failed = { ok: false, status: 503, json: async () => ({ code: 'busy', error: 'Busy' }) };
          let count = 0, failFirst = false, failAfter = false, hold, release;
          globalThis.fetch = async (url, init) => {
            const u = new URL(url, 'http://localhost'), s = u.searchParams;
            const section = s.get('section'), after = s.get('after');
            if (!['outgoing', 'incoming'].includes(section) || !s.get('uri').endsWith('metrics.json')) return fallback(url, init);
            assert.equal(s.get('project'), 'search');
            assert.equal(s.get('limit'), '100');
            calls.push([section, after]);
            if (section === 'incoming' && !after && failFirst) { failFirst = false; return failed; }
            if (section === 'outgoing' && after && failAfter) { failAfter = false; return failed; }
            if (after) assert.equal(after, section + '100');
            if (hold && after) await hold;
            const total = section === 'incoming' && count === 1 ? 0 : count;
            const rows = Array.from({length: after ? Math.max(0, total - 100) : Math.min(total, 100)}, (_, i) => ({
              card_title: section + (after ? 100 + i : i), version: 2, path: 'report.html',
              target_uri: v2 + '/report.html', source_uri: v2 + '/report.html',
            }));
            const more = total > 100 && !after;
            return {ok:true, json:async () => ({[section]: rows, has_more: more, next_after: more ? section + '100' : null})};
          };
          await show();
          assert.equal(disclosure(), null);
          assert.equal(chip(''), null);
          count = 1;
          await show();
          assert.equal(disclosure(), null);
          assert.ok(chip('outgoing0'));
          count = 101; failFirst = true; failAfter = true;
          await show();
          assert.match(mount.textContent, /"p95": 7.9/);
          assert.match(disclosure().textContent, /загружено 100/);
          assert.ok(chip('outgoing99'));
          let start = calls.length;
          await btn('Повторить: Цитируется в').dispatchAsync('click');
          assert.deepEqual(calls.slice(start), [['incoming', null]]);
          assert.ok(chip('incoming99'));
          start = calls.length;
          await btn('Показать ещё: Источники').dispatchAsync('click');
          assert.ok(chip('outgoing99'));
          assert.match(mount.textContent, /Источники: Busy/);
          assert.match(mount.textContent, /"p95": 7.9/);
          await btn('Повторить: Источники').dispatchAsync('click');
          assert.deepEqual(calls.slice(start), [['outgoing', 'outgoing100'], ['outgoing', 'outgoing100']]);
          await btn('Показать ещё: Цитируется в').dispatchAsync('click');
          assert.match(disclosure().textContent, /всего 202/);
          assert.ok(chip('incoming100'));
          // A button opens the linked file, even when it is a non-entry file.
          await chip('outgoing100').dispatchAsync('click');
          assert.ok(findNode(mount, (n) => n.tag === 'iframe'));
          await show();
          hold = new Promise((resolve) => { release = resolve; });
          const late = btn('Показать ещё: Источники').dispatchAsync('click');
          const select = findNode(mount, (n) => n.className === 'st-file-switcher');
          await select.dispatchAsync('change', { target: {value:'report.html'} });
          release(); await late;
          assert.equal(disclosure(), null);
          assert.ok(findNode(mount, (n) => n.tag === 'iframe'));
        """)

    def test_task_pages_restore_only_latest_confirmed_project_revision(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, calls = [];
          const byText = (t) => findNode(mount, (n) => n.tag === 'button' && n.textContent === t);
          const byLabel = (t) => findNode(mount, (n) => n.tag === 'button' && n.attrs['aria-label'] === t);
          const restore = () => byText('Восстановить (reinstate)');
          const failed = {ok:false, status:503, json:async () => ({code:'busy',error:'Busy'})};
          let generation = 'gen-1', failActive = true, failHistory = true, invalid = false, badResponse = false;
          const attempts = [];
          let hold, release;
          globalThis.fetch = async (url, init) => {
            const u = new URL(url, 'http://localhost'), s = u.searchParams, sec = s.get('section');
            if (u.pathname === '/api/artifacts/reinstate') {
              attempts.push(JSON.parse(init.body));
              if (attempts.length === 1) {
                generation = 'gen-4';
                return {ok:false,status:409,json:async()=>({code:'revision_conflict',current_revision:9})};
              }
              return {ok:false,status:403,json:async()=>({code:'not_editing',error:'Key expired'})};
            }
            if (!['tasks', 'task-history'].includes(sec)) return fallback(url, init);
            const project = s.get('project') || '', after = s.get('after');
            calls.push([sec, project, after]);
            assert.equal(s.get('limit'), '200');
            const cursor = sec + '/' + project;
            if (after) assert.equal(after, cursor);
            if (after && hold) await hold;
            if (sec === 'tasks' && !after && failActive) { failActive = false; return failed; }
            if (sec === 'task-history' && project === 'search' && after && failHistory) { failHistory = false; return failed; }
            if (invalid && after) {
              invalid = false; generation = 'gen-2';
              return {ok:false,status:400,json:async()=>({code:'invalid_cursor',error:'New store generation'})};
            }
            if (badResponse && after) { badResponse = false; generation = 'gen-3'; }
            const row = {project_id: project, task_id: 'task:rev', role:'used', state:'revoked', task_title:'Rev candidate'};
            let rows;
            if (sec === 'tasks') rows = after ? [{project_id:'search', task_id:'task:z', role:'used', revision:null}]
              : [{project_id:'search', task_id:'task:a', role:'produced', revision:null}];
            else if (project === 'search') rows = after ? [{...row, revision: ({'gen-1':3, 'gen-4':9})[generation] || 7, at:'2025-01-01'}]
              : [{...row, revision:1, at:'2026-01-01'}];
            else rows = [{...row, task_id:'task:other-' + Boolean(after), revision:0, state:'active'}];
            return {ok:true,json:async()=>({[sec]:rows,generation,has_more:!after,next_after:after ? null : cursor})};
          };
          await RichiStorage.activate('#storage?uri=' + encodeURIComponent(v2));
          await byText('Задачи и теги').dispatchAsync('click');
          assert.ok(byLabel('Повторить: Связи с задачами'));
          assert.doesNotMatch(mount.textContent, /Активных связей с задачами у этой версии нет/);
          assert.equal(restore(), null);
          await byLabel('Повторить: Связи с задачами').dispatchAsync('click');
          await byLabel('Показать ещё: Связи с задачами').dispatchAsync('click');
          assert.ok(byText('Отозвать (unlink)').disabled);
          await byLabel('Показать ещё: Журнал · search').dispatchAsync('click');
          assert.ok(byLabel('Повторить: Журнал · search'));
          assert.match(mount.textContent, /Rev candidate/);
          assert.equal(restore(), null);
          await byLabel('Показать ещё: Журнал · other').dispatchAsync('click');
          await byLabel('Повторить: Журнал · search').dispatchAsync('click');
          assert.match(mount.textContent, /отозвана \(rev 3\)/);
          assert.ok(restore());
          await byText('Задачи и теги').dispatchAsync('click');
          for (const change of ['invalid_cursor','different_generation']) {
            invalid = change === 'invalid_cursor';
            badResponse = !invalid;
            const start = calls.length;
            await byLabel('Показать ещё: Журнал · search').dispatchAsync('click');
            assert.deepEqual(calls.slice(start), [
              ['task-history','search','task-history/search'],['tasks','',null],
              ['task-history','search',null],['task-history','other',null]]);
            assert.equal(restore(), null);
          }
          await byLabel('Показать ещё: Связи с задачами').dispatchAsync('click');
          await byLabel('Показать ещё: Журнал · search').dispatchAsync('click');
          await restore().dispatchAsync('click');
          assert.match(document.getElementById('st-reason-dialog').textContent, /rev 7/);
          const form = findNode(mount, (n) => n.tag === 'form' && n.className === 'st-dialog');
          await document.getElementById('st-reason-input').dispatchAsync('input', {target:{value:'Reviewed'}});
          await form.dispatchAsync('submit', {preventDefault() {}});
          assert.deepEqual([attempts[0].expected_revision, attempts[0].expected_generation], [7, 'gen-3']);
          assert.match(document.getElementById('st-reason-dialog').textContent, /Текущая ревизия 9/);
          assert.equal(byText('Записать ревизию').disabled, false);
          await form.dispatchAsync('submit', {preventDefault() {}});
          assert.deepEqual([attempts[1].expected_revision, attempts[1].expected_generation], [9, 'gen-4']);
          assert.equal(byText('Записать ревизию').disabled, true);
          await form.dispatchAsync('submit', {preventDefault() {}});
          assert.equal(attempts.length, 2);
          await byText('Отмена').dispatchAsync('click');
          hold = new Promise((resolve) => { release = resolve; });
          const late = byLabel('Показать ещё: Журнал · other').dispatchAsync('click');
          await RichiStorage.activate('#storage?project=search&uri=' + encodeURIComponent(v1));
          release(); await late;
          await byText('Задачи и теги').dispatchAsync('click');
          assert.equal(byLabel('Показать ещё: Журнал · other'), null);
          assert.doesNotMatch(mount.textContent, /task:other-true/);
        """)

    def test_map_html_cold_start_defer_order_activates_storage_and_keeps_data_note(self):
        """Open #storage in document order and with the panel arriving after map boot."""
        sources = re.findall(r'<script defer src="([^"]+)"></script>', MAP_HTML.read_text(encoding="utf-8"))
        self.assertIn("/storage-panel.js", sources)
        self.assertIn("/assets/scenarios.js", sources)
        self.assertEqual(sources[-1], "/assets/boot.js")
        paths = [serve.BASE / src.lstrip("/").replace("assets/", "map_assets/", 1) for src in sources]
        script = r"""
        const assert = require('node:assert/strict');
        const fs = require('node:fs');
        const vm = require('node:vm');

        class FakeClassList {
          constructor(owner) { this.owner = owner; this.set = new Set(); }
          add(...cls) { for (const c of cls) this.set.add(c); this._sync(); }
          remove(...cls) { for (const c of cls) this.set.delete(c); this._sync(); }
          toggle(c, force) {
            const next = force === undefined ? !this.set.has(c) : Boolean(force);
            if (next) this.set.add(c); else this.set.delete(c);
            this._sync();
            return next;
          }
          contains(c) { return this.set.has(c); }
          _sync() { this.owner.className = Array.from(this.set).join(' '); }
        }

        class FakeEl {
          constructor(tag, id = '') {
            this.tag = tag;
            this.tagName = tag.toUpperCase();
            this.id = id;
            this.parentNode = null;
            this.childNodes = [];
            this.attrs = id ? { id } : {};
            this.dataset = {};
            this.style = { props: {}, setProperty(k, v) { this.props[k] = String(v); }, removeProperty(k) { delete this.props[k]; } };
            this.className = '';
            this.classList = new FakeClassList(this);
            this.hidden = false;
            this.disabled = false;
            this.checked = false;
            this.clientWidth = 1280;
            this.clientHeight = 800;
            this.listeners = {};
            this._val = '';
          }
          get children() { return this.childNodes.filter(node => node.tag !== '#text'); }
          get value() { return this._val; }
          set value(v) { this._val = String(v ?? ''); }
          get textContent() {
            if (this.tag === '#text') return this.nodeValue || '';
            return this.childNodes.map((c) => c.textContent).join('');
          }
          set textContent(v) {
            this.childNodes = [];
            if (v !== '' && v !== null && v !== undefined) {
              const t = new FakeEl('#text');
              t.nodeValue = String(v);
              this.appendChild(t);
            }
          }
          set innerHTML(_v) { this.childNodes = []; }
          get innerHTML() { return ''; }
          replaceChildren(...nodes) {
            this.childNodes = [];
            this.append(...nodes);
          }
          append(...nodes) {
            for (const n of nodes) {
              if (typeof n === 'string') {
                const t = new FakeEl('#text');
                t.nodeValue = n;
                this.appendChild(t);
              } else if (n) {
                this.appendChild(n);
              }
            }
          }
          appendChild(n) {
            if (n.parentNode) n.parentNode.removeChild(n);
            n.parentNode = this;
            this.childNodes.push(n);
            return n;
          }
          insertBefore(n, ref) {
            if (n.parentNode) n.parentNode.removeChild(n);
            n.parentNode = this;
            const i = ref ? this.childNodes.indexOf(ref) : -1;
            if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n);
            return n;
          }
          removeChild(n) {
            const i = this.childNodes.indexOf(n);
            if (i >= 0) { this.childNodes.splice(i, 1); n.parentNode = null; }
            return n;
          }
          replaceChild(next, old) {
            const i = this.childNodes.indexOf(old);
            if (next.parentNode) next.parentNode.removeChild(next);
            next.parentNode = this;
            old.parentNode = null;
            this.childNodes[i] = next;
            return old;
          }
          setAttribute(k, v) { this.attrs[k] = String(v); }
          getAttribute(k) { return this.attrs[k] ?? null; }
          removeAttribute(k) { delete this.attrs[k]; }
          addEventListener(e, fn, opts) {
            if (!this.listeners[e]) this.listeners[e] = [];
            this.listeners[e].push({ fn, once: Boolean(opts && opts.once) });
          }
          removeEventListener(e, fn) {
            if (!this.listeners[e]) return;
            this.listeners[e] = this.listeners[e].filter((x) => x.fn !== fn);
          }
          dispatch(e, ev = {}) {
            const list = [...(this.listeners[e] || [])];
            if (this.listeners[e]) this.listeners[e] = this.listeners[e].filter((x) => !x.once);
            for (const item of list) item.fn(ev);
          }
          querySelector() { return null; }
          querySelectorAll() { return []; }
          closest() { return null; }
          getBoundingClientRect() { return { left: 0, top: 0, width: 1280, height: 800 }; }
          getContext() {
            return new Proxy({}, { get: () => () => ({ width: 40 }) });
          }
        }

        const elements = new Map();
        const getOrCreate = (id, tag = 'div') => {
          if (!elements.has(id)) elements.set(id, new FakeEl(tag, id));
          return elements.get(id);
        };
        getOrCreate('canvas', 'canvas');
        getOrCreate('storage-panel', 'section').hidden = true;
        getOrCreate('data-note', 'span');
        getOrCreate('view-hint', 'span');

        const winListeners = {};
        globalThis.window = globalThis;
        globalThis.addEventListener = (e, fn, opts) => {
          if (!winListeners[e]) winListeners[e] = [];
          winListeners[e].push({ fn, once: Boolean(opts && opts.once) });
        };
        globalThis.removeEventListener = (e, fn) => {
          if (!winListeners[e]) return;
          winListeners[e] = winListeners[e].filter((x) => x.fn !== fn);
        };
        globalThis.dispatchEvent = (ev) => {
          const type = ev.type;
          const list = [...(winListeners[type] || [])];
          if (winListeners[type]) winListeners[type] = winListeners[type].filter((x) => !x.once);
          for (const item of list) item.fn(ev);
        };
        globalThis.CustomEvent = class { constructor(type) { this.type = type; } };
        globalThis.HashChangeEvent = class { constructor(type) { this.type = type; } };
        globalThis.ResizeObserver = class { observe() {} disconnect() {} };
        globalThis.Option = class extends FakeEl {
          constructor(text = '', val = '') { super('option'); this.textContent = text; this.value = val; }
        };
        const realSetTimeout = globalThis.setTimeout;
        globalThis.setInterval = () => 1;
        globalThis.clearInterval = () => {};
        globalThis.setTimeout = (fn, ms) => (ms > 200 ? 1 : realSetTimeout(fn, ms));
        globalThis.clearTimeout = () => {};
        globalThis.requestAnimationFrame = () => 1;
        globalThis.cancelAnimationFrame = () => {};
        globalThis.devicePixelRatio = 1;
        globalThis.innerWidth = 1280;
        globalThis.innerHeight = 800;

        const docBody = new FakeEl('body');
        globalThis.document = {
          readyState: 'loading',
          body: docBody,
          documentElement: new FakeEl('html'),
          createElement: (t) => new FakeEl(t),
          createTextNode: (txt) => { const n = new FakeEl('#text'); n.nodeValue = String(txt); return n; },
          getElementById: (id) => getOrCreate(id),
          querySelector: selector => selector === '[data-notification-center]' ? null : new FakeEl('div'),
          querySelectorAll: () => [],
          addEventListener: (e, fn, opts) => docBody.addEventListener(e, fn, opts),
        };
        globalThis.location = { hash: '#storage?tab=admin', pathname: '/', search: '', href: 'http://127.0.0.1/#storage?tab=admin' };
        globalThis.history = { state: null, pushState: (st, _t, h) => { history.state = st; location.hash = h; }, replaceState: (st, _t, h) => { history.state = st; location.hash = h; } };
        globalThis.localStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };
        globalThis.sessionStorage = { getItem: () => null, setItem: () => {}, removeItem: () => {} };

        let overviewCalls = 0, releaseGraph;
        const graphGate = new Promise(resolve => { releaseGraph = resolve; });
        globalThis.fetch = async (url) => {
          const u = new URL(url, 'http://127.0.0.1');
          const p = u.pathname;
          if (p === '/api/storage/overview') {
            overviewCalls += 1;
            return {
              ok: true, status: 200,
              json: async () => ({
                status: 'ok', editing: false, writable: false, workspace: 'alpha', cli_prefix: 'richi --workspace alpha',
                store_status: 'ready', schema_version: 7, projects: [{ id: 'search', name: 'Search' }],
                tasks: [], recent_tasks: [], task_totals: { total: 0, with_artifacts: 0 },
                artifact_types: [], tags: [], counts: { cards: 3, versions: 5 },
                storage_stats: { artifact_objects: { logical_bytes: 1024, unique_bytes: 512, unique_objects: 1 }, database_files: {}, files: { areas: { artifact_objects: { bytes: 400 } } } },
              }),
            };
          }
          if (p === '/api/artifacts/list') return { ok: true, status: 200, json: async () => ({ status: 'ok', rows: [], count: 3, has_more: false }) };
          if (p === '/api/storage/tree') return { ok: true, status: 200, json: async () => ({ status: 'ok', cards: [] }) };
          if (p === '/api/graph') {
            await graphGate;
            return { ok: true, status: 200, json: async () => ({ nodes: [], edges: [] }) };
          }
          return { ok: true, status: 200, json: async () => ({ status: 'ok', workspaces: [], current: 'alpha' }) };
        };

        (async () => {
          const delayed = process.env.DELAY_STORAGE === '1';
          const run = path => vm.runInThisContext(fs.readFileSync(path, 'utf8'), {filename: path});
          for (const path of process.argv.slice(1)) {
            if (!delayed || path !== process.env.STORAGE_JS_PATH) run(path);
          }
          assert.equal(docBody.classList.contains('storage-mode'), true, 'Storage mode is active at boot');
          assert.equal(getOrCreate('storage-panel').hidden, false);
          if (delayed) {
            assert.equal(overviewCalls, 0, 'Map waits for the storage bundle');
            run(process.env.STORAGE_JS_PATH);
          }
          assert.ok(overviewCalls >= 1, 'Storage must start reading before DOMContentLoaded or hashchange');
          document.readyState = 'complete';
          docBody.dispatch('DOMContentLoaded');
          await new Promise(setImmediate);
          assert.match(getOrCreate('storage-panel').textContent, /Панель управления хранилищем/);
          releaseGraph();
          await new Promise(setImmediate);
          assert.equal(vm.runInThisContext('state.loaded'), true);
          assert.equal(vm.runInThisContext('state.lastError'), '');
          assert.match(getOrCreate('data-note').textContent, /Хранилище/, 'Graph load must preserve the Storage note');
          const storageLinksForNode = vm.runInThisContext(`(focus, node) => {
            const previous = {...state};
            try {
              state.mode = 'map';
              state.focus = focus;
              renderNodeDetail(node);
              const links = {};
              const visit = el => {
                if (el.tag === 'a') links[el.textContent] = el.href;
                el.childNodes.forEach(visit);
              };
              visit($('detail'));
              return links;
            } finally { Object.assign(state, previous); }
          }`);
          const artifact = {id:'entity:artifact:bench', kind:'artifact', sources:[{type:'artifact', reference:'ra:123',sha256:'a'.repeat(64)}]};
          for (const project of ['search', '']) {
            const focus = project ? 'project:' + project : null;
            const links = storageLinksForNode(focus, artifact);
            const query = label => new URLSearchParams(links[label].split('?')[1]);
            assert.equal(query('Открыть в Хранилище').get('id'), 'bench');
            assert.equal(query('В Хранилище').get('uri'), 'ra:123');
            assert.equal(query('В Хранилище').get('citation'), project ? 'a'.repeat(64) : null);
            assert.equal(query('Открыть в Хранилище').get('citation'), null);
            for (const label of ['Открыть в Хранилище','В Хранилище'])
              assert.equal(query(label).get('project'), project || null);
            const task = storageLinksForNode(focus, {id:'entry:regression', kind:'task'});
            const taskRoute = new URLSearchParams(task['Артефакты задачи'].split('?')[1]);
            assert.equal(taskRoute.get('task'), 'regression');
            assert.equal(taskRoute.get('project'), project || null);
          }
        })().catch((err) => { console.error(err); process.exit(1); });
        """
        for delayed in (False, True):
            with self.subTest(delayed=delayed):
                proc = subprocess.run(
                    [shutil.which("node"), "-e", script, *map(str, paths)],
                    env={**os.environ, "STORAGE_JS_PATH": str(STORAGE_JS), "DELAY_STORAGE": str(int(delayed))},
                    text=True,
                    capture_output=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)


if __name__ == "__main__":
    unittest.main()
