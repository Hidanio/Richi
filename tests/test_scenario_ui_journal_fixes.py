"""Regression and behavioral tests for Package 10:
1. Backlog task card & Run Window context rail overflow/clipping fixes.
2. Scenario canvas step-creation menu (.scn-wire-menu) wheel/pointer isolation, Escape & bounds clamping.
3. Scenario journal automatic TTL retention, active-run protection, manual clear API, and UI pagination.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest

from richi import map_access, memory, rules, scenario_runs, scenario_steps, scenarios, serve

MAP_HTML = serve.BASE / "map.html"
TRACKER_HTML = serve.BASE / "tracker.html"
MAP_CSS = serve.BASE / "map_assets" / "map.css"
RUN_WINDOW_CSS = serve.BASE / "map_assets" / "scenario_run_window.css"
RUN_WINDOW_JS = serve.BASE / "map_assets" / "scenario_run_window.js"
SCENARIOS_JS = serve.BASE / "map_assets" / "scenarios.js"


class Package10JournalAndLayoutTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="richi-pkg10-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.db = self.root / "store.sqlite"
        with closing(memory.connect(self.db, create=True)) as conn:
            memory.initialize(conn, self.db)
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "billing", "name": "Billing API"})

        self.server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.db, workspace="sandbox"))
        self.port = self.server.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        worker.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        _, sess, _ = self.fetch("POST", "/api/session", {"ticket": map_access.issue_ticket(self.db)})
        self.key = sess["secret"]

    def fetch(self, method, path, body=None, key=None):
        headers = {"Origin": self.origin}
        if key:
            headers[map_access.HEADER] = key
        encoded = None
        if body is not None:
            encoded = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        with closing(http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)) as client:
            client.request(method, path, body=encoded, headers=headers)
            resp = client.getresponse()
            raw = resp.read().decode("utf-8")
            ctype = resp.getheader("Content-Type") or ""
            return resp.status, (json.loads(raw) if ctype.startswith("application/json") else raw), dict(resp.getheaders())

    def _seed_simple_scenario(self, conn, scn_id="demo-flow"):
        defn = {
            "format": "richi-scenario",
            "format_version": 1,
            "id": scn_id,
            "title": "Demo Flow",
            "steps": [
                {"id": "gate1", "type": "gate", "title": "Approve", "needs": [], "params": {"question": "Ship?", "options": ["yes", "no"]}},
            ],
        }
        scenarios.change(
            conn,
            {"action": "add", "scope": "global", "definition": defn},
            memory,
            author=rules.Author("user:test", "antigravity"),
        )

    def test_bug1_css_and_dom_layout_invariants_across_run_window_and_tracker(self):
        rw_css = RUN_WINDOW_CSS.read_text(encoding="utf-8")
        tracker_src = TRACKER_HTML.read_text(encoding="utf-8")

        # 1. Run Window: .rw-main-stage and .rw-context-rail MUST be flex column with flex:none children
        #    (not CSS Grid where .rw-zone-card overflow:hidden causes automatic min-height:0 vertical squashing!)
        self.assertIn(".rw-workbench{flex:1 1 auto;min-height:0;display:grid;grid-template-columns:minmax(0,1fr) 336px;overflow:hidden}", rw_css)
        self.assertIn(".rw-main-stage{min-width:0;min-height:0;overflow-y:auto;overscroll-behavior:contain;padding:16px 20px 24px;display:flex;flex-direction:column;", rw_css)
        self.assertIn(".rw-main-stage>*{flex:none}", rw_css)
        self.assertIn(".rw-context-rail{border-left:1px solid var(--line);background:var(--bg);padding:16px 14px 24px;overflow-y:auto;overscroll-behavior:contain;display:flex;flex-direction:column;", rw_css)
        self.assertIn(".rw-context-rail>*{flex:none}", rw_css)
        self.assertIn(".rw-rail-card{padding:13px 14px;display:grid;gap:9px;min-width:0;overflow:hidden}", rw_css)

        # 2. Long task:<uuid>, input keys (.rw-kv-k), sibling pills, and @media(max-width:960px) responsive stack
        self.assertIn(".rw-meta-inline code{", rw_css)
        self.assertIn("max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap", rw_css)
        self.assertIn(".rw-sibling-item{display:grid;grid-template-columns:minmax(0,1fr) auto;", rw_css)
        self.assertIn(".rw-sibling-title{min-width:0;overflow-wrap:anywhere;line-height:1.35}", rw_css)
        self.assertIn(".rw-sibling-item .scn-status{flex:none;white-space:nowrap;justify-self:end}", rw_css)
        self.assertIn(".rw-kv-row{display:grid;grid-template-columns:minmax(0,auto) minmax(0,1fr);align-items:start;", rw_css)
        self.assertIn(".rw-kv-k{color:var(--muted);font-size:11.5px;max-width:145px;overflow-wrap:anywhere}", rw_css)
        self.assertIn("@media(max-width:960px){.run-dialog{width:calc(100vw - 16px);height:calc(100dvh - 16px)}.rw-workbench{display:flex;flex-direction:column;overflow-y:auto;overscroll-behavior:contain}.rw-main-stage,.rw-context-rail{flex:none;min-height:auto;overflow:visible}", rw_css)

        # 3. tracker.html: expanding <details class="task-runs"> inside .card / .board-column must stay min-width:0
        self.assertIn(".card{padding:15px 0;border-top:1px solid var(--line);display:grid;gap:6px;min-width:0}", tracker_src)
        self.assertIn(".task-runs{margin-top:8px;border:1px solid var(--line);border-radius:10px;background:var(--panel-soft);overflow:hidden;min-width:0;max-width:100%}", tracker_src)
        self.assertIn(".task-runs-body{border-top:1px solid var(--line);padding:10px 11px;display:grid;gap:9px;background:var(--well);min-width:0}", tracker_src)
        self.assertIn(".task-run-card{border:1px solid var(--line);border-radius:9px;padding:10px 12px;display:grid;gap:7px;background:var(--panel);box-shadow:0 1px 2px rgba(15,23,42,.04);min-width:0;max-width:100%}", tracker_src)
        self.assertIn(".task-run-head{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:start;gap:8px;min-width:0}", tracker_src)
        self.assertIn(".task-run-meta code{max-width:100%;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;", tracker_src)
        self.assertIn(".run-pill{display:inline-flex;align-items:center;gap:4px;padding:2px 8px;border-radius:999px;font-size:11.5px;font-weight:600;border:1px solid var(--line);background:var(--panel);color:var(--muted);white-space:nowrap;flex:none}", tracker_src)
        self.assertIn(".task-step-chip{display:inline-flex;align-items:center;gap:4px;padding:2px 7px;border-radius:6px;font-size:11.5px;border:1px solid var(--line);background:var(--panel);color:var(--muted);max-width:100%;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}", tracker_src)

        # 4. No unsafe DOM sinks introduced anywhere
        for path in (MAP_HTML, TRACKER_HTML, RUN_WINDOW_JS, SCENARIOS_JS):
            src = path.read_text(encoding="utf-8")
            for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
                self.assertNotIn(sink, src, f"Unsafe DOM sink {sink} in {path.name}")

    @unittest.skipUnless(shutil.which("node"), "node required for JS behavioral tests")
    def test_bug2_wire_menu_wheel_pointerdown_escape_and_clamping_behavioral(self):
        map_css = MAP_CSS.read_text(encoding="utf-8")
        self.assertIn(".scn-wire-menu{position:absolute;z-index:40;width:280px;max-height:min(400px,calc(100% - 20px));overflow-y:auto;overscroll-behavior:contain;touch-action:pan-y;cursor:default", map_css)
        self.assertIn(".scn-wire-menu-head{position:sticky;", map_css)
        self.assertIn(".scn-wire-menu>button{", map_css)

        scn_js = SCENARIOS_JS.read_text(encoding="utf-8")
        canvas_fn_start = scn_js.index("  function renderScenarioCanvas(ed){")
        canvas_fn_end = scn_js.index("  function renderScenarioListView(ed){")
        canvas_fn_code = scn_js[canvas_fn_start:canvas_fn_end]
        pure_code = scn_js[scn_js.index("// scenarios-pure: begin."):scn_js.index("// scenarios-pure: end.")]

        harness = f"""
