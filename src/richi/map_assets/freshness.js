'use strict';
// Memory & Freshness UI (Punisher conditional TTL, Git drift queue, policies & Knowledge Auditor handoff).
let freshStore = '', freshData = null, freshTab = 'queue', freshGroup = 'all', freshPage = 1, freshProject = '';
let freshReading = false, freshBusy = false, freshProgressTimer = 0, freshAutoChecked = false;
const freshSelected = new Set();
const freshClassLabels = {
  code_git: 'Код (Git)',
  external: 'Внешний источник',
  hypothesis_quarantine: 'Карантин гипотез',
  living_confirmed: 'Живое знание',
  exempt: 'Исключение',
};
const freshBucketLabels = {
  git_drift: 'Git-дрейф',
  ttl_expired: 'Истёк TTL',
  hypothesis_quarantine: 'Карантин гипотез',
  unverified: 'Без даты проверки',
};
const freshGitStatusLabels = {
  changed: 'изменён',
  deleted: 'удалён в HEAD',
  unavailable: 'недоступен',
  unchanged: 'совпадает',
};

function readFreshUrlState() {
  const q = new URLSearchParams(location.search);
  const t = q.get('k_tab'), g = q.get('k_group'), p = Number(q.get('k_page')), pr = q.get('k_project');
  if (['queue', 'policies', 'structure'].includes(t)) freshTab = t;
  if (['all', 'git_drift', 'ttl_expired', 'hypothesis_quarantine', 'unverified'].includes(g)) freshGroup = g;
  if (Number.isInteger(p) && p >= 1 && p <= 10000) freshPage = p;
  if (pr && /^[A-Za-z0-9._:-]{1,100}$/.test(pr)) freshProject = pr;
}

function syncFreshUrl() {
  if (location.hash !== '#settings/punisher') return;
  const url = new URL(location.href);
  url.searchParams.set('k_tab', freshTab);
  if (freshGroup && freshGroup !== 'all') url.searchParams.set('k_group', freshGroup);
  else url.searchParams.delete('k_group');
  if (freshPage > 1) url.searchParams.set('k_page', String(freshPage));
  else url.searchParams.delete('k_page');
  if (freshProject) url.searchParams.set('k_project', freshProject);
  else url.searchParams.delete('k_project');
  history.replaceState(history.state, '', url);
}

function showFreshTab(tab, sync = true) {
  freshTab = ['queue', 'policies', 'structure'].includes(tab) ? tab : 'queue';
  for (const name of ['queue', 'policies', 'structure']) {
    $('fresh-view-' + name).hidden = name !== freshTab;
    $('fresh-nav-' + name).setAttribute('aria-pressed', String(name === freshTab));
  }
  if (sync) syncFreshUrl();
}

function connectFreshness(health) {
  if (!list(health.capabilities).includes('freshness')) return;
  if (freshStore && freshStore !== health.maintenance_store_key) return reconnectPunisher();
  freshStore = health.maintenance_store_key;
  readFreshUrlState();
  showFreshTab(freshTab, false);
  if (inPunisher()) loadFreshness();
}

function freshHeaders() {
  const h = { 'X-Richi-Freshness-Store': freshStore };
  if (ruleSecret) h[RULE_HEADER] = ruleSecret;
  return h;
}

function freshEditing() {
  return Boolean(freshData?.editing && ruleSecret);
}

function openFreshRecordOnMap(item) {
  setMode('map');
  if (item.family === 'edge') {
    if (state.edgeMap.has(item.ref)) selectEdge(item.ref);
    return;
  }
  if (state.nodeMap.has(item.ref)) {
    focusNode(item.ref);
    selectNode(item.ref);
  }
}

function openFreshGitDiff(item, gd, trigger) {
  const loaded = state.nodeMap.get(item.ref);
  const existing = loaded && Array.isArray(loaded.sources) ? loaded.sources[gd.source_index - 1] : null;
  const source = existing || { git: { repo_id: gd.repo_id, path: gd.path, commit: gd.captured_commit || '' } };
  openGit(source, gd.source_index, { ref: item.ref, updated_at: item.updated_at, title: item.title }, 'diff', trigger);
}

