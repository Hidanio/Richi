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
  const markdownBlockStart = /^ {0,3}(?:#{1,6}(?:\s|$)|>|(?:[-*+]|\d{1,9}[.)])\s+)/;
  const thematicBreak = /^ {0,3}(?:\*[ \t]*){3,}$|^ {0,3}(?:-[ \t]*){3,}$|^ {0,3}(?:_[ \t]*){3,}$/;
  const headingUnderline = /^ {0,3}(=+|-+)[ \t]*$/;
  const markdownListItem = /^( {0,3})([-*+]|\d{1,9}[.)])([ \t]+)(.*)$/;
  const indented = /^(?: {4}| {0,3}\t)/;

  function closingFence(marker) {
    return new RegExp('^ {0,3}' + marker[0] + '{' + marker.length + ',}\\s*$');
  }

  function indentColumns(space, start = 0) {
    let end = start;
    for (const c of space) end += c === '\t' ? 4 - end % 4 : 1;
    return end - start;
  }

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

  function table(header, rows, { align = [], h = element, format = value => value } = {}) {
    const renderRow = (cells, tag) => h('tr', null, cells.map((value, i) =>
      h(tag, { style: { textAlign: align[i] || 'left' }, scope: tag === 'th' ? 'col' : null }, format(value))));
    return h('div', { className: 'st-md-table', tabindex: '0' },
      h('table', null, h('thead', null, renderRow(header, 'th')), h('tbody', null, rows.map(row => renderRow(row, 'td')))));
  }

  // Published checkpoint reports have no JSON sidecar. Verify the envelope
  // before interpreting generated fields or the final measurements table.
  function checkpointSections(lines, h, cells) {
    const ru = lines[0].startsWith('# Итоговый отчёт по решениям задачи: ');
    if (!ru && !lines[0].startsWith('# Task decision report: ')) return;
    if (lines[1] !== '' || lines[3] !== '') return;
    const task = codeField(lines[2], ru ? 'Задача ' : 'Task ');
    const project = task && codeField(task.tail, ru ? ' в проекте ' : ' in project ');
    const lead = ru ? /^ содержит (\d+) тем[уы]? \(\d+ запис(?:ь|и|ей) в журнале\)\. / :
      /^ records (\d+) topics? across \d+ checkpoints?\. /;
    const topics = project && lead.exec(project.tail);
    if (!topics) return;
    const sources = lines.lastIndexOf(ru ? '## Источники' : '## Sources');
    if (sources < 4 || lines[sources + 1] !== '') return;
    const references = new Set();
    const sections = { references };
    function codeField(text, prefix = '') {
      if (!text.startsWith(prefix)) return;
      text = text.slice(prefix.length);
      const ticks = /^`+/.exec(text)?.[0].length;
      const close = ticks && codeClosers(text).get(0);
      if (!close) return;
      let value = text.slice(ticks, close);
      if (value.startsWith(' ') && value.endsWith(' ')) value = value.slice(1, -1);
      return { value, node: h('code', null, value), tail: text.slice(close + ticks) };
    }
    const list = [];
    let end = sources + 2;
    while (lines[end]) {
      const prefix = (list.length + 1) + '. ';
      if (!lines[end].startsWith(prefix)) return;
      const ref = codeField(lines[end++].slice(prefix.length));
      if (!ref || (ref.tail && !ref.tail.startsWith(' — '))) return;
      references.add(ref.value);
      list.push(h('li', null, ref.node, ref.tail));
    }
    if (!list.length) return;
    const history = lines.slice(end).filter(Boolean);
    if (history.length && !history.slice(0, 2).includes(ru ? '## Полная история' : '## Full history')) return;
    sections[sources + 2] = { end, node: h('ol', null, list) };
    const current = lines.indexOf(ru ? '## Действующие выводы по темам' : '## Current decisions by topic');
    const unfinished = /(?:не завершены|unfinished): (\d+)\)/.exec(project.tail);
    const settled = Number(topics[1]) - Number(unfinished?.[1] || 0);
    sections.summaryEnds = summaryEnds(lines, current, settled, sources, line =>
      references.has(codeField(line || '', ru ? '- **Источники:** ' : '- **Sources:** ')?.value));

    const heading = lines.lastIndexOf(ru ? '## Сводная таблица измерений' : '## Consolidated measurements', sources);
    const header = ru ? '| Метрика | Значение | Выборка | Тема и точка | Источник |' :
      '| Metric | Value | Sample | Topic & checkpoint | Source |';
    const start = heading + 2;
    if (heading < 4 || lines[heading + 1] !== '' || lines[start] !== header ||
        lines[start + 1] !== '|---|---|---|---|---|') return sections;
    const rows = [];
    end = start + 2;
    while (lines[end]) {
      const line = lines[end++];
      if (!line.startsWith('| ') || !line.endsWith(' |')) return sections;
      // The exporter escapes internal pipes, including the ones in the ID.
      const row = line.slice(2, -2).split(' | ').map(value => value.replaceAll('\\|', '|'));
      if (row.length !== 5 || row.includes('')) return sections;
      // Both the topic and the ID can contain parenthesized code. Only a
      // matching closing delimiter just before the generated suffix ends the ID.
      const suffix = ru ? ') [история]' : ') [historical]';
      const topic = row[3];
      const stop = topic.length - (topic.endsWith(suffix) ? suffix.length : 1);
      let closing = stop;
      while (closing > 0 && topic[closing - 1] === '`') closing--;
      if (closing === stop || topic[stop] !== ')') return sections;
      const pair = [...codeClosers(topic)].find(([, close]) => close === closing);
      if (!pair || !topic.slice(0, pair[0]).endsWith(' (')) return sections;
      const id = codeField(topic.slice(pair[0]));
      row[3] = topic.slice(0, pair[0]);
      const values = row.map(value => value.replaceAll('\\\\', '\\'));
      values[3] = [values[3], id.node, id.tail];
      rows.push(values);
    }
    const next = lines[end + 1]?.startsWith('_') ? end + 3 : end + 1;
    const open = ru ? '## Открытые шаги и условия пересмотра' : '## Open steps and reconsideration triggers';
    if (rows.length && (next === sources || lines[next] === open)) {
      sections[start] = { end, node: table(cells(header), rows, { h }) };
    }
    return sections;
  }

  // The exported title, topic, author and stage are plain values. Quote only
  // in the reader, without editing the saved Markdown or the author's prose.
  function reportLiteral(text, force = false) {
    if (!force && !/[\\`*_~[\]#]|  /.test(text)) return text;
    let fence = '`';
    for (const run of text.matchAll(/`+/g)) {
      if (run[0].length >= fence.length) fence = run[0] + '`';
    }
    return fence + ' ' + text + ' ' + fence;
  }

  // Read consecutive code fields from the exporter. Separators may also
  // occur inside a condition, reference, locator or revision.
  function reportFields(text, start, pairs) {
    let pos = start;
    while (text[pos] === '`' && pairs.has(pos)) {
      let size = 1;
      while (text[pos + size] === '`') size++;
      pos = pairs.get(pos) + size;
      if (text.startsWith(', ', pos)) pos += 2;
      else if (text.startsWith(' · ', pos)) pos += 3;
      else return pos;
    }
  }

  // The exporter puts summary and rationale before the signature. Both
  // author and stage can contain the same dashes and middle dots. Keep
  // an ambiguous suffix literal to preserve names and paths.
  function signatureStart(text) {
    const dot = text.lastIndexOf(' · ');
    if (dot < 0) return -1;
    const pairs = codeClosers(text.slice(0, dot));
    const tokens = / — |`+/g;
    let match, separators = 0;
    while ((match = tokens.exec(text)) && match.index < dot) {
      if (match[0] === ' — ') {
        if (++separators === 3) return match.index;
      } else {
        const close = pairs.get(match.index);
        if (close != null) tokens.lastIndex = close + match[0].length;
      }
    }
    // Two unfinished spans in different fields can also look paired.
    // In that case the separators still delimit a literal suffix.
    const why = text.indexOf(' — ', 3);
    const signature = why > 0 ? text.indexOf(' — ', why + 3) : -1;
    return signature < dot ? signature : -1;
  }

  // Split only an unambiguous summary and rationale. An extra dash can
  // belong to an SQL example, even when it looks like the signature starts
  // early. Count through the whole signature before interpreting either field.
  function recapPair(text, signature = text.length) {
    const prose = text.slice(0, signature);
    const why = prose.indexOf(' — ', 2);
    if (why < 0 || why !== prose.lastIndexOf(' — ') ||
        (signature < text.length && text.lastIndexOf(' — ') !== signature)) return { prose };
    return { prose: prose.slice(0, why), rationale: prose.slice(why) };
  }

  function recapFields(text, rejected, references) {
    const pairs = codeClosers(text);
    if (rejected) {
      for (const match of text.matchAll(/ \((?:conditions|условия): /g)) {
        const start = match.index + match[0].length;
        if (text.slice(start) === 'none recorded).' || text.slice(start) === 'не указаны).' ||
            (reportFields(text, start, pairs) === text.length - 2 && text.endsWith(').'))) {
          return { ...recapPair(text.slice(0, match.index)), metadata: text.slice(match.index) };
        }
      }
    } else if (text.startsWith(' — ')) {
      // The author and stage can contain dashes. Find the citation in the
      // bibliography before separating them from the authored fields.
      let conditions;
      for (const match of text.matchAll(/ — (`+)/g)) {
        const start = match.index + 3;
        const end = reportFields(text, start, pairs);
        if (!end) continue;
        const raw = text.slice(start + match[1].length, pairs.get(start));
        const value = raw.startsWith(' ') && raw.endsWith(' ') ? raw.slice(1, -1) : raw;
        if (value.includes('=') && text.startsWith(' — `', end)) {
          conditions = { start: match.index, end };
          continue;
        }
        if (!references.has(value) || (end < text.length &&
            !/^ — (?:next step|следующий шаг|reconsider when|пересмотреть при): /.test(text.slice(end)))) continue;
        const fields = conditions?.end === match.index ? conditions.start : match.index;
        const author = signatureStart(text.slice(0, fields));
        if (author < 0) continue;
        return { ...recapPair(text.slice(0, fields), author),
          metadata: ' — ' + reportLiteral(text.slice(author + 3, fields)) + text.slice(fields, end),
          followup: text.slice(end) };
      }
    }
    return { prose: text };
  }

  // Exported recaps fold newlines to spaces. Pair only standalone runs.
  // A quoted delimiter in SQL cannot end an example.
  function recapFences(line) {
    const spans = [];
    let open;
    for (const match of line.matchAll(/[ \t](`{3,}|~{3,})([^`~\s]*)(?=\s|$)/g)) {
      const marker = match[1], start = match.index + 1, end = start + marker.length;
      const quote = line[start - 2];
      if ((quote === "'" || quote === '"') && line[end + match[2].length + 1] === quote) continue;
      if (!open) {
        // A bare restart could be another delimiter inside the example.
        const previous = !match[2] && spans.length ? spans.pop() : null;
        open = { marker, start: previous ? previous[0] : start };
      } else if (marker.startsWith(open.marker) && !match[2]) {
        spans.push([open.start, end]);
        open = null;
      }
    }
    // The export cannot distinguish an unfinished block from an extra
    // delimiter. Keep the ambiguous part literal, including apparent links.
    if (open) spans.splice(0, spans.length, [spans[0]?.[0] ?? open.start, line.length]);
    return spans;
  }

  // Only the prose between examples can contain a field separator or
  // the indentation of another code block. Skip paired inline code too.
  function recapBoundaries(line, spans) {
    const separators = [];
    let last = 0, indent, quote;
    for (const [start, end] of [...spans, [line.length, line.length]]) {
      const prose = line.slice(last, start);
      const tokens = /\\[\\`]|`+|['"]| —(?= )|(?<indent> (?: {4}| {0,3}\t))/g;
      let match, pairs;
      while ((match = tokens.exec(prose))) {
        // A quoted value in indented SQL can contain the trigger label.
        // A real trigger after the closing quote is still a separate field.
        if (quote) {
          if (match[0] === quote) quote = null;
        } else if (indent != null && (match[0] === "'" || match[0] === '"')) {
          quote = match[0];
        } else if (match[0][0] === '`') {
          pairs ||= codeClosers(prose);
          const close = pairs.get(match.index);
          if (close != null) tokens.lastIndex = close + match[0].length;
        } else if (match.groups.indent) {
          indent ??= last + match.index;
        } else if (match[0] === ' —') {
          separators.push(last + match.index);
        }
      }
      last = end;
    }
    return { separators, indent };
  }

  function prepareReportItem(item, depth, references) {
    const line = item[0];
    if (depth === 1) {
      const later = /^\*(?:Later outcome on topic|Дальнейший ход темы):\* `.+?` \(`\w+`\) —/.exec(line);
      return later && { prefix: later[0], prose: line.slice(later[0].length) };
    }
    if (depth) return;
    const author = /^(\*\*(?:Автор и этап|Author & stage):\*\* )(.+)$/.exec(line);
    if (author) {
      item[0] = author[1] + reportLiteral(author[2]);
      return;
    }
    const decision = /^(\*\*(?:Decision|Решение) \(\w+, )(.+?)(\):\*\* )/.exec(line);
    if (decision) {
      item[0] = decision[1] + reportLiteral(decision[2]) + decision[3] + line.slice(decision[0].length);
      return;
    }
    const recap = /^\*\*(.+?)\*\* (\(`.+?`, `(?:proposed|accepted|rejected|in_progress|done|inconclusive|invalid)`)(?:, (.+?))?\)(?=: | — |$)/.exec(line);
    if (!recap) return;
    const by = recap[3] ? ', ' + reportLiteral(recap[3]) : '';
    if (by && item[1]) {
      // Only rejected attempts have a nested stage and citations.
      item[1] = item[1].replace(/^- (.+?) · (?=`)/, (_, stage) => '- ' + reportLiteral(stage, true) + ' · ');
    }
    let tail = line.slice(recap[0].length);
    // Reason IDs can include both the Markdown delimiters and the separators
    // used in the recap. Protect the whole suffix before splitting fields.
    let reasons = '';
    if (!by && / — (?:\*(?:причины|reasons)|перепроверить|recheck): /.test(tail)) {
      const reason = / — (\*(?:причины|reasons): |(?:перепроверить|recheck): )(?=(?:entry_(?:changed|unavailable)|checkpoint_replaced|dependency_invalid):|dependency_check_incomplete|task_superseded)/y;
      for (const pos of recapBoundaries(tail, recapFences(tail)).separators) {
        reason.lastIndex = pos;
        const suffix = reason.exec(tail);
        if (!suffix) continue;
        const wrapper = suffix[1].startsWith('*') && tail.endsWith('*') ? '*' : '';
        reasons = suffix[0] + reportLiteral(tail.slice(reason.lastIndex, tail.length - wrapper.length)) + wrapper;
        tail = tail.slice(0, pos);
        break;
      }
    }
    const prefix = '**' + reportLiteral(recap[1]) + '** ' + recap[2] + by + ')';
    return { prefix, reasons, ...recapFields(tail, !!by, references) };
  }

  // An exported file has no field offsets. A boundary requires a complete
  // group, a citation in this report and a valid following section. Find
  // them before reading code so a later topic cannot supply a missing close.
  function summaryEnds(lines, current, settled, sources, cited) {
    const ends = new Map();
    if (current < 0) return ends;
    // The total includes rejected topics and decisions awaiting recheck.
    // Historical failures have a later outcome and consume no extra topic.
    let active = settled;
    for (let i = 4; i < current; i++) {
      if (/^- \*\*.+\*\* \(`.+`, `(?:accepted|done)`\): /.test(lines[i])) active--;
    }
    let lastSection;
    const nextSection = /^## (?:Rejected alternatives and failed attempts|Отклонённые варианты и неудачные попытки|Consolidated measurements|Сводная таблица измерений|Open steps and reconsideration triggers|Открытые шаги и условия пересмотра|Sources|Источники)$/;
    for (let i = current + 1; i < sources; i++) {
      if (lines[i - 1] !== '' || !/^- \*\*(?:Why|Основание):\*\*/.test(lines[i])) continue;
      let next = i + 1;
      while (lines[next]?.startsWith('  ')) next++;
      if (!/^- \*\*(?:Author & stage|Автор и этап):\*\* /.test(lines[next])) continue;
      next++;
      if (/^- \*\*(?:Conditions|Условия применимости):\*\* /.test(lines[next])) next++;
      if (/^- \*\*(?:Reconsider when|Когда пересмотреть):\*\*/.test(lines[next])) {
        next++;
        while (lines[next]?.startsWith('  ')) next++;
      }
      if (lines[next + 1] !== '' || !cited(lines[next])) continue;
      const heading = lines[next + 2];
      if (nextSection.test(heading)) lastSection = next + 2;
      if (lastSection === next + 2 || /^### .+ \(`(?:accepted|done)`, `.+`\)$/.test(heading)) {
        ends.set(i - 1, next + 2);
      }
    }
    // Only the last field group leads into the outer report's appendices.
    // The same heading in a quoted report can describe unrelated failures.
    if (/^## (?:Rejected alternatives and failed attempts|Отклонённые варианты и неудачные попытки)$/.test(lines[lastSection])) {
      for (let i = lastSection + 2; i < sources && lines[i]; i++) {
        if (/^- \*\*.+\*\* \(`.+?`, `rejected`, /.test(lines[i]) &&
            !/^  - \*(?:Later outcome on topic|Дальнейший ход темы):\*/.test(lines[i + 2])) active--;
      }
    }
    if (ends.size <= active || !lastSection) return ends;

    // A heading repeated in the generated open steps identifies a real
    // decision even when adjacent summaries both have unfinished fences.
    const known = new Set();
    for (let i = lastSection; i < sources; i++) {
      const item = /^- \*\*(.+?)\*\* \((`.+?`), (`(?:accepted|done)`)\)(?: — |$)/.exec(lines[i]);
      if (item) known.add('### ' + item[1] + ' (' + item[3] + ', ' + item[2] + ')');
    }
    // A bare fence can close an earlier block AND open an independent
    // example in the next topic. Index possible closes right to left so
    // considering both roles never requires rescanning the whole suffix.
    const groups = [...ends];
    const closing = { '`': [], '~': [] }, examples = [];
    let group = groups.length, enSources, ruSources, embedded;
    for (let i = lastSection; i > current; i--) {
      const line = lines[i];
      if (/^1\. `/.test(lines[i + 2]) && lines[i + 1] === '') {
        if (line === '## Sources') enSources = i;
        if (line === '## Источники') ruSources = i;
      }
      if (group && i === groups[group - 1][1]) {
        i = groups[--group][0];
        continue;
      }
      if (lines[i + 1] === '' && lines[i + 3] === '') {
        if (line.startsWith('# Task decision report: ') && /^Task `.+` in project `.+` records \d+ topics? /.test(lines[i + 2])) {
          embedded = { start: group, end: enSources };
        } else if (line.startsWith('# Итоговый отчёт по решениям задачи: ') && /^Задача `.+` в проекте `.+` содержит \d+ тем/.test(lines[i + 2])) {
          embedded = { start: group, end: ruSources };
        }
      }
      const match = markdownFence.exec(line);
      if (!match) continue;
      const marker = match[1], language = line.slice(match[0].length).trim();
      const stack = closing[marker[0]];
      // Lengths decrease towards the nearest possible closing fence.
      let j = stack.length - 1;
      while (j >= 0 && stack[j].length < marker.length) j--;
      const pair = stack[j];
      if (pair && pair.group > group) {
        const full = embedded && embedded.start >= group && embedded.end < pair.line;
        examples.push({ first: full ? embedded.start : group, end: pair.group, full: !!full,
          confirmed: known.has(lines[groups[group][1]]),
          example: /^(md|markdown|text|txt)\b/i.test(language) || !language,
          exact: pair.length === marker.length, length: marker.length });
      }
      if (!language) {
        // A shorter or equal distant close can never win over this one.
        while (stack.length && stack.at(-1).length <= marker.length) stack.pop();
        stack.push({ line: i, group, length: marker.length });
      }
    }
    examples.sort((a, b) => b.full - a.full || a.confirmed - b.confirmed ||
      b.example - a.example || b.exact - a.exact || b.length - a.length);
    for (const { first, end, full } of examples) {
      if (ends.size <= active) break;
      // A pairing that consumes real topics cannot be a single example.
      if (end - first > ends.size - active) continue;
      for (let i = first; i < end; i++) {
        const [index, heading] = groups[i];
        if (heading !== lastSection && (full || !known.has(lines[heading]))) ends.delete(index);
      }
    }
    return ends;
  }

  function blocks(source, h, { project, onArtifactClick, followLink, checkpointReport, fieldEnds, inlineWidths,
    language = globalThis.document?.documentElement?.lang } = {}) {
    // A task recap displays several independent Markdown fields on one line.
    // Reinsert the private boundaries before parsing so list indentation and
    // Unicode text do not change which spans belong together.
    if (inlineWidths?.length) {
      const parts = [];
      let start = 0;
      for (const width of inlineWidths) {
        parts.push(source.slice(start, start + width));
        start += width;
      }
      parts.push(source.slice(start));
      source = parts.join('\0');
    }

    function markdownInline(text) {
      if (inlineWidths?.length && text.includes('\0')) return text.split('\0').map(markdownInline);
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
          // Keep multiplication in measurements such as 1920*1080*3 legible.
          if (token[0] === '*' && /\d/.test(before) && /\d/.test(after)) continue;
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
      return line?.trim() && !markdownBlockStart.test(line) && !thematicBreak.test(line) && !markdownFence.test(line);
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
      return { end, node: table(header, rows, { align, h, format: markdownInline }) };
    }

    function recapContent(line) {
      const label = line.startsWith(' — next step: ') ? ' — reconsider when: ' :
        line.startsWith(' — следующий шаг: ') ? ' — пересмотреть при: ' : null;
      return recapField(line, label);
    }

    function recapField(line, label) {
      const spans = recapFences(line);
      const { separators, indent } = recapBoundaries(line, spans);
      const trigger = label && separators.reverse().find(pos => line.startsWith(label, pos));
      if (trigger > 0) return [recapField(line.slice(0, trigger)), recapField(line.slice(trigger))];
      if (indent != null) {
        // The end of an indented block is unknown after export.
        while (spans.length && spans.at(-1)[0] >= indent) spans.pop();
        spans.push([indent, line.length]);
      }
      if (!spans.length) return markdownInline(line);
      const content = [];
      let last = 0;
      for (const [start, end] of spans) {
        content.push(markdownInline(line.slice(last, start)), h('code', null, line.slice(start, end)));
        last = end;
      }
      content.push(markdownInline(line.slice(last)));
      return content;
    }

    function markdownList(lines, start, depth, offset) {
      const [, indent, marker] = markdownListItem.exec(lines[start]);
      const ordered = /^\d/.test(marker);
      const items = [];
      let end = start;
      while (end < lines.length) {
        const match = markdownListItem.exec(lines[end]);
        if (!match || match[1] !== indent || match[2].at(-1) !== marker.at(-1) || thematicBreak.test(lines[end])) break;
        const prefix = indent.length + match[2].length;
        const padding = indentColumns(match[3], prefix);
        // Five or more columns start indented code, after one separator.
        const width = prefix + (padding > 4 ? 1 : padding);
        const itemOffset = offset + end;
        const item = [' '.repeat(prefix + padding - width) + match[4]];
        end++;
        while (end < lines.length) {
          const line = lines[end];
          const leading = /^[ \t]*/.exec(line)[0];
          const spaces = indentColumns(leading);
          if (line.trim() && spaces <= indent.length) break;
          // Remove only the list prefix. Tabs within a literal code block are content.
          let consumed = 0, column = 0;
          while (consumed < leading.length && column < width) {
            column += indentColumns(leading[consumed++], column);
          }
          item.push(' '.repeat(Math.max(0, column - width)) + line.slice(consumed));
          end++;
        }
        if (sections) {
          const recap = prepareReportItem(item, depth, sections.references);
          // The CLI puts the first line of an authored field beside its label.
          const label = !depth && /^\*\*(?:Why|Основание|Question|Вопрос|Reconsider when|Когда пересмотреть|(?:Decision|Решение) \(.+\)):\*\* /.exec(item[0]);
          if (label) {
            const first = item[0].slice(label[0].length);
            if (item.slice(1).some(line => line.trim()) || !markdownBlockContinues(first) || indented.test(first)) {
              item.splice(0, 1, label[0].trimEnd(), '', first);
            }
          } else if (recap) {
            // A stray delimiter in an explanation cannot borrow a closing
            // backtick from the next citation, condition or reason.
            const { prefix, prose, rationale, metadata, followup, reasons } = recap;
            const content = [markdownInline(prefix), metadata ? recapField(prose) : recapContent(prose)];
            if (rationale) content.push(recapField(rationale));
            if (metadata) content.push(markdownInline(metadata));
            if (followup) content.push(recapContent(followup));
            if (reasons) content.push(markdownInline(reasons));
            items.push(h('li', null, h('p', null, content), markdownBlocks(item.slice(1), depth + 1)));
            continue;
          }
        }
        items.push(h('li', null, markdownBlocks(item, depth + 1, itemOffset)));
      }
      const node = ordered ? h('ol', { start: parseInt(marker, 10) }, items) : h('ul', null, items);
      return { end, node };
    }

    function markdownBlocks(lines, depth = 0, offset = 0) {
      if (depth >= 12) return [h('pre', null, lines.join('\n'))];
      const blocks = [];
      let i = 0;
      while (i < lines.length) {
        const line = lines[i];
        if (!line.trim()) { i++; continue; }
        const section = depth === 0 && sections?.[i];
        if (section) {
          blocks.push(section.node);
          i = section.end;
          continue;
        }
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
          const closing = closingFence(fence[1]);
          while (i < lines.length && !closing.test(lines[i]) && !ends?.has(offset + i) &&
                 (depth || !sections?.summaryEnds?.has(i))) i++;
          blocks.push(h('pre', null, h('code', null, lines.slice(start, i).map(
            row => row.replace(/^ {0,3}/, spaces => spaces.slice(fence[0].length - fence[1].length))
          ).join('\n'))));
          if (closing.test(lines[i])) i++;
        } else if (heading) {
          const title = heading[2].trimEnd();
          const topic = sections && !depth && heading[1] === '###' && /^(.+)( \(`(?:accepted|done)`, `.+`\))$/.exec(title);
          const content = sections && !depth && !i ? title : topic ? [topic[1], markdownInline(topic[2])] :
            markdownInline(title.replace(/(?:^|\s)#+$/, ''));
          blocks.push(h('h' + heading[1].length, null, content));
          i++;
        } else if (/^ {0,3}>/.test(line)) {
          const quote = [];
          while (i < lines.length && /^ {0,3}>/.test(lines[i])) quote.push(lines[i++].replace(/^ {0,3}> ?/, ''));
          blocks.push(h('blockquote', null, markdownBlocks(quote, depth + 1, offset + i - quote.length)));
        } else if (thematicBreak.test(line)) {
          blocks.push(h('hr'));
          i++;
        } else if (markdownListItem.test(line)) {
          const list = markdownList(lines, i, depth, offset);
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
          while (markdownBlockContinues(lines[i]) && !headingUnderline.test(lines[i]) && !markdownTableColumns(lines, i)) {
            para.push(lines[i++]);
          }
          const underline = headingUnderline.exec(lines[i]);
          if (underline) i++;
          const tag = !underline ? 'p' : underline[1][0] === '=' ? 'h1' : 'h2';
          blocks.push(h(tag, null, markdownInline(para.join('\n'))));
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

    const lines = String(source ?? '').replace(/\r\n?/g, '\n').split('\n');
    const sections = checkpointReport ? checkpointSections(lines, h, markdownCells) : null;
    const ends = fieldEnds?.length ? new Set(fieldEnds) : null;
    return markdownBlocks(lines);
  }

  function replyStart(text) {
    // A report may quote a previous gate reply in a fenced example. Only
    // ignore its label when the example actually closes.
    const label = /^(?:Reviewer comment|Outcome \([^) \r\n]+\)|Confirmed via gate|Mitigation selected|Approved mitigation):/;
    let closing, fallback = -1;
    for (const match of text.matchAll(/^[^\r\n]+/gm)) {
      const line = match[0];
      if (closing) {
        if (closing.test(line)) {
          closing = null;
          fallback = -1;
        } else if (fallback < 0 && label.test(line)) fallback = match.index;
      } else {
        if (label.test(line)) return match.index;
        const fence = markdownFence.exec(line);
        if (fence) closing = closingFence(fence[1]);
      }
    }
    return fallback;
  }

  function recordedBlocks(source, options) {
    // memory.record stores prose and the gate reply in one string. A reply can
    // itself contain labels, newlines and Markdown-looking file names.
    const text = String(source ?? '');
    const literal = value => element('div', { className: 'rw-step-text' }, value);
    if (options.literalReply) {
      const marker = '\n' + options.literalReply + '\n';
      const start = text.indexOf(marker);
      if (start >= 0 && start === text.lastIndexOf(marker)) {
        return [blocks(text.slice(0, start), element, options), literal(options.literalReply),
          blocks(text.slice(start + marker.length), element, options)];
      }
    }
    // memory.record appends the run citation and body in the same order.
    // The original run has no separator. A comment can quote one, so only
    // split if later citations each have one matching separator in order.
    const runs = options.recordedSummary ? [] : (options.recordSources || [])
      .filter(s => s?.type === 'scenario-run').map(s => s.reference);
    const parts = [];
    let offset = 0;
    if (runs.length > 1 && new Set(runs).size === runs.length) {
      const later = new Set(runs.slice(1));
      const markers = [...text.matchAll(/\r?\n\r?\n--- Run (run-[\w-]{1,40}-\d{8}-\d{4,}) ---(?=\r?\n)/g)]
        .filter(match => later.has('scenario-run:' + match[1]));
      if (markers.length === later.size && markers.every((m, i) => runs[i + 1] === 'scenario-run:' + m[1])) {
        for (const marker of markers) {
          parts.push(text.slice(offset, marker.index), marker[0]);
          offset = marker.index + marker[0].length;
        }
      }
    }
    parts.push(text.slice(offset));
    const body = [];
    let showSource = runs.length > 1;
    for (let i = 0; i < parts.length; i += 2) {
      if (i) body.push(element('p', null, parts[i - 1].trim()));
      const start = replyStart(parts[i]);
      if (start < 0) {
        body.push(blocks(parts[i], element, options));
        showSource = true;
      } else {
        body.push(blocks(parts[i].slice(0, start), element, options), literal(parts[i].slice(start)));
      }
    }
    // A custom template or appended run has no unambiguous reply boundary.
    if (showSource) {
      const lang = options.language ?? globalThis.document?.documentElement?.lang;
      body.push(element('details', null,
        element('summary', null, lang === 'en' ? 'Original text' : 'Исходный текст'), literal(text)));
    }
    return body;
  }

  function render(source, options) {
    const recorded = options?.recordedSummary || options?.recordTags?.some(
      tag => tag === 'scenario-record' || tag.startsWith('scenario:'));
    return element('div', { className: 'richi-markdown' },
      recorded ? recordedBlocks(source, options) : blocks(source, element, options));
  }

  globalThis.RichiMarkdown = Object.freeze({ render, blocks, table });
})();