'use strict';
const assert = require('assert');
{pure_code}

const SCN_ROLE_LABEL = {{ richi: 'Richi', agent: 'Агент', human: 'Человек' }};
const scenariosState = {{ camera: {{ x: 20, y: 20, k: 1 }}, selectedStepId: 's1', lintResult: null, cameraFitNeeded: false, saveError: '' }};
let renderCount = 0, announced = '';

function list(v) {{ return Array.isArray(v) ? v : []; }}
function cut(s, n) {{ return String(s || '').slice(0, n); }}
function prettyStepLabel(s) {{ return s.title || s.id; }}
function ensureDraftPositions(def) {{
  if (!def.layout) def.layout = {{ positions: {{ s1: {{ x: 40, y: 40 }} }} }};
  return def.layout.positions;
}}
function availableScenarioStepTypes() {{
  return ['instruction','skill','command','gate','checklist','memory.recall','memory.brief','memory.record','compare','condition','scenario'].map(id => ({{ id, label: id }}));
}}
function uniqueStepId(steps, base) {{ return base + '_' + (steps.length + 1); }}
function pushScenarioUndo() {{}}
function markScenarioDirty() {{}}
function announce(msg) {{ announced = msg; }}
function renderScenarios() {{ renderCount++; }}

function makeEl(tag, cls = '', text = '') {{
  const listeners = new Map();
  const classSet = new Set(String(cls || '').split(/\\s+/).filter(Boolean));
  const el = {{
    tagName: String(tag).toUpperCase(),
    dataset: {{}},
    style: {{}},
    children: [],
    parentNode: null,
    textContent: text ? String(text) : '',
    tabIndex: undefined,
    clientWidth: 760,
    clientHeight: 340,
    offsetWidth: 236,
    offsetHeight: 104,
    get isConnected() {{
      let cur = this;
      while (cur) {{ if (cur === rootBody) return true; cur = cur.parentNode; }}
      return false;
    }},
    classList: {{
      add(...c) {{ c.forEach(x => classSet.add(x)); }},
      remove(...c) {{ c.forEach(x => classSet.delete(x)); }},
      toggle(c, f) {{ if (f === undefined ? !classSet.has(c) : f) classSet.add(c); else classSet.delete(c); }},
      contains(c) {{ return classSet.has(c); }},
    }},
    get className() {{ return [...classSet].join(' '); }},
    setAttribute(k, v) {{ this['attr_' + k] = String(v); }},
    append(...nodes) {{
      for (const n of nodes) {{
        if (n && typeof n === 'object') {{
          if (n.parentNode) n.parentNode.children = n.parentNode.children.filter(x => x !== n);
          n.parentNode = this;
          this.children.push(n);
        }}
      }}
    }},
    replaceChildren(...nodes) {{
      for (const c of this.children) c.parentNode = null;
      this.children = [];
      this.append(...nodes);
    }},
    remove() {{
      if (this.parentNode) {{
        this.parentNode.children = this.parentNode.children.filter(x => x !== this);
        this.parentNode = null;
      }}
    }},
    get childElementCount() {{ return this.children.length; }},
    getBoundingClientRect() {{ return {{ left: 0, top: 0, width: 760, height: 340 }}; }},
    setPointerCapture() {{}},
    hasPointerCapture() {{ return true; }},
    releasePointerCapture() {{}},
    focus() {{ focused = this; }},
    matchesSel(sel) {{
      return sel.split(',').map(s => s.trim()).some(part => part.startsWith('.') && classSet.has(part.slice(1)));
    }},
    closest(sel) {{
      let cur = this;
      while (cur) {{ if (cur.matchesSel && cur.matchesSel(sel)) return cur; cur = cur.parentNode; }}
      return null;
    }},
    querySelector(sel) {{
      for (const c of this.children) {{
        if (c.matchesSel && c.matchesSel(sel)) return c;
        const hit = c.querySelector && c.querySelector(sel);
        if (hit) return hit;
      }}
      return null;
    }},
    querySelectorAll(sel) {{
      const out = [];
      const walk = n => {{
        for (const c of n.children || []) {{
          if (c.matchesSel && c.matchesSel(sel)) out.push(c);
          walk(c);
        }}
      }};
      walk(this);
      return out;
    }},
    addEventListener(type, fn) {{
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    }},
    dispatch(type, props = {{}}) {{
      const ev = Object.assign({{
        type,
        target: this,
        defaultPrevented: false,
        propagationStopped: false,
        preventDefault() {{ this.defaultPrevented = true; }},
        stopPropagation() {{ this.propagationStopped = true; }},
      }}, props);
      let cur = this;
      while (cur) {{
        const fns = listeners.get ? (cur._listeners?.get(type) || []) : [];
        for (const fn of fns) fn(ev);
        if (ev.propagationStopped) break;
        cur = cur.parentNode;
      }}
      return ev;
    }},
  }};
  el._listeners = listeners;
  return el;
}}

let focused = null;
const rootBody = makeEl('body');
const docListeners = new Map();
const document = {{
  elementFromPoint() {{ return null; }},
  addEventListener(t, fn) {{ if (!docListeners.has(t)) docListeners.set(t, []); docListeners.get(t).push(fn); }},
  removeEventListener(t, fn) {{ if (docListeners.has(t)) docListeners.set(t, docListeners.get(t).filter(x => x !== fn)); }},
  dispatchDoc(t, props = {{}}) {{
    const ev = Object.assign({{
      type: t,
      defaultPrevented: false,
      propagationStopped: false,
      preventDefault() {{ this.defaultPrevented = true; }},
      stopPropagation() {{ this.propagationStopped = true; }},
    }}, props);
    for (const fn of (docListeners.get(t) || []).slice()) fn(ev);
    return ev;
  }},
}};
function make(tag, cls, txt) {{ return makeEl(tag, cls, txt); }}
function makeSvg(tag, attrs = {{}}) {{ const e = makeEl(tag); for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v); return e; }}
function toolButton(lbl, fn, cls) {{ const b = makeEl('button', cls, lbl); b.addEventListener('click', fn); return b; }}
function requestAnimationFrame(fn) {{ fn(); }}

{canvas_fn_code}

const ed = {{ scope: 'global', project_id: null, draft: {{ steps: [{{ id: 's1', type: 'instruction', title: 'Step 1', needs: [] }}], layout: {{ positions: {{ s1: {{ x: 40, y: 40 }} }} }} }} }};
const viewport = renderScenarioCanvas(ed);
rootBody.append(viewport);

// Drag wire from s1 output port into empty canvas (>36px) to open .scn-wire-menu near bottom-right corner
const outPort = viewport.querySelector('.scn-port-out');
assert(outPort, 'outPort rendered');
outPort.dispatch('pointerdown', {{ button: 0, pointerId: 1, clientX: 280, clientY: 90 }});
outPort.dispatch('pointerup', {{ button: 0, pointerId: 1, clientX: 740, clientY: 330 }});