function renderFreshProgress(snap) {
  const running = snap && snap.state === 'running';
  $('fresh-progress').hidden = !running;
  if (!running) return;
  const done = Number(snap.done || 0), total = Number(snap.total || 0);
  $('fresh-progress-title').textContent = snap.phase === 'saving'
    ? 'Сохраняем кэш свежести…' : 'Проверяем локальные Git-источники…';
  const bar = $('fresh-progress-bar');
  if (total > 0) {
    bar.max = total;
    bar.value = Math.min(done, total);
  } else {
    bar.removeAttribute('value');
  }
  $('fresh-progress-counts').textContent = total > 0
    ? 'Проверено источников: ' + done + ' из ' + total : 'Подготовка списка источников…';
}

async function pollFreshProgress() {
  clearTimeout(freshProgressTimer);
  if (!freshStore || mapStoreChanged || !inPunisher()) return;
  try {
    const snap = await readMapData('/api/freshness/progress', freshHeaders());
    renderFreshProgress(snap);
    if (snap.state === 'running' || freshBusy) freshProgressTimer = setTimeout(pollFreshProgress, 450);
  } catch (error) {
    if (error.code === 'store_changed') reconnectPunisher();
  }
}

function populateProjectSelect(selectId, projects, selected, allLabel) {
  const sel = $(selectId);
  sel.replaceChildren(new Option(allLabel, ''));
  for (const p of list(projects)) {
    sel.append(new Option((p.name && p.name !== p.id ? p.name + ' (' + p.id + ')' : p.id), p.id));
  }
  sel.value = list(projects).some(p => p.id === selected) ? selected : '';
}

function updateFreshSelectionBar() {
  const items = list(freshData?.items);
  const onPage = items.filter(i => freshSelected.has(i.ref)).length;
  $('fresh-select-all').checked = items.length > 0 && onPage === items.length;
  $('fresh-select-all').disabled = !items.length;
  $('fresh-selected-count').textContent = freshSelected.size
    ? 'Выбрано карточек: ' + freshSelected.size : 'Выбрано: вся текущая очередь';
}

