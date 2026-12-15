/* Shared, offline Markdown reader. Build only known elements, never parse HTML.
 * Storage supplies its keyed node factory and resolves links within a pinned file.
 * Other views use DOM nodes and can navigate to workspace artifacts.
 */
(() => {
  'use strict';

  function element(tag, props, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(props || {})) {
      if (value == null) continue;
      if (name === 'style') Object.assign(node.style, value);
      else if (name === 'onClick') node.addEventListener('click', value);
      else if (name === 'className') node.className = value;
      else node.setAttribute(name, String(value));
    }
    for (const child of children.flat(Infinity)) node.append(child);
    return node;
  }

  const markdownTokens = new RegExp([
    /\\[\\`*_[\]()|!<>~]/,
    /(?<ticks>`+)/,
    /!?\[(?<label>[^\[\]]*)\]\((?<target>(?:[^\s()]|\([^\s()]*\))+)\)/,
    /\*{1,3}|_{1,3}|~~|\n/,
  ].map(pattern => pattern.source).join('|'), 'gu');

  // A backtick fence cannot contain another backtick in its info string.
  const markdownFence = /^ {0,3}(`{3,}(?=[^`]*$)|~{3,})/;
  const markdownBlockStart = /^ {0,3}(?:#{1,6}(?:\s|$)|>|(?:[-*+]|\d{1,9}[.)])\s+|---+\s*$)/;
  const markdownListItem = /^( {0,3})([-*+]|\d{1,9}[.)])([ \t]+)(.*)$/;
  const indented = /^(?: {4}| {0,3}\t)/;

  // Match equal-length runs in linear time even when a closing delimiter is missing.
  function codeClosers(text) {
    const last = new Map(), pairs = new Map();
    for (const run of text.matchAll(/`+/g)) {
      const length = run[0].length;
      if (last.has(length)) pairs.set(last.get(length), run.index);
      last.set(length, run.index);
    }
    return pairs;
  }

  function blocks(source, h, { project, onArtifactClick, followLink, language = globalThis.document?.documentElement?.lang } = {}) {
    function markdownInline(text) {
      const stack = [];
      const tokens = new RegExp(markdownTokens);
      let parts = [], last = 0, pairs, match;
      function closeMarker() {
        const { token, outer } = stack.pop();
        const inner = token.length === 3 ? h('em', null, parts) : parts;
        parts = outer;
        parts.push(h(token === '~~' ? 'del' : token.length === 1 ? 'em' : 'strong', null, inner));
      }
      while ((match = tokens.exec(text))) {
        const token = match[0];
        const { ticks, label, target } = match.groups;
        const before = text[match.index - 1] || '';
        const after = text[tokens.lastIndex] || '';
        const marker = /^[*_~]/.test(token);
        let toClose = 0;
        if (marker) {
          if (/\S/.test(before) && (token[0] !== '_' || !/[\p{L}\p{N}]/u.test(after))) {
            let rest = token;
            for (let i = stack.length - 1; i >= 0 && rest.startsWith(stack[i].token); i--) {
              rest = rest.slice(stack[i].token.length);
              toClose++;
            }
            if (rest) toClose = 0;
          }
          if (!toClose && (stack.length >= 8 || !/\S/.test(after) ||
              (token[0] === '_' && /[\p{L}\p{N}]/u.test(before)))) continue;
        }
        if (ticks) {
          pairs ||= codeClosers(text);
          if (!pairs.has(match.index)) continue;
        }
        if (match.index > last) parts.push(text.slice(last, match.index));
        if (ticks) {
          const end = pairs.get(match.index);
          let code = text.slice(tokens.lastIndex, end).replace(/\n/g, ' ');
          if (code.startsWith(' ') && code.endsWith(' ') && code.trim()) code = code.slice(1, -1);
          parts.push(h('code', null, code));
          tokens.lastIndex = end + ticks.length;
        } else if (token === '\n') {
          const hard = text.slice(match.index - 2, match.index) === '  ' || (before === '\\' && match.index > last);
          if (hard && typeof parts.at(-1) === 'string') {
            parts[parts.length - 1] = parts.at(-1).slice(0, before === '\\' ? -1 : -2);
          }
          parts.push(hard ? h('br') : ' ');
        } else if (token.startsWith('\\')) parts.push(token.slice(1));
        else if (token.startsWith('!')) parts.push(label);
        else if (target) parts.push(markdownLink(markdownInline(label), target, token));
        else if (toClose) {
          for (let n = 0; n < toClose; n++) closeMarker();
        } else {
          stack.push({ token, outer: parts });
          parts = [];
        }
        last = tokens.lastIndex;
      }
      if (last < text.length) parts.push(text.slice(last));
      while (stack.length) {
        const open = stack.pop();
        open.outer.push(open.token, parts);
        parts = open.outer;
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

    function markdownBlockContinues(line) {
      return line?.trim() && !markdownBlockStart.test(line) && !markdownFence.test(line);
    }

    function markdownTable(lines, start) {
      const columns = markdownTableColumns(lines, start);
      if (!columns) return null;
      const header = markdownCells(lines[start]);
      const rows = [];
      let end = start + 2;
      // Inside the table, a row of dashes is data. A line without pipes still has one cell.
      while (markdownBlockContinues(lines[end])) {
        rows.push(markdownCells(lines[end++]));
      }
      // Padding or discarding cells can silently move a measurement to another column.
      if (header.length !== columns.length || rows.some(row => row.length !== columns.length)) {
        return { end, node: h('div', null,
          h('div', { className: 'st-banner is-warn', role: 'status' },
            language === 'en' ? 'Rows have different numbers of cells. Showing the table source.' :
              'В строках таблицы разное число ячеек. Показан исходник таблицы.'),
          h('pre', null, lines.slice(start, end).join('\n'))) };
      }
      const align = columns.map(cell => cell.endsWith(':') ? cell.startsWith(':') ? 'center' : 'right' : 'left');
      const renderRow = (cells, tag) => h('tr', null, cells.map((value, i) =>
        h(tag, { style: { textAlign: align[i] }, scope: tag === 'th' ? 'col' : null }, markdownInline(value))));
      return { end, node: h('div', { className: 'st-md-table', tabindex: '0' },
        h('table', null, h('thead', null, renderRow(header, 'th')), h('tbody', null, rows.map(row => renderRow(row, 'td'))))) };
    }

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
        const fence = markdownFence.exec(line);
        const heading = /^ {0,3}(#{1,6})(?:[ \t]+|$)(.*)$/.exec(line);
        if (indented.test(line)) {
          const code = [];
          while (i < lines.length && (!lines[i].trim() || indented.test(lines[i]))) {
            code.push(lines[i++].replace(indented, ''));
          }
          while (code.length && !code.at(-1).trim()) code.pop();
          blocks.push(h('pre', null, h('code', null, code.join('\n'))));
        } else if (fence) {
          const start = ++i;
          const closing = new RegExp('^ {0,3}' + fence[1][0] + '{' + fence[1].length + ',}\\s*$');
          while (i < lines.length && !closing.test(lines[i])) i++;
          blocks.push(h('pre', null, h('code', null, lines.slice(start, i).map(
            row => row.replace(/^ {0,3}/, spaces => spaces.slice(fence[0].length - fence[1].length))
          ).join('\n'))));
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
          while (markdownBlockContinues(lines[i]) && !markdownTableColumns(lines, i)) {
            para.push(lines[i++]);
          }
          blocks.push(h('p', null, markdownInline(para.join('\n'))));
        }
      }
      return blocks;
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
      if (followLink) {
        return h('button', { type: 'button', className: 'st-md-link', title: target,
          onClick: () => followLink(target, isArtifact) }, label);
      }
      // A card has no file manifest against which to resolve relative paths.
      if (!isArtifact) return original;
      const params = new URLSearchParams({ uri: target });
      if (project) params.set('project', project);
      const root = ['/', '/map.html'].includes(globalThis.location?.pathname) ? '' : '/';
      return h('a', { className: 'st-md-link', href: root + '#storage?' + params, title: target,
        onClick: onArtifactClick }, label);
    }

    return markdownBlocks(String(source ?? '').replace(/\r\n?/g, '\n').split('\n'));
  }

  function render(source, options) {
    return element('div', { className: 'richi-markdown' }, blocks(source, element, options));
  }

  globalThis.RichiMarkdown = Object.freeze({ render, blocks });
})();