const menu = viewport.querySelector('.scn-wire-menu');
assert(menu && menu.isConnected, '.scn-wire-menu opened');
assert.strictEqual(focused, menu, 'wire menu received focus for keyboard Escape/scroll');
// Verify clamping inside 760x340 viewport!
const leftPx = parseInt(menu.style.left, 10), topPx = parseInt(menu.style.top, 10), maxHPx = parseInt(menu.style.maxHeight, 10);
assert(leftPx >= 10 && leftPx + 280 <= 750, 'left clamped inside viewport: ' + leftPx);
assert(maxHPx <= 320, 'maxHeight clamped to viewport height - 20: ' + maxHPx);
assert(topPx >= 10 && topPx + maxHPx <= 330, 'top clamped so bottom does not overflow: ' + topPx);

const itemButtons = menu.children.filter(c => c.tagName === 'BUTTON');
assert.strictEqual(itemButtons.length, 11, 'all 11 step types including scenario block are listed');

// CRITICAL BUG 2 CHECK: Scrolling wheel on an option button inside .scn-wire-menu MUST NOT preventDefault, MUST NOT close menu, MUST NOT zoom canvas!
const prevZoom = scenariosState.camera.k;
const wheelInside = itemButtons[2].dispatch('wheel', {{ deltaY: 120, clientX: 500, clientY: 150 }});
assert.strictEqual(wheelInside.defaultPrevented, false, 'wheel inside .scn-wire-menu must allow native scrolling');
assert.strictEqual(menu.isConnected, true, '.scn-wire-menu must stay open during wheel scroll');
assert.strictEqual(scenariosState.camera.k, prevZoom, 'canvas underneath must NOT zoom when scrolling .scn-wire-menu');

// Even if a synthetic wheel event hits viewport directly with target inside .scn-wire-menu, viewport guard ignores it!
const directGuardEv = {{
  target: itemButtons[0],
  deltaY: -120,
  clientX: 500,
  clientY: 150,
  defaultPrevented: false,
  preventDefault() {{ this.defaultPrevented = true; }},
}};
for (const fn of viewport._listeners.get('wheel') || []) fn(directGuardEv);
assert.strictEqual(directGuardEv.defaultPrevented, false, 'viewport wheel guard ignores .scn-wire-menu target');
assert.strictEqual(menu.isConnected, true, 'menu still connected after direct guard test');
assert.strictEqual(scenariosState.camera.k, prevZoom, 'zoom unchanged after direct guard test');

// pointerdown & dblclick on .scn-wire-menu (e.g. scrollbar drag) must NOT close menu or pan/fit canvas
menu.dispatch('pointerdown', {{ button: 0, pointerId: 2, clientX: 500, clientY: 150 }});
menu.dispatch('dblclick', {{ clientX: 500, clientY: 150 }});
assert.strictEqual(menu.isConnected, true, 'pointerdown/dblclick on menu keeps it open');

// Escape key closes .scn-wire-menu cleanly AND calls preventDefault() (prevents Safari fullscreen exit)
const escEv = menu.dispatch('keydown', {{ key: 'Escape' }});
assert.strictEqual(escEv.defaultPrevented, true, 'Escape calls preventDefault()');
assert.strictEqual(menu.isConnected, false, 'Escape closes .scn-wire-menu');

// GA-05 checks:
// (a) Trackpad pinch-to-zoom (ctrlKey: true) inside .scn-wire-menu calls preventDefault()!
outPort.dispatch('pointerdown', {{ button: 0, pointerId: 3, clientX: 280, clientY: 90 }});
outPort.dispatch('pointerup', {{ button: 0, pointerId: 3, clientX: 420, clientY: 140 }});
const menuPinch = viewport.querySelector('.scn-wire-menu');
assert(menuPinch && menuPinch.isConnected, 'menu opened for pinch & HUD tests');
const pinchEv = menuPinch.dispatch('wheel', {{ deltaY: -40, ctrlKey: true, clientX: 430, clientY: 150 }});
assert.strictEqual(pinchEv.defaultPrevented, true, 'ctrlKey pinch over .scn-wire-menu prevents browser zoom');

// (b) Clicking HUD zoom button closes .scn-wire-menu so it never floats at stale coordinates!
const hudBtns = viewport.querySelector('.scn-canvas-hud').children.filter(c => c.tagName === 'BUTTON');
hudBtns[0].dispatch('click');
assert.strictEqual(menuPinch.isConnected, false, 'HUD zoom click closes .scn-wire-menu');

// (c) Document Escape when focus moved outside menu & outside pointerdown (e.g. inspector) close .scn-wire-menu!
outPort.dispatch('pointerdown', {{ button: 0, pointerId: 4, clientX: 280, clientY: 90 }});
outPort.dispatch('pointerup', {{ button: 0, pointerId: 4, clientX: 420, clientY: 140 }});
const menuDoc = viewport.querySelector('.scn-wire-menu');
assert(menuDoc && menuDoc.isConnected);
const docEsc = document.dispatchDoc('keydown', {{ key: 'Escape', target: rootBody }});
assert.strictEqual(docEsc.defaultPrevented, true, 'Document Escape calls preventDefault');
assert.strictEqual(menuDoc.isConnected, false, 'Document Escape closes unfocused .scn-wire-menu');

outPort.dispatch('pointerdown', {{ button: 0, pointerId: 5, clientX: 280, clientY: 90 }});
outPort.dispatch('pointerup', {{ button: 0, pointerId: 5, clientX: 420, clientY: 140 }});
const menuOut = viewport.querySelector('.scn-wire-menu');
assert(menuOut && menuOut.isConnected);
document.dispatchDoc('pointerdown', {{ target: rootBody }});
assert.strictEqual(menuOut.isConnected, false, 'Outside pointerdown closes .scn-wire-menu');

// Re-open and test wheel on canvas background -> zooms canvas and closes menu
const zoomBeforeBg = scenariosState.camera.k;
outPort.dispatch('pointerdown', {{ button: 0, pointerId: 6, clientX: 280, clientY: 90 }});
outPort.dispatch('pointerup', {{ button: 0, pointerId: 6, clientX: 420, clientY: 140 }});
const menu2 = viewport.querySelector('.scn-wire-menu');
assert(menu2 && menu2.isConnected, 'menu re-opened');
const bgWheel = viewport.dispatch('wheel', {{ deltaY: -100, clientX: 100, clientY: 100 }});
assert.strictEqual(bgWheel.defaultPrevented, true, 'canvas wheel prevents page scroll');
assert.strictEqual(menu2.isConnected, false, 'canvas background wheel closes open wire menu');
assert(scenariosState.camera.k > zoomBeforeBg, 'canvas background wheel zooms in');
"""
        proc = subprocess.run(["node", "-"], input=harness, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    @unittest.skipUnless(shutil.which("node"), "node required for JS behavioral tests")
    def test_bug3_scenarios_js_log_toolbar_ttl_select_and_clear_dialog_behavioral(self):
        scn_js = SCENARIOS_JS.read_text(encoding="utf-8")
        pure_code = scn_js[scn_js.index("// scenarios-pure: begin."):scn_js.index("// scenarios-pure: end.")]
        log_fn_start = scn_js.index("  function renderScenarioLogRow(ev){")
        log_fn_end = scn_js.index("  function openRememberFpDialog(finding){")
        log_fn_code = scn_js[log_fn_start:log_fn_end]

        harness = f"""
'use strict';
const assert = require('assert');
{pure_code}