function renderFreshQueue(data) {
  const s = data.summary || {};
  $('fresh-as-of').textContent = data.as_of ? 'На дату ' + data.as_of : '';
  $('fresh-kpi-drift').textContent = String(s.git_drift || 0);
  $('fresh-kpi-ttl').textContent = String(s.ttl_expired || 0);
  $('fresh-kpi-hyp').textContent = String(s.hypothesis_quarantine || 0);
  $('fresh-kpi-pinned').textContent = String(s.pinned || 0);
  $('fresh-cnt-all').textContent = '(' + (s.actionable || 0) + ')';
  for (const key of ['git_drift', 'ttl_expired', 'hypothesis_quarantine', 'unverified']) {
    $('fresh-cnt-' + key).textContent = '(' + (s[key] || 0) + ')';
    $('fresh-filter-' + key).setAttribute('aria-pressed', String(freshGroup === key));
  }
  $('fresh-filter-all').setAttribute('aria-pressed', String(freshGroup === 'all'));
  const scan = data.last_git_scan;
  $('fresh-scan-meta').textContent = scan && scan.checked_at
    ? ('Последняя Git-проверка: ' + new Date(scan.checked_at).toLocaleString('ru-RU')
      + ' · источников: ' + scan.checked_sources
      + (scan.partial ? ' (частично)' : '')
      + (scan.stale_cache ? ' · кэш старше 24 ч' : ''))
    : 'Git-проверка ещё не запускалась. Нажмите «Проверить свежесть и Git» для локальной сверки с HEAD.';

  const total = Number(data.total_items || 0), limit = Number(data.limit || 5);
  const pages = Math.max(1, Math.ceil(total / limit));
  $('fresh-pager').hidden = total <= limit;
  $('fresh-page-info').textContent = 'Страница ' + freshPage + ' из ' + pages + ' · записей: ' + total;
  $('fresh-prev').disabled = freshPage <= 1 || freshReading;
  $('fresh-next').disabled = freshPage >= pages || freshReading;

  const host = $('fresh-items');
  host.replaceChildren();
  const items = list(data.items);
  $('fresh-empty').hidden = items.length > 0;
  if (!items.length) {
    $('fresh-empty').textContent = s.actionable
      ? 'В выбранном фильтре записей нет.' : 'Очередь пуста — все отслеживаемые знания свежие.';
  }
  const canEdit = freshEditing() && !freshBusy;
  for (const item of items) {
    const card = make('article', 'fresh-card');
    const head = make('div', 'fresh-card-head');
    const left = make('div', 'fresh-card-title');
    const cb = document.createElement('input');
    cb.type = 'checkbox';
    cb.checked = freshSelected.has(item.ref);
    cb.setAttribute('aria-label', 'Выбрать ' + item.ref);
    cb.addEventListener('change', () => {
      if (cb.checked) freshSelected.add(item.ref);
      else freshSelected.delete(item.ref);
      updateFreshSelectionBar();
    });
    const pillCls = 'fresh-pill' + (item.bucket === 'git_drift' ? ' drift' : item.bucket === 'hypothesis_quarantine' ? ' warn' : '');
    left.append(cb, make('strong', '', item.title || item.ref), make('span', pillCls, freshBucketLabels[item.bucket] || item.bucket));
    if (item.large_diff) left.append(make('span', 'fresh-pill warn', 'Большой diff'));
    const openBtn = make('button', 'small', 'На карте');
    openBtn.type = 'button';
    openBtn.addEventListener('click', () => openFreshRecordOnMap(item));
    head.append(left, openBtn);
    card.append(head);

    const ev = item.freshness || {};
    const metaParts = [
      item.ref,
      item.kind,
      freshClassLabels[ev.class] || ev.class,
      ev.age_days != null ? (ev.ttl_days != null ? ev.age_days + ' / ' + ev.ttl_days + ' дн.' : ev.age_days + ' дн.') : null,
      ev.policy_source ? 'политика: ' + ev.policy_source : null,
      list(item.project_ids).length ? 'проекты: ' + item.project_ids.join(', ') : null,
    ].filter(Boolean);
    card.append(make('div', 'fresh-meta', metaParts.join(' · ')));
    if (ev.recheck_reason) card.append(make('div', 'disk-note', ev.recheck_reason));

    const gitRows = list(item.git_details);
    const hasDeleted = gitRows.some(g => g.status === 'deleted');
    if (gitRows.length) {
      const glist = make('div', 'fresh-git-list');
      for (const gd of gitRows) {
        const row = make('div', 'fresh-git-row');
        row.append(
          make('code', '', gd.path || ('source #' + gd.source_index)),
          make('span', 'fresh-pill' + (gd.status === 'deleted' ? ' drift' : ''), freshGitStatusLabels[gd.status] || gd.status),
        );
        if (gd.diff_stat) {
          const txt = gd.diff_stat.binary ? 'бинарный' : '+' + gd.diff_stat.added + ' / −' + gd.diff_stat.removed;
          row.append(make('span', 'fresh-pill', txt));
        }
        if (gd.source_index) {
          const diffBtn = make('button', 'small', 'Показать diff');
          diffBtn.type = 'button';
          diffBtn.addEventListener('click', () => openFreshGitDiff(item, gd, diffBtn));
          row.append(diffBtn);
        }
        glist.append(row);
      }
      card.append(glist);
    }

    const allowed = list(item.allowed_actions);
    const actions = make('div', 'disk-row-actions');
    const reanchorSlot = make('div');
    if (allowed.includes('confirm')) {
      const btn = make('button', 'small', 'Актуально');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => runFreshAction(
        { action: 'confirm', ref: item.ref, expected_updated_at: item.expected_updated_at },
        'Подтверждено как актуальное',
      ));
      actions.append(btn);
    }
    if (allowed.includes('confirm_reanchor')) {
      const btn = make('button', 'small', 'Актуально + перепривязать Git');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => {
        if (reanchorSlot.childElementCount) {
          reanchorSlot.replaceChildren();
          return;
        }
        const box = make('div', 'fresh-reanchor-box');
        box.append(make('div', 'disk-note', 'Перепривязка зафиксирует текущие чистые байты HEAD и обновит verified_at. Укажите причину:'));
        const inp = document.createElement('input');
        inp.type = 'text';
        inp.maxLength = 300;
        inp.placeholder = 'Причина перепривязки (обязательно)';
        const rowBtns = make('div', 'disk-row-actions');
        const ok = make('button', 'small primary', 'Подтвердить перепривязку');
        ok.type = 'button';
        ok.addEventListener('click', () => {
          const reason = inp.value.trim();
          if (!reason) {
            $('fresh-feedback').textContent = 'Укажите причину перед перепривязкой Git-якоря.';
            inp.focus();
            return;
          }
          runFreshAction(
            { action: 'confirm_reanchor', ref: item.ref, expected_updated_at: item.expected_updated_at, reason },
            'Подтверждено и перепривязано к HEAD',
          );
        });
        const cancel = make('button', 'small', 'Отмена');
        cancel.type = 'button';
        cancel.addEventListener('click', () => reanchorSlot.replaceChildren());
        rowBtns.append(ok, cancel);
        box.append(inp, rowBtns);
        reanchorSlot.replaceChildren(box);
        inp.focus();
      });
      actions.append(btn);
    } else if (hasDeleted) {
      const dis = make('button', 'small', 'Перепривязка недоступна (файл удалён)');
      dis.type = 'button';
      dis.disabled = true;
      actions.append(dis);
    }
    if (allowed.includes('pin')) {
      const btn = make('button', 'small', 'Закрепить (Pinned)');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => runFreshAction(
        { action: 'pin', ref: item.ref, expected_updated_at: item.expected_updated_at },
        'Запись закреплена (Pinned)',
      ));
      actions.append(btn);
    }
    if (allowed.includes('snooze')) {
      const btn = make('button', 'small', 'Отложить 30д');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => runFreshAction(
        { action: 'snooze', ref: item.ref, snooze_days: 30 },
        'Отложено на 30 дней',
      ));
      actions.append(btn);
    }
    if (allowed.includes('archive_hypothesis')) {
      const btn = make('button', 'small', 'Архивировать (superseded)');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => runFreshAction(
        { action: 'archive_hypothesis', ref: item.ref, expected_updated_at: item.expected_updated_at },
        'Гипотеза переведена в superseded',
      ));
      actions.append(btn);
    }
    const chatBtn = make('button', 'small' + ((item.large_diff || hasDeleted) ? ' primary' : ''), 'В сервисный чат');
    chatBtn.type = 'button';
    chatBtn.title = hasDeleted
      ? 'Файл удалён в HEAD — рекомендуем разбор в сервисном чате'
      : item.large_diff
        ? 'Большой diff — рекомендуем разбор в сервисном чате'
        : 'Сформировать промпт Knowledge Auditor для этой записи';
    chatBtn.addEventListener('click', () => copyFreshHandoff([item.ref]));
    actions.append(chatBtn);
    card.append(actions, reanchorSlot);
    host.append(card);
  }
  updateFreshSelectionBar();
}

