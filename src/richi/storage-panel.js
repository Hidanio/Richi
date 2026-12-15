/* Workspace Artifact Storage & Control Panel UI.
 * Declarative keyed component tree; zero external dependencies; strict CSP safe.
 */
(() => {
  'use strict';

  // storage-pure: begin.
  const SECRET_STORAGE_KEY = 'richi-map-edit-secret';
  const SECRET_HEADER = 'X-Richi-Map-Secret';
  const STORE_HEADER = 'X-Richi-Storage-Store';
  const LAYOUT_STORAGE_KEY = 'richi-storage-layout-v1';

  const SCOPE_MIN = 180;
  const SCOPE_MAX = 360;
  const SCOPE_SNAP_CLOSE = 110;
  const TREE_MIN = 220;
  const TREE_MAX = 680;
  const TREE_SNAP_CLOSE = 130;
  const SINGLE_PANE_MAX = 860;
  const COMPACT_BREAKPOINT = 1160;

  function shellQuote(word) {
    const str = String(word ?? '');
    if (str === '') return "''";
    if (/^[A-Za-z0-9_./:@%+=,-]+$/.test(str) && str[0] !== '=') return str;
    return "'" + str.replace(/'/g, "'\"'\"'") + "'";
  }

  function shellJoin(words) {
    return words.map(shellQuote).join(' ');
  }

  function encodeCanonicalSegment(seg) {
    return encodeURIComponent(String(seg ?? '')).replace(/[!'()*]/g, (ch) => '%' + ch.charCodeAt(0).toString(16).toUpperCase());
  }

  function encodeCanonicalPath(relPath) {
    return String(relPath || '')
      .split('/')
      .filter(Boolean)
      .map(encodeCanonicalSegment)
      .join('/');
  }

  function buildCanonicalFileUri(versionUri, filePath, manifestFiles) {
    if (!versionUri || !filePath) return '';
    if (Array.isArray(manifestFiles)) {
      const hit = manifestFiles.find((f) => f && f.path === filePath && (f.uri || f.file_uri));
      if (hit) return hit.uri || hit.file_uri;
    }
    return `${versionUri}/${encodeCanonicalPath(filePath)}`;
  }

  function buildBundleCommand(cliPrefix, scenario, extraUri, mapPort = null) {
    const prefix = String(cliPrefix || 'richi').trim() || 'richi';
    let tail;
    if (scenario === 'backup') {
      tail = shellJoin(['artifact', 'backup', '--output', './richi-workspace-bundle']);
    } else if (scenario === 'restore') {
      tail = shellJoin(['artifact', 'restore', './richi-workspace-bundle']);
    } else if (scenario === 'export' && extraUri) {
      tail = shellJoin(['artifact', 'export', extraUri, './exported-artifact']);
    } else if (scenario === 'migrate') {
      tail = 'migrate';
    } else if (scenario === 'init') {
      tail = 'init';
    } else {
      tail = shellJoin(['artifact', 'verify']);
    }
    const actionCmd = `${prefix} ${tail}`;
    if (mapPort && (scenario === 'restore' || scenario === 'migrate')) {
      const pStr = shellQuote(String(mapPort));
      return `${prefix} map stop --port ${pStr} && ${actionCmd} && ${prefix} map --port ${pStr} --no-open`;
    }
    return actionCmd;
  }

  function buildAgentArtifactPrompt(workspaceName, cardTitle, versionNum, fileRef, filePath, options = {}) {
    const agentWs = options && 'agentWorkspace' in options ? options.agentWorkspace : workspaceName || null;
    const ws = agentWs ? ` в workspace ${agentWs}` : '';
    const customNote = !agentWs && workspaceName ? ' (карта открыта для отдельной базы вне именованного workspace)' : '';
    const titlePart = cardTitle ? ` из карточки «${cardTitle}» (v${versionNum})` : '';
    const pathNote = filePath ? ` (файл ${filePath})` : '';
    const baseArgs = ['richi', ...(agentWs ? ['--workspace', agentWs] : []), 'artifact'];
    const hasFile = options?.hasFile !== undefined ? Boolean(options.hasFile) : Boolean(filePath);
    let cmd;
    if (!hasFile) {
      cmd = shellJoin([...baseArgs, 'show', fileRef]);
      return `Изучи проверенный манифест${titlePart}${ws}${customNote} командой: ${cmd}`;
    }
    if (options?.isBinary) {
      const leaf = String(filePath || 'artifact.bin').split('/').pop().replace(/[^A-Za-z0-9._-]+/g, '_') || 'artifact.bin';
      cmd = shellJoin([...baseArgs, 'export', fileRef, `./${leaf}`]);
      return `Выгрузи проверенный бинарный файл${titlePart}${pathNote}${ws}${customNote} командой: ${cmd}`;
    }
    cmd = shellJoin([...baseArgs, 'cat', fileRef]);
    return `Проверь и прочитай файл${titlePart}${pathNote}${ws}${customNote} командой: ${cmd}`;
  }

  function formatBytes(bytes) {
    if (!Number.isFinite(bytes) || bytes < 0) return '—';
    if (bytes < 1000) return `${bytes} Б`;
    const units = [
      ['ГБ', 1000000000],
      ['МБ', 1000000],
      ['КБ', 1000],
    ];
    for (const [unit, scale] of units) {
      if (bytes >= scale) {
        return (bytes / scale).toLocaleString('ru-RU', { maximumFractionDigits: 2 }) + ' ' + unit;
      }
    }
    return `${bytes} Б`;
  }

  function formatDateRu(iso) {
    if (!iso) return '';
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString('ru-RU', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
    });
  }

  function parseStorageHash(hash) {
    const raw = String(hash || '');
    if (raw !== '#storage' && !raw.startsWith('#storage?')) return null;
    const qIndex = raw.indexOf('?');
    const params = new URLSearchParams(qIndex >= 0 ? raw.slice(qIndex + 1) : '');
    const tab = ['catalog', 'diff', 'admin'].includes(params.get('tab')) ? params.get('tab') : 'catalog';
    const scopeRaw = params.get('scope');
    const scope = ['all', 'general', 'task'].includes(scopeRaw) ? scopeRaw : 'all';
    const roleRaw = params.get('role') || '';
    const role = ['produced', 'used'].includes(roleRaw) ? roleRaw : '';
    return {
      tab,
      project: params.get('project') || '',
      scope,
      task: params.get('task') || '',
      role,
      type: params.get('type') || '',
      tag: params.get('tag') || '',
      detail: ['forks', 'tasks'].includes(params.get('detail')) ? params.get('detail') : 'files',
      id: params.get('id') || '',
      uri: params.get('uri') || '',
      citation: params.get('citation'),
      file: params.get('file') || '',
      inputMode: params.get('input') || '',
      previewPath: params.get('preview') || '',
      sourceCard: params.get('source') || '',
      sourcePath: params.get('via') || '',
      before: params.get('before') || '',
      after: params.get('after') || '',
    };
  }

  function buildStorageHash(route) {
    const params = new URLSearchParams();
    const tab = route.tab || 'catalog';
    if (tab !== 'catalog') params.set('tab', tab);
    if (route.project) params.set('project', route.project);
    if (tab === 'catalog' || tab === 'diff') {
      if (route.task) {
        params.set('task', route.task);
        if (route.role) params.set('role', route.role);
      } else if (route.scope && route.scope !== 'all') {
        params.set('scope', route.scope);
      }
      if (route.type) params.set('type', route.type);
      if (route.tag) params.set('tag', route.tag);
    }
    if (tab === 'catalog') {
      if (route.uri) params.set('uri', route.uri);
      if (route.file) params.set('file', route.file);
      if (route.uri && ['forks', 'tasks'].includes(route.detail)) params.set('detail', route.detail);
    } else if (tab === 'diff') {
      if (route.before) params.set('before', route.before);
      if (route.after) params.set('after', route.after);
      if (route.before && route.after && route.inputMode) params.set('input', route.inputMode);
      if (route.previewPath) params.set('preview', route.previewPath);
      if (route.sourceCard) params.set('source', route.sourceCard);
      if (route.sourcePath) params.set('via', route.sourcePath);
    }
    const qs = params.toString();
    return qs ? `#storage?${qs}` : '#storage';
  }

  function detectFileKind(path, isBinary) {
    if (isBinary) return 'binary';
    const lower = String(path || '').toLowerCase();
    if (lower.endsWith('.md') || lower.endsWith('.markdown')) return 'markdown';
    if (lower.endsWith('.html') || lower.endsWith('.htm')) return 'html';
    if (lower.endsWith('.json') || lower.endsWith('.jsonl')) return 'json';
    if (lower.endsWith('.csv')) return 'csv';
    if (lower.endsWith('.tsv')) return 'tsv';
    return 'text';
  }

  function fileIconGlyph(path) {
    const kind = detectFileKind(path, false);
    if (kind === 'json') return '{}';
    if (kind === 'markdown') return 'M↓';
    if (kind === 'html') return '⊞';
    if (kind === 'csv' || kind === 'tsv') return '▦';
    const lower = String(path || '').toLowerCase();
    if (lower.endsWith('.log')) return '≣';
    if (lower.endsWith('.py') || lower.endsWith('.js') || lower.endsWith('.ts') || lower.endsWith('.sql')) return '‹›';
    return '▫';
  }

  function buildNestedFileTree(files) {
    const root = { dirs: new Map(), files: [] };
    for (const file of files || []) {
      const parts = String(file.path || '').split('/').filter(Boolean);
      if (!parts.length) continue;
      let cur = root;
      let prefix = '';
      for (let i = 0; i < parts.length - 1; i++) {
        const seg = parts[i];
        prefix = prefix ? `${prefix}/${seg}` : seg;
        if (!cur.dirs.has(seg)) {
          cur.dirs.set(seg, { kind: 'dir', name: seg, path: prefix, dirs: new Map(), files: [], totalBytes: 0, fileCount: 0 });
        }
        const dirNode = cur.dirs.get(seg);
        dirNode.totalBytes += Number(file.size_bytes) || 0;
        dirNode.fileCount += 1;
        cur = dirNode;
      }
      cur.files.push({ kind: 'file', name: parts[parts.length - 1], path: file.path, file });
    }
    const finalize = (node) => {
      const dirs = [...node.dirs.values()]
        .sort((a, b) => a.name.localeCompare(b.name, 'ru'))
        .map((d) => ({ kind: 'dir', name: d.name, path: d.path, totalBytes: d.totalBytes, fileCount: d.fileCount, children: finalize(d) }));
      const leafFiles = node.files.sort((a, b) => a.name.localeCompare(b.name, 'ru'));
      return [...dirs, ...leafFiles];
    };
    return finalize(root);
  }

  function formatJsonPreview(text) {
    try {
      JSON.parse(text);
    } catch {
      return text;
    }
    // Re-indent the original tokens. Converting their values through Number
    // would round large integers and replace overflowing exponents with null.
    const tokens = text.match(/"(?:\\.|[^"\\])*"|[{}\[\],:]|[^\s{}\[\],:"]+/g);
    const parts = [];
    let depth = 0;
    const newline = () => parts.push('\n', '  '.repeat(depth));
    for (const [index, token] of tokens.entries()) {
      if (token === '{' || token === '[') {
        parts.push(token);
        if (++depth > 32) return text;
        if (tokens[index + 1] !== '}' && tokens[index + 1] !== ']') newline();
      } else if (token === '}' || token === ']') {
        depth--;
        if (tokens[index - 1] !== '{' && tokens[index - 1] !== '[') newline();
        parts.push(token);
      } else if (token === ',') {
        parts.push(',');
        newline();
      } else {
        parts.push(token === ':' ? ': ' : token);
      }
    }
    return parts.join('');
  }

  function parseDelimitedTable(text, delimiter = ',', truncated = false) {
    const rows = [];
    let row = [];
    let cell = '';
    let inQuotes = false;
    let rowHasQuotedField = false;
    const src = String(text || '');
    for (let i = 0; i < src.length; i++) {
      const ch = src[i];
      if (inQuotes) {
        if (ch === '"' && src[i + 1] === '"') {
          cell += '"';
          i++;
        } else if (ch === '"') {
          inQuotes = false;
        } else {
          cell += ch;
        }
      } else if (ch === '"' && cell === '') {
        inQuotes = true;
        rowHasQuotedField = true;
      } else if (ch === delimiter) {
        row.push(cell);
        cell = '';
      } else if (ch === '\n' || ch === '\r') {
        if (ch === '\r' && src[i + 1] === '\n') i++;
        row.push(cell);
        cell = '';
        if (rowHasQuotedField || row.length > 1 || row[0] !== '') rows.push(row);
        row = [];
        rowHasQuotedField = false;
        if (rows.length >= 301) {
          for (let rest = i + 1; rest < src.length; rest++) {
            if (src[rest] !== '\r' && src[rest] !== '\n') {
              return { headers: rows[0], rows: rows.slice(1), rowsTruncated: true };
            }
          }
          break;
        }
      } else {
        cell += ch;
      }
    }
    let rowsTruncated = false;
    // Only the end of the full file can terminate a record without a newline.
    if (!truncated && (rowHasQuotedField || cell !== '' || row.length > 0)) {
      row.push(cell);
      if (rows.length < 301) rows.push(row);
      else rowsTruncated = true;
    }
    if (!rows.length) return { headers: [], rows: [], rowsTruncated: false };
    return { headers: rows[0], rows: rows.slice(1), rowsTruncated };
  }

  function detectNumericColumns(headers, rows) {
    const sample = (rows || []).slice(0, 40);
    const numRe = /^[-+]?\d+(?:[.,]\d+)?(?:e[-+]?\d+)?%?$/i;
    return (headers || []).map((_, colIdx) => {
      let nonEmpty = 0;
      let numeric = 0;
      for (const r of sample) {
        const val = String(r[colIdx] ?? '').trim();
        if (!val || val === '—' || val === '-') continue;
        nonEmpty++;
        if (numRe.test(val)) numeric++;
      }
      return nonEmpty > 0 && numeric === nonEmpty;
    });
  }

  function clampSplitWidths({ containerWidth, prefScope, prefTree, filtersCollapsed, userPinnedFilters }) {
    const w = Number.isFinite(containerWidth) && containerWidth > 0 ? containerWidth : 1280;
    const autoCompact = w <= SINGLE_PANE_MAX || (w < COMPACT_BREAKPOINT && !userPinnedFilters);
    const effectiveCollapsed = Boolean(filtersCollapsed || autoCompact);
    const inspectorMin = w < COMPACT_BREAKPOINT ? 340 : 360;

    if (effectiveCollapsed) {
      const maxTree = Math.max(TREE_MIN, Math.min(TREE_MAX, w - inspectorMin - 1));
      const treeWidth = Math.round(Math.min(Math.max(prefTree || 316, TREE_MIN), maxTree));
      return { scopeWidth: Math.round(prefScope || 232), treeWidth, effectiveCollapsed: true, autoCompact };
    }

    const totalBudget = Math.max(SCOPE_MIN + TREE_MIN, w - inspectorMin - 2);
    let treeWidth = Math.min(Math.max(prefTree || 316, TREE_MIN), TREE_MAX);
    let scopeWidth = Math.min(Math.max(prefScope || 232, SCOPE_MIN), SCOPE_MAX);

    if (scopeWidth + treeWidth > totalBudget) {
      // Elastic push-back: shrink Scope down toward SCOPE_MIN first so Tree can expand smoothly
      scopeWidth = Math.max(SCOPE_MIN, totalBudget - treeWidth);
      if (scopeWidth + treeWidth > totalBudget) {
        treeWidth = Math.max(TREE_MIN, totalBudget - scopeWidth);
      }
    }
    return {
      scopeWidth: Math.round(scopeWidth),
      treeWidth: Math.round(treeWidth),
      effectiveCollapsed: false,
      autoCompact: false,
    };
  }

  // --- Lightweight First-Party Keyed VDOM ---
  function h(tag, props, ...children) {
    const flat = [];
    const push = (items) => {
      for (const item of items) {
        if (Array.isArray(item)) push(item);
        else if (item !== null && item !== undefined && item !== false && item !== true) {
          flat.push(typeof item === 'object' ? item : { tag: '#text', text: String(item), key: null });
        }
      }
    };
    push(children);
    const p = props || {};
    return { tag, props: p, children: flat, key: p.key !== undefined ? String(p.key) : null };
  }

  function applyProp(el, name, prevVal, nextVal) {
    if (name === 'key') return;
    if (name.startsWith('on') && typeof nextVal === 'function') {
      const evt = name.slice(2).toLowerCase();
      if (!el._richiHandlers) el._richiHandlers = {};
      if (!(evt in el._richiHandlers)) {
        el.addEventListener(evt, (e) => {
          const fn = el._richiHandlers[evt];
          if (fn) return fn(e);
          return undefined;
        });
      }
      el._richiHandlers[evt] = nextVal;
      return;
    }
    if (name.startsWith('on') && !nextVal && el._richiHandlers) {
      el._richiHandlers[name.slice(2).toLowerCase()] = null;
      return;
    }
    if (prevVal === nextVal && name !== 'value' && name !== 'checked' && name !== 'selected') return;
    if (name === 'className') {
      el.className = nextVal || '';
    } else if (name === 'value') {
      const str = nextVal === undefined || nextVal === null ? '' : String(nextVal);
      if (el.tagName === 'OPTION' || el.tag === 'option') {
        el.setAttribute('value', str);
        el.value = str;
      } else if (el.value !== str) {
        el.value = str;
      }
    } else if (['checked', 'disabled', 'hidden', 'selected', 'readOnly', 'required'].includes(name)) {
      const flag = Boolean(nextVal);
      if (el[name] !== flag) el[name] = flag;
    } else if (name === 'srcdoc') {
      const doc = String(nextVal ?? '');
      if (el.srcdoc !== doc) el.srcdoc = doc;
    } else if (name === 'style' && typeof nextVal === 'object' && nextVal !== null) {
      el.removeAttribute('style');
      for (const [k, v] of Object.entries(nextVal)) {
        if (v === null || v === undefined) continue;
        if (k.startsWith('--') && typeof el.style?.setProperty === 'function') {
          el.style.setProperty(k, String(v));
        } else {
          el.style[k] = String(v);
        }
      }
    } else if (nextVal === null || nextVal === undefined || nextVal === false) {
      el.removeAttribute(name);
    } else {
      el.setAttribute(name, nextVal === true ? '' : String(nextVal));
    }
  }

  function createDom(vnode) {
    if (vnode.tag === '#text') {
      const node = document.createTextNode(vnode.text);
      vnode.el = node;
      return node;
    }
    const el = document.createElement(vnode.tag);
    vnode.el = el;
    const isSelect = vnode.tag === 'select';
    for (const [k, v] of Object.entries(vnode.props)) {
      if (isSelect && k === 'value') continue;
      applyProp(el, k, undefined, v);
    }
    for (const child of vnode.children) {
      el.appendChild(createDom(child));
    }
    if (isSelect && 'value' in vnode.props) {
      applyProp(el, 'value', undefined, vnode.props.value);
    }
    return el;
  }

  function patchNode(parent, oldVNode, newVNode) {
    if (!oldVNode && newVNode) {
      parent.appendChild(createDom(newVNode));
      return newVNode;
    }
    if (oldVNode && !newVNode) {
      if (oldVNode.el && oldVNode.el.parentNode === parent) parent.removeChild(oldVNode.el);
      return null;
    }
    if (oldVNode.tag !== newVNode.tag || oldVNode.key !== newVNode.key) {
      const created = createDom(newVNode);
      if (oldVNode.el && oldVNode.el.parentNode === parent) parent.replaceChild(created, oldVNode.el);
      else parent.appendChild(created);
      return newVNode;
    }
    const el = (newVNode.el = oldVNode.el);
    if (newVNode.tag === '#text') {
      if (oldVNode.text !== newVNode.text) el.nodeValue = newVNode.text;
      return newVNode;
    }
    const oldProps = oldVNode.props;
    const newProps = newVNode.props;
    const isSelect = newVNode.tag === 'select';
    for (const k of Object.keys(oldProps)) {
      if (!(k in newProps)) applyProp(el, k, oldProps[k], undefined);
    }
    for (const [k, v] of Object.entries(newProps)) {
      if (isSelect && k === 'value') continue;
      applyProp(el, k, oldProps[k], v);
    }
    patchChildren(el, oldVNode.children, newVNode.children);
    if (isSelect && 'value' in newProps) {
      applyProp(el, 'value', oldProps.value, newProps.value);
    }
    return newVNode;
  }

  function patchChildren(parent, oldChildren, newChildren) {
    const oldKeyed = new Map();
    for (const c of oldChildren) {
      if (c.key !== null) oldKeyed.set(c.key, c);
    }
    let unkeyedIdx = 0;
    const nextEls = [];
    for (let i = 0; i < newChildren.length; i++) {
      const next = newChildren[i];
      let match = null;
      if (next.key !== null) {
        match = oldKeyed.get(next.key) || null;
        if (match) oldKeyed.delete(next.key);
      } else {
        while (unkeyedIdx < oldChildren.length && oldChildren[unkeyedIdx].key !== null) unkeyedIdx++;
        if (unkeyedIdx < oldChildren.length) match = oldChildren[unkeyedIdx++];
      }
      if (match) patchNode(parent, match, next);
      else createDom(next);
      nextEls.push(next.el);
    }
    const keptEls = new Set(nextEls);
    for (const oldChild of oldChildren) {
      if (oldChild.el && !keptEls.has(oldChild.el) && oldChild.el.parentNode === parent) {
        parent.removeChild(oldChild.el);
      }
    }
    for (let i = 0; i < nextEls.length; i++) {
      const node = nextEls[i];
      const currentAtPos = parent.childNodes[i] || null;
      if (currentAtPos !== node) parent.insertBefore(node, currentAtPos);
    }
  }
  // storage-pure: end.

  const mountRoot = document.getElementById('storage-panel');
  if (!mountRoot) return;

  function loadLayoutPrefs() {
    try {
      const parsed = JSON.parse(localStorage.getItem(LAYOUT_STORAGE_KEY) || 'null');
      if (parsed && typeof parsed === 'object') return parsed;
    } catch {
      // Ignore storage restrictions
    }
    return {};
  }

  function saveLayoutPrefs(prefs) {
    try {
      localStorage.setItem(LAYOUT_STORAGE_KEY, JSON.stringify(prefs));
    } catch {
      // Ignore storage restrictions
    }
  }

  const savedPrefs = loadLayoutPrefs();

  const markdownTokens = new RegExp([
    /\\[\\`*_[\]()|!<>]/,
    /``(?<quoted>(?:[^`]|`(?!`))+)``|`(?<code>[^`]+)`/,
    /!?\[(?<label>[^\[\]]*)\]\((?<target>(?:[^\s()]|\([^\s()]*\))+)\)/,
    /\*{1,3}|_{1,3}/,
  ].map(pattern => pattern.source).join('|'), 'gu');

  function markdownInline(text) {
    // Pair delimiters in one pass so unmatched emphasis never rescans a long report.
    const stack = [];
    let parts = [];
    let last = 0;
    for (const match of text.matchAll(markdownTokens)) {
      const token = match[0];
      const { quoted, code, label, target } = match.groups;
      const end = match.index + token.length;
      const marker = token[0] === '*' || token[0] === '_';
      const before = text[match.index - 1] || '';
      const after = text[end] || '';
      const close = marker && stack.at(-1)?.token === token && /\S/.test(before) &&
        (token[0] === '*' || !/[\p{L}\p{N}]/u.test(after));
      if (marker && !close && (stack.length >= 8 || !/\S/.test(after) ||
          (token[0] === '_' && /[\p{L}\p{N}]/u.test(before)))) continue;
      if (match.index > last) parts.push(text.slice(last, match.index));
      if (token.startsWith('\\')) parts.push(token.slice(1));
      else if (quoted || code) parts.push(h('code', null, quoted || code));
      else if (token.startsWith('!')) parts.push(label);
      else if (target) parts.push(markdownLink(markdownInline(label), target, token));
      else if (close) {
        const inner = token.length === 3 ? h('em', null, parts) : parts;
        parts = stack.pop().parts;
        parts.push(h(token.length === 1 ? 'em' : 'strong', null, inner));
      } else {
        stack.push({ token, parts });
        parts = [];
      }
      last = end;
    }
    if (last < text.length) parts.push(text.slice(last));
    while (stack.length) {
      const open = stack.pop();
      open.parts.push(open.token, parts);
      parts = open.parts;
    }
    return parts;
  }

  function markdownCells(line) {
    const cells = [''];
    for (const token of line.trim().match(/\\[\\|]|./gsu) || []) {
      if (token === '|') cells.push('');
      else cells[cells.length - 1] += token === '\\|' ? '|' : token;
    }
    if (cells[0] === '') cells.shift();
    if (cells[cells.length - 1] === '') cells.pop();
    return cells.map(value => value.trim());
  }

  function markdownTableColumns(lines, start) {
    const separator = lines[start + 1];
    if (!lines[start].includes('|') || !separator?.includes('|') || !/^[\s|:-]+$/.test(separator)) return null;
    const columns = markdownCells(separator);
    return columns.length && columns.every(cell => /^:?-+:?$/.test(cell)) ? columns : null;
  }

  function markdownBlockContinues(lines, i) {
    return lines[i]?.trim() && !markdownBlockStart.test(lines[i]) && !markdownTableColumns(lines, i);
  }

  function markdownTable(lines, start) {
    const columns = markdownTableColumns(lines, start);
    if (!columns) return null;
    const header = markdownCells(lines[start]);
    const rows = [];
    let end = start + 2;
    // A row without pipes still has one cell and must pass the same width check.
    while (markdownBlockContinues(lines, end)) {
      rows.push(markdownCells(lines[end++]));
    }
    // Padding or discarding cells can silently move a measurement to another column.
    if (header.length !== columns.length || rows.some(row => row.length !== columns.length)) {
      return { end, node: h('div', null,
        h('div', { className: 'st-banner is-warn', role: 'status' },
          'В строках таблицы разное число ячеек. Показан исходник таблицы.'),
        h('pre', null, lines.slice(start, end).join('\n'))) };
    }
    const align = columns.map(cell => cell.endsWith(':') ? cell.startsWith(':') ? 'center' : 'right' : 'left');
    const renderRow = (cells, tag) => h('tr', null, cells.map((value, i) =>
      h(tag, { style: { textAlign: align[i] }, scope: tag === 'th' ? 'col' : null }, markdownInline(value))));
    return { end, node: h('div', { className: 'st-md-table', tabindex: '0' },
      h('table', null, h('thead', null, renderRow(header, 'th')), h('tbody', null, rows.map(row => renderRow(row, 'td'))))) };
  }

  const markdownBlockStart = /^ {0,3}(?:`{3,}|~{3,}|#{1,6}(?:\s|$)|>|(?:[-*+]|\d{1,9}[.)])\s+|---+\s*$)/;
  const markdownListItem = /^( {0,3})([-*+]|\d{1,9}[.)])([ \t]+)(.*)$/;

  function markdownList(lines, start, depth) {
    const [, indent, marker] = markdownListItem.exec(lines[start]);
    const ordered = /^\d/.test(marker);
    const items = [];
    let end = start;
    while (end < lines.length) {
      const match = markdownListItem.exec(lines[end]);
      if (!match || match[1] !== indent || /^\d/.test(match[2]) !== ordered) break;
      const item = [match[4]];
      const width = match[0].length - match[4].length;
      end++;
      while (end < lines.length) {
        const line = lines[end];
        const spaces = line.length - line.trimStart().length;
        if (line.trim() && spaces <= indent.length) break;
        item.push(line.slice(Math.min(spaces, width)));
        end++;
      }
      items.push(h('li', null, markdownBlocks(item, depth + 1)));
    }
    const node = ordered ? h('ol', { start: parseInt(marker, 10) }, items) : h('ul', null, items);
    return { end, node };
  }

  function markdownBlocks(lines, depth = 0) {
    if (depth >= 12) return [h('pre', null, lines.join('\n'))];
    const blocks = [];
    let i = 0;
    while (i < lines.length) {
      const line = lines[i];
      if (!line.trim()) { i++; continue; }
      const fence = /^ {0,3}(`{3,}|~{3,})/.exec(line);
      const heading = /^ {0,3}(#{1,6})(?:[ \t]+|$)(.*)$/.exec(line);
      if (fence) {
        const start = ++i;
        const closing = new RegExp('^ {0,3}' + fence[1][0] + '{' + fence[1].length + ',}\\s*$');
        while (i < lines.length && !closing.test(lines[i])) i++;
        blocks.push(h('pre', null, h('code', null, lines.slice(start, i).join('\n'))));
        i++;
      } else if (heading) {
        blocks.push(h('h' + heading[1].length, null, markdownInline(heading[2].trimEnd().replace(/(?:^|\s)#+$/, ''))));
        i++;
      } else if (/^ {0,3}>/.test(line)) {
        const quote = [];
        while (i < lines.length && /^ {0,3}>/.test(lines[i])) quote.push(lines[i++].replace(/^ {0,3}> ?/, ''));
        blocks.push(h('blockquote', null, markdownBlocks(quote, depth + 1)));
      } else if (/^ {0,3}---+\s*$/.test(line)) {
        blocks.push(h('hr'));
        i++;
      } else if (markdownListItem.test(line)) {
        const list = markdownList(lines, i, depth);
        blocks.push(list.node);
        i = list.end;
      } else {
        const table = markdownTable(lines, i);
        if (table) {
          blocks.push(table.node);
          i = table.end;
          continue;
        }
        const para = [lines[i++]];
        while (markdownBlockContinues(lines, i)) {
          para.push(lines[i++]);
        }
        blocks.push(h('p', null, markdownInline(para.join(' '))));
      }
    }
    return blocks;
  }

  function renderSafeMarkdown(sourceText) {
    const lines = String(sourceText || '').replace(/\r\n?/g, '\n').split('\n');
    return h('div', { key: 'viewer-md', className: 'st-md-box', tabindex: '0',
      onScroll: event => rememberFilePosition(event.currentTarget) }, markdownBlocks(lines));
  }

  function markdownLink(label, target, original) {
    if (!label.length || /[\\\s\x00-\x1f\x7f]/.test(target)) return original;
    if (/^https?:\/\/[^/]/i.test(target)) {
      try {
        const url = new URL(target);
        if (!url.hostname || url.username || url.password) return original;
        return h('a', { className: 'st-md-link', href: url.href, title: url.href,
          target: '_blank', rel: 'noopener noreferrer', referrerpolicy: 'no-referrer' }, label);
      } catch {
        return original;
      }
    }

    const isArtifact = target.startsWith('richi://artifact/') || /^ra:[a-zA-Z0-9_-]+$/.test(target);
    if (!isArtifact && /^(?:[a-z][a-z0-9+.-]*:|\/)|[?#]/i.test(target)) return original;
    return h('button', { type: 'button', className: 'st-md-link', title: target,
      onClick: () => followMarkdownLink(target, isArtifact) }, label);
  }

  function markdownPath(source, target) {
    const parts = source.split('/').slice(0, -1);
    try {
      for (const raw of target.split('/')) {
        const segment = decodeURIComponent(raw);
        if (!segment || /[\/\\\x00-\x1f\x7f]/.test(segment)) return null;
        if (segment === '..') {
          if (!parts.pop()) return null;
        } else if (segment !== '.') {
          parts.push(segment);
        }
      }
      return parts.join('/');
    } catch {
      return null;
    }
  }

  function buildSandboxedSrcdoc(rawHtml) {
    const innerCsp =
      "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src data:;\">";
    return `<!doctype html><html><head><meta charset="utf-8">${innerCsp}</head><body>${String(rawHtml || '')}</body></html>`;
  }

  // --- Reactive Store ---
  const state = {
    initialized: false,
    mainTab: 'catalog', // 'catalog' | 'diff' | 'admin'
    explorerMode: 'tree', // 'tree' | 'list'
    treeGroupBy: 'sections', // 'sections' | 'cards'

    // Spatial & Resizer State
    containerWidth: 1280,
    prefScopeWidth: Number(savedPrefs.scopeWidth) || 232,
    prefTreeWidth: Number(savedPrefs.treeWidth) || 316,
    filtersCollapsed: Boolean(savedPrefs.filtersCollapsed),
    userPinnedFilters: false,
    drawerOpen: false,
    treeCollapsed: false,
    diffLeftPct: Number(savedPrefs.diffLeftPct) || 50,
    diffWrapLines: savedPrefs.diffWrapLines !== false,
    tableColWidths: {}, // tableKey -> number[]
    tableCellWrap: false,

    overview: null,
    overviewLoading: false,
    expectedStoreKey: null,
    databaseReplacedMessage: '',
    storeFrozen: false,

    // Scope & Filters
    project: '',
    scope: 'all', // 'all' | 'general' | 'task'
    task: '',
    role: '', // '' | 'produced' | 'used'
    typeFilter: '',
    tag: '',

    // Smart Task Search Combobox
    taskSearchQuery: '',
    taskDropdownOpen: false,
    taskOnlyWithArtifacts: true,
    taskSearchResults: [],
    taskSearchLoading: false,

    // Tree & Catalog data
    query: '',
    suggestions: [],
    suggestOpen: false,
    suggestIndex: -1,
    treeCards: [],
    cards: [],
    cardsLoaded: false,
    lastFilterKey: '',
    listLoading: false,
    listError: '',
    hasMoreCards: false,
    nextCardsAfter: null,
    allMaterialsCount: null,
    treeError: '',
    treeTruncated: false,
    treeFilesTruncated: false,
    treeLinksTruncated: {},
    expandedTreeNodes: new Set(),
    collapsedSections: new Set(),

    // Workspace Inspector & File Viewer
    mobileDetailOpen: false,
    selectedVersionUri: '',
    latestVersionUri: '',
    selectedFilePath: '',
    showData: null,
    versionsList: [],
    fileContent: null,
    fileLoading: false,
    fileError: '',
    fileViewRaw: false,
    fileWordWrap: false,
    fileFindQuery: '',
    fileLinkPages: [],
    graphPages: new Map(),
    inspectorSubTab: 'files', // 'files' | 'forks' | 'tasks'
    taskPages: [],
    taskPagesError: '',

    // Tag & Link Forms
    newTagInput: '',
    linkTaskInput: '',
    linkTaskProject: '',
    linkTaskFilterQuery: '',
    linkTaskResults: [],
    linkTaskError: '',
    reasonModal: null,

    // Diff State
    diffArtifactId: '',
    diffCustomInput: false,
    diffBeforeUri: '',
    diffAfterUri: '',
    diffContext: null,
    submittedDiff: null,
    diffDraftProject: null,
    diffData: null,
    diffLoading: false,
    diffError: '',
    diffFilePreview: null,
    diffPreviewChoice: null,
    diffVersions: null,

    // Control Panel State
    verifySelected: false,
    verifiedScope: '',
    verifyReport: null,
    verifyRunning: false,
    repackMode: 'compress',
    repackReport: null,
    repackRunning: false,
    optimizeReport: null,
    optimizeRunning: false,
    bundleScenario: 'backup',

    toast: '',
    toastError: false,
    manualCopy: '',
  };

  let vdomRoot = null;
  let visibleFileTab = null;
  let overviewController = null;
  let listController = null;
  let suggestController = null;
  let detailController = null;
  let graphController = null;
  let fileController = null;
  let tasksController = null;
  let diffController = null;
  let diffPreviewController = null;
  let visitedComparison = null;
  const readingPositions = new Map();
  let displayedComparison = null;
  let comparisonInteraction = 0;
  let taskSearchController = null;
  let linkTaskController = null;
  let suggestTimer = null;
  let taskSearchTimer = null;
  let activationSeq = 0;
  let failedOpen = null;
  let clearingSecret = false;

  function persistLayout() {
    saveLayoutPrefs({
      scopeWidth: state.prefScopeWidth,
      treeWidth: state.prefTreeWidth,
      filtersCollapsed: state.filtersCollapsed,
      diffLeftPct: state.diffLeftPct,
      diffWrapLines: state.diffWrapLines,
    });
  }

  function readEditSecret() {
    try {
      return sessionStorage.getItem(SECRET_STORAGE_KEY) || '';
    } catch {
      return '';
    }
  }

  function clearEditSecret() {
    if (clearingSecret) return;
    clearingSecret = true;
    try {
      try {
        sessionStorage.removeItem(SECRET_STORAGE_KEY);
      } catch {
        // Ignore storage access errors.
      }
      if (state.overview) {
        state.overview.editing = false;
        state.overview.writable = false;
        state.overview.task_corrections_available = false;
        state.overview.verify_available = false;
        state.overview.repack_available = false;
        state.overview.optimize_available = false;
      }
      updateHostStatusNote(state.overview);
      globalThis.RichiMapHost?.onAuthLost?.();
    } finally {
      clearingSecret = false;
    }
  }

  function isCatalogWritable(ov) {
    if (state.storeFrozen) return false;
    return ov?.writable ?? (Boolean(ov?.editing) && ov?.store_status === 'ready');
  }

  function canCorrectTasks(ov) {
    if (state.storeFrozen) return false;
    return ov?.task_corrections_available ?? isCatalogWritable(ov);
  }

  function canVerifyStore(ov) {
    if (state.storeFrozen) return false;
    return ov?.verify_available ?? (Boolean(ov?.editing) && ['ready', 'legacy_schema_6'].includes(ov?.store_status));
  }

  function canRepackStore(ov) {
    if (state.storeFrozen) return false;
    return ov?.repack_available ?? isCatalogWritable(ov);
  }

  function canOptimizeStore(ov) {
    if (state.storeFrozen) return false;
    return (
      ov?.optimize_available ??
      (Boolean(ov?.editing) && ['ready', 'legacy_schema_6', 'migration_required', 'unavailable'].includes(ov?.store_status))
    );
  }

  function updateHostStatusNote(ov) {
    const note = isCatalogWritable(ov)
      ? 'Хранилище · изменения сохраняются в workspace'
      : ov?.editing && ov?.store_status === 'legacy_schema_6'
        ? 'Хранилище · схема v6 (только чтение до migrate)'
        : 'Хранилище · только чтение';
    globalThis.RichiMapHost?.setStatusNote?.(note);
    const dn = document.getElementById('data-note');
    if (dn && !mountRoot.hidden) dn.textContent = note;
  }

  function handleResponseError(res, data) {
    const code = data?.code || '';
    if (res.status === 403 && code === 'not_editing') {
      clearEditSecret();
      render();
    } else if (res.status === 409 && code === 'store_changed') {
      globalThis.RichiMapHost?.onStoreChanged?.();
    } else if (res.status === 409 && code === 'database_replaced') {
      state.databaseReplacedMessage =
        data?.error || 'Файл базы данных на диске был заменён или восстановлен. Перезапустите richi map для этого пространства.';
      render();
    }
    const err = new Error(data?.error || `HTTP ${res.status}`);
    err.status = res.status;
    err.code = code;
    err.details = data || {};
    return err;
  }

  function render() {
    if (!mountRoot.hidden && mountRoot.clientWidth > 0) {
      state.containerWidth = mountRoot.clientWidth;
    }
    const openingReader = state.containerWidth <= SINGLE_PANE_MAX && state.mobileDetailOpen &&
      state.showData && document.activeElement?.closest?.('.st-list-col');
    vdomRoot = patchNode(mountRoot, vdomRoot, renderApp());
    if (state.reasonModal && !mountRoot.hidden) {
      const dialog = document.getElementById('st-reason-dialog');
      if (dialog && !dialog.open) dialog.showModal();
    } else if (mountRoot.hidden) {
      document.getElementById('st-reason-dialog')?.close();
    }
    if (openingReader) document.getElementById('st-explorer-back')?.focus();

    const tab = mountRoot.querySelector?.('.st-file-pill[aria-selected="true"]');
    if (tab && tab !== visibleFileTab && tab.offsetWidth) {
      const strip = tab.parentElement;
      const bounds = strip.getBoundingClientRect();
      const active = tab.getBoundingClientRect();
      if (active.left < bounds.left) strip.scrollLeft += active.left - bounds.left;
      else if (active.right > bounds.right) strip.scrollLeft += active.right - bounds.right;
    }
    visibleFileTab = tab?.offsetWidth ? tab : null;
  }

  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver((entries) => {
      if (mountRoot.hidden) return;
      const w = Math.round(entries[0]?.contentRect?.width || mountRoot.clientWidth || 0);
      if (w > 0 && Math.abs(w - state.containerWidth) >= 2) {
        state.containerWidth = w;
        if (w >= COMPACT_BREAKPOINT && state.drawerOpen) state.drawerOpen = false;
        render();
      }
    });
    ro.observe(mountRoot);
  }

  function setToast(text, isError = false, manualCopy = '') {
    state.manualCopy = manualCopy;
    state.toast = text;
    state.toastError = isError;
    render();
  }

  function normFold(val) {
    return String(val || '').toLocaleLowerCase('ru').replace(/ё/g, 'е');
  }

  async function readApiResponse(res) {
    if (!res.ok) throw handleResponseError(res, await res.json().catch(() => null));
    let data;
    try {
      data = await res.json();
    } catch (error) {
      if (error.name === 'AbortError') throw error;
    }
    if (!data || typeof data !== 'object' || Array.isArray(data)) {
      throw new TypeError('Не удалось прочитать ответ сервера.');
    }
    return data;
  }

  async function apiGet(path, params = {}, signal = undefined) {
    const qs = new URLSearchParams();
    for (const [k, v] of Object.entries(params)) {
      if (v !== null && v !== undefined && v !== '') qs.set(k, String(v));
    }
    const url = qs.toString() ? `${path}?${qs.toString()}` : path;
    const secret = readEditSecret();
    const headers = {};
    if (secret) headers[SECRET_HEADER] = secret;
    if (state.expectedStoreKey) headers[STORE_HEADER] = state.expectedStoreKey;
    const res = await fetch(url, { cache: 'no-store', headers, signal }).catch(error => {
      if (error.name === 'TypeError') throw new TypeError('Не удалось связаться с сервером карты.');
      throw error;
    });
    return readApiResponse(res);
  }

  async function apiPost(path, body) {
    const secret = readEditSecret();
    const headers = { 'Content-Type': 'application/json' };
    if (secret) headers[SECRET_HEADER] = secret;
    if (state.expectedStoreKey) headers[STORE_HEADER] = state.expectedStoreKey;
    const res = await fetch(path, {
      method: 'POST',
      cache: 'no-store',
      headers,
      body: JSON.stringify(body),
    });
    return readApiResponse(res);
  }

  function syncUrlHash(push = false, {
    project = state.project, uri = state.selectedVersionUri, file = state.selectedFilePath,
  } = {}) {
    if (mountRoot.hidden) return;
    const withFile = state.mainTab === 'catalog' && state.mobileDetailOpen;
    const submitted = state.submittedDiff;
    const comparison = submitted?.project === project && submitted.store === state.expectedStoreKey ? submitted : null;
    const targetHash = buildStorageHash({
      tab: state.mainTab,
      project,
      scope: state.scope,
      task: state.scope === 'task' ? state.task : '',
      role: state.scope === 'task' ? state.role : '',
      type: state.typeFilter,
      tag: state.tag,
      uri: withFile ? uri : '',
      detail: state.inspectorSubTab,
      file: withFile ? file : '',
      inputMode: comparison?.mode || (state.diffCustomInput ? 'manual' : 'card'),
      ...comparison?.preview,
      before: comparison?.before,
      after: comparison?.after,
    });
    if (location.hash === targetHash) return;
    rememberOutgoingComparison();
    const next = push ? { richiStorage: true } : { ...history.state };
    delete next.richiReading;
    setCatalogSearchOnEntry(next, targetHash);
    if (push) history.pushState(next, '', targetHash);
    else history.replaceState(next, '', targetHash);
  }

  function currentFilterParams(scope = state.scope) {
    const p = {};
    if (state.project) p.project = state.project;
    if (scope === 'general') p.general = 1;
    else if (scope === 'task' && state.task) {
      p.task = state.task;
      if (state.role) p.role = state.role;
    }
    if (state.typeFilter) p.type = state.typeFilter;
    if (state.tag) p.tag = state.tag;
    return p;
  }

  // --- Data Loaders ---
  async function loadOverview(deep = false) {
    if (overviewController) overviewController.abort();
    const ctrl = new AbortController();
    overviewController = ctrl;
    const sentSecret = readEditSecret();
    state.overviewLoading = true;
    render();
    try {
      const data = await apiGet('/api/storage/overview', deep ? { deep: 1 } : {}, ctrl.signal);
      if (ctrl !== overviewController) return;
      if (data.store_key) {
        if (state.expectedStoreKey && state.expectedStoreKey !== data.store_key) {
          globalThis.RichiMapHost?.onStoreChanged?.();
          return;
        }
        state.expectedStoreKey = data.store_key;
      }
      state.databaseReplacedMessage = '';
      if (!deep && state.overview?.storage_stats && !data.storage_stats) {
        data.storage_stats = state.overview.storage_stats;
      }
      state.overview = data;
      if (sentSecret && sentSecret === readEditSecret() && !data.editing) {
        clearEditSecret();
      } else {
        updateHostStatusNote(data);
      }
    } catch (err) {
      if (err.name === 'AbortError') return;
      setToast(err.message, true);
    } finally {
      if (ctrl === overviewController) {
        state.overviewLoading = false;
        render();
      }
    }
  }

  function seedDefaultExpandedTree(treeCards) {
    if (state.expandedTreeNodes.size > 0) return;
    for (const card of treeCards.slice(0, 8)) {
      state.expandedTreeNodes.add(`card:${card.artifact_id}`);
      if (card.versions?.length) {
        const latest = card.versions[card.versions.length - 1];
        state.expandedTreeNodes.add(`ver:${latest.version_uri}`);
        for (const v of card.versions) {
          if (v.matched_in_scope && card.versions.length <= 3) {
            state.expandedTreeNodes.add(`ver:${v.version_uri}`);
          }
          for (const f of v.files || []) {
            const parts = f.path.split('/');
            if (parts.length > 1) {
              state.expandedTreeNodes.add(`dir:${v.version_uri}:${parts[0]}`);
            }
          }
        }
      }
    }
  }

  function dismissReasonDialog() {
    const dlg = document.getElementById('st-reason-dialog');
    if (dlg?.open) dlg.close();
    if (!state.storeFrozen) state.reasonModal = null;
  }

  function clearSelection() {
    dismissReasonDialog();
    detailController?.abort();
    graphController?.abort();
    fileController?.abort();
    tasksController?.abort();
    linkTaskController?.abort();
    detailController = graphController = fileController = tasksController = linkTaskController = null;
    Object.assign(state, {
      graphPages: new Map(), showData: null, selectedVersionUri: '', selectedFilePath: '', latestVersionUri: '',
      versionsList: [], fileContent: null, fileError: '', fileLoading: false, fileFindQuery: '',
      fileLinkPages: [], taskPages: [], taskPagesError: '', reasonModal: null,
      newTagInput: '', linkTaskInput: '', linkTaskProject: '', linkTaskFilterQuery: '', linkTaskResults: [], linkTaskError: '',
    });
  }

  function applyCatalogFilters() {
    ++activationSeq;
    failedOpen = null;
    if (state.toastError) state.toast = '';
    state.mobileDetailOpen = false;
    syncUrlHash(true);
    return loadCatalogList(false);
  }

  async function loadCatalogList(append = false, { keepSelection = false, suggest = true } = {}) {
    if (state.scope === 'general' && !state.project) {
      if (state.overview?.projects?.length) state.project = state.overview.projects[0].id;
      else state.scope = 'all';
    }
    if (state.diffContext && state.diffContext !== diffContextKey()) clearDiffResult();
    if (listController) listController.abort();
    const ctrl = new AbortController();
    listController = ctrl;
    const baseParams = currentFilterParams();
    const filterKey = JSON.stringify(baseParams);
    const previousCard = state.showData?.artifact_id;
    if (filterKey !== state.lastFilterKey || !state.overview || !['ready', 'legacy_schema_6'].includes(state.overview.store_status)) {
      clearSelection();
      Object.assign(state, {
        cards: [], treeCards: [], cardsLoaded: false, hasMoreCards: false, nextCardsAfter: null,
        allMaterialsCount: null, treeTruncated: false, treeFilesTruncated: false, treeLinksTruncated: {}, treeError: '',
      });
      state.lastFilterKey = filterKey;
      clearTimeout(suggestTimer);
      suggestController?.abort();
      suggestController = null;
      state.suggestions = [];
      state.suggestOpen = false;
      if (suggest && state.query) triggerSuggest(state.query);
    }
    state.listError = '';
    if (!state.overview || !['ready', 'legacy_schema_6'].includes(state.overview.store_status)) {
      state.listLoading = false;
      render();
      return;
    }
    state.listLoading = true;
    render();
    try {
      const listReq = apiGet(
        '/api/artifacts/list',
        { ...baseParams, limit: 50, after: append ? state.nextCardsAfter : '' },
        ctrl.signal
      );
      const countReq = append
        ? Promise.resolve(null)
        : apiGet('/api/artifacts/list', { ...currentFilterParams('all'), count: 1 }, ctrl.signal).catch(() => null);
      const treeReq = append
        ? Promise.resolve(null)
        : apiGet('/api/storage/tree', baseParams, ctrl.signal).catch((err) => ({ error: err.message }));
      const [page, countRes, treeRes] = await Promise.all([listReq, countReq, treeReq]);
      if (ctrl !== listController) return;
      const rows = Array.isArray(page.rows) ? page.rows : [];
      state.cards = append ? [...state.cards, ...rows] : rows;
      state.cardsLoaded = true;
      state.hasMoreCards = Boolean(page.has_more);
      state.nextCardsAfter = page.next_after || null;
      if (!append) {
        state.treeError = treeRes?.error || '';
        state.treeCards = treeRes?.cards || [];
        state.treeTruncated = Boolean(treeRes.truncated);
        state.treeFilesTruncated = Boolean(treeRes.files_truncated);
        state.treeLinksTruncated = treeRes.links_truncated || {};
        seedDefaultExpandedTree(state.treeCards);
      }
      if (!append) state.allMaterialsCount = countRes?.count ?? null;
      if (!append && !keepSelection && !rows.length) clearSelection();
      if (
        !append &&
        !keepSelection &&
        !mountRoot.hidden &&
        state.cards.length > 0 &&
        !state.cards.some((c) => c.matched_version_uri === state.selectedVersionUri)
      ) {
        const match = state.cards.find((c) => c.artifact_id === previousCard) || state.cards[0];
        state.latestVersionUri = match.latest_version_uri || match.matched_version_uri;
        await openUriInternal(match.matched_version_uri, { pushHistory: false, routeHash: location.hash });
      }
    } catch (err) {
      if (ctrl !== listController || err.name === 'AbortError') return;
      state.listError = err.message;
    } finally {
      if (ctrl === listController) {
        state.listLoading = false;
        render();
      }
    }
  }

  function runTaskSearch(queryText) {
    state.taskSearchQuery = queryText;
    state.taskDropdownOpen = true;
    clearTimeout(taskSearchTimer);
    if (taskSearchController) taskSearchController.abort();
    taskSearchController = null;
    state.taskSearchResults = [];
    state.taskSearchLoading = true;
    render();
    taskSearchTimer = setTimeout(async () => {
      const ctrl = new AbortController();
      taskSearchController = ctrl;
      try {
        const res = await apiGet(
          '/api/storage/tasks',
          {
            project: state.project,
            q: queryText.trim(),
            with_artifacts: state.taskOnlyWithArtifacts ? 1 : '',
            limit: 30,
          },
          ctrl.signal
        );
        if (ctrl !== taskSearchController) return;
        state.taskSearchResults = Array.isArray(res.tasks) ? res.tasks : [];
      } catch (err) {
        if (ctrl === taskSearchController && err.name !== 'AbortError') state.taskSearchResults = [];
      } finally {
        if (ctrl === taskSearchController) {
          state.taskSearchLoading = false;
          render();
        }
      }
    }, 80);
  }

  function sharedTaskProjects(task, cardProjects) {
    return cardProjects.filter(project => (!state.project || state.project === project) && taskMatchesProject(task, project));
  }

  function selectedLinkProject(projects) {
    return projects.length === 1 ? projects[0] : projects.find(id => id === state.linkTaskProject);
  }

  function linkTaskCandidates(projects) {
    const source = state.linkTaskFilterQuery.trim() ? state.linkTaskResults : state.overview?.tasks || [];
    return source.filter(task => sharedTaskProjects(task, projects).length);
  }

  async function runLinkTaskSearch(queryText, cardProjects) {
    linkTaskController?.abort();
    linkTaskController = null;
    state.linkTaskFilterQuery = queryText;
    state.linkTaskResults = [];
    state.linkTaskInput = '';
    state.linkTaskProject = '';
    state.linkTaskError = '';
    if (!queryText.trim()) {
      render();
      return;
    }
    const ctrl = new AbortController();
    linkTaskController = ctrl;
    render();
    try {
      const project = state.project || (cardProjects.length === 1 ? cardProjects[0] : '');
      const res = await apiGet('/api/storage/tasks', { project, q: queryText.trim(), limit: 50 }, ctrl.signal);
      if (ctrl === linkTaskController) state.linkTaskResults = res.tasks || [];
    } catch (err) {
      if (ctrl === linkTaskController && err.name !== 'AbortError') state.linkTaskError = err.message;
    } finally {
      if (ctrl === linkTaskController) {
        linkTaskController = null;
        render();
      }
    }
  }

  function setCatalogSearchOnEntry(entry, hash) {
    if (state.mainTab === 'catalog' && state.query && state.expectedStoreKey && !state.storeFrozen) {
      entry.richiCatalogSearch = { hash, store: state.expectedStoreKey, text: state.query };
    } else {
      delete entry.richiCatalogSearch;
    }
  }

  function clearSuggestions() {
    clearTimeout(suggestTimer);
    if (suggestController) suggestController.abort();
    suggestController = null;
    state.suggestions = [];
    state.suggestOpen = false;
    state.suggestIndex = -1;
  }

  function triggerSuggest(value, openOptions = true, refreshCurrent = null) {
    if (state.query !== value) {
      state.query = value;
      const entry = { ...history.state };
      setCatalogSearchOnEntry(entry, location.hash);
      history.replaceState(entry, '', location.hash);
    }
    clearSuggestions();
    render();
    const trimmed = value.trim();
    const tagOnly = trimmed.startsWith('#');
    const cleanPrefix = trimmed.replace(/^#+/, '');
    if (!cleanPrefix || !state.overview || !['ready', 'legacy_schema_6'].includes(state.overview.store_status)) {
      return;
    }
    const readSuggestions = async () => {
      const ctrl = new AbortController();
      suggestController = ctrl;
      const current = () => ctrl === suggestController && (!refreshCurrent || refreshCurrent());
      try {
        const data = await apiGet(
          '/api/artifacts/suggest',
          { ...currentFilterParams(), prefix: cleanPrefix, all_versions: 1, limit: 8 },
          ctrl.signal
        );
        if (!current()) return;
        const rawSuggestions = Array.isArray(data.suggestions) ? data.suggestions : [];
        state.suggestions = tagOnly ? rawSuggestions.filter((s) => s.kind === 'tag') : rawSuggestions;
        state.suggestOpen = openOptions && state.suggestions.length > 0;
        state.suggestIndex = -1;
        render();
      } catch (err) {
        if (current() && err.name !== 'AbortError') {
          state.suggestions = [];
          state.suggestOpen = false;
          render();
        }
      }
    };
    if (refreshCurrent) return readSuggestions();
    suggestTimer = setTimeout(readSuggestions, 90);
  }

  function taskMatchesProject(taskObj, proj) {
    if (!proj) return true;
    if (Array.isArray(taskObj?.projects)) return taskObj.projects.includes(proj);
    return taskObj?.project_id === proj;
  }

  async function fetchVersionSection(uri, project, section, signal, firstPage = null) {
    const params = { uri, project, section, limit: 200 };
    const seen = new Set();
    const rows = [];
    let page = firstPage || await apiGet('/api/artifacts/show', params, signal);
    while (true) {
      rows.push(...page[section]);
      if (!page.has_more) return rows;
      if (!page[section].length || !page.next_after || seen.has(page.next_after)) throw new Error('Сервер не вернул следующий фрагмент манифеста.');
      seen.add(page.next_after);
      page = await apiGet('/api/artifacts/show', { ...params, after: page.next_after }, signal);
    }
  }

  async function readVersionSelection(uri, project, signal, current) {
    const initial = await apiGet('/api/artifacts/show', { uri, project, limit: 200 }, signal);
    if (!current()) return;
    if (initial.file || initial.has_more) {
      const firstPage = !initial.file && initial.files?.length ? initial : null;
      initial.files = await fetchVersionSection(initial.version_uri, project, 'files', signal, firstPage);
      if (!current()) return;
    }
    const versions = await fetchVersionSection(initial.version_uri, project, 'versions', signal);
    return { initial, versions };
  }

  async function followMarkdownLink(target, isArtifact) {
    const project = state.project;
    const navigation = ++activationSeq;
    const origin = location.hash;
    detailController?.abort();
    const ctrl = new AbortController();
    detailController = ctrl;
    const current = () => ctrl === detailController && navigation === activationSeq && !mountRoot.hidden &&
      location.hash === origin && state.project === project && state.inspectorSubTab === 'files' && !state.fileViewRaw;
    try {
      // Keep the source visible until the destination's complete manifest and checked bytes are available.
      const selection = isArtifact ? await readVersionSelection(target, project, ctrl.signal, current)
        : { initial: { ...state.showData, file: null }, versions: state.versionsList };
      if (!current()) return;
      const { initial } = selection;
      const path = isArtifact ? initial.file?.path || initial.entry_path || (initial.files.length === 1 && initial.files[0].path)
        : markdownPath(state.selectedFilePath, target);
      if (!path) throw new Error(isArtifact ? 'Укажите ссылку на конкретный файл комплекта.' : 'Некорректный путь: ' + target);
      const file = initial.files.find(item => item.path === path);
      if (!file) throw new Error(`В этой версии нет файла «${path}».`);
      const uri = buildCanonicalFileUri(initial.version_uri, path);
      const canonical = target.replace(/%[a-f0-9]{2}/gi, code => code.toUpperCase());
      if (uri !== buildCanonicalFileUri(initial.version_uri, path, [file]) ||
          (initial.file?.uri && uri !== initial.file.uri) ||
          (target.startsWith('richi://') && canonical !== (initial.file ? uri : initial.version_uri))) {
        throw new Error('Ссылка не совпадает с полученной версией или файлом.');
      }
      selection.content = await readFileContent(uri, project, ctrl.signal);
      if (!current()) return;
      if (file.sha256 && selection.content.sha256 !== file.sha256) throw new Error('SHA-256 файла не совпадает с манифестом.');
      // An automatic preview has no file in its address yet. Pin it before adding the next history entry.
      state.mobileDetailOpen = true;
      syncUrlHash(false);
      rememberFilePosition(mountRoot.querySelector('.st-md-box'));
      return openUriInternal(initial.version_uri, { preferredFilePath: path, exactFile: true, selection });
    } catch (err) {
      if (current() && err.name !== 'AbortError') setToast('Не удалось открыть ссылку: ' + err.message, true);
    }
  }

  async function openUriInternal(
    uri,
    { pushHistory = true, explicitProject = null, preferredFilePath = null, exactFile = false, routeHash = '', selection = null } = {}
  ) {
    if (!uri) return;
    const previousVersion = state.selectedVersionUri;
    if (uri !== previousVersion) clearSelection();
    if (pushHistory) {
      ++activationSeq;
      if (state.toastError) state.toast = '';
      state.mobileDetailOpen = true;
    }
    failedOpen = null;
    const navigation = activationSeq;
    if (detailController) detailController.abort();
    if (fileController) {
      fileController.abort();
      fileController = null;
      state.fileLoading = false;
    }
    if (tasksController) tasksController.abort();
    const ctrl = new AbortController();
    detailController = ctrl;
    const current = () => ctrl === detailController && navigation === activationSeq && !mountRoot.hidden;
    const scopeProj = explicitProject !== null ? explicitProject : state.project;
    state.fileError = '';
    render();
    try {
      const result = selection || await readVersionSelection(uri, scopeProj, ctrl.signal, current);
      if (!current()) return;
      const { initial, versions } = result;
      const versionUri = initial.version_uri;
      const requestedFile = initial.file?.path || preferredFilePath;
      const manifestFiles = initial.files;
      if (initial.file) state.inspectorSubTab = 'files';

      state.showData = initial;
      state.selectedVersionUri = versionUri;
      state.fileContent = null;
      state.fileLinkPages = [];
      state.taskPages = [];
      state.taskPagesError = '';
      state.expandedTreeNodes.add(`card:${initial.artifact_id}`);
      state.expandedTreeNodes.add(`ver:${versionUri}`);

      graphController?.abort();
      graphController = new AbortController();
      state.graphPages = new Map();
      state.versionsList = versions;
      state.latestVersionUri = versions.length ? versions[versions.length - 1].version_uri : '';

      if (state.diffArtifactId && state.diffArtifactId !== initial.artifact_id && !state.diffCustomInput && state.diffDraftProject === null) {
        setDiffPair('', '');
        state.diffArtifactId = '';
      }

      const availablePaths = (manifestFiles || []).map((f) => f.path);
      let targetFile = requestedFile || initial.entry_path;
      if (!availablePaths.includes(targetFile)) {
        if (requestedFile && (initial.file || exactFile)) throw new Error(`В этой версии нет файла «${requestedFile}».`);
        targetFile = initial.entry_path && availablePaths.includes(initial.entry_path) ? initial.entry_path : availablePaths[0] || '';
      }
      state.selectedFilePath = targetFile;

      // Update truncated tree node in-place if we just fetched its full file manifest
      const treeCard = state.treeCards.find((c) => c.artifact_id === initial.artifact_id);
      const treeVer = treeCard?.versions?.find((v) => v.version_uri === versionUri);
      if (treeVer && treeVer.files_truncated && Array.isArray(manifestFiles) && manifestFiles.length) {
        treeVer.files = manifestFiles.map((f) => ({
          path: f.path,
          size_bytes: f.size_bytes,
          mime: f.mime,
          sha256: f.sha256,
          file_uri: f.uri || buildCanonicalFileUri(versionUri, f.path, null),
        }));
        treeVer.files_truncated = false;
      }

      // An automatic preview belongs to the existing explorer address.
      if (pushHistory || state.mobileDetailOpen || !routeHash) syncUrlHash(pushHistory);
      render();

      if (state.inspectorSubTab === 'forks') await loadSelectedGraph();
      if (!current()) return;
      if (targetFile) {
        await loadSelectedFileContent(versionUri, targetFile, scopeProj, result.content);
      }
      if (current() && state.inspectorSubTab === 'tasks') {
        await loadVersionTasks(versionUri, scopeProj);
      }
    } catch (err) {
      if (!current() || err.name === 'AbortError') return;
      if (err.status >= 500 || err instanceof TypeError) {
        if (pushHistory && state.mobileDetailOpen && state.mainTab === 'catalog') {
          // Only an explicitly requested file belongs in the URL until the new manifest confirms a carried path.
          syncUrlHash(true, { project: scopeProj, uri, file: exactFile ? preferredFilePath : '' });
          failedOpen = { hash: location.hash, uri, file: preferredFilePath };
        } else if (routeHash) {
          failedOpen = { hash: routeHash, uri, file: preferredFilePath };
        }
      }
      clearSelection();
      state.mobileDetailOpen = false;
      const hint = failedOpen ? ' Для повтора нажмите «Обновить».' : '';
      setToast(`Не удалось открыть артефакт: ${err.message}${hint}`, true);
    }
  }

  function newSectionPage(uri, project, section, limit) {
    return { uri, project, section, limit, rows: [], after: null, seen: new Set(),
      done: false, loading: false, error: '', generation: null };
  }

  async function loadSectionPage(page, signal) {
    if (signal.aborted || page.loading || page.done) return null;
    page.loading = true;
    page.error = '';
    render();
    try {
      const { uri, project, section, limit, after } = page;
      const res = await apiGet('/api/artifacts/show', { uri, project, section, limit, after }, signal);
      if (signal.aborted) return null;
      const rows = res[section];
      if (!Array.isArray(rows) || (res.has_more && (!rows.length || !res.next_after || page.seen.has(res.next_after)))) {
        throw new Error('Сервер вернул неполную страницу без продолжения.');
      }
      if (after && page.generation !== (res.generation || null)) {
        throw Object.assign(new Error('Поколение каталога изменилось.'), { code: 'generation_changed' });
      }
      page.rows.push(...rows);
      page.generation = res.generation || null;
      page.after = res.has_more ? res.next_after : null;
      page.done = !res.has_more;
      if (page.after) page.seen.add(page.after);
      return null;
    } catch (err) {
      if (signal.aborted) return null;
      page.error = err.message;
      return err;
    } finally {
      page.loading = false;
      if (!signal.aborted) render();
    }
  }

  async function readFileLinks(page) {
    const index = state.fileLinkPages.indexOf(page);
    if (index < 0 || !fileController) return;
    const { signal } = fileController;
    const err = await loadSectionPage(page, signal);
    if (!signal.aborted && page.after && ['invalid_cursor', 'generation_changed'].includes(err?.code)) {
      const fresh = newSectionPage(page.uri, page.project, page.section, page.limit);
      state.fileLinkPages[index] = fresh;
      await loadSectionPage(fresh, signal);
    }
  }

  async function readFileContent(uri, project, signal) {
    const content = await apiGet('/api/artifacts/content', { uri, project, max_bytes: 65536 }, signal);
    if (typeof content.binary !== 'boolean' || (!content.binary && typeof content.text !== 'string')) {
      throw new Error('В ответе сервера отсутствуют данные файла.');
    }
    return content;
  }

  async function loadSelectedFileContent(versionUri, filePath, project = state.project, checkedContent = null) {
    fileController?.abort();
    const ctrl = new AbortController();
    fileController = ctrl;
    state.fileViewRaw = Boolean(readingPosition()?.file?.raw);
    state.fileLoading = true;
    state.fileError = '';
    state.fileContent = null;
    const manifestFiles = state.showData?.version_uri === versionUri ? state.showData.files : null;
    const fileUri = buildCanonicalFileUri(versionUri, filePath, manifestFiles);
    state.fileLinkPages = ['outgoing', 'incoming'].map((section) => newSectionPage(fileUri, project, section, 100));
    const links = Promise.all(state.fileLinkPages.map(readFileLinks));
    try {
      const content = checkedContent || await readFileContent(fileUri, project, ctrl.signal);
      if (!ctrl.signal.aborted) state.fileContent = { ...content, fileUri };
    } catch (err) {
      if (!ctrl.signal.aborted) {
        const retryable = err instanceof TypeError || err.status >= 500;
        state.fileError = retryable ? err.message + ' Для повтора нажмите «Обновить».' : err.message;
      }
    } finally {
      if (!ctrl.signal.aborted) {
        state.fileLoading = false;
        render();
        const saved = readingPosition()?.file;
        if (saved?.viewer && !mountRoot.hidden && state.mainTab === 'catalog' && state.fileContent?.fileUri === fileUri &&
            state.selectedVersionUri === versionUri && state.selectedFilePath === filePath) {
          const viewer = mountRoot.querySelector('.' + saved.viewer);
          if (viewer) {
            viewer.scrollLeft = saved.left;
            viewer.scrollTop = saved.top;
          }
        }
      }
    }
    await links;
  }

  function selectManifestFile(path) {
    // A file chosen from the visible manifest supersedes any refresh still reading it.
    ++activationSeq;
    failedOpen = null;
    state.mobileDetailOpen = true;
    state.inspectorSubTab = 'files';
    state.selectedFilePath = path;
    state.fileViewRaw = false;
    syncUrlHash(true);
    render();
    return loadSelectedFileContent(state.selectedVersionUri, path);
  }

  async function readTaskPage(page, allowRestart = true) {
    if (!state.taskPages.includes(page) || !tasksController) return;
    const { signal } = tasksController;
    const err = await loadSectionPage(page, signal);
    if (signal.aborted) return;
    const changed = page.generation && state.taskPages.some((p) => p.generation && p.generation !== page.generation);
    if (!changed && err?.code !== 'generation_changed' && !(page.after && err?.code === 'invalid_cursor')) return;
    if (allowRestart) {
      await loadVersionTasks(page.uri, state.project, false);
    } else {
      tasksController.abort();
      state.taskPages = [];
      state.taskPagesError = 'Поколение каталога изменилось при чтении задач. Загрузите задачи и журнал заново.';
      render();
    }
  }

  async function loadVersionTasks(versionUri, project = state.project, allowRestart = true) {
    if (versionUri !== state.selectedVersionUri || project !== state.project) return;
    tasksController?.abort();
    tasksController = new AbortController();
    const cardProjects = state.showData?.card?.projects || [state.showData?.project_id].filter(Boolean);
    state.taskPagesError = '';
    state.taskPages = [newSectionPage(versionUri, project, 'tasks', 200)];
    if (state.overview?.schema_version >= 7) {
      const historyProjects = project ? [project] : cardProjects;
      state.taskPages.push(...historyProjects.map((p) => newSectionPage(versionUri, p, 'task-history', 200)));
    }
    await Promise.all(state.taskPages.map((page) => readTaskPage(page, allowRestart)));
  }

  function renderPageAction(page, label, load) {
    if (page.done) return null;
    const pending = page.loading || (!page.after && !page.error);
    return h('div', { key: 'page:' + label, className: 'st-page-action' },
      h('span', { role: 'status' }, pending ? `Читаем: ${label}…` : page.error
        ? `${label}: ${page.error}` : `${label}: показано ${page.rows.length}, есть ещё`),
      pending ? null : h('button', { type: 'button', className: 'small',
        'aria-label': `${page.error ? 'Повторить' : 'Показать ещё'}: ${label}`, onClick: () => load(page) },
        page.error ? 'Повторить' : 'Показать ещё'));
  }

  async function runDiffComparison(append = false, previewChoice = null) {
    const { diffBeforeUri: before, diffAfterUri: afterVersion, project } = state;
    const context = diffContextKey();
    const previous = append ? state.diffData : null;
    if (!before || !afterVersion || (append && (state.diffLoading || !previous?.next_after || state.diffContext !== context))) return;
    if (!append) {
      clearDiffResult();
      rememberSubmittedDiff(previewChoice);
      state.diffPreviewChoice = previewChoice;
    }
    const ctrl = new AbortController();
    diffController = ctrl;
    state.diffLoading = true;
    state.diffError = '';
    state.diffContext = context;
    const current = () => ctrl === diffController && !mountRoot.hidden && state.mainTab === 'diff' &&
      context === diffContextKey();
    render();
    try {
      const page = await apiGet('/api/artifacts/diff', {
        before, after_version: afterVersion, project, after: previous?.next_after, limit: 200,
      }, ctrl.signal);
      if (!current()) return;
      if (page.has_more && (!page.next_after || page.next_after === previous?.next_after)) {
        throw new Error('Сервер не вернул продолжение сравнения. Запустите сравнение ещё раз.');
      }
      state.diffData = previous ? {
        ...page, files: [...previous.files, ...page.files], uses: [...previous.uses, ...page.uses],
      } : page;
      state.diffArtifactId = page.artifact_id || state.showData?.artifact_id || '';
      if (!state.diffCustomInput) useComparedEditionUris(page);
      if (!append) rememberComparedVersions(page, before, afterVersion);
      syncUrlHash(false);
      if (!readingPosition()?.comparison) trackComparisonPosition();
    } catch (err) {
      if (err.name !== 'AbortError' && current()) state.diffError = err.message;
    } finally {
      if (ctrl === diffController) {
        state.diffLoading = false;
        render();
      }
    }
  }

  async function loadDiffFilePreview({ title, beforeUri, afterUri, labels = ['До', 'После'], choice }, focus = true) {
    const context = diffContextKey();
    if (!state.diffData || state.diffContext !== context) return;
    diffPreviewController?.abort();
    const ctrl = new AbortController();
    diffPreviewController = ctrl;
    const preview = { title, labels, loading: true };
    state.diffFilePreview = preview;
    state.diffPreviewChoice = choice;
    state.submittedDiff.preview = choice;
    syncUrlHash();
    render();
    if (focus) {
      const card = document.getElementById('st-diff-preview');
      card?.focus({ preventScroll: true });
      card?.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
      ++comparisonInteraction;
      trackComparisonPosition();
    }
    let result;
    try {
      const files = await Promise.all([beforeUri, afterUri].map((uri) =>
        uri ? readFileContent(uri, state.project, ctrl.signal) : null
      ));
      result = { files };
    } catch (err) {
      if (err.name === 'AbortError') return;
      result = { error: err.message };
    }
    if (ctrl !== diffPreviewController || context !== diffContextKey() || state.mainTab !== 'diff' || mountRoot.hidden) return;
    state.diffFilePreview = { ...preview, ...result, loading: false };
    render();
  }

  function renderDiffPreview(preview) {
    if (!preview) return null;
    const delimited = ['csv', 'tsv'].includes(detectFileKind(state.diffPreviewChoice?.previewPath));
    const side = (index) => {
      const file = preview.files?.[index];
      const content = !file ? 'Файл отсутствует' : file.binary ? 'Бинарный файл' : file.text || 'Пустой файл';
      return h('section', { className: 'st-diff-side' },
        h('h4', null, preview.labels[index], file?.truncated ? ' · начало файла' : ''),
        preview.loading
          ? h('pre', index === 0 ? { role: 'status' } : { 'aria-hidden': 'true' }, index === 0 ? 'Читаем обе версии файла…' : '…')
          : h('pre', { tabindex: '0', 'aria-label': preview.labels[index], onScroll: updateComparisonPosition }, content));
    };
    return h('section', { key: 'diff-file-preview', className: 'st-card', id: 'st-diff-preview', tabindex: '-1' },
      h('h3', { className: 'st-preview-title' }, preview.title),
      delimited && !preview.error ? h('label', { className: 'st-diff-wrap-option' },
        h('input', { type: 'checkbox', checked: state.diffWrapLines, onChange: e => {
          state.diffWrapLines = e.target.checked;
          persistLayout();
          render();
        } }), 'Переносить строки') : null,
      preview.error ? h('div', { className: 'st-banner is-error', role: 'alert' }, preview.error)
        : h('div', { className: 'st-diff-split' + (delimited ? ' is-delimited' : '') +
            (delimited && !state.diffWrapLines ? ' is-unwrapped' : ''),
            style: { '--st-diff-left': `${state.diffLeftPct}%` } },
          side(0), preview.loading ? h('div', { className: 'st-sash', 'aria-hidden': 'true' }) : renderDiffSash(), side(1)));
  }

  function sourceCardLabel(source) {
    return source.card_title && source.artifact_id && source.card_title !== source.artifact_id
      ? `${source.card_title} (${source.artifact_id})` : source.card_title || source.artifact_id || '';
  }

  function comparableSources(changes) {
    const groups = new Map();
    for (const change of changes) {
      if (change.external_project || !change.target_uri || !change.artifact_id || !change.path) continue;
      const key = JSON.stringify([change.source_path, change.artifact_id, change.path]);
      if (!groups.has(key)) groups.set(key, { added: [], removed: [] });
      groups.get(key)[change.change].push(change);
    }
    return [...groups.values()].filter((pair) => pair.added.length === 1 && pair.removed.length === 1);
  }

  function changedFilePreview(diff, file) {
    return {
      choice: { previewPath: file.path }, title: file.path,
      beforeUri: file.change === 'added' ? null : buildCanonicalFileUri(diff.before_uri, file.path),
      afterUri: file.change === 'removed' ? null : buildCanonicalFileUri(diff.after_uri, file.path),
    };
  }

  function changedSourcePreview(before, after) {
    return {
      choice: { previewPath: before.path, sourceCard: before.artifact_id, sourcePath: before.source_path },
      title: `${before.path} · ${sourceCardLabel(before)} · для ${before.source_path}`,
      beforeUri: before.target_uri, afterUri: after.target_uri,
      labels: [`До · v${before.version}`, `После · v${after.version}`],
    };
  }

  async function restoreDiffPreview(choice, seq) {
    // A cold shared URL may refer to a change on a later page. Resume only
    // while this exact route is current. Returning from a source reuses its pages.
    const cursors = new Set();
    while (seq === activationSeq && state.diffPreviewChoice === choice && state.diffData && state.mainTab === 'diff') {
      const diff = state.diffData;
      let target;
      if (choice.sourceCard && !diff.has_more) {
        const pair = comparableSources(diff.uses).find(({removed}) => removed[0].artifact_id === choice.sourceCard &&
          removed[0].path === choice.previewPath && removed[0].source_path === choice.sourcePath);
        if (pair) target = changedSourcePreview(pair.removed[0], pair.added[0]);
      } else if (!choice.sourceCard) {
        const file = diff.files.find(row => row.path === choice.previewPath);
        if (file) target = changedFilePreview(diff, file);
      }
      if (target) return loadDiffFilePreview(target, false);
      if (!diff.has_more) {
        state.diffFilePreview = { title: choice.previewPath, error: 'Для выбранных версий это изменение недоступно.' };
        render();
        return;
      }
      if (state.diffError || cursors.has(diff.next_after)) return;
      cursors.add(diff.next_after);
      await runDiffComparison(true);
    }
  }

  // --- Pointer-Captured Pane Sash & Table Column Resizing ---
  function autoFitTreeColumnWidth() {
    const scrollEl = mountRoot.querySelector('.st-tree-scroll');
    if (!scrollEl) {
      state.prefTreeWidth = 316;
      persistLayout();
      render();
      return;
    }
    // If already widened past 350px, toggle back to default 316px
    if (state.prefTreeWidth > 350) {
      state.prefTreeWidth = 316;
      persistLayout();
      render();
      return;
    }
    let maxNatural = 316;
    for (const row of scrollEl.querySelectorAll('.st-tree-row')) {
      const padLeft = parseFloat(getComputedStyle(row).paddingLeft) || 12;
      const textEl = row.querySelector('.st-tree-text');
      const hintEl = row.querySelector('.st-ver-hint');
      const badgeEl = row.querySelector('.st-fork-pill, .st-ver-badge, .st-file-size');
      const textW = textEl ? textEl.scrollWidth : 120;
      const hintW = hintEl ? hintEl.scrollWidth + 10 : 0;
      const badgeW = badgeEl ? badgeEl.offsetWidth + 12 : 36;
      const needed = Math.ceil(padLeft + 44 + textW + hintW + badgeW);
      if (needed > maxNatural) maxNatural = needed;
    }
    state.prefTreeWidth = Math.min(TREE_MAX, maxNatural);
    persistLayout();
    render();
  }

  function renderPaneSash(which, currentVal, minVal, maxVal) {
    const isScope = which === 'scope';
    const label = isScope ? 'Ширина панели фильтров' : 'Ширина проводника хранилища';

    const onPointerDown = (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      const sashEl = e.currentTarget;
      const gridEl = sashEl.closest('.st-catalog-grid');
      if (!gridEl) return;
      sashEl.setPointerCapture(e.pointerId);
      sashEl.classList.add('is-dragging');
      document.body.classList.add('st-is-resizing');

      const gridRect = gridEl.getBoundingClientRect();
      let rafId = 0;

      const onMove = (ev) => {
        if (rafId) cancelAnimationFrame(rafId);
        rafId = requestAnimationFrame(() => {
          const relX = ev.clientX - gridRect.left;
          if (isScope) {
            if (relX < SCOPE_SNAP_CLOSE) {
              state.filtersCollapsed = true;
              state.userPinnedFilters = false;
              render();
              return;
            }
            if (state.filtersCollapsed) state.filtersCollapsed = false;
            state.prefScopeWidth = Math.min(SCOPE_MAX, Math.max(SCOPE_MIN, relX));
            const clamped = clampSplitWidths({
              containerWidth: gridRect.width,
              prefScope: state.prefScopeWidth,
              prefTree: state.prefTreeWidth,
              filtersCollapsed: false,
              userPinnedFilters: true,
            });
            gridEl.style.setProperty('--st-w-scope', `${clamped.scopeWidth}px`);
            gridEl.style.setProperty('--st-w-tree', `${clamped.treeWidth}px`);
          } else {
            const leftOffset = gridEl.classList.contains('is-filters-collapsed')
              ? 0
              : (gridEl.querySelector('.st-scope-col')?.offsetWidth || 0) + 1;
            const rawTree = relX - leftOffset;
            if (rawTree < TREE_SNAP_CLOSE) {
              state.treeCollapsed = true;
              render();
              return;
            }
            if (state.treeCollapsed) state.treeCollapsed = false;
            state.prefTreeWidth = Math.min(TREE_MAX, Math.max(TREE_MIN, rawTree));
            const clamped = clampSplitWidths({
              containerWidth: gridRect.width,
              prefScope: state.prefScopeWidth,
              prefTree: state.prefTreeWidth,
              filtersCollapsed: gridEl.classList.contains('is-filters-collapsed'),
              userPinnedFilters: state.userPinnedFilters,
            });
            state.prefScopeWidth = clamped.scopeWidth;
            gridEl.style.setProperty('--st-w-scope', `${clamped.scopeWidth}px`);
            gridEl.style.setProperty('--st-w-tree', `${clamped.treeWidth}px`);
          }
        });
      };

      const finish = () => {
        if (rafId) cancelAnimationFrame(rafId);
        sashEl.classList.remove('is-dragging');
        document.body.classList.remove('st-is-resizing');
        sashEl.removeEventListener('pointermove', onMove);
        sashEl.removeEventListener('pointerup', finish);
        sashEl.removeEventListener('pointercancel', finish);
        sashEl.removeEventListener('lostpointercapture', finish);
        persistLayout();
        render();
      };

      sashEl.addEventListener('pointermove', onMove);
      sashEl.addEventListener('pointerup', finish);
      sashEl.addEventListener('pointercancel', finish);
      sashEl.addEventListener('lostpointercapture', finish);
    };

    const onKeyDown = (e) => {
      const step = e.shiftKey ? 48 : 18;
      if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
        e.preventDefault();
        const delta = e.key === 'ArrowRight' ? step : -step;
        if (isScope) state.prefScopeWidth = Math.min(SCOPE_MAX, Math.max(SCOPE_MIN, currentVal + delta));
        else state.prefTreeWidth = Math.min(TREE_MAX, Math.max(TREE_MIN, currentVal + delta));
        persistLayout();
        render();
      } else if (e.key === 'Enter') {
        e.preventDefault();
        if (isScope) {
          state.filtersCollapsed = !state.filtersCollapsed;
          persistLayout();
          render();
        } else {
          autoFitTreeColumnWidth();
        }
      }
    };

    return h('div', {
      key: `sash:${which}`,
      className: `st-sash st-sash-${which}`,
      role: 'separator',
      tabindex: '0',
      'aria-orientation': 'vertical',
      'aria-label': label,
      'aria-valuemin': String(minVal),
      'aria-valuemax': String(maxVal),
      'aria-valuenow': String(currentVal),
      title: isScope ? 'Потяните для изменения ширины (двойной клик — сброс)' : 'Потяните для изменения ширины (двойной клик — автоширина по тексту)',
      onPointerDown,
      onKeyDown,
      onDblClick: () => {
        if (isScope) {
          state.prefScopeWidth = 232;
          persistLayout();
          render();
        } else {
          autoFitTreeColumnWidth();
        }
      },
    });
  }

  function renderDiffSash() {
    const onPointerDown = (e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      const sashEl = e.currentTarget;
      const splitEl = sashEl.closest('.st-diff-split');
      if (!splitEl) return;
      sashEl.setPointerCapture(e.pointerId);
      sashEl.classList.add('is-dragging');
      document.body.classList.add('st-is-resizing');
      const rect = splitEl.getBoundingClientRect();

      const onMove = (ev) => {
        const pct = Math.min(78, Math.max(22, ((ev.clientX - rect.left) / Math.max(1, rect.width)) * 100));
        state.diffLeftPct = Math.round(pct * 10) / 10;
        splitEl.style.setProperty('--st-diff-left', `${state.diffLeftPct}%`);
      };
      const finish = () => {
        sashEl.classList.remove('is-dragging');
        document.body.classList.remove('st-is-resizing');
        sashEl.removeEventListener('pointermove', onMove);
        sashEl.removeEventListener('pointerup', finish);
        sashEl.removeEventListener('pointercancel', finish);
        sashEl.removeEventListener('lostpointercapture', finish);
        persistLayout();
        render();
      };
      sashEl.addEventListener('pointermove', onMove);
      sashEl.addEventListener('pointerup', finish);
      sashEl.addEventListener('pointercancel', finish);
      sashEl.addEventListener('lostpointercapture', finish);
    };

    return h('div', {
      key: 'sash:diff',
      className: 'st-sash',
      role: 'separator',
      tabindex: '0',
      'aria-orientation': 'vertical',
      'aria-label': 'Ширина исходной версии',
      'aria-valuemin': '22',
      'aria-valuemax': '78',
      'aria-valuenow': String(state.diffLeftPct),
      onKeyDown: (event) => {
        if (event.key !== 'ArrowLeft' && event.key !== 'ArrowRight') return;
        event.preventDefault();
        state.diffLeftPct = Math.max(22, Math.min(78, state.diffLeftPct + (event.key === 'ArrowRight' ? 5 : -5)));
        persistLayout();
        render();
      },
      title: 'Потяните для изменения пропорции (двойной клик — 50/50)',
      onPointerDown,
      onDblClick: () => {
        state.diffLeftPct = 50;
        persistLayout();
        render();
      },
    });
  }

  function renderResizableTable({ tableKey, className, headers, rows, isNumCols = [], wrapCells = false }) {
    const customWidths = state.tableColWidths[tableKey] || null;
    const cls = `${className}${customWidths ? ' is-col-resized' : ''}${wrapCells ? ' is-cell-wrap' : ''}`;

    const startColumnResize = (colIdx, e) => {
      if (e.button !== 0) return;
      e.preventDefault();
      e.stopPropagation();
      const handle = e.currentTarget;
      const tableEl = handle.closest('table');
      if (!tableEl) return;
      const ths = Array.from(tableEl.querySelectorAll('thead th'));
      const baseWidths = ths.map((th) => Math.max(56, Math.round(th.getBoundingClientRect().width)));
      state.tableColWidths[tableKey] = baseWidths;
      const startX = e.clientX;
      const startW = baseWidths[colIdx];

      handle.setPointerCapture(e.pointerId);
      handle.classList.add('is-dragging');
      document.body.classList.add('st-is-resizing');
      tableEl.classList.add('is-col-resized');

      const cols = Array.from(tableEl.querySelectorAll('colgroup col'));
      cols.forEach((c, idx) => {
        c.style.width = `${baseWidths[idx]}px`;
      });

      const onMove = (ev) => {
        const nextW = Math.min(920, Math.max(56, Math.round(startW + (ev.clientX - startX))));
        state.tableColWidths[tableKey][colIdx] = nextW;
        if (cols[colIdx]) cols[colIdx].style.width = `${nextW}px`;
      };

      const finish = () => {
        handle.classList.remove('is-dragging');
        document.body.classList.remove('st-is-resizing');
        handle.removeEventListener('pointermove', onMove);
        handle.removeEventListener('pointerup', finish);
        handle.removeEventListener('pointercancel', finish);
        handle.removeEventListener('lostpointercapture', finish);
        render();
      };

      handle.addEventListener('pointermove', onMove);
      handle.addEventListener('pointerup', finish);
      handle.addEventListener('pointercancel', finish);
      handle.addEventListener('lostpointercapture', finish);
    };

    const autoFitColumn = (colIdx, e) => {
      e.preventDefault();
      e.stopPropagation();
      const tableEl = e.currentTarget.closest('table');
      if (!tableEl) return;
      const ths = Array.from(tableEl.querySelectorAll('thead th'));
      const widths = state.tableColWidths[tableKey]
        ? [...state.tableColWidths[tableKey]]
        : ths.map((th) => Math.max(56, Math.round(th.getBoundingClientRect().width)));

      // Measure longest text length across header + visible cells in colIdx
      let maxChars = String(headers[colIdx] || '').length + 3;
      for (const tr of Array.from(tableEl.querySelectorAll('tbody tr')).slice(0, 80)) {
        const td = tr.children[colIdx];
        if (td) maxChars = Math.max(maxChars, (td.textContent || '').trim().length);
      }
      const fitted = Math.min(640, Math.max(72, Math.round(maxChars * 7.8 + 26)));
      widths[colIdx] = Math.abs(widths[colIdx] - fitted) < 8 ? 160 : fitted;
      state.tableColWidths[tableKey] = widths;
      render();
    };

    return h(
      'table',
      { key: `tbl:${tableKey}`, className: cls },
      h(
        'colgroup',
        null,
        headers.map((_, idx) =>
          h('col', {
            key: idx,
            style: customWidths && customWidths[idx] ? { width: `${customWidths[idx]}px` } : null,
          })
        )
      ),
      h(
        'thead',
        null,
        h(
          'tr',
          null,
          headers.map((colLabel, idx) =>
            h(
              'th',
              { key: idx, className: isNumCols[idx] ? 'is-num' : '' },
              colLabel || '',
              h('span', {
                className: 'st-col-resizer',
                role: 'separator',
                tabindex: '0',
                'aria-label': `Изменить ширину столбца ${colLabel || idx + 1}`,
                title: 'Потяните границу столбца (двойной клик — автоширина)',
                onPointerDown: (e) => startColumnResize(idx, e),
                onDblClick: (e) => autoFitColumn(idx, e),
                onKeyDown: (e) => {
                  if (e.key !== 'ArrowLeft' && e.key !== 'ArrowRight') return;
                  e.preventDefault();
                  const tableEl = e.currentTarget.closest('table');
                  const ths = tableEl ? Array.from(tableEl.querySelectorAll('thead th')) : [];
                  const widths = state.tableColWidths[tableKey]
                    ? [...state.tableColWidths[tableKey]]
                    : ths.map((th) => Math.max(56, Math.round(th.getBoundingClientRect().width)));
                  widths[idx] = Math.min(920, Math.max(56, (widths[idx] || 140) + (e.key === 'ArrowRight' ? 20 : -20)));
                  state.tableColWidths[tableKey] = widths;
                  render();
                },
              })
            )
          )
        )
      ),
      h('tbody', null, rows)
    );
  }

  // --- Mutations & Actions ---
  async function copyToClipboard(value, success, failure = 'Браузер заблокировал копирование. Скопируйте текст из поля ниже.', reportError = false) {
    try {
      await navigator.clipboard.writeText(value);
      setToast(success, reportError);
    } catch {
      setToast(failure, true, value);
      const field = document.getElementById('st-manual-copy');
      field?.focus();
      field?.select?.();
    }
  }

  async function handleCopyShortOrCanonical(uri) {
    const writable = isCatalogWritable(state.overview);
    let knownShort = null;
    if (state.showData) {
      if (uri === state.showData.version_uri && state.showData.short_uri) {
        knownShort = state.showData.short_uri;
      } else if (Array.isArray(state.showData.files)) {
        const hitFile = state.showData.files.find((f) => f && f.uri === uri && f.short_uri);
        if (hitFile) knownShort = hitFile.short_uri;
      }
    }
    let toCopy = knownShort || uri;
    if (!knownShort && writable && uri.startsWith('richi://artifact/')) {
      try {
        const res = await apiPost('/api/artifacts/shorten', { uri, project: state.project || null });
        toCopy = res.short_uri || uri;
        if (state.showData && uri === state.showData.version_uri) state.showData.short_uri = toCopy;
        render();
      } catch {
        toCopy = uri;
      }
    }
    await copyToClipboard(toCopy, 'Ссылка скопирована');
  }

  async function handleCopyAgentPrompt() {
    if (!state.showData) return;
    const d = state.showData;
    const card = d.card;
    const files = d.files || [];
    const activeFile = state.selectedFilePath
      ? files.find((f) => f.path === state.selectedFilePath) || { path: state.selectedFilePath }
      : files[0] || null;
    const hasFile = Boolean(activeFile);
    const canonicalRef = hasFile
      ? buildCanonicalFileUri(d.version_uri, activeFile.path, files)
      : d.version_uri;
    // cat classifies actual bytes and provides an export command for binary content.
    const isBinary = state.fileContent?.fileUri === canonicalRef && state.fileContent.binary;
    const agentWs = state.overview?.agent_workspace || null;
    const prompt = buildAgentArtifactPrompt(
      agentWs || state.overview?.workspace || '',
      card?.title || d.artifact_id,
      d.version,
      canonicalRef,
      activeFile?.path || '',
      {
        agentWorkspace: agentWs,
        isBinary,
        hasFile,
      }
    );
    await copyToClipboard(prompt, 'Промпт для агента скопирован');
  }

  async function triggerDownload(uri) {
    try {
      await apiGet('/api/artifacts/download', { uri, project: state.project, check: 1 });
    } catch (err) {
      if (err.details?.export_command) {
        await copyToClipboard(err.details.export_command, `${err.message} Команда экспорта скопирована.`,
          `${err.message} Скопируйте команду экспорта из поля ниже.`, true);
      } else {
        setToast(`Не удалось скачать файл: ${err.message}`, true);
      }
      return;
    }
    const qs = new URLSearchParams({ uri });
    if (state.project) qs.set('project', state.project);
    const link = document.createElement('a');
    link.href = `/api/artifacts/download?${qs.toString()}`;
    link.target = '_blank';
    link.rel = 'noopener';
    document.body.appendChild(link);
    link.click();
    link.remove();
  }

  async function submitTagChange(addList, removeList) {
    const card = state.showData?.card;
    if (!card) return;
    const submittedInput = addList.length ? state.newTagInput : null;
    const sameCard = () => state.showData?.artifact_id === card.artifact_id;
    try {
      await apiPost('/api/artifacts/tag', {
        id: card.artifact_id,
        project: (state.project && card.projects?.includes(state.project) ? state.project : card.projects?.[0]) || null,
        add: addList,
        remove: removeList,
        expected_updated_at: card.updated_at,
      });
      if (sameCard() && state.newTagInput === submittedInput) state.newTagInput = '';
      await Promise.all([
        sameCard() && openUriInternal(state.selectedVersionUri, { pushHistory: false, preferredFilePath: state.selectedFilePath }),
        loadOverview(false),
        loadCatalogList(false, { keepSelection: true }),
      ]);
      setToast('Теги карточки обновлены');
    } catch (err) {
      if (err.code === 'version_conflict' && sameCard()) {
        await openUriInternal(state.selectedVersionUri, { pushHistory: false, preferredFilePath: state.selectedFilePath });
        setToast('Карточка обновилась параллельно. Состояние перезагружено — повторите правку.', true);
      } else {
        setToast(err.message, true);
      }
    }
  }

  async function submitTaskLink(e) {
    e.preventDefault();
    if (!state.showData || !canCorrectTasks(state.overview)) return;
    const cardProjects = state.showData.card?.projects || [state.showData.project_id].filter(Boolean);
    const task = linkTaskCandidates(cardProjects).find((candidate) => candidate.id === state.linkTaskInput);
    if (!task) return;
    const project = selectedLinkProject(sharedTaskProjects(task, cardProjects));
    if (!project) return;
    const version = state.showData.version;
    const target = state.selectedVersionUri;
    try {
      await apiPost('/api/artifacts/link', {
        target,
        project,
        task: task.id,
        role: 'used',
      });
      await Promise.all([
        state.selectedVersionUri === target ? loadVersionTasks(target, state.project) : null,
        loadOverview(false),
        loadCatalogList(false, { keepSelection: true }),
      ]);
      setToast(`Версия v${version} привязана к задаче ${task.id}`);
    } catch (err) {
      setToast(err.message, true);
    }
  }

  function reasonRevisionConfirmed(modal) {
    if (modal.uri !== state.selectedVersionUri) return false;
    const current = currentTaskRevision(modal.action, modal.project, modal.task);
    return current?.generation === modal.generation && current?.revision === modal.revision;
  }

  async function refreshConflictingRevision(modal) {
    await loadVersionTasks(modal.uri);
    const ctrl = tasksController;
    const pages = state.taskPages.filter((p) => p.section === 'tasks' || p.project === modal.project);
    for (const page of pages) {
      while (ctrl === tasksController && state.reasonModal === modal && page.after && !page.loading && !page.error && !ctrl.signal.aborted) {
        await readTaskPage(page);
      }
    }
    if (state.reasonModal !== modal || state.selectedVersionUri !== modal.uri || ctrl !== tasksController) return null;
    return currentTaskRevision(modal.action, modal.project, modal.task);
  }

  async function submitReasonModal(e) {
    e.preventDefault();
    const modal = state.reasonModal;
    if (!modal || modal.busy || modal.conflictBlocked || !reasonRevisionConfirmed(modal)) return;
    const reason = modal.reason.trim();
    if (!reason) {
      modal.error = 'Укажите причину длиной от 1 до 300 символов.';
      render();
      return;
    }
    modal.busy = true;
    modal.error = '';
    render();
    try {
      const endpoint = modal.action === 'unlink' ? '/api/artifacts/unlink' : '/api/artifacts/reinstate';
      await apiPost(endpoint, {
        uri: modal.uri,
        project: modal.project,
        task: modal.task,
        expected_revision: modal.revision,
        expected_generation: modal.generation,
        reason,
      });
      if (state.reasonModal !== modal) return;
      closeReasonDialog();
      await Promise.all([
        loadVersionTasks(modal.uri),
        loadOverview(false),
        loadCatalogList(false, { keepSelection: true }),
      ]);
      setToast(modal.action === 'unlink' ? 'Использование отозвано и записано в task-history' : 'Связь с задачей восстановлена');
    } catch (err) {
      if (state.reasonModal !== modal) return;
      modal.busy = false;
      if (err.code === 'revision_conflict') {
        modal.conflictBlocked = true;
        const current = await refreshConflictingRevision(modal);
        if (state.reasonModal !== modal) return;
        if (current) {
          modal.revision = current.revision;
          modal.generation = current.generation;
          modal.conflictBlocked = false;
          modal.error = `Связь изменилась. Текущая ревизия ${current.revision}${current.reason ? ' · ' + current.reason : ''}. Проверьте причину перед повторной записью.`;
        } else {
          modal.error = 'Состояние связи изменилось. Закройте форму и проверьте журнал ревизий.';
        }
      } else {
        modal.error = err.message;
      }
      render();
    }
  }

  async function runVerifyWorkspace() {
    const target = state.verifySelected ? state.selectedVersionUri : '';
    state.verifiedScope = target ? `${state.showData.card.title} · v${state.showData.version}` : 'Всё хранилище';
    state.verifyRunning = true;
    state.verifyReport = null;
    render();
    try {
      const report = await apiPost('/api/storage/verify', target ? { uri: target, project: state.project || undefined } : {});
      state.verifyReport = report;
      await loadOverview(true);
      setToast(`Проверка целостности завершена: проверено объектов ${report.checked}`);
    } catch (err) {
      state.verifyReport = err.details && Object.keys(err.details).length ? err.details : { status: 'error', error: err.message };
      setToast(err.message, true);
    } finally {
      state.verifyRunning = false;
      render();
    }
  }

  async function runRepackWorkspace() {
    state.repackRunning = true;
    render();
    try {
      const report = await apiPost('/api/storage/repack', { raw: state.repackMode === 'raw' });
      state.repackReport = report;
      await loadOverview(true);
      setToast(`Переупаковка завершена: проверено ${report.checked}, перезаписано ${report.rewritten}`);
    } catch (err) {
      setToast(err.message, true);
    } finally {
      state.repackRunning = false;
      render();
    }
  }

  async function runOptimizeWorkspace(apply) {
    state.optimizeRunning = true;
    render();
    try {
      const report = await apiPost('/api/storage/optimize', { apply });
      state.optimizeReport = report;
      if (apply) await loadOverview(true);
      setToast(apply ? 'Индексы оптимизированы со страховочной копией БД' : 'План оптимизации рассчитан');
    } catch (err) {
      setToast(err.message, true);
    } finally {
      state.optimizeRunning = false;
      render();
    }
  }

  // --- UI Components ---
  function navigateTabs(event) {
    const keys = ['ArrowLeft', 'ArrowRight', 'Home', 'End'];
    if (!keys.includes(event.key)) return;
    const tabs = Array.from(event.currentTarget.querySelectorAll('[role="tab"]'));
    const index = tabs.indexOf(event.target);
    if (index < 0) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1
      : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
    tabs[next].focus();
    tabs[next].click();
  }

  function renderTopBar() {
    const ov = state.overview;
    const writable = isCatalogWritable(ov);
    const legacyKeyActive = Boolean(ov?.editing) && ov?.store_status === 'legacy_schema_6';
    const stats = ov?.storage_stats;
    const diskBytes = stats?.files?.areas?.artifact_objects?.bytes;
    return h(
      'div',
      { key: 'topbar', className: 'st-topbar' },
      h(
        'div',
        { className: 'st-subtabs', role: 'tablist', onKeyDown: navigateTabs, 'aria-label': 'Разделы хранилища' },
        [
          ['catalog', 'Проводник', ov?.counts ? `${ov.counts.cards}` : null],
          ['diff', 'Сравнение', null],
          ['admin', 'Управление', Number.isFinite(diskBytes) ? formatBytes(diskBytes) : null],
        ].map(([id, label, badge]) =>
          h(
            'button',
            {
              key: id,
              type: 'button',
              role: 'tab',
              className: 'st-subtab',
              tabindex: state.mainTab === id ? '0' : '-1',
              'aria-selected': String(state.mainTab === id),
              onClick: async () => {
                if (id !== 'catalog' && state.reasonModal && !state.storeFrozen) dismissReasonDialog();
                state.mainTab = id;
                ++activationSeq;
                if (id === 'diff' && state.diffDraftProject !== null && state.diffDraftProject !== state.project) {
                  setDiffPair('', '', state.diffCustomInput);
                  state.diffArtifactId = '';
                }
                if (id === 'diff' && state.diffDraftProject === null) {
                  const curUris = new Set(state.versionsList.map((v) => v.version_uri));
                  const belongsToCurrent =
                    state.diffCustomInput ||
                    (state.diffBeforeUri && curUris.has(state.diffBeforeUri) && state.diffAfterUri && curUris.has(state.diffAfterUri));
                  if (!belongsToCurrent) {
                    if (state.versionsList.length >= 2) {
                      setDiffPair(state.versionsList[state.versionsList.length - 2].version_uri,
                        state.versionsList[state.versionsList.length - 1].version_uri, false);
                      state.diffArtifactId = state.showData?.artifact_id || '';
                      runDiffComparison();
                    } else {
                      setDiffPair('', '', false);
                      state.diffArtifactId = '';
                    }
                  } else if (state.diffContext && (state.diffContext !== diffContextKey() ||
                      (!state.diffData && !state.diffError && !state.diffLoading))) {
                    runDiffComparison();
                  }
                }
                syncUrlHash(true);
                render();
                if (id === 'admin' && !state.overview?.storage_stats) await loadOverview(true);
              },
            },
            label,
            badge ? h('span', { className: 'st-subtab-badge' }, badge) : null
          )
        )
      ),
      h(
        'div',
        { className: 'st-topbar-meta' },
        ov?.schema_version !== null && ov?.schema_version !== undefined
          ? h('span', { className: 'st-mode-pill' }, `Схема БД v${ov.schema_version}`)
          : null,
        h(
          'span',
          {
            className: 'st-mode-pill' + (writable ? ' is-editing' : ''),
            title: writable
              ? 'Открыто через richi map с правом редактирования'
              : legacyKeyActive
                ? `Схема 6 открыта только для чтения. Выполните ${ov?.recovery_command || (ov?.cli_prefix || 'richi') + ' migrate'}`
                : `Режим чтения. Для записи запустите ${ov?.cli_prefix || 'richi'} map`,
          },
          writable ? '● Режим редактирования' : legacyKeyActive ? 'Схема v6 · чтение' : 'Только чтение'
        )
      )
    );
  }

  function selectTaskFilter(taskObj, role = state.role) {
    state.scope = 'task';
    state.task = taskObj.id;
    state.role = role;
    if (!state.project) {
      state.project = Array.isArray(taskObj.projects)
        ? taskObj.projects.length === 1
          ? taskObj.projects[0]
          : ''
        : taskObj.project_id || '';
    }
    state.taskDropdownOpen = false;
    state.taskSearchQuery = '';
    state.drawerOpen = false;
    state.mobileDetailOpen = false;
    return applyCatalogFilters();
  }

  function selectedFilterTask() {
    const tasks = [...(state.overview?.tasks || []), ...(state.overview?.recent_tasks || []), ...state.taskSearchResults];
    return tasks.find((task) => task.id === state.task && taskMatchesProject(task, state.project));
  }

  function taskDotClass(workState) {
    if (workState === 'in_progress') return 'st-task-dot is-active';
    if (['done', 'merged', 'released', 'implemented'].includes(workState)) return 'st-task-dot is-done';
    return 'st-task-dot';
  }

  function closeFilterDrawer(restoreFocus = true) {
    state.drawerOpen = false;
    state.taskDropdownOpen = false;
    render();
    if (restoreFocus) document.getElementById('st-filter-toggle')?.focus();
  }

  function renderScopeSidebar(isDrawerMode) {
    const ov = state.overview;
    const projects = ov?.projects || [];
    const tags = ov?.tags || [];
    const types = ov?.artifact_types || [];
    const allTasks = (ov?.tasks || []).filter((t) => taskMatchesProject(t, state.project));

    const recentPool = (ov?.recent_tasks?.length ? ov.recent_tasks : allTasks).filter((t) =>
      taskMatchesProject(t, state.project)
    );
    const seenIds = new Set();
    const recentFour = [];
    for (const t of recentPool) {
      if (seenIds.has(t.id)) continue;
      seenIds.add(t.id);
      recentFour.push(t);
      if (recentFour.length >= 4) break;
    }

    const activeTaskInRecent = recentFour.some((t) => t.id === state.task);
    const pinnedTask =
      state.scope === 'task' && state.task && !activeTaskInRecent
        ? selectedFilterTask() || {
            id: state.task,
            title: state.task,
            artifact_count: null,
          }
        : null;

    const taskArtCount = (t) =>
      state.project && t.project_artifact_counts && state.project in t.project_artifact_counts
        ? t.project_artifact_counts[state.project]
        : t.artifact_count || 0;

    const projStat = state.project ? ov?.project_task_totals?.[state.project] : null;
    const totalTasksCount = state.project
      ? projStat?.total ?? allTasks.length
      : ov?.task_totals?.total || allTasks.length;
    const withArtCount = state.project
      ? projStat?.with_artifacts ?? allTasks.filter((t) => taskArtCount(t) > 0).length
      : ov?.task_totals?.with_artifacts || 0;

    const dropdownItems = state.taskSearchQuery.trim() || state.taskSearchResults.length
      ? state.taskSearchResults.filter((t) => taskMatchesProject(t, state.project))
      : allTasks.filter((t) => !state.taskOnlyWithArtifacts || taskArtCount(t) > 0).slice(0, 20);

    return h(
      'div',
      {
        key: 'scope-sidebar',
        id: 'st-scope-sidebar',
        className: 'st-scope-col',
        role: isDrawerMode ? 'dialog' : 'region',
        'aria-label': 'Фильтры и выбор задачи',
        onFocusOut: (event) => {
          if (isDrawerMode && event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) {
            closeFilterDrawer(false);
          }
        },
      },
      h(
        'div',
        null,
        h(
          'div',
          { className: 'st-scope-head' },
          h('label', { className: 'st-field-label', style: { marginBottom: '0' }, for: 'st-project-select' }, 'Проект'),
          h(
            'button',
            {
              type: 'button',
              className: 'st-icon-btn',
              title: isDrawerMode ? 'Закрыть панель фильтров' : 'Свернуть панель фильтров (можно также утянуть границу влево)',
              onClick: () => {
                if (isDrawerMode) return closeFilterDrawer();
                state.filtersCollapsed = true;
                state.userPinnedFilters = false;
                persistLayout();
                render();
                document.getElementById('st-filter-toggle')?.focus();
              },
            },
            isDrawerMode ? '× Закрыть' : '⇤'
          )
        ),
        h(
          'select',
          {
            id: 'st-project-select',
            className: 'st-select',
            style: { marginTop: '5px' },
            value: state.project,
            onChange: async (e) => {
              const project = e.target.value;
              const task = state.scope === 'task' ? state.task : '';
              const selection = ++activationSeq;
              if (state.toastError) state.toast = '';
              let keepTask = true;
              if (task && project) {
                try {
                  const res = await apiGet('/api/storage/task-membership', { project, task });
                  if (typeof res?.member !== 'boolean') throw new Error('Сервер не подтвердил принадлежность задачи.');
                  keepTask = res.member;
                } catch (err) {
                  if (selection === activationSeq) {
                    setToast(`Не удалось проверить задачу в проекте «${project}». ${err.message} Выберите проект ещё раз.`, true);
                  }
                  return;
                }
                if (selection !== activationSeq) return;
              }
              state.project = project;
              state.taskSearchQuery = '';
              state.taskSearchResults = [];
              state.taskDropdownOpen = false;
              clearTimeout(taskSearchTimer);
              taskSearchController?.abort();
              taskSearchController = null;
              if (!keepTask || (!project && state.scope === 'general')) {
                state.scope = 'all';
                state.task = '';
                state.role = '';
              }
              await applyCatalogFilters();
            },
          },
          h('option', { value: '' }, 'Все проекты workspace'),
          projects.map((p) => h('option', { key: p.id, value: p.id }, `${p.name} (${p.id})`))
        )
      ),
      h(
        'div',
        { className: 'st-nav-group' },
        h('div', { className: 'st-nav-heading' }, h('span', null, 'Раздел')),
        h(
          'button',
          {
            type: 'button',
            className: 'st-nav-item',
            'aria-current': String(state.scope === 'all'),
            onClick: async () => {
              state.scope = 'all';
              state.task = '';
              state.role = '';
              state.drawerOpen = false;
              state.mobileDetailOpen = false;
              await applyCatalogFilters();
            },
          },
          h('span', { className: 'st-nav-item-label' }, h('span', { className: 'st-tree-icon' }, '▤'), h('span', { className: 'st-nav-item-text' }, 'Все материалы')),
          state.allMaterialsCount !== null ? h('span', { className: 'st-count-pill' + (state.allMaterialsCount ? ' has-items' : '') }, String(state.allMaterialsCount)) : null
        ),
        h(
          'button',
          {
            type: 'button',
            className: 'st-nav-item',
            'aria-current': String(state.scope === 'general'),
            onClick: async () => {
              if (!state.project && projects.length) state.project = projects[0].id;
              state.scope = 'general';
              state.task = '';
              state.role = '';
              state.drawerOpen = false;
              state.mobileDetailOpen = false;
              await applyCatalogFilters();
            },
          },
          h('span', { className: 'st-nav-item-label' }, h('span', { className: 'st-tree-icon' }, '◇'), h('span', { className: 'st-nav-item-text' }, 'Общее (без задачи)'))
        )
      ),

      // Smart Recent 4 Tasks + Instant Task Search
      h(
        'div',
        { className: 'st-nav-group st-task-picker-wrap' },
        h(
          'div',
          { className: 'st-nav-heading' },
          h('span', { title: `Всего задач: ${totalTasksCount}, с артефактами: ${withArtCount}` }, `Недавние задачи (${withArtCount}/${totalTasksCount})`),
          state.scope === 'task'
            ? h(
                'button',
                {
                  type: 'button',
                  className: 'st-link-reset',
                  onClick: async () => {
                    state.scope = 'all';
                    state.task = '';
                    state.role = '';
                    await applyCatalogFilters();
                  },
                },
                'Сброс'
              )
            : null
        ),
        h(
          'div',
          { className: 'st-task-picker' },
          h('input', {
            key: 'st-task-search-input',
            type: 'search',
            className: 'st-input',
            placeholder: totalTasksCount > 4 ? `Найти задачу (из ${totalTasksCount})…` : 'Поиск задачи…',
            'aria-label': 'Найти задачу по названию, ID или ключу Jira',
            value: state.taskSearchQuery,
            onFocus: () => {
              state.taskDropdownOpen = true;
              if (!state.taskSearchResults.length) runTaskSearch(state.taskSearchQuery);
              else render();
            },
            onInput: (e) => runTaskSearch(e.target.value),
            onKeyDown: (e) => {
              if (e.key === 'Escape' && state.taskDropdownOpen) {
                e.stopPropagation();
                state.taskDropdownOpen = false;
                render();
              } else if (e.key === 'Enter' && !state.taskSearchLoading && dropdownItems.length > 0) {
                e.preventDefault();
                selectTaskFilter(dropdownItems[0]);
              }
            },
          }),
          state.taskDropdownOpen
            ? h(
                'div',
                { className: 'st-task-dropdown', role: 'listbox', 'aria-label': 'Найденные задачи' },
                h(
                  'div',
                  { className: 'st-task-filter-bar' },
                  h(
                    'button',
                    {
                      type: 'button',
                      className: 'st-mini-pill',
                      'aria-pressed': String(state.taskOnlyWithArtifacts),
                      onClick: () => {
                        state.taskOnlyWithArtifacts = !state.taskOnlyWithArtifacts;
                        runTaskSearch(state.taskSearchQuery);
                      },
                    },
                    state.taskOnlyWithArtifacts ? '✓ С артефактами' : 'Все задачи'
                  ),
                  h(
                    'button',
                    {
                      type: 'button',
                      className: 'st-link-reset',
                      onClick: () => {
                        state.taskDropdownOpen = false;
                        render();
                      },
                    },
                    'Закрыть'
                  )
                ),
                state.taskSearchLoading
                  ? h('div', { style: { padding: '6px', fontSize: '11.5px', color: 'var(--st-muted)' } }, 'Ищем задачи…')
                  : dropdownItems.length
                    ? dropdownItems.map((t) =>
                        h(
                          'button',
                          {
                            key: `dd:${t.project_id}:${t.id}`,
                            type: 'button',
                            className: 'st-nav-item',
                            'aria-current': String(state.scope === 'task' && state.task === t.id),
                            onClick: () => selectTaskFilter(t),
                          },
                          h(
                            'span',
                            { className: 'st-nav-item-label', title: `${t.title} (${t.id})` },
                            h('span', { className: taskDotClass(t.work_state) }),
                            h('span', { className: 'st-nav-item-text' }, t.jira_key ? `[${t.jira_key}] ${t.title}` : t.title)
                          ),
                          h('span', { className: 'st-count-pill' + (taskArtCount(t) > 0 ? ' has-items' : '') }, String(taskArtCount(t)))
                        )
                      )
                    : h(
                        'div',
                        { style: { padding: '8px 6px', fontSize: '11.5px', color: 'var(--st-muted)' } },
                        state.taskOnlyWithArtifacts
                          ? 'Нет задач с артефактами. Переключите «С артефактами» → «Все задачи».'
                          : 'Задачи не найдены.'
                      )
              )
            : null
        ),
        pinnedTask
          ? h(
              'button',
              {
                key: 'pinned:' + pinnedTask.id,
                type: 'button',
                className: 'st-nav-item',
                'aria-current': 'true',
                title: pinnedTask.title || pinnedTask.id,
                onClick: () => selectTaskFilter(pinnedTask),
              },
              h('span', { className: 'st-nav-item-label' }, h('span', { className: taskDotClass(pinnedTask.work_state) }), h('span', { className: 'st-nav-item-text' }, pinnedTask.title || pinnedTask.id)),
              pinnedTask.artifact_count !== null ? h('span', { className: 'st-count-pill has-items' }, String(pinnedTask.artifact_count || 0)) : null
            )
          : null,
        recentFour.length
          ? recentFour.map((t) =>
              h(
                'button',
                {
                  key: 'rec:' + t.id,
                  type: 'button',
                  className: 'st-nav-item',
                  'aria-current': String(state.scope === 'task' && state.task === t.id),
                  title: `${t.title || t.id} (${t.id})`,
                  onClick: () => selectTaskFilter(t),
                },
                h('span', { className: 'st-nav-item-label' }, h('span', { className: taskDotClass(t.work_state) }), h('span', { className: 'st-nav-item-text' }, t.title || t.id)),
                h('span', { className: 'st-count-pill' + ((t.artifact_count || 0) > 0 ? ' has-items' : '') }, String(t.artifact_count || 0))
              )
            )
          : h('div', { style: { fontSize: '11.5px', color: 'var(--st-muted)', padding: '3px 4px' } }, 'Задач пока нет'),
        state.scope === 'task' && state.task
          ? h(
              'div',
              { className: 'st-role-pills', role: 'group', 'aria-label': 'Роль артефактов в задаче' },
              [
                ['', 'Все роли'],
                ['produced', 'Создано'],
                ['used', 'Использовано'],
              ].map(([rVal, rLabel]) =>
                h(
                  'button',
                  {
                    key: 'role:' + rVal,
                    type: 'button',
                    className: 'st-mini-pill',
                    'aria-pressed': String(state.role === rVal),
                    onClick: async () => {
                      state.role = rVal;
                      await applyCatalogFilters();
                    },
                  },
                  rLabel
                )
              )
            )
          : null
      ),

      h(
        'div',
        null,
        h('label', { className: 'st-field-label', for: 'st-type-select' }, 'Тип артефакта'),
        h(
          'select',
          {
            id: 'st-type-select',
            className: 'st-select',
            value: state.typeFilter,
            onChange: async (e) => {
              state.typeFilter = e.target.value;
              await applyCatalogFilters();
            },
          },
          h('option', { value: '' }, 'Любой тип'),
          types.map((tp) => h('option', { key: tp, value: tp }, tp))
        )
      ),
      tags.length
        ? h(
            'div',
            { className: 'st-nav-group' },
            h(
              'div',
              { className: 'st-nav-heading' },
              h('span', null, 'Теги'),
              state.tag
                ? h(
                    'button',
                    {
                      type: 'button',
                      className: 'st-link-reset',
                      onClick: async () => {
                        state.tag = '';
                        await applyCatalogFilters();
                      },
                    },
                    'Сброс'
                  )
                : null
            ),
            h(
              'div',
              { className: 'st-tag-cloud' },
              tags.slice(0, 18).map((tg) =>
                h(
                  'button',
                  {
                    key: 'tg:' + tg,
                    type: 'button',
                    className: 'st-tag-btn',
                    'aria-pressed': String(state.tag === tg),
                    onClick: async () => {
                      state.tag = state.tag === tg ? '' : tg;
                      await applyCatalogFilters();
                    },
                  },
                  '#' + tg
                )
              )
            )
          )
        : null
    );
  }

  function applySuggestion(item) {
    state.suggestOpen = false;
    state.suggestions = [];
    state.suggestIndex = -1;
    if (item.kind === 'tag') {
      state.tag = item.label;
      state.query = '';
      return applyCatalogFilters();
    }
    const targetUri = item.kind === 'file' ? item.file_uri : item.matched_version_uri;
    if (item.kind === 'file') state.inspectorSubTab = 'files';
    state.query = '';
    state.suggestions = [];
    state.latestVersionUri = item.latest_version_uri || item.matched_version_uri;
    state.mobileDetailOpen = true;
    return openUriInternal(targetUri, { pushHistory: true, explicitProject: state.project });
  }

  function toggleTreeKey(key) {
    if (state.expandedTreeNodes.has(key)) state.expandedTreeNodes.delete(key);
    else state.expandedTreeNodes.add(key);
    render();
  }

  function expandOrCollapseAll(expand) {
    if (!expand) {
      state.expandedTreeNodes.clear();
      render();
      return;
    }
    for (const card of state.treeCards) {
      state.expandedTreeNodes.add(`card:${card.artifact_id}`);
      for (const v of card.versions || []) {
        state.expandedTreeNodes.add(`ver:${v.version_uri}`);
        for (const f of v.files || []) {
          const parts = f.path.split('/');
          let prefix = '';
          for (let i = 0; i < parts.length - 1; i++) {
            prefix = prefix ? `${prefix}/${parts[i]}` : parts[i];
            state.expandedTreeNodes.add(`dir:${v.version_uri}:${prefix}`);
          }
        }
      }
    }
    state.collapsedSections.clear();
    render();
  }

  // --- Flat-Depth Tree Renderer (Edge-to-Edge Rows + Lineage Fork Thread) ---
  function appendNestedFileFlatRows(outRows, nodes, versionObj, cardProject, forceExpand, depth, branchMeta, sectionPrefix) {
    for (const node of nodes) {
      const branchCls = branchMeta ? ` in-ver-branch${branchMeta.isForked ? ' is-forked' : ''}` : '';
      const rowStyle = branchMeta
        ? { '--depth': depth, '--branch-depth': branchMeta.branchDepth }
        : { '--depth': depth };

      if (node.kind === 'dir') {
        const dirKey = `dir:${versionObj.version_uri}:${node.path}`;
        const domDirKey = `${sectionPrefix}:${dirKey}`;
        const isOpen = forceExpand || state.expandedTreeNodes.has(dirKey);
        outRows.push(
          h(
            'div',
            { key: domDirKey, className: `st-tree-row${branchCls}`, style: rowStyle, role: 'treeitem', 'aria-expanded': String(isOpen) },
            h(
              'button',
              {
                type: 'button',
                className: 'st-tree-twisty',
                'aria-label': isOpen ? 'Свернуть папку' : 'Развернуть папку',
                onClick: () => toggleTreeKey(dirKey),
              },
              isOpen ? '▾' : '▸'
            ),
            h(
              'button',
              { type: 'button', className: 'st-tree-main', title: node.path, onClick: () => toggleTreeKey(dirKey) },
              h('span', { className: 'st-tree-label' }, h('span', { className: 'st-tree-icon' }, '▢'), h('span', { className: 'st-tree-text' }, node.name)),
              h('span', { className: 'st-file-size' }, `${node.fileCount}`)
            )
          )
        );
        if (isOpen) {
          appendNestedFileFlatRows(outRows, node.children, versionObj, cardProject, forceExpand, depth + 1, branchMeta, sectionPrefix);
        }
        continue;
      }

      const f = node.file;
      const isSelected = state.selectedVersionUri === versionObj.version_uri && state.selectedFilePath === f.path;
      const isEntry = versionObj.entry_path === f.path && (versionObj.files?.length || 0) > 1;
      outRows.push(
        h(
          'div',
          {
            key: `${sectionPrefix}:file:${versionObj.version_uri}:${f.path}`,
            className: `st-tree-row${branchCls}${isSelected ? ' is-selected' : ''}`,
            style: rowStyle,
            role: 'treeitem',
          },
          h(
            'button',
            {
              type: 'button',
              className: 'st-tree-main is-leaf',
              title: `${f.path} (${formatBytes(f.size_bytes)})`,
              onClick: () => {
                if (state.selectedVersionUri === versionObj.version_uri && state.showData) {
                  return selectManifestFile(f.path);
                }
                state.inspectorSubTab = 'files';
                return openUriInternal(versionObj.version_uri, { preferredFilePath: f.path, exactFile: true });
              },
            },
            h(
              'span',
              { className: 'st-tree-label' },
              h('span', { className: 'st-tree-icon' }, fileIconGlyph(f.path)),
              h('span', { className: 'st-tree-text' }, node.name),
              isEntry ? h('span', { style: { color: 'var(--st-accent)', fontSize: '10px', flex: '0 0 auto' }, title: 'Входной файл комплекта' }, '★') : null
            ),
            h('span', { className: 'st-file-size' }, formatBytes(f.size_bytes))
          )
        )
      );
    }
  }

  function versionForkSummary(ver, isLatest) {
    const parts = [];
    const usedTasks = (ver.tasks || []).filter((t) => t.role === 'used');
    if (usedTasks.length) {
      parts.push(`исп.: ${usedTasks.map((t) => t.task_title || t.task_id).join(', ')}`);
    }
    const inc = (ver.incoming || []).filter((l) => !l.external_project && l.card_title);
    if (inc.length) {
      parts.push(`→ ${inc[0].card_title} v${inc[0].version}`);
    }
    const out = (ver.outgoing || []).filter((l) => !l.external_project && l.card_title);
    if (!parts.length && out.length) {
      parts.push(`← ${out[0].card_title} v${out[0].version}`);
    }
    if (!parts.length) return isLatest ? 'актуальная' : '';
    return parts.join(' · ');
  }

  function appendTreeCardFlatRows(outRows, card, queryTokens, baseDepth, sectionPrefix = 'flat', groupVersion = null) {
    const cardKey = `card:${card.artifact_id}`;
    const domCardKey = `${sectionPrefix}:${cardKey}`;
    const forceExpand = queryTokens.length > 0;
    const isCardOpen = forceExpand || state.expandedTreeNodes.has(cardKey);
    const versions = card.versions || [];
    const multiVer = versions.length > 1;
    const targetVer = groupVersion ||
      (state.scope !== 'all' && [...versions].reverse().find((v) => v.matched_in_scope)) ||
      versions[versions.length - 1];
    let badge = `v${targetVer?.version || card.latest_version || 1}`;
    if (multiVer && groupVersion) badge = `Открыть v${groupVersion.version}`;
    else if (multiVer) badge = `v${versions[0].version}${card.has_forks ? '→' : '..'}v${versions[versions.length - 1].version}`;
    const cardProj = card.projects?.[0] || '';
    const isCardSelected = state.showData?.artifact_id === card.artifact_id;

    const tagHay = (card.tags || []).map((t) => `#${t} ${t}`).join(' ');
    const filterVersionFiles = (ver) => {
      if (!queryTokens.length) return ver.files || [];
      const cardMatches = queryTokens.every((tok) =>
        normFold(`${card.title} ${card.artifact_id} ${tagHay}`).includes(tok)
      );
      if (cardMatches) return ver.files || [];
      return (ver.files || []).filter((f) => queryTokens.every((tok) => normFold(f.path).includes(tok)));
    };

    outRows.push(
      h(
        'div',
        {
          key: domCardKey,
          className: 'st-tree-row' + (isCardSelected && !multiVer && !state.selectedFilePath ? ' is-selected' : ''),
          style: { '--depth': baseDepth },
          role: 'treeitem',
          'aria-expanded': String(isCardOpen),
        },
        h(
          'button',
          {
            type: 'button',
            className: 'st-tree-twisty',
            'aria-label': isCardOpen ? 'Свернуть карточку' : 'Развернуть карточку',
            onClick: () => toggleTreeKey(cardKey),
          },
          isCardOpen ? '▾' : '▸'
        ),
        h(
          'button',
          {
            type: 'button',
            className: 'st-tree-main',
            title: `${card.title} (${card.artifact_id} · ${card.artifact_type})`,
            onClick: async () => {
              state.expandedTreeNodes.add(cardKey);
              state.mobileDetailOpen = true;
              if (targetVer) {
                state.latestVersionUri = card.latest_version_uri;
                await openUriInternal(targetVer.version_uri, { pushHistory: true, explicitProject: state.project });
              }
            },
          },
          h(
            'span',
            { className: 'st-tree-label', style: { fontWeight: isCardSelected ? '650' : '550' } },
            h('span', { className: 'st-tree-icon' }, multiVer ? '◈' : '▫'),
            h('span', { className: 'st-tree-text' }, card.title || card.artifact_id)
          ),
          card.has_forks
            ? h('span', { className: 'st-fork-pill', title: 'Развилка версий: разные редакции используются в задачах или отчётах' }, `⑂ ${badge}`)
            : h('span', { className: 'st-ver-badge' }, badge)
        )
      )
    );

    if (!isCardOpen) return;

    if (!multiVer) {
      const singleVersion = versions[0];
      if (singleVersion) {
        appendNestedFileFlatRows(
          outRows,
          buildNestedFileTree(filterVersionFiles(singleVersion)),
          singleVersion,
          cardProj,
          forceExpand,
          baseDepth + 1,
          null,
          sectionPrefix
        );
      }
      return;
    }

    const branchMeta = { branchDepth: baseDepth, isForked: Boolean(card.has_forks) };
    versions.forEach((ver) => {
      const isLatest = ver.version_uri === card.latest_version_uri;
      const verKey = `ver:${ver.version_uri}`;
      const domVerKey = `${sectionPrefix}:${verKey}`;
      const verFiles = filterVersionFiles(ver);
      if (queryTokens.length && !verFiles.length && !ver.matched_in_scope) return;
      const isVerOpen = forceExpand || state.expandedTreeNodes.has(verKey);
      const isVerSelected = state.selectedVersionUri === ver.version_uri;
      const hint = versionForkSummary(ver, isLatest);
      const hasBranchUse = !isLatest && ver.active_use;
      const totalFilesCount = ver.file_count ?? (ver.files || []).length;

      outRows.push(
        h(
          'div',
          {
            key: domVerKey,
            className: `st-tree-row in-ver-branch is-ver-node${card.has_forks ? ' is-forked' : ''}${isVerSelected ? ' is-selected' : ''}`,
            style: { '--depth': baseDepth + 1, '--branch-depth': baseDepth },
            role: 'treeitem',
            'aria-expanded': String(isVerOpen),
          },
          h(
            'button',
            {
              type: 'button',
              className: 'st-tree-twisty',
              'aria-label': isVerOpen ? 'Свернуть версию' : 'Развернуть файлы версии',
              onClick: () => toggleTreeKey(verKey),
            },
            isVerOpen ? '▾' : '▸'
          ),
          h(
            'button',
            {
              type: 'button',
              className: 'st-tree-main',
              title: `Версия v${ver.version}${hint ? ' · ' + hint : ''}`,
              onClick: async () => {
                state.expandedTreeNodes.add(verKey);
                state.mobileDetailOpen = true;
                state.latestVersionUri = card.latest_version_uri;
                await openUriInternal(ver.version_uri, { pushHistory: true, explicitProject: state.project });
              },
            },
            h(
              'span',
              { className: 'st-tree-label' },
              h(
                'span',
                {
                  className: 'st-tree-icon',
                  style: { color: hasBranchUse ? 'var(--st-fork)' : isLatest ? 'var(--st-ok)' : 'var(--st-muted)' },
                },
                hasBranchUse ? '⑂' : isLatest ? '●' : '○'
              ),
              h('strong', { style: { fontFamily: 'var(--st-mono)', fontSize: '11.5px', flex: '0 0 auto' } }, `v${ver.version}`),
              hint ? h('span', { className: 'st-ver-hint' }, hint) : null
            ),
            h('span', { className: 'st-file-size' }, `${totalFilesCount} ф.`)
          )
        )
      );

      if (isVerOpen) {
        appendNestedFileFlatRows(
          outRows,
          buildNestedFileTree(verFiles),
          ver,
          cardProj,
          forceExpand,
          baseDepth + 2,
          branchMeta,
          sectionPrefix
        );
        if (ver.files_truncated) {
          outRows.push(
            h(
              'div',
              { key: `${domVerKey}:trunc`, className: 'st-tree-row', style: { '--depth': baseDepth + 2 } },
              h(
                'button',
                {
                  type: 'button',
                  className: 'st-tree-main is-leaf',
                  onClick: () => openUriInternal(ver.version_uri, { pushHistory: true, explicitProject: state.project }),
                },
                h('span', { className: 'st-tree-text', style: { color: 'var(--st-warn)' } }, `Показана часть из ${totalFilesCount} файлов — открыть полный список →`)
              )
            )
          );
        }
      }
    });
  }

  function treeCardsForSearch(queryTokens) {
    const taskFilter = state.scope === 'task' && state.task;
    if (!queryTokens.length || (!taskFilter && state.scope !== 'general')) {
      return state.treeCards;
    }
    // The tree also carries sibling editions for browsing. Search only their
    // active task facts in the selected scope, before matching paths or titles.
    const inScope = version => {
      const tasks = (version.tasks || []).filter(t => !state.project || t.project_id === state.project);
      if (state.scope === 'general') return !tasks.some(t => t.role === 'produced');
      return tasks.some(t => t.task_id === state.task && (!state.role || t.role === state.role));
    };
    return state.treeCards.map(card => ({ ...card, versions: card.versions.filter(inScope) }))
      .filter(card => card.versions.length);
  }

  function filterCatalogCards(cards, queryTokens, matchingIds) {
    if (!queryTokens.length) return cards;
    return cards.filter((card) => {
      if (matchingIds.has(card.artifact_id)) return true;
      const tagHay = (card.tags || []).map((t) => `#${t} ${t}`).join(' ');
      const baseHay = normFold(`${card.title} ${card.artifact_id} ${card.artifact_type || ''} ${tagHay}`);
      const filePaths = (card.versions || []).flatMap((v) => [
        ...(v.files || []).map((f) => normFold(f.path)),
        ...(v.tasks || []).map((t) => normFold(`${t.task_title || ''} ${t.task_id}`)),
      ]);
      const fullHay = `${baseHay} ${filePaths.join(' ')}`;
      return queryTokens.every((tok) => fullHay.includes(tok));
    });
  }

  function renderStorageTreeView(filteredTreeCards, queryTokens) {
    const truncationNotes = [];
    if (state.treeTruncated) {
      truncationNotes.push(`Показано карточек: ${state.treeCards.length}. Продолжение доступно в списке.`);
    }
    if (state.treeFilesTruncated) truncationNotes.push('Выберите версию, чтобы увидеть полный список её файлов.');
    if (Object.values(state.treeLinksTruncated).some(Boolean)) {
      truncationNotes.push('Дерево показывает часть связей. Откройте «Развилки и связи» у нужной версии.');
    }
    const truncationFooter = truncationNotes.length
      ? h('div', { key: 'tree-trunc-footer', className: 'st-load-more-bar' }, truncationNotes.join(' '))
      : null;

    const useSections = state.treeGroupBy === 'sections' && state.scope === 'all';
    if (!useSections) {
      const flatRows = [];
      for (const card of filteredTreeCards) appendTreeCardFlatRows(flatRows, card, queryTokens, 0, 'flat');
      if (truncationFooter) flatRows.push(truncationFooter);
      return h('div', { key: 'tree-scroll', className: 'st-tree-scroll', role: 'tree', 'aria-label': 'Дерево хранилища' }, flatRows);
    }

    const generalCards = [];
    const taskGroups = new Map();
    for (const card of filteredTreeCards) {
      const producerVersions = new Map();
      let generalVersion = null;
      for (const v of card.versions || []) {
        const verProducers = (v.tasks || []).filter((t) => t.role === 'produced');
        if (verProducers.length === 0) generalVersion = v;
        for (const t of verProducers) {
          if (!taskGroups.has(t.task_id)) taskGroups.set(t.task_id, { id: t.task_id, title: t.task_title || t.task_id, cards: [] });
          producerVersions.set(t.task_id, v);
        }
      }
      if (generalVersion || !producerVersions.size) {
        generalCards.push({ card, version: generalVersion });
      }
      for (const [tid, version] of producerVersions) {
        taskGroups.get(tid).cards.push({ card, version });
      }
    }

    const sections = [];
    if (generalCards.length) {
      sections.push({ key: 'sec:general', icon: '◇', label: 'Общее (без задачи-создателя)', cards: generalCards });
    }
    for (const grp of taskGroups.values()) {
      sections.push({ key: `sec:task:${grp.id}`, icon: '▤', label: grp.title, subtitle: grp.id, cards: grp.cards });
    }

    const allNodes = [];
    for (const sec of sections) {
      const isCollapsed = !queryTokens.length && state.collapsedSections.has(sec.key);
      allNodes.push(
        h(
          'button',
          {
            key: sec.key,
            type: 'button',
            className: 'st-tree-section-head',
            title: sec.subtitle ? `${sec.label} (${sec.subtitle})` : sec.label,
            onClick: () => {
              if (state.collapsedSections.has(sec.key)) state.collapsedSections.delete(sec.key);
              else state.collapsedSections.add(sec.key);
              render();
            },
          },
          h('span', { className: 'st-tree-label' }, h('span', null, isCollapsed ? '▸' : '▾'), h('span', { className: 'st-tree-icon' }, sec.icon), h('span', { className: 'st-tree-text' }, sec.label)),
          h('span', { className: 'st-count-pill has-items' }, String(sec.cards.length))
        )
      );
      if (!isCollapsed) {
        for (const { card, version } of sec.cards) appendTreeCardFlatRows(allNodes, card, queryTokens, 0, sec.key, version);
      }
    }
    if (truncationFooter) allNodes.push(truncationFooter);

    return h('div', { key: 'tree-scroll', className: 'st-tree-scroll', role: 'tree', 'aria-label': 'Иерархическое дерево хранилища' }, allNodes);
  }

  function navigateExplorerRows(event) {
    if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
    const container = event.target.closest('.st-tree-scroll');
    if (!container) return;
    const rows = [...container.querySelectorAll('.st-tree-main, .st-tree-section-head, .st-card-row')];
    const row = event.target.closest('.st-tree-row')?.querySelector('.st-tree-main') || event.target;
    const index = rows.indexOf(row);
    if (index < 0) return;
    event.preventDefault();
    const next = event.key === 'Home' ? 0 : event.key === 'End' ? rows.length - 1 : index + (event.key === 'ArrowUp' ? -1 : 1);
    rows[Math.max(0, Math.min(next, rows.length - 1))].focus();
  }

  function renderMasterExplorer(filtersHidden, autoCompact) {
    const queryTokens = normFold(state.query).split(/\s+/).filter(Boolean);
    const matchingIds = new Set(state.suggestions.map(s => s.artifact_id).filter(Boolean));
    const filteredTreeCards = filterCatalogCards(treeCardsForSearch(queryTokens), queryTokens, matchingIds);
    if (queryTokens.length) {
      for (const card of filteredTreeCards) matchingIds.add(card.artifact_id);
    }
    const visibleFlatCards = filterCatalogCards(state.cards, queryTokens, matchingIds);

    const activeFilterCount =
      (state.scope !== 'all' ? 1 : 0) +
      (state.typeFilter ? 1 : 0) +
      (state.tag ? 1 : 0) +
      ((state.overview?.projects?.length || 0) > 1 && state.project ? 1 : 0);

    const explorerError = state.listError || (state.explorerMode === 'tree' && state.treeError);
    const hasLocalMatches = (state.explorerMode === 'tree' ? filteredTreeCards : visibleFlatCards).length > 0;
    const noMatches = !hasLocalMatches && !state.suggestions.length && (state.explorerMode === 'tree' || !state.hasMoreCards);
    let message = null;
    if (explorerError) {
      message = h('div', { key: 'list-error', className: 'st-empty', role: 'alert' },
        h('strong', null, state.listError ? 'Не удалось загрузить каталог' : 'Не удалось загрузить дерево'),
        h('p', null, explorerError),
        h('button', { type: 'button', className: 'small', onClick: () => loadCatalogList(false) }, 'Повторить'));
    } else if (state.listLoading && !state.cardsLoaded) {
      message = h('div', { key: 'catalog-loading', className: 'st-empty', role: 'status' }, 'Загружаем каталог…');
    } else if (noMatches) {
      const filtered = Boolean(activeFilterCount || state.project);
      const heading = state.query.trim() ? 'Совпадений нет' : filtered ? 'В этом разделе нет материалов' : 'Хранилище пока пусто';
      const hint = state.query.trim() ? 'Попробуйте другое название, путь или тег.'
        : filtered ? 'Выберите другой раздел или измените фильтры.' : 'Добавьте первый материал командой richi artifact put.';
      message = h('div', { key: 'catalog-empty', className: 'st-empty', role: 'status' }, h('strong', null, heading), h('p', null, hint));
    }

    const kindNames = { title: 'Карточка', file: 'Файл', tag: 'Тег' };
    const suggestionButtons = state.suggestions.map((item, idx) =>
      h('button', {
        key: `${item.kind}:${item.file_uri || item.matched_version_uri || item.label}:${idx}`,
        type: 'button',
        ...(state.suggestOpen ? { role: 'option', id: `st-suggestion-${idx}`, tabindex: '-1',
          'aria-selected': String(idx === state.suggestIndex) } : {}),
        className: 'st-suggest-item' + (state.suggestOpen && idx === state.suggestIndex ? ' is-active' : ''),
        onClick: () => applySuggestion(item),
      },
      h('span', { className: item.kind === 'file' ? 'st-nav-item-text st-suggest-path' : 'st-nav-item-text' },
        h('strong', null, item.path || (item.kind === 'tag' ? '#' + item.label : item.label)),
        item.path && item.title ? h('span', { style: { color: 'var(--st-muted)', marginLeft: '6px' } }, `· ${item.title}`) : null),
      h('span', { className: 'st-file-size' }, `${kindNames[item.kind] || item.kind}${item.version ? ' v' + item.version : ''}`)));
    const remoteRows = !hasLocalMatches && !state.suggestOpen && suggestionButtons.length ? suggestionButtons : null;
    if (!message && remoteRows && state.explorerMode === 'tree') {
      message = h('div', { key: 'search-results', className: 'st-tree-scroll' }, remoteRows);
    }

    return h(
      'section',
      { key: 'explorer', className: 'st-list-col', 'aria-label': 'Проводник хранилища', onKeyDown: navigateExplorerRows },
      h(
        'div',
        { className: 'st-list-head' },
        h(
          'div',
          { className: 'st-search-row' },
          filtersHidden
            ? h(
                'button',
                {
                  type: 'button',
                  className: 'st-icon-btn',
                  style: { height: '32px' },
                  id: 'st-filter-toggle',
                  'aria-expanded': String(state.drawerOpen),
                  'aria-controls': 'st-scope-sidebar',
                  title: 'Открыть фильтры проекта, задач и тегов',
                  onClick: () => {
                    if (autoCompact || state.containerWidth < COMPACT_BREAKPOINT) {
                      state.drawerOpen = !state.drawerOpen;
                    } else {
                      state.filtersCollapsed = false;
                      state.userPinnedFilters = true;
                      persistLayout();
                    }
                    render();
                    document.getElementById('st-project-select')?.focus();
                  },
                },
                `◧ Фильтры${activeFilterCount ? ` (${activeFilterCount})` : ''}`
              )
            : null,
          h(
            'div',
            { className: 'st-search-box' },
            h('input', {
              id: 'st-search-input',
              key: 'st-search-input',
              type: 'search',
              placeholder: 'Файл, путь, карточка или #тег…',
              role: 'combobox',
              'aria-autocomplete': 'list',
              'aria-expanded': String(state.suggestOpen),
              'aria-controls': state.suggestOpen ? 'st-search-options' : null,
              'aria-activedescendant': state.suggestOpen && state.suggestIndex >= 0 ? `st-suggestion-${state.suggestIndex}` : null,
              'aria-label': 'Поиск по дереву хранилища, файлам и тегам',
              value: state.query,
              onInput: (e) => triggerSuggest(e.target.value),
              onKeyDown: (e) => {
                if (!state.suggestOpen || !state.suggestions.length) {
                  if (e.key === 'Escape' && state.query) {
                    triggerSuggest('');
                  }
                  return;
                }
                if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                  e.preventDefault();
                  const count = state.suggestions.length;
                  state.suggestIndex = e.key === 'ArrowDown' ? (state.suggestIndex + 1) % count
                    : (Math.max(0, state.suggestIndex) + count - 1) % count;
                  render();
                  const list = document.getElementById('st-search-options');
                  const option = document.getElementById(`st-suggestion-${state.suggestIndex}`);
                  // Keep focus on the input and scroll only the listbox.
                  const bottom = option.offsetTop + option.offsetHeight;
                  list.scrollTop = Math.min(option.offsetTop, Math.max(list.scrollTop, bottom - list.clientHeight));
                } else if (e.key === 'Enter' && state.suggestIndex >= 0) {
                  e.preventDefault();
                  applySuggestion(state.suggestions[state.suggestIndex]);
                } else if (e.key === 'Escape') {
                  e.preventDefault();
                  state.suggestOpen = false;
                  render();
                }
              },
            }),
            state.query
              ? h(
                  'button',
                  {
                    type: 'button',
                    className: 'st-search-clear',
                    title: 'Очистить фильтр',
                    onClick: () => {
                      triggerSuggest('');
                      document.getElementById('st-search-input')?.focus();
                    },
                  },
                  '×'
                )
              : h('span', { className: 'st-search-kbd' }, '/')
          )
        ),

        // Dismissible Active Filter Chips when left sidebar is collapsed
        filtersHidden && (state.scope !== 'all' || state.tag || state.typeFilter)
          ? h(
              'div',
              { className: 'st-active-facets' },
              state.scope === 'task' && state.task
                ? h(
                    'button',
                    {
                      type: 'button',
                      className: 'st-facet-chip',
                      title: 'Сбросить фильтр задачи',
                      onClick: () => {
                        state.scope = 'all';
                        state.task = '';
                        state.role = '';
                        applyCatalogFilters();
                      },
                    },
                    h('span', { className: 'st-nav-item-text' }, `Задача: ${selectedFilterTask()?.title || state.task}`),
                    '×'
                  )
                : state.scope === 'general'
                  ? h(
                      'button',
                      {
                        type: 'button',
                        className: 'st-facet-chip',
                        onClick: () => {
                          state.scope = 'all';
                          applyCatalogFilters();
                        },
                      },
                      'Общее ×'
                    )
                  : null,
              state.typeFilter
                ? h(
                    'button',
                    {
                      type: 'button',
                      className: 'st-facet-chip',
                      onClick: () => {
                        state.typeFilter = '';
                        applyCatalogFilters();
                      },
                    },
                    `Тип: ${state.typeFilter} ×`
                  )
                : null,
              state.tag
                ? h(
                    'button',
                    {
                      type: 'button',
                      className: 'st-facet-chip',
                      onClick: () => {
                        state.tag = '';
                        applyCatalogFilters();
                      },
                    },
                    `#${state.tag} ×`
                  )
                : null
            )
          : null,

        state.suggestOpen && state.suggestions.length
          ? h(
              'div',
              { id: 'st-search-options', className: 'st-suggest-pop', role: 'listbox', 'aria-label': 'Быстрый переход' },
              suggestionButtons
            )
          : null,

        h(
          'div',
          { className: 'st-explorer-bar' },
          h(
            'div',
            { className: 'st-seg', role: 'group', 'aria-label': 'Вид проводника' },
            h(
              'button',
              {
                type: 'button',
                'aria-pressed': String(state.explorerMode === 'tree'),
                onClick: () => {
                  state.explorerMode = 'tree';
                  render();
                },
              },
              '⑂ Дерево'
            ),
            h(
              'button',
              {
                type: 'button',
                'aria-pressed': String(state.explorerMode === 'list'),
                onClick: () => {
                  state.explorerMode = 'list';
                  render();
                },
              },
              '☰ Список'
            )
          ),
          state.explorerMode === 'tree'
            ? h(
                'div',
                { style: { display: 'inline-flex', gap: '4px', alignItems: 'center' } },
                state.scope === 'all'
                  ? h(
                      'button',
                      {
                        type: 'button',
                        className: 'st-mini-pill',
                        'aria-pressed': String(state.treeGroupBy === 'sections'),
                        title: 'Группировать по Общему и создавшим задачам',
                        onClick: () => {
                          state.treeGroupBy = state.treeGroupBy === 'sections' ? 'cards' : 'sections';
                          render();
                        },
                      },
                      state.treeGroupBy === 'sections' ? 'По задачам' : 'По карточкам'
                    )
                  : null,
                h('button', { type: 'button', className: 'st-link-reset', title: 'Развернуть всё дерево', onClick: () => expandOrCollapseAll(true) }, '+ Всё'),
                h('button', { type: 'button', className: 'st-link-reset', title: 'Свернуть дерево', onClick: () => expandOrCollapseAll(false) }, '−')
              )
            : h('span', { style: { fontSize: '11px', color: 'var(--st-muted)' } }, `${visibleFlatCards.length} карт.`)
        )
      ),

      message || (state.explorerMode === 'tree'
          ? renderStorageTreeView(filteredTreeCards, queryTokens)
          : h(
              'div',
              { key: 'list-scroll', className: 'st-tree-scroll', style: { padding: '0' } },
              remoteRows,
              visibleFlatCards.map((card) => {
                const isHistorical = card.latest_version_uri && card.matched_version_uri !== card.latest_version_uri;
                const selected = state.selectedVersionUri === card.matched_version_uri;
                return h(
                  'button',
                  {
                    key: `${card.artifact_id}:${card.matched_version_uri}`,
                    type: 'button',
                    className: 'st-card-row',
                    'aria-selected': String(selected),
                    onClick: async () => {
                      state.latestVersionUri = card.latest_version_uri || card.matched_version_uri;
                      state.mobileDetailOpen = true;
                      await openUriInternal(card.matched_version_uri, { pushHistory: true, explicitProject: state.project });
                    },
                  },
                  h(
                    'div',
                    { className: 'st-card-row-top' },
                    h('span', { className: 'st-card-title', title: card.title || card.artifact_id }, card.title || card.artifact_id),
                    h('span', { className: 'st-ver-badge' + (isHistorical ? ' is-historical' : '') }, isHistorical ? `v${card.version} · есть новее` : `v${card.version}`)
                  ),
                  h(
                    'div',
                    { style: { fontSize: '11px', color: 'var(--st-muted)', display: 'flex', gap: '6px', flexWrap: 'wrap' } },
                    card.project_id ? h('span', null, card.project_id) : null,
                    card.artifact_type ? h('span', null, `· ${card.artifact_type}`) : null,
                    (card.roles || []).map((r) => h('span', { key: r }, `· ${r === 'produced' ? 'создан' : 'исп.'}`))
                  )
                );
              }),
              state.hasMoreCards
                ? h(
                    'div',
                    { key: 'load-more', className: 'st-load-more-bar' },
                    h(
                      'button',
                      {
                        type: 'button',
                        className: 'small',
                        disabled: state.listLoading,
                        onClick: () => loadCatalogList(true, { keepSelection: true }),
                      },
                      state.listLoading ? 'Загружаем…' : 'Загрузить ещё карточки…'
                    )
                  )
                : null
            ))
    );
  }

  function renderCodeWithLineNumbers(rawText, queryStr) {
    const lines = String(rawText || '').replace(/\r\n/g, '\n').split('\n');
    const q = normFold(queryStr.trim());
    let hitCount = 0;
    const trs = lines.map((line, idx) => {
      const hit = q ? normFold(line).includes(q) : false;
      if (hit) hitCount++;
      return h(
        'tr',
        { key: idx, className: hit ? 'is-hit' : '' },
        h('td', { className: 'st-ln' }, String(idx + 1)),
        h('td', { className: 'st-lc' }, line || ' ')
      );
    });
    return {
      hitCount,
      vnode: h(
        'div',
        { key: 'viewer-code', className: 'st-code-scroll', onScroll: event => rememberFilePosition(event.currentTarget) },
        h('table', { className: 'st-code-lines' + (state.fileWordWrap ? ' is-wrap' : '') }, h('tbody', null, trs))
      ),
    };
  }

  function rememberFilePosition(element) {
    const route = parseStorageHash(location.hash);
    if (mountRoot.hidden || state.mainTab !== 'catalog' || !state.fileContent ||
        route?.uri !== state.selectedVersionUri || route.file !== state.selectedFilePath) return;
    readingPosition(true).file = {
      raw: state.fileViewRaw, viewer: element?.className, left: element?.scrollLeft || 0, top: element?.scrollTop || 0,
    };
  }

  function renderFileViewer(d) {
    const files = d.files || [];
    const activeFileObj = state.selectedFilePath
      ? files.find((f) => f.path === state.selectedFilePath) || { path: state.selectedFilePath }
      : files[0] || null;
    const fc = state.fileContent;
    const kind = activeFileObj ? detectFileKind(activeFileObj.path, fc?.binary) : 'text';
    const partialMarkdown = kind === 'markdown' && fc?.truncated;
    const showSource = state.fileViewRaw || partialMarkdown;
    const isTableKind = (kind === 'csv' || kind === 'tsv') && !state.fileViewRaw;
    const dataTableKey = `csv:${d.version_uri}:${activeFileObj?.path || ''}`;

    let formattedText = fc?.text || '';
    if (kind === 'json' && !state.fileViewRaw && fc && !fc.binary && !fc.truncated) {
      formattedText = formatJsonPreview(formattedText);
    }

    const canSearchInFile = fc && !fc.binary && (kind === 'json' || kind === 'text' || isTableKind || showSource);
    const codeRender = canSearchInFile && !isTableKind
      ? renderCodeWithLineNumbers(formattedText, state.fileFindQuery)
      : null;

    let bodyNode = null;
    let tableHitCount = null;
    let tableRowsTruncated = false;
    if (state.fileLoading) {
      bodyNode = h('div', { key: 'viewer-loading', className: 'st-empty' }, 'Читаем и сверяем SHA-256 файла…');
    } else if (state.fileError) {
      bodyNode = h('div', { key: 'viewer-error', className: 'st-empty', style: { color: 'var(--st-err)' } }, `Ошибка чтения: ${state.fileError}`);
    } else if (!fc) {
      bodyNode = h('div', { key: 'viewer-empty', className: 'st-empty' }, 'Выберите файл в дереве слева для просмотра');
    } else if (fc.binary) {
      bodyNode = h(
        'div',
        { key: 'viewer-binary', className: 'st-empty' },
        h('strong', null, `Бинарный файл (${activeFileObj?.mime || 'octet-stream'})`),
        h('p', { style: { fontSize: '12.5px' } }, `Размер: ${formatBytes(fc.size_bytes)}. Скачайте проверенную копию для локального открытия.`),
        h('button', { type: 'button', className: 'primary', onClick: () => triggerDownload(fc.fileUri) }, 'Скачать проверенный файл')
      );
    } else if (kind === 'markdown' && !showSource) {
      bodyNode = renderSafeMarkdown(fc.text);
    } else if (kind === 'html' && !state.fileViewRaw) {
      bodyNode = h('iframe', {
        key: 'viewer-html',
        className: 'st-html-frame',
        sandbox: '',
        referrerpolicy: 'no-referrer',
        title: `Изолированный предпросмотр ${activeFileObj?.path || 'HTML'}`,
        srcdoc: buildSandboxedSrcdoc(fc.text),
      });
    } else if (isTableKind) {
      const parsed = parseDelimitedTable(fc.text, kind === 'tsv' ? '\t' : ',', fc.truncated);
      tableRowsTruncated = Boolean(parsed.rowsTruncated);
      const isNumCols = detectNumericColumns(parsed.headers, parsed.rows);
      const q = normFold(state.fileFindQuery.trim());
      const filteredRows = q ? parsed.rows.filter((r) => r.some((cell) => normFold(cell).includes(q))) : parsed.rows;
      if (q) tableHitCount = filteredRows.length;
      const trNodes = filteredRows.map((row, rIdx) =>
        h(
          'tr',
          { key: rIdx },
          parsed.headers.map((_, cIdx) => {
            const val = row[cIdx] ?? '';
            return h('td', { key: cIdx, className: isNumCols[cIdx] ? 'is-num' : '', title: val.length > 24 ? val : null }, val);
          })
        )
      );
      bodyNode = h(
        'div',
        { key: 'viewer-table', className: 'st-data-table-wrap', onScroll: event => rememberFilePosition(event.currentTarget) },
        renderResizableTable({
          tableKey: dataTableKey,
          className: 'st-data-table',
          headers: parsed.headers.map((col, idx) => col || `Col ${idx + 1}`),
          rows: trNodes,
          isNumCols,
          wrapCells: state.tableCellWrap,
        })
      );
    } else {
      bodyNode = codeRender ? codeRender.vnode : null;
    }

    // Show single-row docked file strip ONLY when files are NOT already visible in the Tree column
    const showDockedStrip =
      files.length > 1 && (state.treeCollapsed || state.explorerMode === 'list' || state.containerWidth <= SINGLE_PANE_MAX);

    return h(
      'div',
      { key: 'file-viewer', className: 'st-viewer-card' },
      showDockedStrip
        ? h(
            'div',
            { key: 'bundle-strip', className: 'st-bundle-strip', role: 'tablist', onKeyDown: navigateTabs, 'aria-label': 'Файлы текущей версии' },
            files.map((f) =>
              h(
                'button',
                {
                  key: f.path,
                  type: 'button',
                  role: 'tab',
                  className: 'st-file-pill',
                  title: f.path,
                  tabindex: f.path === state.selectedFilePath ? '0' : '-1',
                  'aria-selected': String(f.path === state.selectedFilePath),
                  onClick: () => selectManifestFile(f.path),
                },
                `${fileIconGlyph(f.path)} ${f.path}`,
                h('span', { style: { opacity: '0.68', fontSize: '10px' } }, formatBytes(f.size_bytes))
              )
            )
          )
        : null,
      h(
        'div',
        { key: 'viewer-toolbar', className: 'st-viewer-toolbar' },
        h(
          'div',
          { className: 'st-viewer-meta' },
          files.length > 1
            ? h(
                'select',
                {
                  className: 'st-file-switcher',
                  'aria-label': 'Переключить файл в комплекте',
                  title: state.selectedFilePath,
                  value: state.selectedFilePath,
                  onChange: (e) => selectManifestFile(e.target.value),
                },
                files.map((f) => h('option', { key: f.path, value: f.path }, `${fileIconGlyph(f.path)} ${f.path} (${formatBytes(f.size_bytes)})`))
              )
            : activeFileObj
              ? h('strong', { title: activeFileObj.path, style: { color: 'var(--st-text)' } }, activeFileObj.path)
              : null,
          files.length > 1 ? h('span', null, `${files.findIndex((f) => f.path === state.selectedFilePath) + 1}/${files.length}`) : activeFileObj ? h('span', null, formatBytes(activeFileObj.size_bytes)) : null,
          activeFileObj ? h('button', { type: 'button', className: 'small', title: 'Скопировать ссылку на выбранный файл',
            onClick: () => handleCopyShortOrCanonical(buildCanonicalFileUri(d.version_uri, activeFileObj.path, files)) }, 'URI файла') : null,
          activeFileObj?.sha256 ? h('span', { title: `SHA-256: ${activeFileObj.sha256}` }, `sha256:${activeFileObj.sha256.slice(0, 10)}…`) : null,
          tableRowsTruncated ? h('span', { style: { color: 'var(--st-warn)' } }, 'показаны первые 300 строк') : null,
          fc?.truncated && !partialMarkdown ? h('span', { style: { color: 'var(--st-warn)' } },
            isTableKind ? 'Показаны только целые строки из начала файла' : 'первые 64 КБ') : null
        ),
        fc && !fc.binary
          ? h(
              'div',
              { className: 'st-viewer-tools' },
              canSearchInFile
                ? h('input', {
                    key: 'st-file-find',
                    type: 'search',
                    className: 'st-file-find',
                    'aria-label': 'Найти в открытом файле',
                    placeholder: 'Найти в файле…',
                    value: state.fileFindQuery,
                    onInput: (e) => {
                      state.fileFindQuery = e.target.value;
                      render();
                    },
                  })
                : null,
              state.fileFindQuery && (codeRender || tableHitCount !== null)
                ? h('span', { style: { fontSize: '11px', color: 'var(--st-muted)', fontFamily: 'var(--st-mono)' } }, `${tableHitCount !== null ? tableHitCount : codeRender.hitCount} стр.`)
                : null,
              isTableKind
                ? [
                    h(
                      'button',
                      {
                        key: 'wrap-cells',
                        type: 'button',
                        className: 'small',
                        'aria-pressed': String(state.tableCellWrap),
                        title: 'Переносить длинный текст ячеек по словам без прокрутки',
                        onClick: () => {
                          state.tableCellWrap = !state.tableCellWrap;
                          render();
                        },
                      },
                      'Перенос'
                    ),
                    state.tableColWidths[dataTableKey]
                      ? h(
                          'button',
                          {
                            key: 'reset-cols',
                            type: 'button',
                            className: 'small',
                            title: 'Сбросить ручную ширину столбцов таблицы',
                            onClick: () => {
                              delete state.tableColWidths[dataTableKey];
                              render();
                            },
                          },
                          '↺ Столбцы'
                        )
                      : null,
                  ]
                : null,
              !partialMarkdown && ['markdown', 'html', 'csv', 'tsv', 'json'].includes(kind)
                ? h(
                    'button',
                    {
                      key: 'toggle-raw',
                      type: 'button',
                      className: 'small',
                      onClick: () => {
                        state.fileViewRaw = !state.fileViewRaw;
                        render();
                        rememberFilePosition(mountRoot.querySelector('.st-code-scroll, .st-data-table-wrap, .st-md-box'));
                      },
                    },
                    state.fileViewRaw
                      ? kind === 'markdown'
                        ? 'Документ'
                        : kind === 'html'
                          ? 'Песочница HTML'
                          : kind === 'json'
                            ? 'Форматировать'
                            : 'Таблица'
                      : 'Исходник'
                  )
                : null,
              codeRender
                ? h(
                    'button',
                    {
                      key: 'toggle-wrap',
                      type: 'button',
                      className: 'small',
                      'aria-pressed': String(state.fileWordWrap),
                      onClick: () => {
                        state.fileWordWrap = !state.fileWordWrap;
                        render();
                      },
                    },
                    state.fileWordWrap ? 'Без переноса' : 'Перенос'
                  )
                : null,
              h(
                'button',
                {
                  key: 'copy-btn',
                  type: 'button',
                  className: 'small',
                  onClick: () => copyToClipboard(fc.text || '', fc.truncated ? 'Фрагмент файла скопирован' : 'Содержимое файла скопировано'),
                },
                fc.truncated ? 'Копировать фрагмент исходника' : 'Копировать'
              )
            )
          : null
      ),
      partialMarkdown ? h('div', { key: 'partial-markdown', className: 'st-strip is-warn', role: 'status' },
        h('span', null, 'Показано только начало исходника Markdown',
          Number.isInteger(fc.returned_bytes) && Number.isInteger(fc.size_bytes)
            ? ` (${fc.returned_bytes.toLocaleString('ru-RU')} из ${fc.size_bytes.toLocaleString('ru-RU')} байт)` : '',
          '. Последняя строка может обрываться внутри числа или ссылки.'),
        h('button', { type: 'button', className: 'small', onClick: () => triggerDownload(fc.fileUri) },
          'Скачать полную версию')) : null,
      bodyNode
    );
  }

  const graphSections = {
    tasks: ['Задачи этой версии', 'Общее (без привязанных задач)'],
    outgoing: ['Входные источники (--uses)', 'Первичный материал'],
    incoming: ['Зависящие отчёты и выводы', 'Производных ссылок нет'],
  };

  function treeSectionComplete(version, section) {
    return Array.isArray(version?.[section]) && (section === 'tasks' || state.treeLinksTruncated[section] === false);
  }

  function launchCardDiff(artifactId, beforeUri, afterUri) {
    if (state.reasonModal && !state.storeFrozen) dismissReasonDialog();
    ++activationSeq;
    state.mainTab = 'diff';
    state.diffArtifactId = artifactId || '';
    setDiffPair(beforeUri, afterUri, false);
    runDiffComparison();
    syncUrlHash(true);
  }

  async function loadGraphPage(uri, section) {
    if (!state.showData) return;
    if (!graphController || graphController.signal.aborted) {
      graphController = new AbortController();
    }
    const { signal } = graphController;
    const key = section + ':' + uri;
    let page = state.graphPages.get(key);
    if (!page) {
      page = newSectionPage(uri, state.project, section, 100);
      state.graphPages.set(key, page);
    }
    const err = await loadSectionPage(page, signal);
    if (!signal.aborted && page.after && (err?.code === 'invalid_cursor' || err?.code === 'generation_changed')) {
      const fresh = newSectionPage(uri, page.project, section, page.limit);
      state.graphPages.set(key, fresh);
      await loadSectionPage(fresh, signal);
    }
  }

  function loadSelectedGraph() {
    const uri = state.selectedVersionUri;
    const card = state.treeCards.find((c) => c.artifact_id === state.showData?.artifact_id);
    const version = card?.versions.find((v) => v.version_uri === uri);
    return Promise.all(Object.keys(graphSections)
      .filter((section) => !treeSectionComplete(version, section) && !state.graphPages.has(section + ':' + uri))
      .map((section) => loadGraphPage(uri, section)));
  }

  function renderGraphLane(version, section) {
    const uri = version.version_uri;
    const page = state.graphPages.get(section + ':' + uri);
    const complete = page ? page.done : treeSectionComplete(version, section);
    const rows = page ? page.rows : (complete ? version[section] : []);
    const [title, empty] = graphSections[section];
    return h('div', { className: 'st-fork-lane' },
      h('div', { className: 'st-fork-lane-title' }, title),
      rows.map((row, i) => section === 'tasks'
        ? h('button', { type: 'button', className: 'st-prov-chip', key: JSON.stringify([row.project_id, row.role, row.task_id]),
          title: `${row.task_id} · ${row.project_id}`,
          onClick: () => selectTaskFilter({ id: row.task_id, project_id: row.project_id }, row.role) },
          `${row.role === 'produced' ? '✦ создано:' : '⑂ исп.:'} ${row.task_title || row.task_id}`,
          !state.project && row.project_id ? ` · ${row.project_id}` : '')
        : renderFileLink({ section }, row, i, section === 'outgoing' ? row.src_path : row.dst_path)),
      !rows.length && complete ? h('span', { className: 'st-muted' }, empty) : null,
      page?.error ? h('span', { role: 'status' }, page.error) : null,
      complete ? null : h('button', { type: 'button', className: 'small', disabled: Boolean(page?.loading),
        'aria-label': `${title}, v${version.version}: ${page?.error ? 'повторить' : 'загрузить'}`,
        onClick: () => loadGraphPage(uri, section) },
        page?.loading ? 'Загрузка…' : page?.error ? 'Повторить' : rows.length ? 'Показать ещё' : 'Загрузить')
    );
  }

  function renderForksAndLineageView(d) {
    const treeCard = state.treeCards.find((c) => c.artifact_id === d.artifact_id);
    const treeVersions = new Map((treeCard?.versions || []).map((v) => [v.version_uri, v]));
    const versions = state.versionsList.map((v) => ({ ...treeVersions.get(v.version_uri), ...v }));

    if (!versions.length) {
      return h('div', { className: 'st-card' }, 'Нет данных о версиях.');
    }

    return h(
      'div',
      { className: 'st-fork-timeline' },
      h(
        'div',
        { className: 'st-card', style: { padding: '12px 16px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '8px' } },
        h(
          'div',
          null,
          h('strong', { style: { fontSize: '14px' } }, 'Граф версий, развилок задач и происхождения файлов'),
          h('p', { style: { fontSize: '12px', color: 'var(--st-muted)', marginTop: '2px' } }, 'Каждая опубликованная версия неизменяема: видно, какие задачи и производные отчёты опираются на конкретную редакцию.')
        ),
        versions.length >= 2
          ? h(
              'button',
              {
                type: 'button',
                className: 'small primary',
                onClick: () =>
                  launchCardDiff(
                    d.artifact_id,
                    versions[versions.length - 2].version_uri,
                    versions[versions.length - 1].version_uri
                  ),
              },
              `Сравнить v${versions[versions.length - 2].version} ↔ v${versions[versions.length - 1].version}`
            )
          : null
      ),
      [...versions].reverse().map((ver) => {
        const isLatest = ver.version_uri === state.latestVersionUri;
        const isCurrent = ver.version_uri === d.version_uri;
        const isBranched = !isLatest && ver.active_use;

        return h(
          'article',
          {
            key: ver.version_uri,
            className: 'st-fork-node' + (isCurrent ? ' is-current' : isBranched ? ' is-branched' : ''),
          },
          h(
            'div',
            { className: 'st-fork-head' },
            h(
              'div',
              { style: { display: 'flex', alignItems: 'center', gap: '8px', flexWrap: 'wrap' } },
              h('span', { className: isBranched ? 'st-fork-pill' : 'st-code-pill' }, `${isBranched ? '⑂ ' : ''}v${ver.version}${isLatest ? ' · актуальная' : ''}`),
              isCurrent ? h('span', { style: { fontSize: '11.5px', color: 'var(--st-accent)', fontWeight: '600' } }, '● открыта сейчас') : null,
              ver.created_at ? h('span', { style: { fontSize: '12px', color: 'var(--st-muted)' } }, formatDateRu(ver.created_at)) : null,
              ver.commit_oid ? h('span', { className: 'st-code-pill' }, `git:${ver.commit_oid.slice(0, 8)}`) : null
            ),
            h(
              'div',
              { style: { display: 'flex', gap: '6px' } },
              !isCurrent
                ? h(
                    'button',
                    {
                      type: 'button',
                      className: 'small',
                      onClick: () => openUriInternal(ver.version_uri, { pushHistory: true }),
                    },
                    `Открыть v${ver.version}`
                  )
                : null,
              !isCurrent
                ? h(
                    'button',
                    {
                      type: 'button',
                      className: 'small',
                      onClick: () => {
                        const [first, second] = ver.version < d.version ? [ver.version_uri, d.version_uri] : [d.version_uri, ver.version_uri];
                        launchCardDiff(d.artifact_id, first, second);
                      },
                    },
                    `Сравнить с v${d.version}`
                  )
                : null
            )
          ),
          h(
            'div',
            { className: 'st-fork-lanes' },
            Object.keys(graphSections).map((section) => renderGraphLane(ver, section))
          )
        );
      })
    );
  }

  function renderFileLink(page, link, index = 0, localPath = '') {
    const outgoing = page.section === 'outgoing';
    const target = outgoing ? link.target_uri : link.source_uri;
    const path = link.path ? ' / ' + link.path : '';
    const remote = link.external_project ? 'Источник: внешний проект'
      : `${outgoing ? '← Источник' : '→ Цитируется в'}: ${sourceCardLabel(link)} (v${link.version})${path}`;
    const label = localPath ? `${localPath} · ${remote}` : remote;
    return h('button', { key: page.section + ':' + index, type: 'button', className: 'st-prov-chip', title: label,
      disabled: Boolean(link.external_project) || !target,
      onClick: () => {
        state.inspectorSubTab = 'files';
        return openUriInternal(target, { pushHistory: true });
      } }, label);
  }

  function latestTaskEvents(rows) {
    const latest = new Map();
    for (const row of rows) {
      const key = JSON.stringify([row.project_id, row.task_id]);
      const old = latest.get(key);
      if (Number.isSafeInteger(row.revision) && (!old || row.revision > old.revision)) latest.set(key, row);
    }
    return latest;
  }

  function currentTaskRevision(action, project, task) {
    const tasks = state.taskPages[0];
    if (!tasks?.generation || tasks.project !== state.project || tasksController?.signal.aborted || !canCorrectTasks(state.overview)) return null;
    const active = tasks.rows.find((row) => row.project_id === project && row.task_id === task && row.role === 'used');
    if (action === 'unlink') {
      return Number.isSafeInteger(active?.revision) ? { revision: active.revision, generation: tasks.generation } : null;
    }
    const history = state.taskPages.find((p) => p.section === 'task-history' && p.project === project);
    if (active || !tasks.done || !history?.done || history.generation !== tasks.generation) return null;
    const latest = latestTaskEvents(history.rows.filter((row) => row.task_id === task)).get(JSON.stringify([project, task]));
    return latest?.state === 'revoked' ? { revision: latest.revision, generation: history.generation, reason: latest.reason } : null;
  }

  function openTaskCorrection(action, row, uri) {
    const current = currentTaskRevision(action, row.project_id, row.task_id);
    if (!current || current.revision !== row.revision || state.selectedVersionUri !== uri) return;
    state.reasonModal = {
      action, uri, project: row.project_id, task: row.task_id, taskTitle: row.task_title || row.task_id,
      ...current, reason: '', error: '', busy: false,
    };
    render();
  }

  function renderTasksAndTagsTab(d, writable, taskCorrections) {
    const card = d.card || {};
    const cardTags = card.tags || [];
    const cardProjects = card.projects || [d.project_id].filter(Boolean);
    const candidateTasks = linkTaskCandidates(cardProjects);
    if (!candidateTasks.some((task) => task.id === state.linkTaskInput)) {
      state.linkTaskInput = candidateTasks[0]?.id || '';
      state.linkTaskProject = '';
    }
    const sharedProjects = sharedTaskProjects(candidateTasks.find(task => task.id === state.linkTaskInput), cardProjects);
    const stateLabels = { active: 'привязана', revoked: 'отозвана', reinstated: 'восстановлена' };

    const [tasks, ...histories] = state.taskPages;
    const taskHistory = histories.flatMap((page) => page.rows).sort((a, b) =>
      String(a.at || a.recorded_at || '').localeCompare(String(b.at || b.recorded_at || '')) || a.revision - b.revision);
    const activeKeys = new Set((tasks?.rows || []).filter((row) => row.role === 'used')
      .map((row) => JSON.stringify([row.project_id, row.task_id])));
    const reinstateCandidates = tasks?.done ? histories.filter((p) => p.done && p.generation && p.generation === tasks.generation)
      .flatMap((page) => [...latestTaskEvents(page.rows)].filter(([key, row]) =>
        row.state === 'revoked' && !activeKeys.has(key)).map(([, row]) => row)) : [];

    return h(
      'div',
      { key: 'tab-tasks', style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gap: '12px' } },
      h(
        'section',
        { className: 'st-card', style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gap: '10px' } },
        h('h3', { style: { fontSize: '14px' } }, `Теги карточки «${card.title || d.artifact_id}»`),
        cardTags.length
          ? h(
              'div',
              { className: 'st-pill-row' },
              cardTags.map((tg) =>
                h(
                  'span',
                  { key: tg, className: 'st-code-pill', style: { display: 'inline-flex', alignItems: 'center', gap: '6px' } },
                  `#${tg}`,
                  writable
                    ? h('button', { type: 'button', className: 'st-link-reset', title: `Удалить тег #${tg}`, onClick: () => submitTagChange([], [tg]) }, '×')
                    : null
                )
              )
            )
          : h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)' } }, 'У карточки пока нет тегов.'),
        h(
          'form',
          {
            style: { display: 'flex', gap: '8px', flexWrap: 'wrap', maxWidth: '420px' },
            onSubmit: (e) => {
              e.preventDefault();
              const val = state.newTagInput.trim().replace(/^#+/, '');
              if (val) submitTagChange([val], []);
            },
          },
          h('input', {
            key: 'st-tag-add-input',
            type: 'text',
            className: 'st-input',
            style: { flex: '1 1 200px' },
            placeholder: writable ? 'Новый тег (например, verified)…' : 'Изменение тегов доступно в режиме редактирования на схеме v7 или новее',
            disabled: !writable && !(state.storeFrozen && state.newTagInput.trim()),
            readOnly: state.storeFrozen && Boolean(state.newTagInput.trim()),
            value: state.newTagInput,
            onInput: (e) => {
              state.newTagInput = e.target.value;
            },
          }),
          h('button', { type: 'submit', className: 'small primary', disabled: !writable }, 'Добавить тег')
        )
      ),

      h(
        'section',
        { className: 'st-card', style: { display: 'grid', gridTemplateColumns: 'minmax(0, 1fr)', gap: '12px' } },
        h('h3', { style: { fontSize: '14px' } }, `Связи версии v${d.version} с задачами`),
        !taskCorrections && writable
          ? h(
              'div',
              { className: 'st-banner is-warn' },
              h('span', null, 'Корректировка связей версий с задачами (link / unlink / reinstate) недоступна: в базе отсутствует таблица ревизий связей.')
            )
          : null,
        state.taskPagesError ? h('div', { role: 'alert' }, state.taskPagesError,
          h('button', { type: 'button', onClick: () => loadVersionTasks(d.version_uri) }, 'Повторить')) : null,
        tasks?.rows.length
          ? h(
              'div',
              { className: 'st-table-wrap' },
              renderResizableTable({
                tableKey: `tasks:${d.version_uri}`,
                className: 'st-table',
                headers: ['Задача', 'Роль', 'Ревизия', 'Действие'],
                rows: tasks.rows.map((row) =>
                  h(
                    'tr',
                    { key: `${row.project_id}:${row.task_id}:${row.role}` },
                    h('td', null, h('strong', null, row.task_title || row.task_id), h('div', { style: { fontSize: '11px', color: 'var(--st-muted)' } }, `${row.task_id} · ${row.project_id}`)),
                    h('td', null, row.role === 'produced' ? 'Создано (неизменяемо)' : 'Использовано'),
                    h('td', { style: { fontFamily: 'var(--st-mono)' } }, row.revision !== null && row.revision !== undefined ? `rev ${row.revision}` : '—'),
                    h(
                      'td',
                      { style: { textAlign: 'right' } },
                      row.role === 'used' && taskCorrections
                        ? h(
                            'button',
                            {
                              type: 'button',
                              className: 'small',
                              disabled: !Number.isSafeInteger(row.revision) || !tasks.generation,
                              onClick: () => openTaskCorrection('unlink', row, d.version_uri),
                            },
                            'Отозвать (unlink)'
                          )
                        : null
                    )
                  )
                ),
              })
            )
          : tasks?.done ? h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)' } }, 'Активных связей с задачами у этой версии нет.') : null,
        tasks ? renderPageAction(tasks, 'Связи с задачами', readTaskPage) : null,

        reinstateCandidates.map((ev) =>
          h(
            'div',
            { key: `reinstate:${ev.project_id}:${ev.task_id}`, className: 'st-banner is-warn' },
            h('span', null, `Связь с задачей «${ev.task_title || ev.task_id}» (${ev.project_id}) отозвана (rev ${ev.revision}): «${ev.reason}»`),
            taskCorrections
              ? h(
                  'button',
                  {
                    type: 'button',
                    className: 'small primary',
                    onClick: () => openTaskCorrection('reinstate', ev, d.version_uri),
                  },
                  'Восстановить (reinstate)'
                )
              : null
          )
        ),

        candidateTasks.length || (state.overview?.task_totals?.total || 0) > 0
          ? h(
              'form',
              { style: { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' }, onSubmit: submitTaskLink },
              (state.overview?.task_totals?.total || 0) > candidateTasks.length || state.linkTaskFilterQuery || !candidateTasks.length
                ? h('input', {
                    key: 'st-link-task-filter',
                    'aria-label': 'Поиск задачи для привязки',
                    type: 'search',
                    className: 'st-input',
                    style: { flex: '1 1 180px' },
                    placeholder: 'Найти задачу для привязки…',
                    disabled: !taskCorrections,
                    value: state.linkTaskFilterQuery,
                    onInput: (e) => runLinkTaskSearch(e.target.value, cardProjects),
                  })
                : null,
              candidateTasks.length
                ? h(
                    'select',
                    {
                      className: 'st-select',
                      'aria-label': 'Задача для привязки',
                      style: { flex: '1 1 240px' },
                      disabled: !taskCorrections,
                      value: state.linkTaskInput,
                      onChange: (e) => {
                        state.linkTaskInput = e.target.value;
                        state.linkTaskProject = '';
                        render();
                      },
                    },
                    candidateTasks.map((t) => h('option', { key: t.id, value: t.id }, `${t.title || t.id} (${t.id})`))
                  )
                : state.linkTaskFilterQuery.trim()
                  ? h('span', { role: 'status' }, linkTaskController ? 'Ищем задачи…' : state.linkTaskError || 'Задач не найдено')
                  : null,
              sharedProjects.length > 1 ? h('select', {
                className: 'st-select', 'aria-label': 'Проект для привязки', disabled: !taskCorrections,
                value: state.linkTaskProject,
                onChange: e => { state.linkTaskProject = e.target.value; render(); },
              }, h('option', { value: '' }, 'Выберите проект для привязки'),
              sharedProjects.map(id => h('option', { key: id, value: id }, state.overview.projects.find(p => p.id === id)?.name || id))) : null,
              h('button', { type: 'submit', className: 'small', disabled: !taskCorrections || !selectedLinkProject(sharedProjects) }, 'Привязать как использованную (used)')
            )
          : null,

        taskHistory.length
          ? h(
              'div',
              { style: { marginTop: '4px' } },
              h('div', { className: 'st-field-label' }, 'Журнал ревизий ролей (task-history)'),
              h(
                'div',
                { style: { display: 'grid', gap: '4px', fontSize: '12px' } },
                taskHistory.map((ev, idx) => {
                  const evState = ev.state || ev.action || '';
                  const evLabel = stateLabels[evState] || evState;
                  const ts = ev.at || ev.recorded_at || '';
                  return h(
                    'div',
                    { key: `${ev.project_id || ''}:${ev.task_id}:${ev.revision}:${idx}`, className: 'st-code-pill', style: { display: 'flex', justifyContent: 'space-between', gap: '8px', flexWrap: 'wrap' } },
                    h('span', null, `rev ${ev.revision} (${evLabel}) · ${ev.task_title || ev.task_id}${ev.project_id ? ' [' + ev.project_id + ']' : ''}${ev.reason ? ' — «' + ev.reason + '»' : ''}`),
                    ts ? h('span', { style: { color: 'var(--st-muted)' } }, formatDateRu(ts)) : null
                  );
                })
              )
            )
          : null,
        histories.map((page) => renderPageAction(page, 'Журнал · ' + page.project, readTaskPage))
      )
    );
  }

  function storeStatusHeading(status) {
    switch (status) {
      case 'uninitialized':
        return 'База workspace ещё не инициализирована';
      case 'restore_required':
        return 'Файл базы хранилища отсутствует (требуется холодное восстановление)';
      case 'restore_pending':
        return 'Не завершено восстановление хранилища (restore pending)';
      case 'workspace_mismatch':
        return 'Несовпадение идентификатора или пути хранилища workspace';
      case 'corrupt_store':
        return 'Повреждена служебная регистрация хранилища';
      case 'unsupported_schema':
        return 'База создана более новой версией Richi';
      case 'unavailable':
        return 'Хранилище артефактов недоступно в этом режиме';
      default:
        return 'Требуется обновление схемы хранилища';
    }
  }

  function renderInspector() {
    const ov = state.overview;
    if (ov && !['ready', 'legacy_schema_6'].includes(ov.store_status)) {
      const recoveryCmd =
        ov.recovery_command ||
        (['uninitialized', 'migration_required'].includes(ov.store_status)
          ? buildBundleCommand(
              ov.cli_prefix || 'richi',
              ov.store_status === 'uninitialized' ? 'init' : 'migrate',
              null,
              ov.map_port
            )
          : null);
      const heading = storeStatusHeading(ov.store_status);
      return h(
        'section',
        { key: 'inspector', className: 'st-inspector-col' },
        h(
          'div',
          { key: 'ws-body-status', className: 'st-ws-body' },
          h(
            'div',
            { className: 'st-banner ' + (['corrupt_store', 'workspace_mismatch', 'restore_required'].includes(ov.store_status) ? 'is-error' : 'is-warn') },
            h(
              'div',
              null,
              h('strong', null, heading),
              h('p', { style: { marginTop: '4px' } }, ov.store_message || 'Проверьте состояние базы в терминале.')
            ),
            recoveryCmd
              ? h(
                  'button',
                  {
                    type: 'button',
                    className: 'small primary',
                    onClick: () => copyToClipboard(recoveryCmd, 'Команда скопирована'),
                  },
                  `Скопировать: ${recoveryCmd}`
                )
              : null
          )
        )
      );
    }

    const d = state.showData;
    if (!d) {
      return h(
        'section',
        { key: 'inspector', className: 'st-inspector-col' },
        h(
          'div',
          { key: 'inspector-empty', className: 'st-empty', style: { margin: 'auto' } },
          state.treeCollapsed
            ? h('button', { type: 'button', className: 'small', onClick: () => { state.treeCollapsed = false; render(); } }, '☰ Показать проводник')
            : null,
          h('strong', null, 'Выберите файл или карточку в проводнике'),
          h('p', { style: { fontSize: '12.5px', maxWidth: '40ch' } }, 'Раскройте раздел, задачу или развилку версий (v1 → v2), чтобы открыть файл и его связи.')
        )
      );
    }

    const writable = isCatalogWritable(ov);
    const taskCorrections = canCorrectTasks(ov);
    const card = d.card || { title: d.artifact_id, artifact_id: d.artifact_id, tags: [], projects: [d.project_id].filter(Boolean) };
    const singlePane = state.containerWidth <= SINGLE_PANE_MAX;
    const isHistorical = state.latestVersionUri && d.version_uri !== state.latestVersionUri;
    const files = d.files || [];
    const activeManifestFile = state.selectedFilePath
      ? files.find((f) => f.path === state.selectedFilePath) || { path: state.selectedFilePath }
      : files[0] || null;
    const activeDownloadUri = activeManifestFile
      ? buildCanonicalFileUri(d.version_uri, activeManifestFile.path, files)
      : state.fileContent?.fileUri || '';
    const treeCard = state.treeCards.find((c) => c.artifact_id === d.artifact_id);
    const fileLinks = state.fileLinkPages;
    const linkCount = fileLinks.reduce((count, page) => count + page.rows.length, 0);
    const singleLinkPage = linkCount === 1 ? fileLinks.find((page) => page.rows.length) : null;

    return h(
      'section',
      { key: 'inspector', className: 'st-inspector-col', 'aria-label': 'Просмотр файла и связей артефакта' },
      // Compact 2-line Workspace Header (~68px total)
      h(
        'header',
        { key: 'ws-header', className: 'st-ws-header' },
        h(
          'div',
          { className: 'st-ws-toprow' },
          h(
            'div',
            { className: 'st-crumbs' },
            singlePane
              ? h(
                  'button',
                  {
                    key: 'back-to-explorer',
                    id: 'st-explorer-back',
                    type: 'button',
                    className: 'st-icon-btn',
                    onClick: () => {
                      state.mobileDetailOpen = false;
                      state.treeCollapsed = false;
                      syncUrlHash(true);
                      render();
                      const selected = mountRoot.querySelector('.st-tree-row.is-selected .st-tree-main, .st-card-row[aria-selected="true"]');
                      (selected || document.getElementById('st-search-input'))?.focus();
                    },
                  },
                  '← Проводник'
                )
              : h(
                  'button',
                  {
                    key: 'toggle-reading',
                    type: 'button',
                    className: 'st-icon-btn',
                    title: state.treeCollapsed ? 'Вернуть панель проводника' : 'Развернуть чтение файла на всю ширину окна',
                    'aria-pressed': String(state.treeCollapsed),
                    onClick: () => {
                      state.treeCollapsed = !state.treeCollapsed;
                      if (state.treeCollapsed) {
                        state.mobileDetailOpen = true;
                        syncUrlHash(true);
                      }
                      render();
                    },
                  },
                  state.treeCollapsed ? '☰ Проводник' : '⤢ Чтение'
                ),
            h(
              'div',
              { className: 'st-crumb-identity' },
              (card.projects || []).length
                ? h('span', { className: 'st-crumb-proj', title: card.projects.join(', ') }, card.projects.join(', '))
                : null,
              h('h2', { className: 'st-crumb-card', title: card.title || d.artifact_id }, card.title || d.artifact_id)
            ),
            h(
              'span',
              { className: 'st-ver-inline' },
              h(
                'select',
                {
                  'aria-label': 'Выбор версии артефакта',
                  value: d.version_uri,
                  onChange: (e) => openUriInternal(e.target.value, { pushHistory: true, preferredFilePath: state.selectedFilePath }),
                },
                (state.versionsList.length ? state.versionsList : [{ version: d.version, version_uri: d.version_uri }]).map((v) =>
                  h('option', { key: v.version_uri, value: v.version_uri }, `v${v.version}${!state.latestVersionUri ? '' : v.version_uri === state.latestVersionUri ? ' (актуальная)' : ' (историч.)'}`)
                )
              )
            )
          ),
          h(
            'div',
            { className: 'st-ws-actions' },
            state.versionsList.length >= 2
              ? h(
                  'button',
                  {
                    type: 'button',
                    className: 'small',
                    onClick: () => {
                      const prev = state.versionsList.find((v) => v.version === d.version - 1) || state.versionsList[0];
                      const next = d.version_uri === prev.version_uri ? state.versionsList[state.versionsList.length - 1] : d;
                      launchCardDiff(d.artifact_id, prev.version_uri, next.version_uri);
                    },
                  },
                  'Сравнить'
                )
              : null,
            h('button', { type: 'button', className: 'small', title: d.short_uri || 'Скопировать ссылку на эту версию', onClick: () => handleCopyShortOrCanonical(d.version_uri) }, 'URI версии'),
            h('button', { type: 'button', className: 'small', onClick: handleCopyAgentPrompt }, 'Промпт'),
            activeDownloadUri
              ? h('button', { type: 'button', className: 'small primary', onClick: () => triggerDownload(activeDownloadUri) }, 'Скачать')
              : null,
            files.length > 1
              ? h('button', { type: 'button', className: 'small', title: 'Скачать весь комплект версии в .zip', onClick: () => triggerDownload(d.version_uri) }, 'ZIP')
              : null
          )
        ),
        h(
          'div',
          { className: 'st-ws-tabbar' },
          h(
            'div',
            { className: 'st-tabs-line', role: 'tablist', onKeyDown: navigateTabs, 'aria-label': 'Сведения об артефакте' },
            [
              ['files', `Просмотр файла${files.length > 1 ? ` (${files.length})` : ''}`, 'Файл'],
              ['forks', `Развилки и связи (${treeCard?.versions?.length || state.versionsList.length || 1})`, 'Связи'],
              ['tasks', 'Задачи и теги', 'Задачи и теги'],
            ].map(([tid, label, compactLabel]) =>
              h(
                'button',
                {
                  key: tid,
                  type: 'button',
                  role: 'tab',
                  className: 'st-tab-btn',
                  'aria-label': label,
                  title: singlePane ? label : null,
                  tabindex: state.inspectorSubTab === tid ? '0' : '-1',
                  'aria-selected': String(state.inspectorSubTab === tid),
                  onClick: async () => {
                    state.inspectorSubTab = tid;
                    state.mobileDetailOpen = true;
                    syncUrlHash(false);
                    render();
                    if (tid === 'forks') await loadSelectedGraph();
                    if (tid === 'tasks') await loadVersionTasks(d.version_uri);
                  },
                },
                singlePane ? compactLabel : label
              )
            )
          ),
          state.inspectorSubTab === 'files' && singleLinkPage
            ? renderFileLink(singleLinkPage, singleLinkPage.rows[0])
            : (card.tags || []).length
              ? h('div', { key: 'inline-tags', className: 'st-pill-row', style: { paddingBottom: '4px' } }, (card.tags || []).slice(0, 4).map((tg) => h('span', { key: tg, className: 'st-code-pill' }, `#${tg}`)))
              : null
        )
      ),

      ov?.store_status === 'legacy_schema_6' || (ov?.editing && ov?.task_corrections_available === false)
        ? h(
            'div',
            { key: 'strip-schema', className: 'st-strip is-warn', role: 'status' },
            h(
              'span',
              null,
              ov?.store_status === 'legacy_schema_6'
                ? `В схеме v6 доступны текущие связи. Журнал ревизий и редактирование появятся после миграции. Выполните ${ov?.recovery_command || (ov?.cli_prefix || 'richi') + ' migrate'}`
                : 'Таблица ревизий связей задач недоступна в этой базе: изменение связей с задачами отключено.'
            )
          )
        : null,

      // Slim Historical Version Strip
      isHistorical
        ? h(
            'div',
            { key: 'strip-historical', className: 'st-strip is-warn', role: 'status' },
            h('span', null, `⚠ Открыта историческая версия v${d.version} (в каталоге доступна более новая редакция).`),
            h(
              'div',
              { style: { display: 'flex', gap: '6px' } },
              h(
                'button',
                {
                  type: 'button',
                  className: 'small',
                  onClick: () => launchCardDiff(d.artifact_id, d.version_uri, state.latestVersionUri),
                },
                'Сравнить с новой'
              ),
              h(
                'button',
                {
                  type: 'button',
                  className: 'small primary',
                  onClick: () => openUriInternal(state.latestVersionUri, { pushHistory: true, preferredFilePath: state.selectedFilePath }),
                },
                'Перейти к актуальной'
              )
            )
          )
        : null,

      state.inspectorSubTab === 'files' && (linkCount > 1 || fileLinks.some((page) => !page.done))
        ? h('div', { key: 'strip-prov', className: 'st-strip is-prov' },
            linkCount > 1 ? h('details', { key: fileLinks[0].uri, className: 'st-file-links' },
              h('summary', null, `Связи файла · ${fileLinks.every((page) => page.done) ? 'всего' : 'загружено'} ${linkCount}`),
              h('div', { className: 'st-prov-chips', tabindex: '0', role: 'region', 'aria-label': 'Связи файла' },
                fileLinks.flatMap((page) => page.rows.map((row, i) => renderFileLink(page, row, i))))) : null,
            fileLinks.map((page) => renderPageAction(page, page.section === 'outgoing' ? 'Источники' : 'Цитируется в', readFileLinks)))
        : null,

      h(
        'div',
        { key: 'ws-body', className: 'st-ws-body' },
        state.inspectorSubTab === 'files'
          ? renderFileViewer(d)
          : state.inspectorSubTab === 'forks'
            ? renderForksAndLineageView(d)
            : renderTasksAndTagsTab(d, writable, taskCorrections)
      )
    );
  }

  function diffContextKey() {
    return JSON.stringify([state.expectedStoreKey, state.project, state.diffBeforeUri, state.diffAfterUri]);
  }

  function clearDiffResult() {
    diffController?.abort();
    diffPreviewController?.abort();
    diffController = null;
    diffPreviewController = null;
    state.diffLoading = false;
    state.diffData = null;
    state.diffError = '';
    state.diffFilePreview = null;
    state.diffPreviewChoice = null;
  }

  function rememberSubmittedDiff(preview) {
    state.diffDraftProject = null;
    state.submittedDiff = {
      before: state.diffBeforeUri, after: state.diffAfterUri, project: state.project,
      store: state.expectedStoreKey, mode: state.diffCustomInput ? 'manual' : 'card', preview,
    };
  }

  function setDiffPair(before, after, customInput = state.diffCustomInput, editing = false) {
    if (state.diffData && state.diffVersions?.card === state.diffArtifactId) {
      state.diffVersions.lastBefore = state.diffData.before_uri;
      state.diffVersions.lastAfter = state.diffData.after_uri;
    }
    clearDiffResult();
    state.diffContext = null;
    state.diffDraftProject = editing ? state.project : null;
    if (!editing) state.submittedDiff = null;
    state.diffBeforeUri = before;
    state.diffAfterUri = after;
    state.diffCustomInput = customInput;
    render();
  }

  function editDiffPair(before, after, customInput) {
    ++activationSeq;
    setDiffPair(before, after, customInput, true);
  }

  function selectedVersionOptions() {
    const title = state.showData?.card?.title || state.showData?.artifact_id || 'Артефакт';
    return state.versionsList.map(v => ({ uri: v.version_uri, version: v.version, label: `${title} — v${v.version}` }));
  }

  function useComparedEditionUris(page) {
    state.diffBeforeUri = page.before_uri;
    state.diffAfterUri = page.after_uri;
    state.diffContext = diffContextKey();
    state.submittedDiff.before = page.before_uri;
    state.submittedDiff.after = page.after_uri;
  }

  async function rememberComparedVersions(page, before, after) {
    const card = state.diffArtifactId, project = state.project, storeKey = state.expectedStoreKey;
    let versions = state.diffVersions;
    if (!versions || versions.card !== card || versions.project !== project || versions.storeKey !== storeKey) {
      versions?.request?.abort();
      versions = state.diffVersions = { card, project, storeKey, options: [], aliases: new Map() };
    }
    versions.aliases.set(before, page.before_uri);
    versions.aliases.set(after, page.after_uri);
    // The comparison can be read and edited while the card's editions load.
    const title = page.card_title || card;
    const options = new Map(versions.options.map(option => [option.uri, option]));
    if (card && card === state.showData?.artifact_id) {
      for (const option of selectedVersionOptions()) options.set(option.uri, option);
    }
    const knownPair = options.has(page.before_uri) && options.has(page.after_uri);
    for (const [uri, edition] of [[page.before_uri, page.before_version], [page.after_uri, page.after_version]]) {
      if (uri && Number.isInteger(edition)) options.set(uri, { uri, version: edition, label: `${title} — v${edition}` });
    }
    versions.options = [...options.values()];
    if (knownPair && (versions.loaded || (versions.request && !versions.request.signal.aborted))) return;
    versions.request?.abort();
    versions.loaded = false;
    const request = new AbortController();
    versions.request = request;
    try {
      const rows = await fetchVersionSection(page.before_uri, project, 'versions', request.signal);
      if (request.signal.aborted || versions !== state.diffVersions) return;
      const uris = new Set(rows.map(row => row.version_uri));
      if (uris.has(page.before_uri) && uris.has(page.after_uri) && versions.options.every(option => uris.has(option.uri))) {
        versions.options = rows.map(row => ({ uri: row.version_uri, version: row.version, label: `${title} — v${row.version}` }));
        versions.loaded = true;
      }
    } catch {
      // Keep the compared editions if their catalog is temporarily unavailable.
    } finally {
      if (versions.request === request) versions.request = null;
      if (versions === state.diffVersions && state.mainTab === 'diff' && !mountRoot.hidden) render();
    }
  }

  function comparisonVersionOptions() {
    const saved = state.diffVersions;
    const pair = [state.diffBeforeUri, state.diffAfterUri].filter(Boolean);
    if (saved && saved.storeKey === state.expectedStoreKey && saved.project === state.project &&
        (state.diffArtifactId === saved.card || (pair.length && pair.every(uri => saved.options.some(o => o.uri === uri))))) {
      return saved.options;
    }
    const selected = selectedVersionOptions();
    return !pair.length || state.diffArtifactId === state.showData?.artifact_id ||
      pair.every(uri => selected.some(option => option.uri === uri)) ? selected : [];
  }

  function readingPosition(create = false) {
    const id = history.state?.richiReading;
    const saved = readingPositions.get(id);
    if (saved && saved.hash === location.hash && saved.store === state.expectedStoreKey) return saved;
    if (!saved && id && state.mainTab === 'diff' && state.expectedStoreKey && !state.storeFrozen) {
      // Only numeric offsets survive a new document. The history entry and store own them.
      try {
        const comparison = JSON.parse(sessionStorage.getItem('richi-comparison:' + state.expectedStoreKey + ':' + id));
        if (comparison && Number.isFinite(comparison.pageScrollTop) && Array.isArray(comparison.textPositions)) {
          const visit = { id, hash: location.hash, store: state.expectedStoreKey, comparison };
          readingPositions.set(id, visit);
          return visit;
        }
      } catch { /* The tab can disallow session storage. */ }
    }
    if (!create) return null;
    const key = crypto.randomUUID();
    const position = { id: key, hash: location.hash, store: state.expectedStoreKey };
    history.replaceState({ ...history.state, richiReading: key }, '', location.hash);
    readingPositions.set(key, position);
    return position;
  }

  function trackComparisonPosition() {
    const visit = readingPosition(true);
    if (!visit.comparison) visit.comparison = { textPositions: [] };
    displayedComparison = visit;
  }

  function rememberComparisonPanes(position) {
    const pane = mountRoot.querySelector('.st-diff-wrap');
    if (!pane) return;
    position.pageScrollTop = document.scrollingElement?.scrollTop;
    position.scrollTop = pane.scrollTop;
    const texts = document.getElementById('st-diff-preview') ? mountRoot.querySelectorAll('#st-diff-preview pre') : [];
    position.textPositions = Array.from(texts, pre => ({
      left: pre.scrollLeft, top: pre.scrollTop,
    }));
  }

  function updateComparisonPosition() {
    if (displayedComparison && !mountRoot.hidden && state.mainTab === 'diff' &&
        displayedComparison === readingPosition()) rememberComparisonPanes(displayedComparison.comparison);
  }

  function openComparedSource(uri) {
    trackComparisonPosition();
    rememberOutgoingComparison();
    visitedComparison = { context: state.diffContext, data: state.diffData, versions: state.diffVersions,
      choice: state.diffPreviewChoice, preview: state.diffFilePreview };
    diffController?.abort();
    diffPreviewController?.abort();
    diffController = diffPreviewController = null;
    state.diffLoading = false;
    state.mainTab = 'catalog';
    state.inspectorSubTab = 'files';
    return openUriInternal(uri);
  }

  function renderDiffView() {
    const versionOptions = comparisonVersionOptions();
    const versions = state.diffVersions;
    const aliases = versions?.project === state.project && versions.storeKey === state.expectedStoreKey ? versions.aliases : null;
    const optionFor = uri => versionOptions.find(o => o.uri === (aliases?.get(uri) || uri));
    const left = optionFor(state.diffBeforeUri), right = optionFor(state.diffAfterUri);
    const selectValue = (raw, known, previous, fallback) => {
      if (known) return known.uri;
      if (!raw || /^(?:ra:|richi:\/\/artifact\/).+/.test(raw)) return raw;
      return (optionFor(previous) || fallback)?.uri || '';
    };
    const optionsFor = value => {
      const rows = versionOptions.map(o => h('option', { key: o.uri, value: o.uri }, o.label));
      if (!versionOptions.some(o => o.uri === value)) rows.unshift(h('option', { key: value, value }, value || 'Выберите версию'));
      return rows;
    };
    const leftValue = selectValue(state.diffBeforeUri, left, versions?.lastBefore, versionOptions[versionOptions.length - 2]);
    const rightValue = selectValue(state.diffAfterUri, right, versions?.lastAfter, versionOptions[versionOptions.length - 1]);
    const useSelects = versionOptions.length >= 2 && !state.diffCustomInput;
    const diff = state.diffData;
    const comparedTitle = !useSelects && diff && (diff.card_title || diff.artifact_id);

    return h(
      'div',
      { key: 'view-diff', className: 'st-diff-wrap', onScroll: updateComparisonPosition },
      h(
        'div',
        { className: 'st-diff-inner' },
        h(
          'div',
          { className: 'st-card' },
          h(
            'div',
            { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', flexWrap: 'wrap', marginBottom: '4px' } },
            h('h2', { style: { fontSize: '17px' } }, 'Сравнение версий'),
            versionOptions.length >= 2
              ? h(
                  'button',
                  {
                    type: 'button',
                    className: 'st-link-reset',
                    onClick: () => {
                      state.diffCustomInput = useSelects;
                      if (state.diffContext === diffContextKey() && state.submittedDiff) {
                        state.submittedDiff.mode = state.diffCustomInput ? 'manual' : 'card';
                        if (!state.diffCustomInput && diff) useComparedEditionUris(diff);
                        syncUrlHash();
                      }
                      render();
                    },
                  },
                  useSelects ? 'Ввести ссылки' : 'Выбрать версии карточки'
                )
              : null
          ),
          h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)', marginBottom: '10px' } }, useSelects ? 'Выберите две версии карточки, чтобы сравнить файлы и их источники.' : 'Укажите две ссылки на версии одной карточки. Подойдут ссылки richi:// и ra:.'),
          h(
            'form',
            {
              className: 'st-diff-controls',
              onSubmit: (e) => {
                e.preventDefault();
                ++activationSeq;
                if (useSelects) {
                  state.diffBeforeUri = leftValue;
                  state.diffAfterUri = rightValue;
                }
                runDiffComparison();
                syncUrlHash(true);
              },
            },
            h(
              'div',
              null,
              h('label', { className: 'st-field-label', for: 'st-diff-before' }, 'Базовая версия (до)',
                comparedTitle && Number.isInteger(diff.before_version)
                  ? h('span', { className: 'st-diff-edition' }, `${comparedTitle} — v${diff.before_version}`) : !useSelects && Number.isInteger(left?.version)
                    ? h('span', { className: 'st-diff-edition' }, 'v' + left.version) : null),
              useSelects
                ? h('select', { key: 'diff-before-sel', id: 'st-diff-before', required: true, className: 'st-select', value: leftValue, onChange: (e) => editDiffPair(e.target.value, state.diffAfterUri) }, optionsFor(leftValue))
                : h('input', { key: 'diff-before-inp', id: 'st-diff-before', required: true, type: 'text', className: 'st-input', placeholder: 'richi://artifact/... или ra:...', value: state.diffBeforeUri, onInput: (e) => editDiffPair(e.target.value, state.diffAfterUri, true) })
            ),
            h('button', { type: 'button', className: 'st-diff-swap', title: 'Поменять версии местами',
              'aria-label': 'Поменять версии местами', disabled: !state.diffBeforeUri && !state.diffAfterUri,
              onClick: () => editDiffPair(state.diffAfterUri, state.diffBeforeUri) }, '⇄'),
            h(
              'div',
              null,
              h('label', { className: 'st-field-label', for: 'st-diff-after' }, 'Целевая версия (после)',
                comparedTitle && Number.isInteger(diff.after_version)
                  ? h('span', { className: 'st-diff-edition' }, `${comparedTitle} — v${diff.after_version}`) : !useSelects && Number.isInteger(right?.version)
                    ? h('span', { className: 'st-diff-edition' }, 'v' + right.version) : null),
              useSelects
                ? h('select', { key: 'diff-after-sel', id: 'st-diff-after', required: true, className: 'st-select', value: rightValue, onChange: (e) => editDiffPair(state.diffBeforeUri, e.target.value) }, optionsFor(rightValue))
                : h('input', { key: 'diff-after-inp', id: 'st-diff-after', required: true, type: 'text', className: 'st-input', placeholder: 'richi://artifact/... или ra:...', value: state.diffAfterUri, onInput: (e) => editDiffPair(state.diffBeforeUri, e.target.value, true) })
            ),
            h('button', { type: 'submit', className: 'primary', disabled: state.diffLoading || !state.diffBeforeUri.trim() || !state.diffAfterUri.trim() }, state.diffLoading && !diff ? 'Сравниваем…' : 'Сравнить')
          )
        ),
        !diff && state.diffError ? h('div', { key: 'diff-error', className: 'st-banner is-error', role: 'alert' }, state.diffError) : null,
        diff
          ? [
              (diff.uses || []).length > 0
                ? h(
                    'section',
                    { key: 'diff-uses', className: 'st-card', style: { borderLeft: '3px solid var(--st-warn)' } },
                    h('h3', { style: { fontSize: '14.5px', marginBottom: '6px' } }, `Смена входных источников (--uses): ${diff.uses.length}${!(diff.files || []).length ? ' · байты самих файлов не изменились' : ''}`),
                    h(
                      'div',
                      { className: 'st-table-wrap' },
                      renderResizableTable({
                        tableKey: `diff-uses:${state.diffBeforeUri}:${state.diffAfterUri}`,
                        className: 'st-table',
                        headers: ['Изменение', 'Файл отчёта', 'Целевой источник'],
                        rows: diff.uses.map((u, idx) => {
                          const srcPath = u.source_path || u.src_path || u.path || '';
                          const dstPath = u.path || decodeURIComponent((u.target_uri || '').split('/').pop() || '');
                          return h(
                            'tr',
                            { key: `${u.change}:${srcPath}:${u.target_uri}:${idx}` },
                            h('td', { style: { color: u.change === 'added' ? 'var(--st-ok)' : 'var(--st-err)', fontWeight: '600' } }, u.change === 'added' ? '+ Добавлен' : '− Убран'),
                            h('td', { style: { fontFamily: 'var(--st-mono)' } }, srcPath),
                            h(
                              'td',
                              null,
                              u.external_project
                                ? 'Внешний проект'
                                : h(
                                    'button',
                                    {
                                      type: 'button',
                                      className: 'st-prov-chip',
                                      onClick: () => openComparedSource(u.target_uri),
                                    },
                                    `${sourceCardLabel(u)} (v${u.version || '?'}) · ${dstPath}`
                                  )
                            )
                          );
                        }),
                      })
                    ),
                    !diff.has_more && comparableSources(diff.uses).map(({ removed, added }) => {
                      const before = removed[0], after = added[0];
                      const preview = changedSourcePreview(before, after);
                      return h('button', { type: 'button', className: 'small st-source-compare',
                        key: `${before.target_uri}:${after.target_uri}:${before.source_path}`,
                        onClick: () => loadDiffFilePreview(preview) },
                        `Сравнить ${preview.title} · v${before.version} → v${after.version}`);
                    })
                  )
                : null,
              h(
                'section',
                { key: 'diff-files', className: 'st-card' },
                h('h3', { style: { fontSize: '14.5px', marginBottom: '8px' } }, `Изменения файлов комплекта (${(diff.files || []).length})`),
                (diff.files || []).length === 0
                  ? h('p', { style: { fontSize: '13px', color: 'var(--st-muted)' } }, 'Файлы в обеих версиях побайтово идентичны (0 файловых изменений).')
                  : h(
                      'div',
                      { className: 'st-table-wrap' },
                      renderResizableTable({
                        tableKey: `diff-files:${state.diffBeforeUri}:${state.diffAfterUri}`,
                        className: 'st-table st-changed-files',
                        headers: ['Путь файла', 'Статус', 'Размер'],
                        rows: diff.files.map((f) => {
                          const bSize = f.before?.size_bytes ?? f.before_size ?? null;
                          const aSize = f.after?.size_bytes ?? f.after_size ?? null;
                          return h(
                            'tr',
                            { key: f.path },
                            h('td', null, h('button', {
                              type: 'button',
                              className: 'st-diff-path',
                              'aria-label': 'Сравнить содержимое файла ' + f.path,
                              onClick: () => loadDiffFilePreview(changedFilePreview(diff, f)),
                            }, f.path)),
                            h('td', null, h('span', { className: 'st-change is-' + f.change },
                              ({ added: 'Добавлен', removed: 'Удалён', changed: 'Изменён' })[f.change] || f.change)),
                            h('td', { className: 'st-size-change' },
                              `${bSize !== null ? formatBytes(bSize) : '—'} → ${aSize !== null ? formatBytes(aSize) : '—'}`,
                              f.before && f.after ? h('small', { title: `SHA-256\n${f.before.sha256}\n→ ${f.after.sha256}` },
                                `${aSize > bSize ? '+' : aSize < bSize ? '−' : ''}${formatBytes(Math.abs(aSize - bSize))} · изменён SHA-256`) : null),
                          );
                        }),
                      })
                    ),
              ),
              diff.has_more ? h('div', { key: 'diff-more', className: 'st-banner' },
                state.diffError
                  ? h('span', { role: 'alert' }, `Не удалось загрузить продолжение. ${state.diffError}`)
                  : h('span', { role: 'status' }, `Показана часть изменений (${diff.files.length + diff.uses.length}).`),
                h('button', { type: 'button', className: 'small', disabled: state.diffLoading, onClick: async () => {
                  const seq = activationSeq, choice = state.diffPreviewChoice;
                  await runDiffComparison(true);
                  if (choice && !state.diffFilePreview && !state.diffError) await restoreDiffPreview(choice, seq);
                } },
                  state.diffLoading ? 'Загружаем…' : state.diffError ? 'Повторить загрузку' : 'Показать ещё')) : null,
              renderDiffPreview(state.diffFilePreview),
            ]
          : null
      )
    );
  }

  function formatVerifyReportText(rep) {
    const lines = [];
    if (rep.error) lines.push(`Ошибка: ${rep.error}`);
    if (rep.checked !== undefined) {
      lines.push(
        `${rep.status === 'ok' && !rep.error ? '✓ ' : ''}Статус: ${rep.status || 'failed'} · Проверено: ${rep.checked}`
      );
      lines.push(
        `Уникальных байт: ${formatBytes(rep.unique_bytes)} · На диске: ${formatBytes(rep.stored_bytes)} (сжато: ${rep.compressed_objects ?? 0})`
      );
      lines.push(
        `Повреждено: ${rep.corrupt || 0} · Отсутствует: ${rep.missing || 0} · Сирот: ${rep.orphan_count || 0}`
      );
    }
    if (Array.isArray(rep.examples) && rep.examples.length) {
      for (const ex of rep.examples.slice(0, 5)) {
        lines.push(`• ${ex.kind || 'issue'}: ${ex.sha256 || ex.path || JSON.stringify(ex)}`);
      }
    }
    return lines.join('\n') || 'Неизвестный результат проверки.';
  }

  function navigateSettingsLink(e, hashTarget) {
    if (e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    e.preventDefault();
    if (globalThis.RichiMapHost?.navigateSettings) {
      globalThis.RichiMapHost.navigateSettings(hashTarget);
      return;
    }
    if (location.hash !== hashTarget) {
      history.pushState({ fromRichiView: true }, '', hashTarget);
    }
    globalThis.dispatchEvent?.(new HashChangeEvent('hashchange'));
  }

  function renderAdminPanel() {
    const ov = state.overview;
    const canVerify = canVerifyStore(ov);
    const canRepack = canRepackStore(ov);
    const canOptimize = canOptimizeStore(ov);
    const stats = ov?.storage_stats;
    const logicalBytes = stats?.artifact_objects?.logical_bytes ?? null;
    const uniqueBytes = stats?.artifact_objects?.unique_bytes ?? null;
    const uniqueObjects = stats?.artifact_objects?.unique_objects ?? null;
    const areas = stats?.files?.areas || {};
    const diskArtifactBytes = areas.artifact_objects?.bytes ?? null;
    const savingsPct =
      Number.isFinite(logicalBytes) && logicalBytes > 0 && Number.isFinite(diskArtifactBytes)
        ? Math.max(0, ((logicalBytes - diskArtifactBytes) / logicalBytes) * 100).toFixed(1)
        : null;

    const dbBytes = (stats?.database_files?.main?.bytes || 0) + (stats?.database_files?.wal?.bytes || 0);
    const artBytes = areas.artifact_objects?.bytes || 0;
    const gitBytes = areas['artifacts/git']?.bytes || 0;
    const backupBytes = areas.backups?.bytes || 0;
    const totalArea = Math.max(1, dbBytes + artBytes + gitBytes + backupBytes);

    const exportRef = state.showData?.short_uri || state.selectedVersionUri;
    const cliCmd = state.bundleScenario === 'export' && !exportRef ? '' : buildBundleCommand(
      ov?.cli_prefix || 'richi',
      state.bundleScenario,
      exportRef,
      ov?.map_port
    );

    return h(
      'div',
      { key: 'view-admin', className: 'st-admin-wrap' },
      h(
        'div',
        { className: 'st-admin-inner' },
        h(
          'section',
          { className: 'st-card' },
          h(
            'div',
            { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '12px', flexWrap: 'wrap' } },
            h(
              'div',
              null,
              h('h2', { style: { fontSize: '18px' } }, 'Панель управления хранилищем'),
              h('p', { className: 'st-admin-context' }, `Пространство ${ov?.workspace || 'текущее'}`,
                ov?.schema_version ? ` · Схема ${ov.schema_version}` : ''),
              ov?.generation ? h('details', { className: 'st-store-generation' },
                h('summary', null, 'Поколение хранилища'), h('code', null, ov.generation)) : null
            ),
            h('button', { type: 'button', className: 'small', disabled: state.overviewLoading, onClick: () => loadOverview(true) }, state.overviewLoading ? 'Обновляем…' : '↻ Обновить замеры')
          ),
          ov && !ov.editing && ['ready', 'legacy_schema_6'].includes(ov.store_status)
            ? h('div', { className: 'st-banner', style: { marginTop: '12px' } }, h('span', null, `Для запуска проверок, переупаковки и оптимизации откройте карту с ключом правки: ${ov?.cli_prefix || 'richi'} map`))
            : ov?.recovery_command && ov?.store_status !== 'ready'
              ? h('div', { className: 'st-banner is-warn', style: { marginTop: '12px' } }, h('span', null, `${ov.store_message || storeStatusHeading(ov.store_status)} Команда: ${ov.recovery_command}`))
              : null,
          h(
            'div',
            { className: 'st-waterfall' },
            h(
              'div',
              { className: 'st-metric-box' },
              h('span', { className: 'st-metric-label' }, 'Логический объём всех версий'),
              h('span', { className: 'st-metric-val' }, formatBytes(logicalBytes)),
              h('span', { className: 'st-metric-sub' }, ov?.counts ? `Карточек: ${ov.counts.cards} · версий: ${ov.counts.versions}` : 'По всем файловым ссылкам')
            ),
            h(
              'div',
              { className: 'st-metric-box' },
              h('span', { className: 'st-metric-label' }, 'Уникальные объекты (CAS SHA-256)'),
              h('span', { className: 'st-metric-val' }, formatBytes(uniqueBytes)),
              h('span', { className: 'st-metric-sub' }, uniqueObjects !== null ? `Уникальных SHA-256: ${uniqueObjects}` : 'До сжатия bzip2')
            ),
            h(
              'div',
              { className: 'st-metric-box is-highlight' },
              h('span', { className: 'st-metric-label' }, 'Объекты на диске'),
              h('span', { className: 'st-metric-val' }, formatBytes(diskArtifactBytes)),
              h('span', { className: 'st-metric-sub' }, savingsPct !== null ? `Общая экономия места: −${savingsPct}%` : 'Включая сжатые потоки')
            )
          ),
          stats
            ? h(
                'div',
                { style: { marginTop: '14px' } },
                h('div', { style: { fontSize: '12px', color: 'var(--st-muted)' } }, 'Размер базы, объектов и копий'),
                h(
                  'div',
                  { className: 'st-area-bar' },
                  h('div', { style: { width: `${(dbBytes / totalArea) * 100}%`, background: 'var(--project)' }, title: `SQLite + WAL: ${formatBytes(dbBytes)}` }),
                  h('div', { style: { width: `${(artBytes / totalArea) * 100}%`, background: 'var(--accent)' }, title: `Артефакты CAS: ${formatBytes(artBytes)}` }),
                  h('div', { style: { width: `${(gitBytes / totalArea) * 100}%`, background: 'var(--record)' }, title: `Снимки Git: ${formatBytes(gitBytes)}` }),
                  h('div', { style: { width: `${(backupBytes / totalArea) * 100}%`, background: 'var(--entity)' }, title: `Резервные копии SQLite: ${formatBytes(backupBytes)}` })
                ),
                h(
                  'div',
                  { className: 'st-pill-row', style: { gap: '14px' } },
                  h('span', null, ` SQLite + WAL: ${formatBytes(dbBytes)}`),
                  h('span', null, ` Объекты артефактов: ${formatBytes(artBytes)}`),
                  h('span', null, ` Снимки Git: ${formatBytes(gitBytes)}`),
                  h('span', null, ` Копии БД: ${formatBytes(backupBytes)}`)
                )
              )
            : null
        ),
        h(
          'div',
          { className: 'st-admin-grid' },
          h(
            'section',
            { className: 'st-card', style: { display: 'flex', flexDirection: 'column', justifyContent: 'space-between', gap: '12px' } },
            h(
              'div',
              { style: { display: 'grid', gap: '8px' } },
              h('h3', { style: { fontSize: '15px' } }, 'Целостность файлов'),
              h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)' } }, 'Проверяет длину и SHA-256 сохранённых файлов. При проверке всего хранилища также учитывает объекты без ссылок.'),
              state.selectedVersionUri ? h('select', {
                className: 'st-select', 'aria-label': 'Область проверки целостности',
                value: state.verifySelected ? 'version' : 'all', disabled: state.verifyRunning,
                onChange: (event) => { state.verifySelected = event.target.value === 'version'; state.verifyReport = null; render(); },
              }, h('option', { value: 'all' }, 'Всё хранилище'),
              h('option', { value: 'version' }, `${state.showData?.card?.title || 'Выбранная карточка'} · v${state.showData?.version}`)) : null,
              state.verifyReport
                ? h(
                    'div',
                    { className: 'st-log-box ' + (state.verifyReport.error || state.verifyReport.status !== 'ok' ? 'is-error' : 'is-ok') },
                    `${state.verifiedScope}\n${formatVerifyReportText(state.verifyReport)}`
                  )
                : null
            ),
            h('div', { style: { display: 'flex', justifyContent: 'flex-end' } }, h('button', { type: 'button', className: 'primary', disabled: !canVerify || state.verifyRunning, onClick: runVerifyWorkspace }, state.verifyRunning ? 'Проверяем…' : 'Проверить целостность'))
          ),
          h(
            'section',
            { className: 'st-card', style: { display: 'flex', flexDirection: 'column', justifyContent: 'space-between', gap: '12px' } },
            h(
              'div',
              { style: { display: 'grid', gap: '8px' } },
              h('h3', { style: { fontSize: '15px' } }, 'Сжатие объектов'),
              h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)' } }, 'Оптимизирует объекты алгоритмом bzip2-9 (выгода ≥64 Б и ≥2%) или возвращает исходные байты перед откатом релиза.'),
              h(
                'label',
                { className: 'st-radio-card' },
                h('input', { type: 'radio', name: 'st-repack-mode', checked: state.repackMode === 'compress', onChange: () => { state.repackMode = 'compress'; render(); } }),
                h('div', null, h('strong', null, 'Сжать несжатые объекты (bzip2-9)'), h('div', { style: { color: 'var(--st-muted)' } }, 'Каждый объект остаётся независимо читаемым без базовой версии'))
              ),
              h(
                'label',
                { className: 'st-radio-card' },
                h('input', { type: 'radio', name: 'st-repack-mode', checked: state.repackMode === 'raw', onChange: () => { state.repackMode = 'raw'; render(); } }),
                h('div', null, h('strong', null, 'Распаковать в исходные байты (--raw)'), h('div', { style: { color: 'var(--st-muted)' } }, 'Для совместимости со старым runtime'))
              ),
              state.repackReport
                ? h('div', { className: 'st-log-box is-ok' }, `Проверено: ${state.repackReport.checked} · Перезаписано: ${state.repackReport.rewritten}\nДо: ${formatBytes(state.repackReport.before_bytes)} → После: ${formatBytes(state.repackReport.after_bytes)}`)
                : null
            ),
            h('div', { style: { display: 'flex', justifyContent: 'flex-end' } }, h('button', { type: 'button', disabled: !canRepack || state.repackRunning, onClick: runRepackWorkspace }, state.repackRunning ? 'Переупаковываем…' : state.repackMode === 'raw' ? 'Распаковать объекты' : 'Сжать объекты'))
          ),
          h(
            'section',
            { className: 'st-card', style: { display: 'flex', flexDirection: 'column', justifyContent: 'space-between', gap: '12px' } },
            h(
              'div',
              { style: { display: 'grid', gap: '8px' } },
              h('h3', { style: { fontSize: '15px' } }, 'Поисковые индексы'),
              h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)' } }, 'Создаёт проверенную страховочную копию SQLite и атомарно обновляет сегменты FTS5 и статистику планировщика.'),
              state.optimizeReport
                ? h(
                    'div',
                    { className: 'st-log-box ' + (state.optimizeReport.status === 'applied' ? 'is-ok' : '') },
                    `Режим: ${state.optimizeReport.status}${state.optimizeReport.backup ? '\nСтраховочная копия: ' + state.optimizeReport.backup : ''}\n` +
                      (state.optimizeReport.actions || []).map((a) => `${a.action}: ${a.status}`).join(' · ')
                  )
                : null
            ),
            h(
              'div',
              { style: { display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: '8px', flexWrap: 'wrap' } },
              h(
                'div',
                { style: { display: 'flex', gap: '10px', fontSize: '12px' } },
                h('a', { href: '#settings', style: { color: 'var(--st-accent)' }, onClick: (e) => navigateSettingsLink(e, '#settings') }, 'Индексы поиска →'),
                h('a', { href: '#settings/sanitizer', style: { color: 'var(--st-accent)' }, onClick: (e) => navigateSettingsLink(e, '#settings/sanitizer') }, 'Санитайзер диска →')
              ),
              h(
                'div',
                { style: { display: 'flex', gap: '6px' } },
                h('button', { type: 'button', disabled: !canOptimize || state.optimizeRunning, onClick: () => runOptimizeWorkspace(false) }, 'План'),
                h('button', { type: 'button', className: 'primary', disabled: !canOptimize || state.optimizeRunning, onClick: () => runOptimizeWorkspace(true) }, 'Применить с бэкапом')
              )
            )
          ),
          h(
            'section',
            { className: 'st-card', style: { display: 'flex', flexDirection: 'column', justifyContent: 'space-between', gap: '12px' } },
            h(
              'div',
              { style: { display: 'grid', gap: '8px' } },
              h('h3', { style: { fontSize: '15px' } }, 'Резервная копия и экспорт'),
              h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)' } }, 'Комплект содержит базу, объекты артефактов и снимки Git. Выберите операцию и выполните команду в терминале.'),
              h(
                'select',
                { className: 'st-select', 'aria-label': 'Операция с комплектом', value: state.bundleScenario, onChange: (e) => { state.bundleScenario = e.target.value; render(); } },
                h('option', { value: 'backup' }, 'Сохранить полный комплект (artifact backup --output)'),
                h('option', { value: 'restore' }, 'Холодное восстановление (artifact restore)'),
                h('option', { value: 'export' }, 'Выгрузить выбранную версию в папку (artifact export)')
              ),
              h('div', { className: 'st-log-box' }, cliCmd || 'Выберите версию в проводнике, чтобы получить команду экспорта.')
            ),
            h(
              'div',
              { style: { display: 'flex', justifyContent: 'flex-end' } },
              h(
                'button',
                {
                  type: 'button',
                  disabled: !cliCmd,
                  onClick: () => copyToClipboard(cliCmd, 'Команда скопирована'),
                },
                'Скопировать команду'
              )
            )
          )
        )
      )
    );
  }

  function closeReasonDialog() {
    document.getElementById('st-reason-dialog')?.close();
    state.reasonModal = null;
    render();
  }

  function renderReasonDialog() {
    const m = state.reasonModal;
    if (!m) return null;
    return h(
      'dialog',
      {
        id: 'st-reason-dialog',
        key: 'reason-dialog',
        className: 'st-reason-dialog',
        'aria-labelledby': 'st-reason-title',
        onCancel: (e) => {
          e.preventDefault();
          if (!m.busy) closeReasonDialog();
        },
      },
      h(
        'form',
        { className: 'st-dialog', onSubmit: submitReasonModal },
        h('h3', { id: 'st-reason-title', style: { fontSize: '16px', marginBottom: '6px' } }, m.action === 'unlink' ? 'Отозвать использование версии в задаче' : 'Восстановить отозванную связь с задачей'),
        h('p', { style: { fontSize: '12.5px', color: 'var(--st-muted)', marginBottom: '12px' } }, `Задача: ${m.taskTitle} (${m.task}) · ожидаемая ревизия rev ${m.revision}`),
        h('label', { className: 'st-field-label', for: 'st-reason-input' }, 'Причина записи в журнал ревизий (1..300 символов)'),
        h('input', {
          id: 'st-reason-input',
          key: 'st-reason-input',
          type: 'text',
          className: 'st-input',
          maxlength: '300',
          autofocus: true,
          readOnly: m.busy,
          required: true,
          value: m.reason,
          onInput: (e) => {
            m.reason = e.target.value;
          },
        }),
        m.error ? h('p', { role: 'alert', style: { color: 'var(--st-err)', fontSize: '12px', marginTop: '8px' } }, m.error) : null,
        h(
          'div',
          { style: { display: 'flex', justifyContent: 'flex-end', gap: '8px', marginTop: '14px' } },
          h('button', { type: 'button', disabled: m.busy, onClick: closeReasonDialog }, 'Отмена'),
          h('button', { type: 'submit', className: 'primary', disabled: m.busy || m.conflictBlocked || !reasonRevisionConfirmed(m) }, m.busy ? 'Сохраняем…' : 'Записать ревизию')
        )
      )
    );
  }

  function renderApp() {
    const clamped = clampSplitWidths({
      containerWidth: state.containerWidth,
      prefScope: state.prefScopeWidth,
      prefTree: state.prefTreeWidth,
      filtersCollapsed: state.filtersCollapsed,
      userPinnedFilters: state.userPinnedFilters,
    });
    const singlePane = state.containerWidth <= SINGLE_PANE_MAX;
    const needsRecovery = state.overview && !['ready', 'legacy_schema_6'].includes(state.overview.store_status);
    const isDrawerMode = clamped.effectiveCollapsed && state.drawerOpen;
    const gridCls =
      'st-catalog-grid' +
      (clamped.effectiveCollapsed ? ' is-filters-collapsed' : '') +
      (isDrawerMode ? ' is-drawer-open' : '') +
      (singlePane ? ' is-single-pane' : '') +
      (state.treeCollapsed && !singlePane ? ' is-tree-collapsed' : '') +
      (singlePane && state.mobileDetailOpen && state.showData ? ' is-mobile-detail' : '');

    return h(
      'div',
      { className: 'st-root' },
      renderTopBar(),
      state.databaseReplacedMessage
        ? h(
            'div',
            { key: 'db-replaced', className: 'st-banner is-error', role: 'alert', style: { margin: '8px 16px 0' } },
            h(
              'div',
              null,
              h('strong', null, 'Файл базы данных хранилища заменён на диске'),
              h('p', { style: { marginTop: '2px' } }, `${state.databaseReplacedMessage} Перезапустите процесс richi map в терминале.`)
            )
          )
        : null,
      state.toast
        ? h(
            'div',
            { key: 'toast', className: 'st-toast' + (state.toastError ? ' is-error' : ''), role: 'status', 'aria-live': 'polite' },
            h('div', { className: 'st-toast-content' },
              h('span', null, state.toast),
              state.manualCopy ? h('textarea', { id: 'st-manual-copy', className: 'st-input', readOnly: true,
                'aria-label': 'Текст для копирования', rows: 2, value: state.manualCopy }) : null
            ),
            h('button', { type: 'button', className: 'small', onClick: () => { state.toast = ''; render(); } }, 'Скрыть')
          )
        : null,
      state.mainTab === 'catalog' && needsRecovery
        ? renderInspector()
        : state.mainTab === 'catalog'
        ? h(
            'div',
            {
              key: 'view-catalog',
              className: gridCls,
              style: {
                '--st-w-scope': `${clamped.scopeWidth}px`,
                '--st-w-tree': `${clamped.treeWidth}px`,
              },
            },
            isDrawerMode
              ? h('div', {
                  key: 'drawer-backdrop',
                  className: 'st-drawer-backdrop',
                  onClick: () => closeFilterDrawer(),
                })
              : null,
            renderScopeSidebar(isDrawerMode),
            renderPaneSash('scope', clamped.scopeWidth, SCOPE_MIN, SCOPE_MAX),
            renderMasterExplorer(clamped.effectiveCollapsed, clamped.autoCompact),
            renderPaneSash('tree', clamped.treeWidth, TREE_MIN, TREE_MAX),
            renderInspector()
          )
        : state.mainTab === 'diff'
          ? renderDiffView()
          : renderAdminPanel(),
      renderReasonDialog()
    );
  }

  // The host can activate the destination on both popstate and hashchange.
  // Read the outgoing document before native scroll restoration runs.
  function rememberOutgoingComparison() {
    const visit = displayedComparison;
    displayedComparison = null;
    if (!visit || mountRoot.hidden || state.storeFrozen) return;
    rememberComparisonPanes(visit.comparison);
    if (visit.store && Number.isFinite(visit.comparison.pageScrollTop)) {
      try {
        sessionStorage.setItem('richi-comparison:' + visit.store + ':' + visit.id, JSON.stringify(visit.comparison));
      } catch { /* In-document history still has the offsets. */ }
    }
  }

  globalThis.navigation?.addEventListener('navigate', e => {
    if (e.navigationType !== 'replace' || e.destination.url !== location.href) rememberOutgoingComparison();
  });
  globalThis.addEventListener?.('popstate', rememberOutgoingComparison, true);
  globalThis.addEventListener?.('pagehide', rememberOutgoingComparison);
  document.addEventListener('scroll', updateComparisonPosition);
  for (const event of ['pointerdown', 'touchmove', 'wheel', 'keydown']) {
    document.addEventListener(event, () => { ++comparisonInteraction; }, { passive: true, capture: true });
  }

  document.addEventListener('keydown', (e) => {
    if (mountRoot.hidden || state.reasonModal || e.defaultPrevented) return;
    if (e.key === 'Escape') {
      if (state.drawerOpen) {
        closeFilterDrawer();
        return;
      }
    }
    const editField = document.activeElement?.matches?.('input, textarea, select, [contenteditable=true]');
    const searchShortcut = (e.key === '/' && !e.metaKey && !e.ctrlKey && !editField) ||
      (e.key.toLowerCase() === 'k' && (e.metaKey || e.ctrlKey));
    if (searchShortcut && !e.altKey && !state.drawerOpen && state.mainTab === 'catalog') {
      e.preventDefault();
      state.treeCollapsed = false;
      state.mobileDetailOpen = false;
      syncUrlHash(true);
      render();
      document.getElementById('st-search-input')?.focus();
    }
  });

  document.addEventListener('click', (e) => {
    let changed = false;
    if (state.suggestOpen && !e.target.closest('.st-list-head')) {
      state.suggestOpen = false;
      changed = true;
    }
    if (state.taskDropdownOpen && !e.target.closest('.st-task-picker-wrap')) {
      state.taskDropdownOpen = false;
      changed = true;
    }
    if (changed) render();
  });

  async function activateFromHash(hashString, retry = null) {
    if (state.reasonModal && !state.storeFrozen) dismissReasonDialog();
    displayedComparison = null;
    const interaction = comparisonInteraction;
    const seq = ++activationSeq;
    const active = () => seq === activationSeq && !mountRoot.hidden;
    failedOpen = null;
    if (state.toastError) state.toast = '';
    detailController?.abort();
    detailController = null;
    diffController?.abort();
    diffPreviewController?.abort();
    diffController = diffPreviewController = null;
    state.diffLoading = false;
    if (state.diffFilePreview?.loading) state.diffFilePreview = null;
    const hash = hashString || location.hash;
    const parsed = parseStorageHash(hash) || {
      tab: 'catalog',
      project: '',
      scope: 'all',
      task: '',
      role: '',
      type: '',
      tag: '',
      uri: '',
      file: '',
      id: '',
      before: '',
      after: '',
    };

    const hasSecretNow = Boolean(readEditSecret());
    if (!state.initialized || !state.overview) {
      state.initialized = true;
      await loadOverview(parsed.tab === 'admin');
      if (!active()) return;
    } else if (
      (parsed.tab === 'admin' && !state.overview?.storage_stats) ||
      hasSecretNow !== Boolean(state.overview?.editing)
    ) {
      await loadOverview(parsed.tab === 'admin');
      if (!active()) return;
    }

    state.mainTab = parsed.tab;
    const search = history.state?.richiCatalogSearch;
    clearSuggestions();
    state.query = parsed.tab === 'catalog' && !state.storeFrozen && search?.hash === hash &&
      search.store === state.expectedStoreKey && typeof search.text === 'string' ? search.text : '';
    const restoredQuery = state.query;
    if (parsed.tab !== 'catalog') {
      state.drawerOpen = false;
      state.suggestOpen = false;
      state.taskDropdownOpen = false;
    }
    const projects = state.overview?.projects || [];
    if (parsed.project) {
      state.project = parsed.project;
    } else {
      state.project = !parsed.id && !parsed.uri && projects.length === 1 ? projects[0].id : '';
    }

    if (parsed.task) {
      state.scope = 'task';
      state.task = parsed.task;
    } else {
      state.scope = parsed.scope || 'all';
      state.task = '';
      if (state.scope === 'general' && !state.project && projects.length) {
        state.project = projects[0].id;
      }
    }
    state.role = state.scope === 'task' ? parsed.role || '' : '';
    state.typeFilter = parsed.type || '';
    state.tag = parsed.tag || '';

    if (parsed.tab === 'diff') {
      state.diffArtifactId = '';
      const manual = parsed.inputMode === 'manual' || (parsed.inputMode !== 'card' && [parsed.before, parsed.after].some(
        uri => uri && !state.versionsList.some(v => v.version_uri === uri)));
      setDiffPair(parsed.before, parsed.after, manual);
    }

    const catalogRoute = parsed.tab === 'catalog';
    if (catalogRoute && parsed.uri && parsed.project && parsed.citation != null) {
      // The focused project belongs to the citing page. Resolve the exact cited
      // artifact before deciding which project to use for its manifest and bytes.
      listController?.abort();
      listController = null;
      state.listLoading = false;
      clearSelection();
      const current = () => seq === activationSeq && !mountRoot.hidden && location.hash === hash;
      try {
        const result = await apiGet('/api/storage/citation-membership', {
          project: parsed.project, uri: parsed.uri, sha256: parsed.citation,
        });
        if (!current()) return;
        if (typeof result?.member !== 'boolean') throw new Error('Сервер не подтвердил область источника.');
        if (!result.member) state.project = '';
      } catch (err) {
        if (!current()) return;
        if (err.status >= 500 || err instanceof TypeError) failedOpen = { hash };
        state.mobileDetailOpen = false;
        setToast(`Не удалось открыть источник: ${err.message}`, true);
        return;
      }
    }
    const explicitSelection = Boolean(parsed.uri || parsed.id);
    state.mobileDetailOpen = catalogRoute && explicitSelection;
    if (catalogRoute) state.inspectorSubTab = parsed.detail || 'files';
    const filterKey = JSON.stringify(currentFilterParams());
    if (!state.cardsLoaded || state.listLoading || filterKey !== state.lastFilterKey) {
      await loadCatalogList(false, { keepSelection: true, suggest: false });
      if (!active()) return;
    }
    // Filename matches in the flat list come from the scoped suggestion service.
    if (restoredQuery && state.query === restoredQuery) triggerSuggest(restoredQuery, false);
    // A prior successful lookup pins the historical URI, even if the task list changes order.
    const resolvedUri = parsed.uri || retry?.uri;
    if (catalogRoute && resolvedUri && (explicitSelection || state.cards.length)) {
      await openUriInternal(resolvedUri, {
        pushHistory: false,
        explicitProject: state.project,
        preferredFilePath: parsed.file || retry?.file,
        exactFile: Boolean(parsed.file),
        routeHash: hash,
      });
    } else if (catalogRoute && parsed.id) {
      clearSelection();
      render();
      try {
        const params = { ...currentFilterParams(), id: parsed.id, limit: 1 };
        const res = await apiGet('/api/artifacts/list', params);
        if (!active()) return;
        const hit = res?.rows?.[0];
        if (!hit?.matched_version_uri) throw new Error(`Карточка «${parsed.id}» не найдена в этом разделе.`);
        await openUriInternal(hit.matched_version_uri, {
          pushHistory: false,
          explicitProject: parsed.project || null,
          preferredFilePath: parsed.file,
          exactFile: true,
          routeHash: hash,
        });
      } catch (err) {
        if (!active()) return;
        if (err.status >= 500 || err instanceof TypeError) failedOpen = { hash };
        state.mobileDetailOpen = false;
        setToast(err.message + (failedOpen ? ' Для повтора нажмите «Обновить».' : ''), true);
      }
    } else if (catalogRoute && !explicitSelection) {
      const firstUri = state.cards[0]?.matched_version_uri;
      if (firstUri && (state.selectedVersionUri !== firstUri || state.selectedFilePath !== state.showData?.entry_path)) {
        await openUriInternal(firstUri, { pushHistory: false, routeHash: hash });
      } else if (!firstUri) {
        clearSelection();
      }
    }
    if (!active()) return;
    const returnPosition = readingPosition()?.comparison;
    if (parsed.tab === 'diff' && parsed.before && parsed.after) {
      const choice = parsed.previewPath ? { previewPath: parsed.previewPath, sourceCard: parsed.sourceCard,
        sourcePath: parsed.sourcePath } : null;
      const saved = visitedComparison?.context === diffContextKey() ? visitedComparison : null;
      if (saved) {
        rememberSubmittedDiff(choice);
        state.diffContext = saved.context;
        state.diffData = saved.data;
        state.diffVersions = saved.versions;
        state.diffArtifactId = saved.data.artifact_id || '';
        state.diffPreviewChoice = choice;
        if (choice && saved.choice?.previewPath === choice.previewPath &&
            (saved.choice.sourceCard || '') === choice.sourceCard && (saved.choice.sourcePath || '') === choice.sourcePath &&
            saved.preview && !saved.preview.loading && !saved.preview.error) state.diffFilePreview = saved.preview;
      } else {
        await runDiffComparison(false, choice);
      }
      if (choice && !state.diffFilePreview) await restoreDiffPreview(choice, seq);
      if (!active()) return;
    }
    render();
    if (returnPosition && globalThis.requestAnimationFrame) {
      // A cached comparison can render inside popstate, before the browser restores its own scroll.
      // Keep scroll events detached from the saved visit until that traversal has finished.
      await new Promise(resolve => requestAnimationFrame(resolve));
      if (!active()) return;
    }
    if (returnPosition && interaction === comparisonInteraction && location.hash === hash && !mountRoot.hidden) {
      const pane = mountRoot.querySelector('.st-diff-wrap');
      if (pane && returnPosition.scrollTop != null) pane.scrollTop = returnPosition.scrollTop;
      const texts = document.getElementById('st-diff-preview') ? mountRoot.querySelectorAll('#st-diff-preview pre') : [];
      texts.forEach((pre, index) => {
        const saved = returnPosition.textPositions[index];
        if (saved) {
          pre.scrollLeft = saved.left;
          pre.scrollTop = saved.top;
        }
      });
      if (document.scrollingElement && returnPosition.pageScrollTop != null) {
        document.scrollingElement.scrollTop = returnPosition.pageScrollTop;
      }
    }
    if (parsed.tab === 'diff' && state.diffData && location.hash === hash) trackComparisonPosition();
  }

  async function refreshActive() {
    visitedComparison = null;
    // Editing clears diffContext. Only a submitted pair owns a result or a failed request to retry.
    const refreshComparison = state.mainTab === 'diff' && state.diffContext === diffContextKey();
    if (refreshComparison && state.diffVersions) {
      state.diffVersions.request?.abort();
      state.diffVersions.loaded = false;
    }
    const seq = activationSeq, hash = location.hash;
    const wasEmpty = state.cardsLoaded && !state.cards.length;
    const current = () => seq === activationSeq && hash === location.hash && !mountRoot.hidden;
    const route = parseStorageHash(hash);
    let suggestions;
    if (state.mainTab === 'catalog' && state.query) {
      // Reopening an explicit selection already restores the search from its history entry.
      if (failedOpen?.hash === hash || (route?.uri && state.selectedVersionUri)) clearSuggestions();
      else suggestions = triggerSuggest(state.query, state.suggestOpen, current);
    }
    await loadOverview(state.mainTab === 'admin');
    if (!current()) return;
    if (state.mainTab === 'catalog' && !route?.uri && !route?.id && !state.cardsLoaded && !failedOpen && state.overview) {
      // The initial overview or list failed before an automatic selection was available.
      return activateFromHash(hash);
    }
    await loadCatalogList(false, { keepSelection: true });
    if (!current()) return;
    if (state.mainTab === 'catalog' && (failedOpen?.hash === hash || (route?.uri && state.selectedVersionUri))) {
      await activateFromHash(hash, failedOpen);
    } else if (state.mainTab === 'catalog' && !route?.uri && !route?.id && !state.listError &&
        (state.selectedVersionUri || wasEmpty)) {
      const match = state.cards.find(card => card.artifact_id === state.showData?.artifact_id) || state.cards[0];
      if (match) {
        await openUriInternal(match.matched_version_uri, { pushHistory: false, routeHash: hash });
      } else {
        clearSelection();
        render();
      }
    } else if (refreshComparison) {
      const choice = state.diffPreviewChoice;
      await runDiffComparison(false, choice);
      if (choice) await restoreDiffPreview(choice, seq);
    }
    await suggestions;
  }

  function hasUnsavedDraft() {
    return Boolean(state.newTagInput.trim() || (state.reasonModal && state.reasonModal.reason.trim()));
  }

  function syncAuth(hasSecret) {
    if (clearingSecret) return;
    if (!hasSecret && state.overview) {
      state.overview.editing = false;
      state.overview.writable = false;
      state.overview.task_corrections_available = false;
      state.overview.verify_available = false;
      state.overview.repack_available = false;
      state.overview.optimize_available = false;
      updateHostStatusNote(state.overview);
      if (!mountRoot.hidden) render();
      return;
    }
    if (hasSecret && !mountRoot.hidden && state.initialized) {
      loadOverview(state.mainTab === 'admin');
    }
  }

  function notifyStoreChanged() {
    displayedComparison = null;
    readingPositions.clear();
    visitedComparison = null;
    state.diffVersions?.request?.abort();
    state.diffVersions = null;
    state.submittedDiff = null;
    state.diffDraftProject = null;
    clearDiffResult();
    state.storeFrozen = true;
    if (state.overview) {
      state.overview.editing = false;
      state.overview.writable = false;
      state.overview.task_corrections_available = false;
      state.overview.verify_available = false;
      state.overview.repack_available = false;
      state.overview.optimize_available = false;
    }
    render();
  }

  function deactivatePanel() {
    rememberOutgoingComparison();
    const hadModal = Boolean(state.reasonModal);
    dismissReasonDialog();
    if (!state.storeFrozen) {
      state.drawerOpen = false;
      state.suggestOpen = false;
      state.taskDropdownOpen = false;
      if (hadModal) render();
    }
  }

  globalThis.RichiStorage = {
    activate: activateFromHash,
    deactivate: deactivatePanel,
    refresh: refreshActive,
    hasUnsavedDraft,
    syncAuth,
    notifyStoreChanged,
    openUri(uri, project = '') {
      const hash = buildStorageHash({ tab: 'catalog', project, uri });
      if (location.hash !== hash) history.pushState({ richiStorage: true }, '', hash);
      globalThis.dispatchEvent?.(new HashChangeEvent('hashchange'));
    },
  };
  globalThis.dispatchEvent?.(new CustomEvent('richi-storage-ready'));
})();