function makeNode(tag, cls = '', txt = '') {{
  const listeners = new Map();
  const node = {{
    tagName: String(tag).toUpperCase(),
    className: cls || '',
    textContent: txt ? String(txt) : '',
    style: {{}},
    children: [],
    options: [],
    value: '',
    disabled: false,
    hidden: false,
    open: false,
    append(...ns) {{ for (const n of ns) if (n && typeof n === 'object') this.children.push(n); }},
    replaceChildren(...ns) {{ this.children = []; this.append(...ns); }},
    setAttribute(k, v) {{ this['attr_' + k] = String(v); }},
    add(opt) {{ this.options.push(opt); if (opt.selected || !this.value) this.value = opt.value; }},
    addEventListener(t, fn) {{ if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); }},
    dispatch(t) {{ for (const fn of listeners.get(t) || []) fn({{ currentTarget: this, stopPropagation() {{}} }}); }},
    showModal() {{ this.open = true; openedDialog = this; }},
    close() {{ this.open = false; }},
    findAll(pred) {{
      const out = [];
      const walk = cur => {{
        if (pred(cur)) out.push(cur);
        for (const c of cur.children || []) walk(c);
      }};
      walk(this);
      return out;
    }},
    allText() {{
      let s = this.textContent || '';
      for (const c of this.children || []) s += ' ' + (c.allText ? c.allText() : '');
      return s;
    }},
  }};
  return node;
}}

global.Option = function(lbl, val) {{ this.text = lbl; this.value = String(val); this.selected = false; }};
let openedDialog = null, loadCount = 0, shouldFailChange = false;
const sentChanges = [];
// GA-01 / GB-02: real core.js `state` NEVER has `.editing`; edit mode lives on `rulesState.editing`!
const state = {{ mode: 'scenarios' }};
const rulesState = {{ editing: false }};
const SCN_ACTION_LABEL = {{ run_started: 'Запуск стартовал' }};
const scenariosState = {{
  data: {{
    log: Array.from({{ length: 35 }}, (_, i) => ({{
      at: new Date(Date.now() - i * 3600000).toISOString(),
      action: 'run_started',
      scenario_id: 'scn-' + i,
      run_id: i % 2 === 0 ? 'run-' + i : null,
    }})),
    log_total: 120,
    log_ttl_hours: 72,
    log_more: true,
  }},
  logFilter: 'all',
  logWindow: 'all',
  logLimit: 25,
  query: '',
  outcome: '',
  saveError: '',
}};
function list(v) {{ return Array.isArray(v) ? v : []; }}
function normalized(s) {{ return String(s || '').toLowerCase(); }}
function dateText(s) {{ return s; }}
function make(tag, cls, txt) {{ return makeNode(tag, cls, txt); }}
function toolButton(lbl, fn, cls) {{ const b = makeNode('button', cls, lbl); b.addEventListener('click', fn); return b; }}
function ruleMark() {{ return makeNode('span'); }}
function ruleDialog(title, sub) {{
  const dialog = makeNode('dialog'), body = makeNode('div'), foot = makeNode('div');
  dialog.title = title; dialog.sub = sub; dialog.append(body, foot);
  return {{ dialog, body, foot }};
}}
function announce() {{}}
function editKeyProblem() {{ return ''; }}
async function sendScenarioChange(req) {{
  if (shouldFailChange) throw new Error('Simulated backend failure');
  sentChanges.push(req);
  return {{ status: 'ok', deleted: 18, protected_active: 2, pruned: 4 }};
}}
function loadScenarios() {{ loadCount++; }}
function renderScenarios() {{ root.replaceChildren(); renderScenarioLog(root); }}

{log_fn_code}