function renderFreshPolicies(data) {
  const pol = data.policy || {}, eff = pol.effective || {}, defs = eff.defaults || {};
  const canEdit = freshEditing() && !freshBusy;
  $('fresh-policy-fields').disabled = !canEdit;
  $('fresh-rule-fields').disabled = !canEdit;
  $('fresh-pol-code-mode').value = (defs.code_git && defs.code_git.mode) || 'git_only';
  $('fresh-pol-external').value = String((defs.external && defs.external.ttl_days) || 90);
  $('fresh-pol-hypothesis').value = String((defs.hypothesis_quarantine && defs.hypothesis_quarantine.ttl_days) || 14);
  $('fresh-pol-living').value = String((defs.living_confirmed && defs.living_confirmed.ttl_days) || 180);
  $('fresh-pol-mixed').value = eff.mixed_mode || 'git_only';
  $('fresh-pol-threshold').value = String(eff.notify_threshold ?? 5);
  $('fresh-pol-drift-alert').checked = eff.notify_on_decision_git_drift !== false;

  const rulesHost = $('fresh-rules-list');
  rulesHost.replaceChildren();
  const rules = list(pol.rules);
  if (!rules.length) {
    rulesHost.append(make('p', 'index-detail', 'Групповых правил пока нет. Добавьте правило ниже, если нужно переопределить режим по путям или типам.'));
  } else {
    const tbl = document.createElement('table');
    tbl.className = 'fresh-table';
    const head = document.createElement('tr');
    for (const col of ['ID', 'Область', 'Режим', 'Селекторы', 'Приоритет', '']) {
      const th = document.createElement('th');
      th.textContent = col;
      head.append(th);
    }
    tbl.append(head);
    for (const rule of rules) {
      const tr = document.createElement('tr');
      const sel = rule.match || {};
      const selText = [
        list(sel.path_globs).length ? 'пути: ' + sel.path_globs.join(', ') : null,
        list(sel.kinds).length ? 'типы: ' + sel.kinds.join(', ') : null,
        list(sel.source_types).length ? 'источники: ' + sel.source_types.join(', ') : null,
      ].filter(Boolean).join('; ') || 'все';
      const modeTxt = rule.mode + (rule.ttl_days ? ' (' + rule.ttl_days + ' дн.)' : '');
      for (const val of [rule.id, rule.scope === 'project' ? ('проект: ' + rule.project_id) : 'workspace', modeTxt, selText, String(rule.priority || 0)]) {
        const td = document.createElement('td');
        td.textContent = val;
        tr.append(td);
      }
      const actTd = document.createElement('td');
      const del = make('button', 'small', 'Удалить');
      del.type = 'button';
      del.disabled = !canEdit;
      del.addEventListener('click', () => runFreshPolicy(
        { op: 'rule-remove', id: rule.id, expected_updated_at: rule.updated_at }, 'Правило удалено',
      ));
      actTd.append(del);
      tr.append(actTd);
      tbl.append(tr);
    }
    rulesHost.append(tbl);
  }

  const ovHost = $('fresh-overrides-list');
  ovHost.replaceChildren();
  const ovs = list(pol.overrides);
  if (!ovs.length) {
    ovHost.append(make('p', 'index-detail', 'Точечных переопределений (Pinned или отложенных записей) нет.'));
  } else {
    const tbl = document.createElement('table');
    tbl.className = 'fresh-table';
    const head = document.createElement('tr');
    for (const col of ['Запись', 'Режим / отложено', 'Причина', '']) {
      const th = document.createElement('th');
      th.textContent = col;
      head.append(th);
    }
    tbl.append(head);
    for (const ov of ovs) {
      const tr = document.createElement('tr');
      const desc = [ov.mode, ov.ttl_days ? ov.ttl_days + ' дн.' : null, ov.snooze_until ? 'отложено до ' + ov.snooze_until : null].filter(Boolean).join(' · ') || 'override';
      for (const val of [ov.ref, desc, ov.reason || '—']) {
        const td = document.createElement('td');
        td.textContent = val;
        tr.append(td);
      }
      const actTd = document.createElement('td');
      const clr = make('button', 'small', 'Сбросить');
      clr.type = 'button';
      clr.disabled = !canEdit;
      clr.addEventListener('click', () => runFreshAction({ action: 'clear', ref: ov.ref }, 'Переопределение сброшено'));
      actTd.append(clr);
      tr.append(actTd);
      tbl.append(tr);
    }
    ovHost.append(tbl);
  }

  const warnHost = $('fresh-policy-warnings');
  const bad = [...list(data.invalid_policies), ...list(data.unsupported_policies)];
  warnHost.hidden = !bad.length;
  if (bad.length) {
    warnHost.replaceChildren(
      make('h4', '', 'Пропущенные строки политик (' + bad.length + ')'),
      make('p', 'index-detail', 'Некоторые сохранённые политики не прочитались или требуют более новую версию Richi; использованы резервные настройки: ' + bad.map(b => b.key || b.error || 'unknown').join(', ')),
    );
  }
}

