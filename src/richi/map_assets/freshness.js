'use strict';
// Memory & Freshness UI (Punisher conditional TTL, Git drift queue, policies & Knowledge Auditor handoff).
let freshStore = '', freshData = null, freshTab = 'queue', freshGroup = 'all', freshPage = 1;
let freshProject = '', freshPolicyScope = '';
let freshReading = false, freshPendingReload = false, freshPendingForce = false;
let freshBusy = false, freshVersion = 0, freshProgressTimer = 0, freshAutoChecked = false;
const freshSelected = new Set();
const freshClassLabels = {
  code_git: 'Код (Git)',
  external: 'Внешний источник',
  hypothesis_quarantine: 'Карантин гипотез',
  living_confirmed: 'Живое знание',
  link: 'Связь графа',
  artifact: 'Артефакт',
  tracker_task: 'Задача трекера',
  tracker_todo: 'To-do трекера',
  historical: 'История',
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

const SAFE_URL_PROJECT = /^[A-Za-z0-9._:-]{1,100}$/;

function readFreshUrlState() {
  const q = new URLSearchParams(location.search);
  const t = q.get('k_tab'), g = q.get('k_group'), p = Number(q.get('k_page')), pr = q.get('k_project');
  if (['queue', 'policies', 'structure'].includes(t)) freshTab = t;
  if (['all', 'git_drift', 'ttl_expired', 'hypothesis_quarantine', 'unverified'].includes(g)) freshGroup = g;
  if (Number.isInteger(p) && p >= 1 && p <= 10000) freshPage = p;
  if (pr && SAFE_URL_PROJECT.test(pr)) {
    freshProject = pr;
    if (!freshPolicyScope) freshPolicyScope = pr;
  }
}

function syncFreshUrl() {
  if (location.hash !== '#settings/punisher') return;
  const url = new URL(location.href);
  url.searchParams.set('k_tab', freshTab);
  if (freshGroup && freshGroup !== 'all') url.searchParams.set('k_group', freshGroup);
  else url.searchParams.delete('k_group');
  if (freshPage > 1) url.searchParams.set('k_page', String(freshPage));
  else url.searchParams.delete('k_page');
  if (freshProject && SAFE_URL_PROJECT.test(freshProject)) url.searchParams.set('k_project', freshProject);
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
  if (freshStore === health.maintenance_store_key) return;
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

async function openFreshRecordOnMap(item) {
  setMode('map');
  const needsHypToggle = (
    $('hypotheses') && !$('hypotheses').checked
    && (item.knowledge_state === 'hypothesis'
      || (item.family === 'edge' && !state.edgeMap.has(item.ref))
      || (item.family !== 'edge' && !state.nodeMap.has(item.ref)))
  );
  if (needsHypToggle) {
    $('hypotheses').checked = true;
    if (typeof loadGraph === 'function') {
      try { await loadGraph(); } catch {}
    }
  }
  if (item.family === 'edge') {
    const edge = state.edgeMap.get(item.ref);
    if (edge) {
      const ep = (edge.from_ref && state.nodeMap.has(edge.from_ref)) ? edge.from_ref
        : ((edge.to_ref && state.nodeMap.has(edge.to_ref)) ? edge.to_ref : null);
      if (ep) focusNode(ep);
      selectEdge(item.ref);
    }
    return;
  }
  if (state.nodeMap.has(item.ref)) {
    focusNode(item.ref);
    selectNode(item.ref);
  }
}

function canOpenFreshGitDiff(item, gd) {
  if (!gd || !gd.source_index) return false;
  const loaded = state.nodeMap.get(item.ref) || state.edgeMap.get(item.ref);
  const existing = loaded && Array.isArray(loaded.sources) ? loaded.sources[gd.source_index - 1] : null;
  if (existing && (existing.git || (typeof existing.reference === 'string' && /^git:[0-9a-f]{40,64}:.+/.test(existing.reference)))) {
    return true;
  }
  if (gd.source_kind === 'legacy_file') {
    return Boolean(gd.captured_commit && gd.path);
  }
  return Boolean(gd.repo_id && gd.path && gd.captured_commit);
}

function openFreshGitDiff(item, gd, trigger) {
  if (!canOpenFreshGitDiff(item, gd)) {
    $('fresh-feedback').textContent = 'Локальный diff недоступен: привязка к файлу или коммиту не разрешена.';
    return;
  }
  const loaded = state.nodeMap.get(item.ref) || state.edgeMap.get(item.ref);
  const existing = loaded && Array.isArray(loaded.sources) ? loaded.sources[gd.source_index - 1] : null;
  const source = existing || (gd.source_kind === 'legacy_file'
    ? { reference: 'git:' + gd.captured_commit + ':' + gd.path }
    : { git: { repo_id: gd.repo_id, path: gd.path, commit: gd.captured_commit } });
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
  if (!sel) return;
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
  const groupSuffix = freshGroup && freshGroup !== 'all' ? ' (' + (freshBucketLabels[freshGroup] || freshGroup) + ')' : '';
  $('fresh-selected-count').textContent = freshSelected.size
    ? 'Выбрано карточек: ' + freshSelected.size : 'Выбрано: вся текущая очередь' + groupSuffix;
}

function computeScopeEffective(pol, scopeProject) {
  const base = {
    code_git: { mode: 'git_only', ttl_days: null },
    external: { mode: 'calendar', ttl_days: 90 },
    hypothesis_quarantine: { mode: 'calendar', ttl_days: 14 },
    living_confirmed: { mode: 'calendar', ttl_days: 180 },
    mixed_git_and_external: 'git_only',
    notify_threshold: 5,
    notify_on_decision_git_drift: true,
  };
  const applyLayer = layer => {
    if (!layer || typeof layer !== 'object') return;
    const d = layer.defaults || {};
    for (const cls of ['code_git', 'external', 'hypothesis_quarantine', 'living_confirmed']) {
      if (d[cls] && typeof d[cls] === 'object') {
        if (d[cls].mode != null) base[cls].mode = d[cls].mode;
        if ('ttl_days' in d[cls]) base[cls].ttl_days = d[cls].ttl_days;
        if (base[cls].mode === 'git_only' || base[cls].mode === 'pinned') base[cls].ttl_days = null;
      }
    }
    if (layer.mixed_git_and_external != null) base.mixed_git_and_external = layer.mixed_git_and_external;
    if (layer.notify_threshold != null) base.notify_threshold = layer.notify_threshold;
    if (layer.notify_on_decision_git_drift != null) base.notify_on_decision_git_drift = layer.notify_on_decision_git_drift;
  };
  if (pol && pol.workspace_policy) applyLayer(pol.workspace_policy);
  else if (pol && pol.effective && !scopeProject) {
    const eff = pol.effective, d = eff.defaults || {};
    for (const cls of ['code_git', 'external', 'hypothesis_quarantine', 'living_confirmed']) {
      if (d[cls]) base[cls] = { ...base[cls], ...d[cls] };
    }
    if (eff.mixed_git_and_external != null) base.mixed_git_and_external = eff.mixed_git_and_external;
    if (eff.notify_threshold != null) base.notify_threshold = eff.notify_threshold;
    if (eff.notify_on_decision_git_drift != null) base.notify_on_decision_git_drift = eff.notify_on_decision_git_drift;
  }
  const wsSnapshot = JSON.parse(JSON.stringify(base));
  const projPol = scopeProject
    ? ((pol && pol.project_policies && pol.project_policies[scopeProject])
      || (pol && pol.project === scopeProject ? pol.project_policy : null))
    : null;
  if (projPol) applyLayer(projPol);
  return { effective: base, workspaceEffective: wsSnapshot, projectPolicy: projPol, workspacePolicy: pol?.workspace_policy || null };
}

function syncCodeDaysInputState() {
  const daysInput = $('fresh-pol-code-days');
  if (!daysInput) return;
  const mode = $('fresh-pol-code-mode').value;
  const usesCalendar = mode === 'calendar' || mode === 'git_and_calendar';
  daysInput.disabled = !usesCalendar;
  if (!usesCalendar) daysInput.value = '';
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
  if (Number.isInteger(data.page) && data.page >= 1) freshPage = data.page;
  if (freshPage > pages) freshPage = pages;
  syncFreshUrl();
  $('fresh-pager').hidden = total <= limit && freshPage <= 1;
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
    const hasLegacyDrift = Boolean(item.has_legacy_git_drift) || gitRows.some(g => g.source_kind === 'legacy_file' && ['changed', 'deleted'].includes(g.status));
    if (gitRows.length) {
      const glist = make('div', 'fresh-git-list');
      for (const gd of gitRows) {
        const row = make('div', 'fresh-git-row');
        row.append(
          make('code', '', gd.path || ('source #' + gd.source_index)),
          make('span', 'fresh-pill' + (gd.status === 'deleted' ? ' drift' : ''), freshGitStatusLabels[gd.status] || gd.status),
        );
        if (gd.source_kind === 'legacy_file') {
          row.append(make('span', 'fresh-pill warn', 'legacy git:'));
        }
        if (gd.diff_stat) {
          const txt = gd.diff_stat.binary ? 'бинарный' : '+' + gd.diff_stat.added + ' / −' + gd.diff_stat.removed;
          row.append(make('span', 'fresh-pill', txt));
        }
        if (canOpenFreshGitDiff(item, gd)) {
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
    } else if (hasLegacyDrift) {
      const dis = make('button', 'small', 'Перепривязка недоступна (legacy Git-якорь)');
      dis.type = 'button';
      dis.disabled = true;
      dis.title = 'Для legacy git:<commit>:<path> передайте карточку в сервисный чат для замены через sources capture + put';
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
    if (allowed.includes('unpin')) {
      const btn = make('button', 'small', 'Снять Pinned');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => runFreshAction(
        { action: 'unpin', ref: item.ref },
        'Закрепление Pinned снято',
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
    if (allowed.includes('clear_snooze')) {
      const btn = make('button', 'small', 'Сбросить отсрочку');
      btn.type = 'button';
      btn.disabled = !canEdit;
      btn.addEventListener('click', () => runFreshAction(
        { action: 'clear_snooze', ref: item.ref },
        'Отсрочка сброшена',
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
    const chatBtn = make('button', 'small' + ((item.large_diff || hasDeleted || hasLegacyDrift) ? ' primary' : ''), 'В сервисный чат');
    chatBtn.type = 'button';
    chatBtn.title = hasDeleted
      ? 'Файл удалён в HEAD — рекомендуем разбор в сервисном чате'
      : hasLegacyDrift
        ? 'Legacy Git-якорь изменился — рекомендуем замену через сервисный чат'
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
  const pol = data.policy || {};
  const canEdit = freshEditing() && !freshBusy;
  if (freshPolicyScope && !list(data.projects).some(p => p.id === freshPolicyScope)) {
    freshPolicyScope = '';
  }
  populateProjectSelect('fresh-policy-scope', data.projects, freshPolicyScope, 'Весь workspace');
  const { effective: eff, workspaceEffective: wsEff, projectPolicy, workspacePolicy } = computeScopeEffective(pol, freshPolicyScope);

  $('fresh-policy-fields').disabled = !canEdit;
  $('fresh-rule-fields').disabled = !canEdit;
  const codeMode = (eff.code_git && eff.code_git.mode) || 'git_only';
  $('fresh-pol-code-mode').value = codeMode;
  if ($('fresh-pol-code-days')) {
    const codeDays = eff.code_git && eff.code_git.ttl_days;
    $('fresh-pol-code-days').value = (codeMode === 'calendar' || codeMode === 'git_and_calendar') && codeDays != null
      ? String(codeDays) : '';
    const inheritedCodeDays = freshPolicyScope && wsEff.code_git && wsEff.code_git.ttl_days != null
      ? wsEff.code_git.ttl_days
      : (eff.living_confirmed && eff.living_confirmed.ttl_days);
    $('fresh-pol-code-days').placeholder = String(inheritedCodeDays || 180);
    syncCodeDaysInputState();
  }
  $('fresh-pol-external').value = String((eff.external && eff.external.ttl_days) || 90);
  $('fresh-pol-hypothesis').value = String((eff.hypothesis_quarantine && eff.hypothesis_quarantine.ttl_days) || 14);
  $('fresh-pol-living').value = String((eff.living_confirmed && eff.living_confirmed.ttl_days) || 180);
  $('fresh-pol-mixed').value = eff.mixed_git_and_external || 'git_only';
  $('fresh-pol-threshold').value = String(wsEff.notify_threshold ?? 5);
  $('fresh-pol-drift-alert').checked = wsEff.notify_on_decision_git_drift !== false;
  const isProjScope = Boolean(freshPolicyScope);
  $('fresh-pol-threshold').disabled = !canEdit || isProjScope;
  $('fresh-pol-drift-alert').disabled = !canEdit || isProjScope;
  if ($('fresh-policy-reset')) {
    const hasCustom = isProjScope ? Boolean(projectPolicy) : Boolean(workspacePolicy);
    $('fresh-policy-reset').disabled = !canEdit || !hasCustom;
    $('fresh-policy-reset').textContent = isProjScope
      ? 'Сбросить политику проекта к workspace' : 'Сбросить политику workspace';
  }

  const rulesHost = $('fresh-rules-list');
  rulesHost.replaceChildren();
  const rules = list(pol.rules).filter(r => !freshPolicyScope || r.scope === 'workspace' || r.project_id === freshPolicyScope);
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
      const rpol = rule.policy || {};
      const rMode = rpol.mode || rule.mode || '—';
      const rTtl = rpol.ttl_days ?? rule.ttl_days;
      const selText = [
        list(sel.path_globs).length ? 'пути: ' + sel.path_globs.join(', ') : null,
        list(sel.kinds).length ? 'типы: ' + sel.kinds.join(', ') : null,
        list(sel.source_types).length ? 'источники: ' + sel.source_types.join(', ') : null,
        list(sel.arch_node_ids).length ? 'arch-узлы (резерв): ' + sel.arch_node_ids.join(', ') : null,
        list(sel.arch_zones).length ? 'arch-зоны (резерв): ' + sel.arch_zones.join(', ') : null,
      ].filter(Boolean).join('; ') || 'все';
      const modeTxt = rMode + (rTtl ? ' (' + rTtl + ' дн.)' : '');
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
  const ovs = list(pol.overrides).filter(
    ov => !freshPolicyScope || !list(ov.project_ids).length || list(ov.project_ids).includes(freshPolicyScope),
  );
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
  renderFreshQueue(data);
  renderFreshPolicies(data);
  $('fresh-load-error').hidden = true;
}

async function loadFreshness(force = false) {
  if (!freshStore || mapStoreChanged) return;
  if (freshReading) {
    freshPendingReload = true;
    freshPendingForce = freshPendingForce || force;
    return;
  }
  const keyVersion = ruleKeyVersion, reqVersion = freshVersion;
  const reqProject = freshProject, reqGroup = freshGroup, reqPage = freshPage;
  freshReading = true;
  let retry = false, retryForce = false;
  try {
    const q = new URLSearchParams({ page: String(reqPage), limit: '5' });
    if (reqProject) q.set('project', reqProject);
    if (reqGroup && reqGroup !== 'all') q.set('group', reqGroup);
    const data = await readMapData('/api/freshness/status?' + q, freshHeaders());
    if (mapStoreChanged) return;
    const viewMatches = (freshProject === reqProject && freshGroup === reqGroup && freshPage === reqPage);
    if (reqVersion !== freshVersion) {
      if (!viewMatches) freshPendingReload = true;
      return;
    }
    if (keyVersion === ruleKeyVersion) {
      if (viewMatches) renderFreshness(data);
      else freshPendingReload = true;
    }
    const stale = !data.last_git_scan || data.last_git_scan.stale_cache;
    if (viewMatches && !freshAutoChecked && !force && stale && freshEditing() && !freshBusy && inPunisher()) {
      freshAutoChecked = true;
      runFreshCheck();
    }
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    if (reqProject && freshProject === reqProject
        && (error.status === 400 || error.status === 404 || error.code === 'invalid_request' || error.code === 'not_found')) {
      freshProject = '';
      if (freshPolicyScope === reqProject) freshPolicyScope = '';
      freshPage = 1;
      syncFreshUrl();
      freshPendingReload = true;
      return;
    }
    $('fresh-load-error').hidden = false;
    $('fresh-load-error').textContent = 'Не удалось загрузить состояние свежести: ' + error.message;
  } finally {
    freshReading = false;
    if (keyVersion !== ruleKeyVersion && !mapStoreChanged && !freshBusy) {
      freshPendingReload = false;
      retry = true;
      retryForce = freshPendingForce || force;
      freshPendingForce = false;
    } else if (freshPendingReload && !mapStoreChanged && !freshBusy) {
      freshPendingReload = false;
      retry = true;
      retryForce = freshPendingForce;
      freshPendingForce = false;
    } else if (freshData && reqVersion === freshVersion) {
      renderFreshQueue(freshData);
    }
  }
  if (retry) return loadFreshness(retryForce);
}

function syncCachedPunisherReport() {
  if (typeof runPunisher === 'function') {
    try { runPunisher('cached'); } catch {}
  }
  globalThis.dispatchEvent?.(new CustomEvent('richi-notifications-source-update'));
}

async function runFreshCheck() {
  if (!freshEditing() || !freshStore || freshBusy) return;
  freshBusy = true;
  freshVersion++;
  freshAutoChecked = true;
  const reqProject = freshProject, reqGroup = freshGroup, reqPage = freshPage;
  $('fresh-check').disabled = true;
  $('fresh-check').textContent = 'Проверяем…';
  $('fresh-feedback').textContent = '';
  if (freshData) {
    renderFreshQueue(freshData);
    renderFreshPolicies(freshData);
  }
  renderFreshProgress({ state: 'running', phase: 'git_checks', done: 0, total: 0 });
  freshProgressTimer = setTimeout(pollFreshProgress, 200);
  let needReload = false;
  try {
    const body = { project: reqProject || null, view_group: reqGroup === 'all' ? null : reqGroup, view_page: reqPage, view_limit: 5 };
    const data = await sendMapChange('/api/freshness/check', body, { 'X-Richi-Freshness-Store': freshStore }, 60000);
    if (mapStoreChanged) return;
    freshSelected.clear();
    if (freshProject === reqProject && freshGroup === reqGroup && freshPage === reqPage) {
      freshPendingReload = false;
      freshPendingForce = false;
      renderFreshness(data);
    } else {
      needReload = true;
    }
    $('fresh-feedback').textContent = data.last_git_scan?.partial
      ? 'Проверка завершена (частичный обход по бюджету).' : 'Проверка свежести и Git завершена.';
    syncCachedPunisherReport();
  } catch (error) {
    if (error.code === 'store_changed') return reconnectPunisher();
    $('fresh-feedback').textContent = editKeyProblem(error)
      || (error.code === 'busy' ? 'Идёт другая проверка свежести. Повторите позже.' : 'Ошибка проверки: ' + error.message);
  } finally {
    freshBusy = false;
    clearTimeout(freshProgressTimer);
    $('fresh-progress').hidden = true;
    $('fresh-check').textContent = 'Проверить свежесть и Git';
    if ((needReload || freshPendingReload) && !mapStoreChanged) {
      freshPendingReload = false;
      freshPendingForce = false;
      loadFreshness(true);
    } else if (freshData) renderFreshness(freshData);
  }
}

async function runFreshAction(payload, okMessage) {
  if (!freshEditing() || !freshStore || freshBusy) return false;
  freshBusy = true;
  freshVersion++;
  const reqProject = freshProject, reqGroup = freshGroup, reqPage = freshPage;
  let needReload = false;
  $('fresh-check').disabled = true;
  $('fresh-feedback').textContent = 'Сохраняем…';
  if (freshData) {
    renderFreshQueue(freshData);
    renderFreshPolicies(freshData);
  }
  try {
    const body = { ...payload, view_project: reqProject || null, view_group: reqGroup === 'all' ? null : reqGroup, view_page: reqPage, view_limit: 5 };
    const data = await sendMapChange('/api/freshness/action', body, { 'X-Richi-Freshness-Store': freshStore }, 30000);
    if (mapStoreChanged) return false;
    freshSelected.delete(payload.ref);
    if (freshProject === reqProject && freshGroup === reqGroup && freshPage === reqPage) {
      freshPendingReload = false;
      freshPendingForce = false;
      renderFreshness(data);
    } else needReload = true;
    $('fresh-feedback').textContent = okMessage + (data.action_result?.git_unverified ? ' (Git-репозиторий локально недоступен).' : '.');
    syncCachedPunisherReport();
    return true;
  } catch (error) {
    if (error.code === 'store_changed') {
      reconnectPunisher();
      return false;
    }
    $('fresh-feedback').textContent = editKeyProblem(error)
      || (error.code === 'conflict' ? 'Запись изменилась в другом месте — обновите список и повторите.' : error.message);
    return false;
  } finally {
    freshBusy = false;
    if ((needReload || freshPendingReload) && !mapStoreChanged) {
      freshPendingReload = false;
      freshPendingForce = false;
      loadFreshness(true);
    } else if (freshData) renderFreshness(freshData);
  }
}

async function runFreshPolicy(payload, okMessage) {
  if (!freshEditing() || !freshStore || freshBusy) return false;
  freshBusy = true;
  freshVersion++;
  const reqProject = freshProject, reqGroup = freshGroup, reqPage = freshPage;
  let needReload = false;
  $('fresh-check').disabled = true;
  $('fresh-feedback').textContent = 'Сохраняем политику…';
  if (freshData) {
    renderFreshQueue(freshData);
    renderFreshPolicies(freshData);
  }
  try {
    const body = { ...payload, view_project: reqProject || null, view_group: reqGroup === 'all' ? null : reqGroup, view_page: reqPage, view_limit: 5 };
    const data = await sendMapChange('/api/freshness/policy', body, { 'X-Richi-Freshness-Store': freshStore }, 25000);
    if (mapStoreChanged) return false;
    if (freshProject === reqProject && freshGroup === reqGroup && freshPage === reqPage) {
      freshPendingReload = false;
      freshPendingForce = false;
      renderFreshness(data);
    } else needReload = true;
    $('fresh-feedback').textContent = okMessage + '.';
    syncCachedPunisherReport();
    return true;
  } catch (error) {
    if (error.code === 'store_changed') {
      reconnectPunisher();
      return false;
    }
    $('fresh-feedback').textContent = editKeyProblem(error) || error.message;
    return false;
  } finally {
    freshBusy = false;
    if ((needReload || freshPendingReload) && !mapStoreChanged) {
      freshPendingReload = false;
      freshPendingForce = false;
      loadFreshness(true);
    } else if (freshData) renderFreshness(freshData);
  }
}

async function copyFreshHandoff(refs = null) {
  if (!freshStore) return;
  $('fresh-handoff-status').textContent = 'Собираем промпт…';
  try {
    const chosen = refs || (freshSelected.size ? [...freshSelected] : null);
    const body = chosen
      ? { refs: chosen }
      : { project: freshProject || null, group: freshGroup && freshGroup !== 'all' ? freshGroup : null };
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
  freshPolicyScope = event.target.value;
  if (freshData) renderFreshPolicies(freshData);
});
$('fresh-pol-code-mode').addEventListener('change', () => syncCodeDaysInputState());
if ($('fresh-policy-reset')) {
  $('fresh-policy-reset').addEventListener('click', () => {
    const scope = freshPolicyScope ? 'project' : 'workspace';
    runFreshPolicy(
      { op: 'reset', scope, project: freshPolicyScope || null },
      scope === 'project' ? 'Политика проекта сброшена к workspace' : 'Политика workspace сброшена к базовой',
    );
  });
}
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
  const scope = freshPolicyScope ? 'project' : 'workspace';
  const codeMode = $('fresh-pol-code-mode').value;
  const isCodeCalendar = codeMode === 'calendar' || codeMode === 'git_and_calendar';
  const codeDaysRaw = $('fresh-pol-code-days') ? $('fresh-pol-code-days').value.trim() : '';
  const codeDays = isCodeCalendar && codeDaysRaw ? Number(codeDaysRaw) : null;
  const externalDays = Number($('fresh-pol-external').value);
  const hypothesisDays = Number($('fresh-pol-hypothesis').value);
  const livingDays = Number($('fresh-pol-living').value);
  const mixedMode = $('fresh-pol-mixed').value;

  if (scope === 'workspace') {
    runFreshPolicy({
      op: 'set',
      scope: 'workspace',
      project: null,
      code_git_mode: codeMode,
      code_git_days: codeDays,
      clear_code_git_days: Boolean(isCodeCalendar && !codeDaysRaw),
      external_days: externalDays,
      hypothesis_days: hypothesisDays,
      living_days: livingDays,
      mixed_mode: mixedMode,
      notify_threshold: Number($('fresh-pol-threshold').value),
      notify_on_decision_git_drift: $('fresh-pol-drift-alert').checked,
    }, 'Политики свежести workspace сохранены');
    return;
  }

  const { workspaceEffective: wsEff, projectPolicy: projPol } = computeScopeEffective(freshData?.policy || {}, freshPolicyScope);
  const pdefs = (projPol && projPol.defaults) || {};
  const payload = { op: 'set', scope: 'project', project: freshPolicyScope };
  let changedCount = 0;
  if (codeMode !== wsEff.code_git.mode || pdefs.code_git) {
    payload.code_git_mode = codeMode;
    changedCount++;
  }
  if (codeDays != null && (codeDays !== wsEff.code_git.ttl_days || (pdefs.code_git && pdefs.code_git.ttl_days != null))) {
    payload.code_git_days = codeDays;
    changedCount++;
  } else if (isCodeCalendar && !codeDaysRaw && pdefs.code_git && pdefs.code_git.ttl_days != null) {
    payload.clear_code_git_days = true;
    changedCount++;
  }
  if (externalDays !== wsEff.external.ttl_days || pdefs.external) {
    payload.external_days = externalDays;
    changedCount++;
  }
  if (hypothesisDays !== wsEff.hypothesis_quarantine.ttl_days || pdefs.hypothesis_quarantine) {
    payload.hypothesis_days = hypothesisDays;
    changedCount++;
  }
  if (livingDays !== wsEff.living_confirmed.ttl_days || pdefs.living_confirmed) {
    payload.living_days = livingDays;
    changedCount++;
  }
  if (mixedMode !== wsEff.mixed_git_and_external || (projPol && projPol.mixed_git_and_external != null)) {
    payload.mixed_mode = mixedMode;
    changedCount++;
  }
  if (!changedCount) {
    $('fresh-feedback').textContent = 'Все значения совпадают с настройками workspace — проект наследует их автоматически.';
    return;
  }
  runFreshPolicy(payload, 'Политики проекта ' + freshPolicyScope + ' сохранены');
});
$('fresh-rule-form').addEventListener('submit', async event => {
  event.preventDefault();
  const id = $('fresh-rule-id').value.trim();
  const splitCsv = v => v.split(',').map(x => x.trim()).filter(Boolean);
  const paths = splitCsv($('fresh-rule-paths').value);
  const kinds = splitCsv($('fresh-rule-kinds').value);
  const ttlRaw = $('fresh-rule-ttl').value.trim();
  const scope = freshPolicyScope ? 'project' : 'workspace';
  const ok = await runFreshPolicy({
    op: 'rule-add',
    id,
    scope,
    project: freshPolicyScope || null,
    mode: $('fresh-rule-mode').value,
    ttl_days: ttlRaw ? Number(ttlRaw) : null,
    path_globs: paths.length ? paths : null,
    kinds: kinds.length ? kinds : null,
    priority: Number($('fresh-rule-priority').value || 0),
    reason: $('fresh-rule-reason').value.trim() || null,
  }, 'Групповое правило сохранено');
  if (ok) $('fresh-rule-form').reset();
});