(async () => {{
  const root = makeNode('div');
  global.root = root;

  // 0. Read-only mode (rulesState.editing === false) hides TTL select & clear button and shows inline note
  renderScenarioLog(root);
  assert.strictEqual(root.findAll(n => n.className === 'scn-log-ttl-select').length, 0, 'Read-only hides TTL select');
  assert.strictEqual(root.findAll(n => n.tagName === 'BUTTON' && n.textContent.includes('Очистить…')).length, 0, 'Read-only hides clear button');
  assert(root.allText().includes('Автоочистка: старше 72 ч'));

  // Enable edit mode on rulesState.editing (while state.editing remains undefined!)
  rulesState.editing = true;
  renderScenarios();

  // 1. Initial pagination shows 25 of 35 loaded (and mentions total 120 in DB)
  assert.strictEqual(root.findAll(n => n.className === 'scn-log-row').length, 25);
  assert(root.allText().includes('Показано 25 из 35 (всего в базе: 120)'));

  // 2. Show more expands to all 35
  const moreBtn = root.findAll(n => n.tagName === 'BUTTON' && n.textContent.includes('Показать ещё'))[0];
  assert(moreBtn, 'Показать ещё button rendered');
  moreBtn.dispatch('click');
  assert.strictEqual(root.findAll(n => n.className === 'scn-log-row').length, 35);

  // 3. Time-window filter 'За 6 ч' filters down and resets logLimit to 25
  const win6Btn = root.findAll(n => n.tagName === 'BUTTON' && n.textContent === 'За 6 ч')[0];
  win6Btn.dispatch('click');
  const shownAfter6h = root.findAll(n => n.className === 'scn-log-row').length;
  assert(shownAfter6h >= 5 && shownAfter6h <= 7, '6h window filtered rows: ' + shownAfter6h);

  // 4. Changing TTL select posts set_log_ttl
  const ttlSel = root.findAll(n => n.className === 'scn-log-ttl-select')[0];
  assert(ttlSel, 'TTL select rendered');
  ttlSel.value = '24';
  ttlSel.dispatch('change');
  await new Promise(r => setTimeout(r, 15));
  assert.deepStrictEqual(sentChanges[0], {{ action: 'set_log_ttl', ttl_hours: 24 }});

  // 5. Clicking '🧹 Очистить…' opens dialog; confirming posts clear_log with older_than_hours: 24 by default, or null when full clear chosen
  const openClearBtn = root.findAll(n => n.tagName === 'BUTTON' && n.textContent.includes('Очистить…'))[0];
  openClearBtn.dispatch('click');
  assert(openedDialog && openedDialog.open, 'Clear dialog opened');
  const fullOpt = openedDialog.findAll(n => n.tagName === 'BUTTON' && n.allText().includes('Очистить весь журнал'))[0];
  fullOpt.dispatch('click');
  const confirmBtn = openedDialog.findAll(n => n.tagName === 'BUTTON' && n.textContent.includes('Очистить выбранное'))[0];
  confirmBtn.dispatch('click');
  await new Promise(r => setTimeout(r, 15));
  assert.deepStrictEqual(sentChanges[1], {{ action: 'clear_log' }});
  assert.strictEqual(openedDialog.open, false);

  // 6. MUT-18: Failed clear_log & set_log_ttl surface error AND re-enable confirmBtn / ttlSel!
  shouldFailChange = true;
  openClearBtn.dispatch('click');
  const failConfirm = openedDialog.findAll(n => n.tagName === 'BUTTON' && n.textContent.includes('Очистить выбранное'))[0];
  failConfirm.dispatch('click');
  await new Promise(r => setTimeout(r, 15));
  assert.strictEqual(openedDialog.open, true, 'Dialog stays open on error');
  assert.strictEqual(failConfirm.disabled, false, 'confirmBtn re-enabled after failure');
  assert(openedDialog.allText().includes('Simulated backend failure'), 'Error note shown in dialog');
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-"], input=harness, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_bug3_journal_auto_ttl_max_events_and_active_run_protection(self):
        with closing(memory.connect(self.db)) as conn:
            # Default TTL is 72 hours
            self.assertEqual(scenarios.journal_ttl_hours(conn), 72)

            # Corrupt metadata value falls back safely to default 72h
            with memory.transaction(conn):
                conn.execute("INSERT INTO metadata(key, value) VALUES (?, 'not-an-int')", (scenarios.JOURNAL_TTL_KEY,))
            self.assertEqual(scenarios.journal_ttl_hours(conn), 72)

            # Set TTL to 24h; verify invalid types (including bool!) are rejected
            for bad_ttl in (True, False, -1, 8761, "24", None):
                with self.assertRaises(memory.MemoryError) as ctx:
                    with memory.transaction(conn):
                        scenarios.set_journal_ttl(conn, memory, bad_ttl)
                self.assertEqual(ctx.exception.code, "invalid_request")

            with memory.transaction(conn):
                res_ttl = scenarios.set_journal_ttl(conn, memory, 24)
                self.assertEqual(res_ttl["ttl_hours"], 24)
                self._seed_simple_scenario(conn, "ttl-flow")

            # Start three runs: waiting (ACTIVE), paused (ACTIVE — MUT-01!), and cancelled (TERMINAL)
            with memory.transaction(conn):
                r_active = scenario_runs.start_run(
                    conn, memory, self.db, "ttl-flow", author=rules.Author("user:a", "antigravity")
                )["run_id"]
                r_paused = scenario_runs.start_run(
                    conn, memory, self.db, "ttl-flow", author=rules.Author("user:a", "antigravity")
                )["run_id"]
                scenario_runs.set_run_state(conn, memory, self.db, r_paused, "pause", author=rules.Author("user:a", "antigravity"))
                r_done = scenario_runs.start_run(
                    conn, memory, self.db, "ttl-flow", author=rules.Author("user:a", "antigravity")
                )["run_id"]
                scenario_runs.set_run_state(conn, memory, self.db, r_done, "cancel", author=rules.Author("user:a", "antigravity"))

            # Backdate ALL runs' existing events AND a definition event to 48 hours ago (> 24h TTL!)
            # Plus add a +03:00 expired event AND a sub-second boundary event (GA-04)!
            now_anchor = datetime(2026, 12, 5, 12, 0, 0, 100000, tzinfo=timezone.utc)
            old_iso = (now_anchor - timedelta(hours=48)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            tz3 = timezone(timedelta(hours=3))
            old_plus3_iso = (now_anchor.astimezone(tz3) - timedelta(hours=25)).isoformat()
            # Cutoff for 24h before 12:00:00.100000Z is 2026-12-04T12:00:00.100000Z;
            # 12:00:00.900000Z is 0.8s NEWER than cutoff and MUST NOT be prematurely deleted!
            subsec_keep_iso = "2026-12-04T12:00:00.900000Z"
            with memory.transaction(conn):
                conn.execute("UPDATE scenario_events SET at = ?", (old_iso,))
                conn.execute(
                    "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
                    "VALUES (?, 'ttl-flow', ?, NULL, 'offset_old', 'user:a', 'antigravity', '{}')",
                    (old_plus3_iso, r_done),
                )
                conn.execute(
                    "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
                    "VALUES (?, 'ttl-flow', ?, NULL, 'subsec_fresh', 'user:a', 'antigravity', '{}')",
                    (subsec_keep_iso, r_done),
                )
                pruned_cnt = scenarios.auto_prune_events(conn, now_anchor.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
                self.assertGreater(pruned_cnt, 0)

            active_ev_cnt = conn.execute("SELECT count(*) FROM scenario_events WHERE run_id = ?", (r_active,)).fetchone()[0]
            paused_ev_cnt = conn.execute("SELECT count(*) FROM scenario_events WHERE run_id = ?", (r_paused,)).fetchone()[0]
            done_rem_actions = [
                row[0] for row in conn.execute("SELECT action FROM scenario_events WHERE run_id = ?", (r_done,)).fetchall()
            ]
            old_def_cnt = conn.execute("SELECT count(*) FROM scenario_events WHERE scenario_id = 'ttl-flow' AND run_id IS NULL").fetchone()[0]

            self.assertGreater(active_ev_cnt, 0, "Active waiting run events MUST survive auto-TTL pruning!")
            self.assertGreater(paused_ev_cnt, 0, "MUT-01: Active paused run events MUST survive auto-TTL pruning!")
            self.assertEqual(done_rem_actions, ["subsec_fresh"], "GA-04: expired Z and +03:00 events pruned while sub-second newer event survives!")
            self.assertEqual(old_def_cnt, 0, "Expired definition events MUST be auto-pruned!")

            with memory.transaction(conn):
                self._seed_simple_scenario(conn, "trigger-prune")
            new_def_cnt = conn.execute("SELECT count(*) FROM scenario_events WHERE scenario_id = 'trigger-prune'").fetchone()[0]
            self.assertEqual(new_def_cnt, 1, "Newly written event remains!")

            # Turn off time-based TTL (0) and verify MAX_EVENTS cap still bounds non-active events without touching r_active
            with memory.transaction(conn):
                scenarios.set_journal_ttl(conn, memory, 0)
            self.assertEqual(scenarios.journal_ttl_hours(conn), 0)

            orig_max = scenarios.MAX_EVENTS
            scenarios.MAX_EVENTS = 5
            try:
                with memory.transaction(conn):
                    for idx in range(10):
                        scenario_steps._record_event(
                            conn, old_iso, "ttl-flow", r_done, None, f"synthetic_{idx}", "user:a", "antigravity", {}
                        )
                rem_done = conn.execute("SELECT count(*) FROM scenario_events WHERE run_id = ?", (r_done,)).fetchone()[0]
                rem_active = conn.execute("SELECT count(*) FROM scenario_events WHERE run_id = ?", (r_active,)).fetchone()[0]
                self.assertLessEqual(rem_done, 5)
                self.assertEqual(rem_active, active_ev_cnt, "Active run events MUST survive MAX_EVENTS cap!")
            finally:
                scenarios.MAX_EVENTS = orig_max

    def test_bug3_http_clear_log_and_set_log_ttl_endpoints_and_validation(self):
        with closing(memory.connect(self.db)) as conn, memory.transaction(conn):
            self._seed_simple_scenario(conn, "http-flow")
            self._seed_simple_scenario(conn, "other-flow")
            r_wait = scenario_runs.start_run(conn, memory, self.db, "http-flow", author=rules.Author("u:1", "antigravity"))["run_id"]
            r_paused = scenario_runs.start_run(conn, memory, self.db, "http-flow", author=rules.Author("u:1", "antigravity"))["run_id"]
            scenario_runs.set_run_state(conn, memory, self.db, r_paused, "pause", author=rules.Author("u:1", "antigravity"))
            r_fin = scenario_runs.start_run(conn, memory, self.db, "http-flow", author=rules.Author("u:1", "antigravity"))["run_id"]
            scenario_runs.set_run_state(conn, memory, self.db, r_fin, "cancel", author=rules.Author("u:1", "antigravity"))
            # Add an event 60h ago (to test immediate prune on set_log_ttl=48 -> MUT-03!)
            # and an event with +03:00 timezone offset 20 hours ago on r_fin!
            tz_plus3 = timezone(timedelta(hours=3))
            very_old_iso = (datetime.now(timezone.utc) - timedelta(hours=60)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            old_offset_iso = (datetime.now(tz_plus3) - timedelta(hours=20)).isoformat()
            conn.execute(
                "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
                "VALUES (?, 'http-flow', ?, NULL, 'very_old_60h', 'u:1', 'antigravity', '{}')",
                (very_old_iso, r_fin),
            )
            conn.execute(
                "INSERT INTO scenario_events(at, scenario_id, run_id, step_key, action, chat, agent, detail_json) "
                "VALUES (?, 'http-flow', ?, NULL, 'custom_old', 'u:1', 'antigravity', '{}')",
                (old_offset_iso, r_fin),
            )

        # 1. Unauthenticated POST is rejected with 403
        st, body, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log"})
        self.assertEqual(st, 403)

        # 2. Invalid payloads (booleans, out-of-range ints, extra keys) rejected with 400
        for bad_payload in (
            {"action": "set_log_ttl", "ttl_hours": True},
            {"action": "set_log_ttl", "ttl_hours": -5},
            {"action": "set_log_ttl", "ttl_hours": 99999},
            {"action": "set_log_ttl", "ttl_hours": 24, "extra": 1},
            {"action": "clear_log", "older_than_hours": False},
            {"action": "clear_log", "older_than_hours": 0},
            {"action": "clear_log", "run_id": ""},
            {"action": "clear_log", "scenario_id": "INVALID UPPERCASE!"},
        ):
            st, body, _ = self.fetch("POST", "/api/scenarios", bad_payload, key=self.key)
            self.assertEqual(st, 400, msg=f"Expected 400 for {bad_payload}, got {st}: {body}")

        # 3. Clearing an active waiting OR paused (MUT-04) run directly is rejected with 409 conflict!
        for active_rid in (r_wait, r_paused):
            st, body, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log", "run_id": active_rid}, key=self.key)
            self.assertEqual(st, 409)
            self.assertEqual(body["code"], "conflict")

        # 4. Unknown run_id returns 404 not_found
        st, body, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log", "run_id": "run-missing-999"}, key=self.key)
        self.assertEqual(st, 404)
        self.assertEqual(body["code"], "not_found")

        # 5. Set TTL=48 via HTTP -> immediately prunes 60h event (MUT-03) and NEVER pollutes invalid_scenarios (GB-01)!
        st, body, _ = self.fetch("POST", "/api/scenarios", {"action": "set_log_ttl", "ttl_hours": 48}, key=self.key)
        self.assertEqual(st, 200)
        self.assertEqual(body["ttl_hours"], 48)
        self.assertEqual(body["pruned"], 1, "MUT-03: set_log_ttl immediately prunes events older than 48h")

        st, snap, _ = self.fetch("GET", "/api/scenarios", key=self.key)
        self.assertEqual(st, 200)
        self.assertEqual(snap["invalid_scenarios"], [], "GB-01: JOURNAL_TTL_KEY must never pollute invalid_scenarios")
        self.assertEqual(snap["log_ttl_hours"], 48)
        self.assertGreaterEqual(snap["log_total"], len(snap["log"]))

        # 5b. MUT-06: Clear by scenario_id='other-flow' on schema 8+ deletes ONLY other-flow events!
        st, res_scn, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log", "scenario_id": "other-flow"}, key=self.key)
        self.assertEqual(st, 200)
        self.assertEqual(res_scn["deleted"], 1)
        self.assertEqual(res_scn["remaining"], 0)

        # 6. Prune older_than_hours=12 -> deletes ONLY the 20h-old +03:00 event on r_fin!
        st, res12, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log", "older_than_hours": 12}, key=self.key)
        self.assertEqual(st, 200)
        self.assertEqual(res12["deleted"], 1)
        self.assertGreater(res12["protected_active"], 0)

        # 7. Clear specific finished run r_fin -> clears remaining events of r_fin only
        st, run_det_before, _ = self.fetch("GET", f"/api/scenarios/run?id={r_fin}")
        self.assertEqual(st, 200)
        self.assertGreater(run_det_before["log_total"], 0)

        st, res_run, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log", "run_id": r_fin}, key=self.key)
        self.assertEqual(st, 200)
        self.assertGreater(res_run["deleted"], 0)
        self.assertEqual(res_run["remaining"], 0)

        st, run_det_after, _ = self.fetch("GET", f"/api/scenarios/run?id={r_fin}")
        self.assertEqual(run_det_after["log"], [])
        self.assertEqual(run_det_after["log_total"], 0)

        # 8. Clear entire finished/definition journal -> active run r_wait events STILL remain intact!
        st, res_all, _ = self.fetch("POST", "/api/scenarios", {"action": "clear_log"}, key=self.key)
        self.assertEqual(st, 200)
        self.assertGreater(res_all["protected_active"], 0)
        self.assertEqual(res_all["remaining"], res_all["protected_active"])

    def test_bug3_pre_v8_metadata_log_pruning(self):
        v6_db = self.root / "v6.sqlite"
        with closing(sqlite3.connect(v6_db)) as conn:
            conn.execute("CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            conn.execute("PRAGMA user_version = 6")
            old_ts = (datetime.now(timezone.utc) - timedelta(hours=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            new_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                (f"scenario-log:{old_ts}:global:s1", json.dumps({"at": old_ts, "id": "s1", "action": "created"})),
            )
            conn.execute(
                "INSERT INTO metadata(key, value) VALUES (?, ?)",
                (f"scenario-log:{new_ts}:global:s2", json.dumps({"at": new_ts, "id": "s2", "action": "updated"})),
            )
            for extra_i in range(5):
                conn.execute(
                    "INSERT INTO metadata(key, value) VALUES (?, ?)",
                    (f"scenario-log:{new_ts}:{extra_i}:global:s2", json.dumps({"at": new_ts, "id": "s2", "action": "updated"})),
                )
            # GA-07: pre-v8 log() reports exact total even when entries=2 < total, and run_id log/prune behave cleanly
            sub_log = scenarios.log(conn, scenario_id="s2", entries=2)
            self.assertEqual(len(sub_log["entries"]), 2)
            self.assertTrue(sub_log["more"])
            self.assertEqual(sub_log["total"], 6)
            run_log_v6 = scenarios.log(conn, run_id="run-v6", entries=10)
            self.assertEqual(run_log_v6["total"], 0)
            self.assertIn("ttl_hours", run_log_v6)
            with self.assertRaises(memory.NotFoundError):
                scenarios.prune_log(conn, memory, run_id="run-v6")
            res = scenarios.prune_log(conn, memory, older_than_hours=12)
            self.assertEqual(res["deleted"], 1)
            self.assertEqual(res["remaining"], 6)
            res_all = scenarios.prune_log(conn, memory, scenario_id="s2")
            self.assertEqual(res_all["deleted"], 6)

    @unittest.skipUnless(shutil.which("node"), "node required for JS behavioral tests")
    def test_bug3_frontend_journal_pagination_window_filter_and_clear_ui(self):
        scn_js = SCENARIOS_JS.read_text(encoding="utf-8")
        pure_code = scn_js[scn_js.index("// scenarios-pure: begin."):scn_js.index("// scenarios-pure: end.")]
        rw_js = RUN_WINDOW_JS.read_text(encoding="utf-8")

        # Part A: Pure filterScenarioLogByWindow + Run Window Journal pagination & clear button
        harness = f"""
'use strict';
const assert = require('assert');
{pure_code}

const nowMs = Date.parse('2026-12-05T12:00:00Z');
const sample = [
  {{ id: 1, at: '2026-12-05T10:00:00Z' }}, // 2h ago
  {{ id: 2, at: '2026-12-05T00:00:00Z' }}, // 12h ago
  {{ id: 3, at: '2026-12-03T12:00:00Z' }}, // 48h ago
  {{ id: 4, at: 'invalid-date' }},
];
assert.strictEqual(filterScenarioLogByWindow(sample, 'all', nowMs).length, 4);
assert.strictEqual(filterScenarioLogByWindow(sample, '6h', nowMs).length, 1);
assert.strictEqual(filterScenarioLogByWindow(sample, '24h', nowMs).length, 2);
assert.strictEqual(filterScenarioLogByWindow(sample, '168h', nowMs).length, 3);

// Part B: Run Window journal pagination (25 items + Show more) & active-run protection vs finished-run clear button
function makeDomNode(tag) {{
  const listeners = new Map();
  const classSet = new Set();
  const node = {{
    tagName: String(tag).toUpperCase(),
    id: '',
    dataset: {{}},
    style: {{}},
    children: [],
    parentNode: null,
    open: false,
    disabled: false,
    hidden: false,
    type: '',
    title: '',
    textContent: '',
    get isConnected() {{ return true; }},
    classList: {{
      add(...c) {{ c.forEach(x => classSet.add(x)); }},
      remove(...c) {{ c.forEach(x => classSet.delete(x)); }},
      toggle(c, f) {{ if (f === undefined ? !classSet.has(c) : f) classSet.add(c); else classSet.delete(c); }},
      contains(c) {{ return classSet.has(c); }},
    }},
    get className() {{ return [...classSet].join(' '); }},
    set className(v) {{ classSet.clear(); String(v || '').split(/\\s+/).filter(Boolean).forEach(x => classSet.add(x)); }},
    setAttribute(k, v) {{ this[k] = String(v); }},
    getAttribute(k) {{ return this[k] ?? null; }},
    append(...ns) {{
      for (const n of ns) {{
        if (typeof n === 'string') {{ const t = makeDomNode('#text'); t.textContent = n; t.parentNode = this; this.children.push(t); }}
        else if (n) {{ n.parentNode = this; this.children.push(n); }}
      }}
    }},
    replaceChildren(...ns) {{ this.children = []; this.append(...ns); }},
    showModal() {{ this.open = true; }},
    close() {{ this.open = false; }},
    focus() {{}},
    addEventListener(t, fn) {{ if (!listeners.has(t)) listeners.set(t, []); listeners.get(t).push(fn); }},
    click() {{ for (const fn of listeners.get('click') || []) fn({{ preventDefault() {{}}, stopPropagation() {{}}, currentTarget: this, button: 0 }}); }},
    matches(sel) {{
      if (sel.startsWith('.')) return classSet.has(sel.slice(1));
      if (sel.startsWith('#')) return this.id === sel.slice(1);
      return this.tagName.toLowerCase() === sel.toLowerCase();
    }},
    querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }},
    querySelectorAll(sel) {{
      const out = [];
      const walk = cur => {{
        for (const c of cur.children || []) {{
          if (c.matches && c.matches(sel)) out.push(c);
          walk(c);
        }}
      }};
      walk(this);
      return out;
    }},
    allText() {{
      let s = this.textContent || '';
      for (const c of this.children || []) s += ' ' + (c.allText ? c.allText() : '');
      return s;
    }},
  }};
  return node;
}}

const runDlg = makeDomNode('dialog'); runDlg.id = 'run-dialog';
const body = makeDomNode('body'); body.append(runDlg);
const posted = [];
const manyLogs = Array.from({{ length: 40 }}, (_, i) => ({{ at: '2026-12-05T10:00:00Z', action: 'ev_' + i, step_key: 's1' }}));
let currentRunStatus = 'waiting';
let failNextPost = false;
let currentLogMore = true;

const window = {{
  location: {{ href: 'http://127.0.0.1:8791/board?project=billing', pathname: '/board', hash: '' }},
  history: {{ state: null, pushState() {{}}, replaceState() {{}}, back() {{}} }},
  addEventListener() {{}},
}};
global.window = window;
global.location = window.location;
global.history = window.history;
global.HTMLElement = Object;
global.sessionStorage = {{ getItem(k) {{ return k === 'richi-map-edit-secret' ? 'sec-123' : null; }}, removeItem() {{}} }};
Object.defineProperty(global, 'navigator', {{ value: {{ clipboard: {{ async writeText() {{}} }} }}, configurable: true }});
global.document = {{
  readyState: 'complete',
  documentElement: {{ lang: 'ru' }},
  activeElement: null,
  body,
  getElementById(id) {{ return id === 'run-dialog' ? runDlg : null; }},
  createElement(tag) {{ return makeDomNode(tag); }},
  createElementNS(_ns, tag) {{ return makeDomNode(tag); }},
  addEventListener() {{}},
}};
global.fetch = async (url, opts) => {{
  if (opts && opts.method === 'POST') {{
    if (failNextPost) {{
      failNextPost = false;
      return {{ ok: false, status: 500, async json() {{ return {{ error: 'Server clear error' }}; }} }};
    }}
    posted.push([url, JSON.parse(opts.body)]);
    manyLogs.length = 0;
    currentLogMore = false;
    return {{ ok: true, status: 200, async json() {{ return {{ status: 'cleared', deleted: 40, remaining: 0 }}; }} }};
  }}
  if (String(url).startsWith('/api/health')) return {{ ok: true, status: 200, async json() {{ return {{}}; }} }};
  return {{
    ok: true,
    status: 200,
    async json() {{
      return {{
        run: {{
          run_id: 'run-long-journal-0001',
          scenario_id: 'demo',
          scenario_title: 'Demo',
          scenario_version: 1,
          status: currentRunStatus,
          revision: 3,
          run_kind: 'prod',
          user_task_id: 'task:960fa415422f4e429067d8743e832364long',
          user_task: {{ id: 'task:960fa415422f4e429067d8743e832364long', title: 'Stripe Webhooks', project: 'billing', board_stage: 'in_progress' }},
          sibling_runs: [
            {{ run_id: 'run-long-journal-0001', scenario_id: 'demo', scenario_title: 'Demo', scenario_version: 1, status: currentRunStatus, display_status: currentRunStatus }},
            {{ run_id: 'run-2', scenario_id: 'lint', scenario_title: 'Lint', scenario_version: 1, status: 'done', display_status: 'done' }},
          ],
          inputs: {{ very_long_snake_case_input_parameter_key_name: 'val-1' }},
          steps: [],
          findings: [],
        }},
        log: manyLogs.slice(),
        log_total: manyLogs.length,
        log_more: currentLogMore,
      }};
    }},
  }};
}};

{rw_js}

(async () => {{
  // 1. Open active waiting AND paused (MUT-19!) runs on 'log' tab -> clear button MUST NOT appear; active protection note MUST appear
  for (const activeSt of ['waiting', 'paused']) {{
    currentRunStatus = activeSt;
    window.openScenarioRunWindow('run-long-journal-0001', {{ initialTab: 'log', lang: 'ru' }});
    await new Promise(r => setTimeout(r, 20));
    assert(runDlg.allText().includes('Активный прогон'), 'Active ' + activeSt + ' run shows protection note');
    assert(!runDlg.allText().includes('🧹 Очистить журнал'), 'Active ' + activeSt + ' run hides clear button');
  }}

  // Also verify Bug 1 & MUT-22 & GA-03 DOM attributes: task code tooltip, passport run_id tooltip, input key tooltip, & sibling title class!
  const sibTitle = runDlg.querySelector('.rw-sibling-title');
  assert(sibTitle, '.rw-sibling-title class rendered on sibling run');
  const codes = runDlg.querySelectorAll('code');
  assert(codes.some(c => c.title === 'task:960fa415422f4e429067d8743e832364long'), 'Long task UUID has full title tooltip');
  assert(codes.some(c => c.title === 'very_long_snake_case_input_parameter_key_name'), 'GA-03: input key code has title tooltip');
  const fileBtns = runDlg.querySelectorAll('.scn-file-btn');
  assert(fileBtns.some(b => b.title === 'run-long-journal-0001'), 'MUT-22: Run Passport ID button has title tooltip');

  // 2. Switch run to finished ('done') -> 25 rows rendered initially, Show more preserves scroll (GA-06) & expands to 40 + CLI hint
  currentRunStatus = 'done';
  window.openScenarioRunWindow('run-long-journal-0001', {{ initialTab: 'log', lang: 'en' }});
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(runDlg.querySelectorAll('.scn-log-row').length, 25, 'Paginated to 25 rows initially');
  runDlg.querySelector('.rw-main-stage').scrollTop = 180;
  runDlg.querySelector('.rw-workbench').scrollTop = 95;
  const btns = runDlg.querySelectorAll('button');
  const moreBtn = btns.find(b => b.allText().includes('Show more'));
  assert(moreBtn, 'Show more button rendered');
  moreBtn.click();
  assert.strictEqual(runDlg.querySelectorAll('.scn-log-row').length, 40, 'Expanded to all 40 rows');
  assert.strictEqual(runDlg.querySelector('.rw-main-stage').scrollTop, 180, 'GA-06: Show more preserves .rw-main-stage scrollTop');
  assert.strictEqual(runDlg.querySelector('.rw-workbench').scrollTop, 95, 'GB-03: Show more preserves .rw-workbench scrollTop');
  assert(runDlg.allText().includes('richi scenario log --run'), 'GA-06: log_more renders CLI 200-events hint');

  // 3. MUT-20: Failed Clear log surfaces error banner AND re-renders Clear log button enabled!
  failNextPost = true;
  const clearBtnFail = runDlg.querySelectorAll('button').find(b => b.allText().includes('Clear log'));
  assert(clearBtnFail, 'Clear log button rendered on finished run');
  clearBtnFail.click();
  await new Promise(r => setTimeout(r, 20));
  assert(runDlg.allText().includes('Server clear error'), 'MUT-20: error banner rendered on failed clear_log');
  const clearBtnRetry = runDlg.querySelectorAll('button').find(b => b.allText().includes('Clear log'));
  assert(clearBtnRetry && clearBtnRetry.disabled === false, 'MUT-20: Clear log button re-enabled for retry');

  // 4. Successful Clear log posts clear_log, shows logCleared notice (GA-06), and empties rows!
  clearBtnRetry.click();
  await new Promise(r => setTimeout(r, 20));
  assert.strictEqual(posted.length, 1);
  assert.deepStrictEqual(posted[0], ['/api/scenarios', {{ action: 'clear_log', run_id: 'run-long-journal-0001' }}]);
  assert.strictEqual(runDlg.querySelectorAll('.scn-log-row').length, 0, 'Journal cleared in UI after POST');
  assert(runDlg.allText().includes('Run log cleared ✓'), 'GA-06: logCleared notice rendered visibly');
}})().catch(err => {{ console.error(err); process.exit(1); }});
"""
        proc = subprocess.run(["node", "-"], input=harness, capture_output=True, text=True, timeout=10)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

    def test_v140_artifact_shortlinks_expand_to_canonical_uri_in_step_reports(self):
        """Post-v1.4.0 integration: `ra:<token>` short links expand to canonical `richi://artifact/...` in step reports."""
        from types import SimpleNamespace
        from unittest.mock import patch
        from richi import artifact_shortlinks, scenario_commands
        from richi_launcher.config import resolve_settings

        settings = resolve_settings(db=self.db, environ={"RICHI_DATA_DIR": str(self.root / "data")})
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        with closing(memory.connect(self.db)) as conn:
            with memory.transaction(conn):
                memory.project_put(conn, {"id": "app", "name": "App", "verified_at": "2026-12-05T00:00:00Z"})
                store_uuid = conn.execute("SELECT value FROM metadata WHERE key='artifact_store_uuid'").fetchone()[0]
                vuid = "11111111-2222-4333-8444-555555555555"
                conn.execute(
                    "INSERT INTO entities(id, kind, title, summary, sources, knowledge_state, created_at, updated_at) "
                    "VALUES ('artifact:spec', 'artifact', 'spec', 's', '[]', 'confirmed', '2026-12-05T00:00:00Z', '2026-12-05T00:00:00Z')"
                )
                conn.execute(
                    "INSERT INTO artifact_catalog(entity_id, artifact_type) VALUES ('artifact:spec', 'report')"
                )
                conn.execute(
                    "INSERT INTO artifact_projects(entity_id, project_id) VALUES ('artifact:spec', 'app')"
                )
                conn.execute(
                    "INSERT INTO artifact_versions(entity_id, version, version_uid, request_id, digest, project_id, created_at, closed) "
                    "VALUES ('artifact:spec', 1, ?, 'req-1', ?, 'app', '2026-12-05T00:00:00Z', 0)",
                    (vuid, "a" * 64),
                )
                conn.execute(
                    "INSERT INTO artifact_blobs(sha256, size_bytes) VALUES (?, 5)", ("b" * 64,)
                )
                conn.execute(
                    "INSERT INTO artifact_files(entity_id, version_uid, path, sha256, mime) VALUES ('artifact:spec', ?, 'report.txt', ?, 'text/plain')",
                    (vuid, "b" * 64),
                )
                conn.execute("UPDATE artifact_versions SET closed = 1 WHERE entity_id = 'artifact:spec' AND version_uid = ?", (vuid,))
                canonical = f"richi://artifact/{store_uuid}/spec/versions/{vuid}"
                short_uri = artifact_shortlinks.shorten(conn, canonical)
                self.assertTrue(short_uri.startswith("ra:"))
                scenarios.change(
                    conn,
                    {
                        "action": "add", "scope": "global",
                        "definition": {
                            "format": "richi-scenario", "format_version": 1, "id": "shortlink-flow", "title": "Shortlink Flow",
                            "steps": [
                                {"id": "s1", "type": "instruction", "title": "Publish", "needs": [], "params": {"text": "Publish"}},
                                {"id": "lookup", "type": "memory.recall", "needs": ["s1"],
                                 "params": {"query": "{{steps.s1.artifacts[0]}} {{steps.s1.artifacts[1].uri}}"}},
                            ],
                        },
                    },
                    memory,
                    author=rules.Author("user:test", "antigravity"),
                )
                author = rules.Author("user:a", "antigravity")
                run_id = scenario_runs.start_run(conn, memory, self.db, "shortlink-flow", project_id="app", author=author)["run_id"]
                scenario_runs.next_step(conn, memory, self.db, run_id, claim=True, author=author)
            caller_report = {"status": "done", "summary": "Published", "artifacts": [short_uri, {"uri": short_uri, "title": "Spec"}]}
            args = SimpleNamespace(action="report", run_id=run_id, step_key="s1")
            with patch.object(memory, "semantic_settings", return_value={"enabled": True}), \
                    patch.object(memory, "embed_semantic_queries", return_value={}) as embed:
                scenario_commands._preflight_runtime_io(conn, args, memory, request=caller_report, database=self.db, author=author)
                [query] = embed.call_args.args[1]
                self.assertEqual(query, canonical + " " + canonical)
            with memory.transaction(conn):
                res = scenario_runs.report_step(conn, memory, self.db, run_id, "s1", caller_report, author=author)
                self.assertEqual(res["status"], "accepted")
                # Caller's dict is not mutated in-place, while stored step result holds canonical URIs!
                self.assertEqual(caller_report["artifacts"][0], short_uri)
                shown = scenario_runs.run_status(conn, memory, run_id)
                self.assertEqual(shown["steps"][0]["artifacts"], [canonical, {"uri": canonical, "title": "Spec"}])


if __name__ == "__main__":
    unittest.main()