function renderFreshness(data) {
  freshData = data;
  const canEdit = freshEditing();
  const access = $('fresh-access');
  access.hidden = canEdit;
  if (!canEdit) {
    access.textContent = 'Карта открыта только для чтения. Можно просматривать очередь и копировать промпт Knowledge Auditor; для проверки Git и 1-клик действий откройте карту через ' + editMapCommand(state.mapStore) + '.';
  }
  $('fresh-check').disabled = !canEdit || freshBusy;
  populateProjectSelect('fresh-project', data.projects, freshProject, 'Все проекты');
  populateProjectSelect('fresh-policy-scope', data.projects, freshProject, 'Весь workspace');
  renderFreshQueue(data);
  renderFreshPolicies(data);
  $('fresh-load-error').hidden = true;
}

async function loadFreshness(force = false) {
  if (!freshStore || mapStoreChanged || freshReading) return;
  const keyVersion = ruleKeyVersion;
  freshReading = true;
  try {
    const q = new URLSearchParams({ page: String(freshPage), limit: '5' });
    if (freshProject) q.set('project', freshProject);
    if (freshGroup && freshGroup !== 'all') q.set('group', freshGroup);
    const data = await readMapData('/api/freshness/status?' + q, freshHeaders());
    if (mapStoreChanged) return;
    if (keyVersion === ruleKeyVersion) renderFreshness(data);
    const stale = !data.last_git_scan || data.last_git_scan.stale_cache;
    if (!freshAutoChecked && !force && stale && freshEditing() && !freshBusy && inPunisher()) {
      freshAutoChecked = true;
      runFreshCheck();
    }
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    $('fresh-load-error').hidden = false;
    $('fresh-load-error').textContent = 'Не удалось загрузить состояние свежести: ' + error.message;
  } finally {
    freshReading = false;
    if (keyVersion !== ruleKeyVersion && !mapStoreChanged) loadFreshness(force);
    else if (freshData) renderFreshQueue(freshData);
  }
}

async function runFreshCheck() {
  if (!freshEditing() || !freshStore || freshBusy) return;
  freshBusy = true;
  freshAutoChecked = true;
  $('fresh-check').disabled = true;
  $('fresh-check').textContent = 'Проверяем…';
  $('fresh-feedback').textContent = '';
  renderFreshProgress({ state: 'running', phase: 'git_checks', done: 0, total: 0 });
  freshProgressTimer = setTimeout(pollFreshProgress, 200);
  try {
    const body = { project: freshProject || null, view_group: freshGroup === 'all' ? null : freshGroup, view_page: freshPage, view_limit: 5 };
    const data = await sendMapChange('/api/freshness/check', body, { 'X-Richi-Freshness-Store': freshStore }, 60000);
    if (mapStoreChanged) return;
    renderFreshness(data);
    $('fresh-feedback').textContent = data.last_git_scan?.partial
      ? 'Проверка завершена (частичный обход по бюджету).' : 'Проверка свежести и Git завершена.';
    globalThis.dispatchEvent?.(new CustomEvent('richi-notifications-source-update'));
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    $('fresh-feedback').textContent = editKeyProblem(error)
      || (error.code === 'busy' ? 'Идёт другая проверка свежести. Повторите позже.' : 'Ошибка проверки: ' + error.message);
  } finally {
    freshBusy = false;
    clearTimeout(freshProgressTimer);
    $('fresh-progress').hidden = true;
    $('fresh-check').textContent = 'Проверить свежесть и Git';
    if (freshData) renderFreshness(freshData);
  }
}

async function runFreshAction(payload, okMessage) {
  if (!freshEditing() || !freshStore || freshBusy) return;
  freshBusy = true;
  $('fresh-feedback').textContent = 'Сохраняем…';
  try {
    const body = { ...payload, view_project: freshProject || null, view_group: freshGroup === 'all' ? null : freshGroup, view_page: freshPage, view_limit: 5 };
    const data = await sendMapChange('/api/freshness/action', body, { 'X-Richi-Freshness-Store': freshStore }, 30000);
    if (mapStoreChanged) return;
    freshSelected.delete(payload.ref);
    renderFreshness(data);
    $('fresh-feedback').textContent = okMessage + '.';
    globalThis.dispatchEvent?.(new CustomEvent('richi-notifications-source-update'));
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    $('fresh-feedback').textContent = editKeyProblem(error)
      || (error.code === 'conflict' ? 'Запись изменилась в другом месте — обновите список и повторите.' : error.message);
  } finally {
    freshBusy = false;
    if (freshData) renderFreshness(freshData);
  }
}

async function runFreshPolicy(payload, okMessage) {
  if (!freshEditing() || !freshStore || freshBusy) return;
  freshBusy = true;
  $('fresh-feedback').textContent = 'Сохраняем политику…';
  try {
    const body = { ...payload, view_project: freshProject || null, view_group: freshGroup === 'all' ? null : freshGroup, view_page: freshPage, view_limit: 5 };
    const data = await sendMapChange('/api/freshness/policy', body, { 'X-Richi-Freshness-Store': freshStore }, 25000);
    if (mapStoreChanged) return;
    renderFreshness(data);
    $('fresh-feedback').textContent = okMessage + '.';
    globalThis.dispatchEvent?.(new CustomEvent('richi-notifications-source-update'));
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    $('fresh-feedback').textContent = editKeyProblem(error) || error.message;
  } finally {
    freshBusy = false;
    if (freshData) renderFreshness(freshData);
  }
}

async function copyFreshHandoff(refs = null) {
  if (!freshStore) return;
  $('fresh-handoff-status').textContent = 'Собираем промпт…';
  try {
    const chosen = refs || (freshSelected.size ? [...freshSelected] : null);
    const body = chosen ? { refs: chosen } : { project: freshProject || null };
    const packet = await sendMapChange('/api/freshness/handoff', body, { 'X-Richi-Freshness-Store': freshStore }, 25000);
    const prompt = packet.prompt || '';
    $('fresh-handoff-prompt').value = prompt;
    $('fresh-handoff-preview').hidden = !prompt;
    if (!prompt) {
      $('fresh-handoff-status').textContent = 'Нет записей для передачи в сервисный чат.';
      return;
    }
    try {
      await navigator.clipboard.writeText(prompt);
      $('fresh-handoff-status').textContent = 'Промпт скопирован (' + packet.count + ' шт.)';
    } catch {
      $('fresh-handoff-preview').open = true;
      $('fresh-handoff-prompt').focus();
      $('fresh-handoff-prompt').select();
      $('fresh-handoff-status').textContent = 'Текст выделен для копирования';
    }
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    $('fresh-handoff-status').textContent = 'Не удалось собрать промпт: ' + error.message;
  }
}

for (const name of ['queue', 'policies', 'structure']) {
  $('fresh-nav-' + name).addEventListener('click', () => showFreshTab(name));
}
for (const key of ['all', 'git_drift', 'ttl_expired', 'hypothesis_quarantine', 'unverified']) {
  $('fresh-filter-' + key).addEventListener('click', () => {
    freshGroup = key;
    freshPage = 1;
    syncFreshUrl();
    loadFreshness();
  });
}
$('fresh-project').addEventListener('change', event => {
  freshProject = event.target.value;
  freshPage = 1;
  freshSelected.clear();
  syncFreshUrl();
  loadFreshness();
});
$('fresh-policy-scope').addEventListener('change', event => {
  freshProject = event.target.value;
  freshPage = 1;
  syncFreshUrl();
  loadFreshness();
});
$('fresh-prev').addEventListener('click', () => {
  if (freshPage > 1) {
    freshPage--;
    syncFreshUrl();
    loadFreshness();
  }
});
$('fresh-next').addEventListener('click', () => {
  freshPage++;
  syncFreshUrl();
  loadFreshness();
});
$('fresh-check').addEventListener('click', () => runFreshCheck());
$('fresh-select-all').addEventListener('change', event => {
  for (const item of list(freshData?.items)) {
    if (event.target.checked) freshSelected.add(item.ref);
    else freshSelected.delete(item.ref);
  }
  if (freshData) renderFreshQueue(freshData);
});
$('fresh-copy-handoff').addEventListener('click', () => copyFreshHandoff());
$('fresh-policy-form').addEventListener('submit', event => {
  event.preventDefault();
  const scope = freshProject ? 'project' : 'workspace';
  runFreshPolicy({
    op: 'set',
    scope,
    project: freshProject || null,
    code_git_mode: $('fresh-pol-code-mode').value,
    external_days: Number($('fresh-pol-external').value),
    hypothesis_days: Number($('fresh-pol-hypothesis').value),
    living_days: Number($('fresh-pol-living').value),
    mixed_mode: $('fresh-pol-mixed').value,
    notify_threshold: Number($('fresh-pol-threshold').value),
    notify_on_decision_git_drift: $('fresh-pol-drift-alert').checked,
  }, 'Политики свежести сохранены');
});
$('fresh-rule-form').addEventListener('submit', event => {
  event.preventDefault();
  const id = $('fresh-rule-id').value.trim();
  const splitCsv = v => v.split(',').map(x => x.trim()).filter(Boolean);
  const paths = splitCsv($('fresh-rule-paths').value);
  const kinds = splitCsv($('fresh-rule-kinds').value);
  const ttlRaw = $('fresh-rule-ttl').value.trim();
  const scope = freshProject ? 'project' : 'workspace';
  runFreshPolicy({
    op: 'rule-add',
    id,
    scope,
    project: freshProject || null,
    mode: $('fresh-rule-mode').value,
    ttl_days: ttlRaw ? Number(ttlRaw) : null,
    path_globs: paths.length ? paths : null,
    kinds: kinds.length ? kinds : null,
    priority: Number($('fresh-rule-priority').value || 0),
    reason: $('fresh-rule-reason').value.trim() || null,
  }, 'Групповое правило сохранено');
  $('fresh-rule-form').reset();
});
