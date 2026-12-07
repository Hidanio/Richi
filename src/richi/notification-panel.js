/* Shared by the map, project, backlog and board. The server owns episode and read state. */
(() => {
  'use strict';
  const mount = document.querySelector('[data-notification-center]');
  if (!mount) return;
  const text = (ru, en) => document.documentElement.lang === 'en' ? en : ru;
  function element(tag, value, cls) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (value !== undefined) node.textContent = value;
    return node;
  }
  function button(label, key, action, cls) {
    const node = element('button', label, cls);
    node.type = 'button';
    node.dataset.noticeKey = key;
    node.addEventListener('click', action);
    return node;
  }
  const bell = button('', 'bell', () => openPanel('active'), 'notification-bell');
  bell.id = 'notification-bell';
  bell.setAttribute('aria-haspopup', 'dialog');
  bell.setAttribute('aria-controls', 'notification-panel');
  bell.innerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 7-3 9h18c0-2-3-2-3-9ZM9.5 20a3 3 0 0 0 5 0"/></svg>';
  const badge = element('span', '', 'notification-badge');
  badge.setAttribute('aria-hidden', 'true');
  bell.append(badge);
  const hint = button('', 'hint', () => openPanel('storage', hint), 'notification-hint');
  hint.hidden = true;
  hint.setAttribute('aria-haspopup', 'dialog');
  mount.append(hint, bell);

  const dialog = element('dialog', undefined, 'richi-notices');
  dialog.id = 'notification-panel';
  dialog.setAttribute('aria-labelledby', 'notification-title');
  const head = element('div', undefined, 'notice-head');
  const heading = element('h2');
  heading.id = 'notification-title';
  const workspace = element('p', '', 'notice-workspace');
  const headingGroup = element('div');
  headingGroup.append(heading, workspace);
  const close = button('×', 'close', closePanel);
  head.append(headingGroup, close);
  const body = element('div', undefined, 'notice-scroll');
  const status = element('div', '', 'notice-feedback');
  status.setAttribute('role', 'status');
  status.setAttribute('aria-live', 'polite');
  const foot = element('div', undefined, 'notice-footer');
  dialog.append(head, body, status, foot);
  document.body.append(dialog);

  let data = null, view = 'active', itemId = null, opener = bell, error = '', lastChecked = null;
  let controller = null, generation = 0, writing = false, busyReading = false, timer = null;
  let fingerprint = '', message = '', incompatible = null;
  const broadcastKey = 'richi-notifications-read-v1';
  const pollInterval = 15000;

  const sources = {
    schema: () => text('База workspace', 'Workspace database'),
    storage: () => text('Хранилище файлов', 'File storage'),
    punisher: () => text('Память и свежесть', 'Memory & Freshness'),
    sanitizer: () => text('Санитайзер', 'Sanitizer')
  };
  function sourceName(row) { return Object.hasOwn(sources,row.source) ? sources[row.source]() : 'Richi'; }
  function titleFor(row) {
    if (row.action === 'migration') return text('Обновите базу workspace «', 'Update the database for “') + scopeLabel() + text('»', '”');
    if (document.documentElement.lang !== 'en') return row.title;
    return ({update_required:'Update Richi', storage_error:'Workspace storage check failed',
      punisher_findings:'Punisher found items to review', directory_growth:'A directory is growing quickly', disk_alert:'Sanitizer disk alert'})[row.kind] || row.title;
  }
  function messageFor(row) {
    if (document.documentElement.lang !== 'en') return row.message;
    const d = row.details || {};
    switch (row.kind) {
      case 'migration_required':
        if (d.migration_scope === 'task_corrections') return 'Catalog reads and publishing are available. Update the workspace database to correct file links to tasks. ' + (d.schema_version === d.required_schema ? 'The schema number will stay at ' + d.schema_version + '.' : 'Update to schema ' + d.required_schema + '.');
        if (d.can_publish) return 'Current schema: ' + d.schema_version + '. Catalog reads and publishing are available. To run scenarios, update to schema ' + d.required_schema + '.';
        return 'Current schema: ' + d.schema_version + '. ' + (d.catalog_available ? 'The catalog can be read. To publish files, ' :
          'To open the catalog and publish files, ') + 'update to schema ' + d.required_schema + '.';
      case 'update_required': return 'This workspace uses schema ' + d.schema_version + '. This build supports schemas up to ' + d.required_schema + '.';
      case 'storage_error': return d.error || 'Could not verify workspace storage.';
      case 'punisher_findings': return 'Items requiring review: ' + d.actionable_count + '.';
      case 'directory_growth':
      case 'disk_alert': {
        const reasons = d.reasons || [];
        const messages = [];
        if (reasons.includes('low_disk')) messages.push('Free disk space is below the threshold.');
        if (reasons.includes('large_leftovers')) messages.push('Temporary files exceeded the configured limit.');
        if (d.growth?.length) messages.push(d.growth[0].path + ' · ' + growthAmount(d.growth[0]));
        return messages.join(' ') || 'Open the saved disk report.';
      }
      default: return row.message;
    }
  }
  function imageFor(row) {
    if (row.action === 'migration') return 'db';
    if (row.action === 'update') return 'build';
    if (row.action === 'punisher') return 'punisher';
    if (row.action === 'sanitizer') return 'sanitizer';
    return 'error';
  }
  function icon(row) {
    const tile = element('span', undefined, 'notice-mark');
    const picture = element('img');
    picture.alt = '';
    picture.width = picture.height = 24;
    picture.src = '/notification-' + imageFor(row) + '.webp';
    tile.append(picture);
    return tile;
  }
  function storageIssue() {
    return data?.active.find(row => row.source === 'storage') || data?.active.find(row => row.source === 'schema');
  }
  function receiptsAvailable() { return Boolean(data && data.receipts_available !== false); }
  function renderBell() {
    const count = receiptsAvailable() ? data.unread_count : null;
    const failed = error || data?.storage?.state === 'unavailable';
    badge.textContent = failed ? '!' : count > 99 ? '99+' : count || '';
    badge.hidden = !badge.textContent;
    bell.setAttribute('aria-expanded', String(dialog.open));
    const label = text('Уведомления', 'Notifications');
    bell.title = bell.ariaLabel = incompatible ? label + ' · ' + text('Обновите Richi', 'Update Richi')
      : failed ? label + ' · ' + text('Ошибка проверки', 'Check failed')
      : count !== null ? label + ' · ' + text('Непрочитанных: ', 'Unread: ') + count : label;
    const issue = storageIssue();
    hint.hidden = !incompatible && Boolean(error || !issue || issue.read_at || !['migration', 'update'].includes(issue.action));
    if (incompatible) {
      hint.textContent = text('Обновить Richi', 'Update Richi') + (incompatible.workspace ? ' · ' + incompatible.workspace : '');
      hint.title = text('Центру уведомлений нужна новая сборка Richi.', 'The notification center requires a newer Richi build.');
    } else if (!hint.hidden) {
      hint.textContent = (issue.action === 'migration' ? text('Обновить базу', 'Update database')
        : text('Обновить Richi', 'Update Richi')) + ' · ' + (data.workspace || text('локальная база', 'local database'));
      hint.title = messageFor(issue);
    }
  }
  function dateLabel(raw) {
    if (!raw) return '';
    const when = new Date(raw);
    return Number.isNaN(when.valueOf()) ? '' : when.toLocaleString(document.documentElement.lang || 'ru');
  }
  function labelFor(action) {
    return ({
      migration: text('Как обновить базу', 'How to update the database'),
      update: text('Как обновить Richi', 'How to update Richi'),
      punisher: text('Посмотреть сводку', 'View summary'),
      sanitizer: text('Открыть отчёт', 'Open report'),
      retry: text('Посмотреть причину', 'View details')
    })[action] || text('Подробнее', 'View details');
  }
  function card(row, archived) {
    const outer = element('article', undefined, 'notice-card');
    const content = element('div');
    const meta = element('p', '', 'notice-meta');
    if (!archived && receiptsAvailable() && !row.read_at) {
      const dot = element('span', '', 'notice-new');
      dot.setAttribute('aria-hidden', 'true');
      meta.append(dot);
    }
    meta.append(document.createTextNode(sourceName(row)));
    const date = dateLabel(archived ? row.resolved_at : row.created_at);
    if (date) meta.append(document.createTextNode(' · ' + date));
    content.append(meta, element('h3', titleFor(row)), element('p', messageFor(row)));
    if (!archived || row.kind === 'directory_growth') {
      const actions = element('div', undefined, 'notice-actions');
      const label = archived ? text('Посмотреть замеры', 'View measurements') : labelFor(row.action);
      const open = button(label, 'open:' + row.id, () => openItem(row), 'notice-primary');
      actions.append(open);
      if (!archived && receiptsAvailable() && !row.read_at) {
        const read = button(text('Отметить прочитанным', 'Mark as read'), 'read:' + row.id, () => mark([row.id]));
        read.disabled = writing || Boolean(error);
        actions.append(read);
      }
      content.append(actions);
    }
    outer.append(icon(row), content);
    return outer;
  }
  function scopeLabel() { return data?.workspace || text('Локальная база', 'Local database'); }
  function notify(value) { message = value; status.textContent = value; }
  function switchView(next) {
    view = next;
    itemId = null;
    body.scrollTop = 0;
    notify('');
    render();
  }
  function list() {
    const tabs = element('div', undefined, 'notice-tabs');
    tabs.setAttribute('role', 'group');
    tabs.setAttribute('aria-label', text('Разделы уведомлений', 'Notification lists'));
    for (const [tab, label] of [['active', text('Активные', 'Active')], ['history', text('История', 'History')]]) {
      const toggle = button(label + ' · ' + data[tab].length, 'tab:' + tab, () => {
        switchView(tab);
        findControl('tab:' + tab)?.focus();
      });
      toggle.setAttribute('aria-pressed', String(view === tab));
      tabs.append(toggle);
    }
    body.append(tabs);
    const tools = element('div', undefined, 'notice-controls');
    if (view === 'active' && receiptsAvailable()) {
      tools.append(element('span', text('Непрочитанных: ', 'Unread: ') + data.unread_count, 'notice-meta'));
      if (data.unread_count) {
        const ids = data.active.filter(row => !row.read_at).map(row => row.id);
        const all = button(text('Прочитать все', 'Mark all as read'), 'all', () => mark(ids));
        all.disabled = writing || Boolean(error);
        tools.append(all);
      }
    } else if (view === 'history') tools.append(element('span', text('Завершённые события', 'Resolved events'), 'notice-meta'));
    if (tools.childElementCount) body.append(tools);
    const rows = element('div', undefined, 'notice-cards');
    const items = view === 'active' ? [...data.active].sort((a,b) =>
      Number(!['schema','storage'].includes(a.source)) - Number(!['schema','storage'].includes(b.source))) : data.history;
    for (const row of items) rows.append(card(row, view === 'history'));
    if (!data[view].length) rows.append(element('p', view === 'active'
      ? text('Активных уведомлений нет.', 'No active notifications.')
      : text('Завершённых уведомлений пока нет.', 'No resolved notifications yet.')));
    body.append(rows);
  }
  async function copyCommand(pre, trigger) {
    try {
      await navigator.clipboard.writeText(pre.textContent);
      if (trigger.isConnected) notify(text('Скопировано.', 'Copied.'));
    } catch {
      if (!pre.isConnected) return;
      pre.focus();
      const range = document.createRange();
      range.selectNodeContents(pre);
      const selection = getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      notify(text('Текст выделен. Скопируйте его с клавиатуры.', 'Text selected. Copy it using the keyboard.'));
    }
  }
  function commandBlock(host, commands, suffix = '') {
    const pre = element('pre', commands.join('\n'));
    pre.tabIndex = 0;
    pre.dataset.noticeKey = 'command' + suffix;
    const copy = button(commands.length > 1 ? text('Скопировать команды', 'Copy commands')
      : text('Скопировать команду', 'Copy command'), 'copy' + suffix, () => copyCommand(pre, copy));
    const actions = element('div', undefined, 'notice-actions');
    actions.append(copy);
    host.append(pre, actions);
  }
  function updateGuidance(host, checkout, configCommand) {
    if (checkout) host.append(element('p', text('Активный checkout: ', 'Active checkout: ') + checkout));
    host.append(element('p', text('Проверьте выбранный runtime. В режиме разработки обновите активный checkout до совместимой ревизии. Для установленной версии проверьте доступные релизы.',
      'Check the selected runtime. In development mode, update the active checkout to a compatible revision. For an installed release, check for updates.')));
    commandBlock(host, configCommand ? [configCommand, 'richi update check'] : ['richi update check']);
  }
  function storageDetails(host, row) {
    if (row) host.append(element('h3', titleFor(row)), element('p', messageFor(row)));
    const access = data.storage || {};
    const details = row?.details || {};
    if (access.catalog_available && access.has_artifacts === false) {
      host.append(element('p', access.can_publish ? text('Файлов пока нет. Можно сохранить первый файл.', 'There are no files yet. You can publish the first file.')
        : text('Файлов пока нет. Каталог проверен.', 'There are no files yet. The catalog was checked.')));
    } else if (access.catalog_available && access.has_artifacts === true) {
      host.append(element('p', text('В каталоге уже есть опубликованные файлы.', 'This catalog already contains published files.')));
    }
    if (row?.action === 'migration') {
      host.append(element('p', text('До миграции Richi создаст и проверит резервную копию этой базы. Скопируйте шаги до остановки сервера карты и выполняйте их по очереди.',
        'Richi creates and verifies a database backup before migration. Copy these steps before stopping the map server and run them one at a time.')));
      if (Array.isArray(details.commands) && details.commands.length) commandBlock(host, details.commands);
      host.append(element('p', details.migration_scope === 'task_corrections'
        ? text('После запуска карты проверьте, что уведомление о связях с задачами перешло в историю.',
          'After restarting the map, check that the task link notification has moved to history.')
        : access.can_publish
        ? text('После запуска карты проверьте, что уведомление об обновлении базы перешло в историю.',
          'After restarting the map, check that the database update notification has moved to history.')
        : text('После запуска карты вернитесь к этой странице и проверьте доступность файлов.',
          'After restarting the map, return here and check file access again.')));
    } else if (row?.action === 'update' || access.state === 'update_required') {
      updateGuidance(host, details.development_source, access.config_command);
    }
    if (access.catalog_available && access.can_publish) {
      host.append(element('h3', text('Хранилище готово к публикации', 'File storage is ready to publish')),
        element('p', text('Чтение каталога и публикация доступны. Файл появится после отдельной команды публикации в этом workspace.',
          'Catalog reads and publishing are available. Files appear after you publish them in this workspace.')));
      host.append(element('p', text('Для публикации укажите файл и его зарегистрированный проект. Параметры команды:',
        'To publish, choose a file and its registered project. Command options:')));
      commandBlock(host, ['richi help artifact put'], '-publish');
    } else if (access.state === 'uninitialized') {
      host.append(element('p', text('База этого workspace ещё не инициализирована. Проверьте конфигурацию workspace в терминале.',
        'This workspace database has not been initialized. Check the workspace configuration in your terminal.')));
    } else if (!row) {
      host.append(element('p', access.catalog_available ? text('Каталог доступен для чтения. Допуск к публикации пока не подтверждён.',
        'The catalog can be read. Publishing has not been confirmed.')
        : text('Готовность каталога пока не подтверждена.', 'Catalog availability has not been confirmed.')));
    }
    if (access.catalog_available && typeof access.list_command === 'string') {
      host.append(element('p', text('Посмотреть файлы выбранного workspace:', 'List files in this workspace:')));
      commandBlock(host, [access.list_command], '-catalog');
    }
  }
  function diskSize(bytes) {
    const units = ['byte', 'kilobyte', 'megabyte', 'gigabyte', 'terabyte'];
    let scale = 0;
    while (bytes >= 1000 && scale < units.length - 1) { bytes /= 1000; scale++; }
    return new Intl.NumberFormat(document.documentElement.lang || 'ru', {
      style: 'unit', unit: units[scale], maximumFractionDigits: 2
    }).format(bytes);
  }
  function growthAmount(item) {
    const seconds = item.elapsed_seconds;
    const duration = seconds < 60 ? seconds + text(' с', ' s') : Math.round(seconds / 60) + text(' мин', ' min');
    return '+' + diskSize(item.delta_bytes) + text(' за ', ' in ') + duration;
  }
  function sanitizerDetails(host, row) {
    host.append(element('h3', titleFor(row)));
    const d = row.details || {};
    const hasGrowth = row.kind === 'directory_growth' && d.growth?.length;
    if (hasGrowth) {
      for (const item of d.growth) {
        const group = element('div', undefined, 'notice-growth');
        group.append(element('strong', growthAmount(item)), element('p', item.path),
          element('p', diskSize(item.before_bytes) + ' → ' + diskSize(item.after_bytes), 'notice-meta'));
        if (item.checked_at) group.append(element('p', dateLabel(item.checked_at), 'notice-meta'));
        host.append(group);
      }
      const link = element('a', row.resolved_at ? text('Открыть текущие замеры', 'View current measurements')
        : text('Посмотреть, что выросло', 'Review directory growth'), 'notice-link notice-primary');
      link.dataset.noticeKey = 'sanitizer-growth';
      link.href = '/?section=growth#settings/sanitizer';
      link.addEventListener('click', event => {
        if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) closePanel();
      });
      host.append(link);
    } else {
      host.append(element('p', messageFor(row)));
      if (d.checked_at) host.append(element('p', text('Проверено: ', 'Checked: ') + dateLabel(d.checked_at), 'notice-meta'));
    }
    for (const [reason, field, label] of [
      ['low_disk','free_bytes',text('Свободное место', 'Free space')],
      ['low_disk','min_free_bytes',text('Минимум свободного места', 'Minimum free space')],
      ['large_leftovers','known_bytes',text('Размер найденных файлов', 'Size of known files')],
      ['large_leftovers','confirmed_leftover_bytes',text('Последний подтверждённый объём', 'Last confirmed size')],
      ['large_leftovers','leftover_bytes',text('Порог временных файлов', 'Temporary file threshold')]
    ]) {
      if (hasGrowth && !d.reasons?.includes(reason)) continue;
      if (Number.isFinite(d[field])) {
        const size = hasGrowth ? diskSize(d[field]) :
          d[field].toLocaleString(document.documentElement.lang || 'ru') + text(' байт', ' bytes');
        host.append(element('p', label + ' · ' + size, 'notice-meta'));
      }
    }
    if (typeof d.command === 'string' && d.command) {
      if (hasGrowth) {
        const details = element('details');
        details.append(element('summary', text('Команда для терминала', 'Terminal command')));
        commandBlock(details, [d.command]);
        host.append(details);
      } else commandBlock(host, [d.command]);
    }
  }
  function punisherDetails(host, row) {
    const d = row.details || {};
    host.append(element('h3', text('Сводка: Память и свежесть', 'Memory & Freshness summary')));
    host.append(element('p', Number.isInteger(d.actionable_count)
      ? text('Требуют проверки: ', 'Items requiring review: ') + d.actionable_count + '.' : messageFor(row)));
    if (d.freshness_summary && typeof d.freshness_summary === 'object') {
      const fs = d.freshness_summary;
      const parts = [];
      if (fs.should_notify) {
        if (fs.git_drift) parts.push(text('Git-дрейф: ', 'Git drift: ') + fs.git_drift);
        const aging = (fs.stale || 0) + (fs.quarantine_expired || 0);
        if (aging) parts.push(text('истёк TTL / карантин: ', 'TTL / quarantine expired: ') + aging);
      }
      const structural = fs.should_notify
        ? Math.max(0, (fs.structural_actionable || 0) - (fs.unverified_git_drift_overlap || 0))
        : (fs.structural_actionable || 0);
      if (structural) parts.push(text('структура: ', 'structure: ') + structural);
      if (parts.length) host.append(element('p', parts.join(' · ') + '.', 'notice-meta'));
    }
    if (d.checked_at) host.append(element('p', text('Проверено: ', 'Checked: ') + dateLabel(d.checked_at), 'notice-meta'));
    if (typeof d.coverage?.complete === 'boolean') {
      host.append(element('p', d.coverage.complete ? text('Охват проверки: полный.', 'Review coverage: complete.')
        : text('Охват проверки: частичный.', 'Review coverage: partial.'), 'notice-meta'));
    }
    const link = element('a', text('Настройки и новая проверка Punisher', 'Punisher settings and new review'), 'notice-link');
    link.href = '/#settings/punisher';
    link.dataset.noticeKey = 'punisher-settings';
    link.addEventListener('click', event => {
      if (!event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) closePanel();
    });
    host.append(link);
  }
  function item() {
    const row = view === 'storage' ? storageIssue() : data.active.find(n => n.id === itemId);
    const detail = element('div', undefined, 'notice-detail');
    if (view === 'storage' || (row && ['schema','storage'].includes(row.source))) storageDetails(detail, row);
    else if (!row) {
      const archived = data.history.find(n => n.id === itemId);
      if (archived?.kind === 'directory_growth') sanitizerDetails(detail, archived);
      else detail.append(element('h3', (archived && titleFor(archived)) || text('Событие больше не активно', 'This event is no longer active')));
      if (archived?.resolved_at) detail.append(element('p', text('Завершено: ', 'Resolved: ') + dateLabel(archived.resolved_at)));
    } else if (row.action === 'sanitizer') sanitizerDetails(detail, row);
    else if (row.action === 'punisher') punisherDetails(detail, row);
    else detail.append(element('h3', titleFor(row)), element('p', messageFor(row)));
    body.append(detail);
  }
  function findControl(key) { return [...dialog.querySelectorAll('[data-notice-key]')].find(n => n.dataset.noticeKey === key); }
  function render() {
    renderBell();
    if (!dialog.open) return;
    const focused = document.activeElement;
    const key = focused?.dataset.noticeKey;
    const inside = dialog.contains(focused);
    const scroll = body.scrollTop;
    close.ariaLabel = text('Закрыть уведомления', 'Close notifications');
    heading.textContent = view === 'storage' ? text('Файлы workspace', 'Workspace files') : text('Уведомления', 'Notifications');
    const currentScope = data ? scopeLabel() : incompatible?.workspace;
    workspace.textContent = currentScope ? 'Workspace · ' + currentScope : '';
    body.replaceChildren();foot.replaceChildren();
    if (incompatible) {
      const info = element('div', undefined, 'notice-detail');
      info.append(element('h3', text('Обновите Richi', 'Update Richi')),
        element('p', text('Эта сборка карты не поддерживает центр уведомлений. Проверить доступность файлов можно после обновления приложения.',
          'This map build does not support notifications. Update Richi to check file access.')));
      updateGuidance(info, incompatible.runtime?.source, incompatible.configCommand);
      body.append(info);
    } else if (error) {
      const previous = lastChecked ? text(' Последняя успешная проверка: ', ' Last successful check: ') + dateLabel(lastChecked) : '';
      body.append(element('p', error + previous, 'notice-problem'));
    }
    if (data) {
      if (!receiptsAvailable()) {
        body.append(element('p', text('Отметки прочтения недоступны, пока Richi не подтвердит базу workspace.',
          'Read receipts are unavailable until Richi can verify the workspace database.'), 'notice-problem'));
      }
      if (view === 'active' || view === 'history') list(); else item();
      if (data.source_status?.punisher === 'partial') {
        body.append(element('p', text('Последняя проверка Punisher охватила часть записей.',
          'The last Punisher review only covered part of the store.'), 'notice-problem'));
      }
      if (data.source_errors && Object.keys(data.source_errors).length) {
        body.append(element('p', text('Не все источники обновились: ', 'Some sources could not be refreshed: ')
          + Object.keys(data.source_errors).map(k => Object.hasOwn(sources,k) ? sources[k]() : k).join(', '), 'notice-problem'));
      }
      if (view === 'active' || view === 'history') foot.append(button(text('Файлы workspace', 'Workspace files'), 'storage', () => openStorage()));
      else foot.append(button(text('К уведомлениям', 'Back to notifications'), 'back', () => {
        const prior = itemId;
        const tab = data.history.some(row => row.id === prior) ? 'history' : 'active';
        switchView(tab);
        (findControl('open:' + prior) || findControl('tab:' + tab))?.focus();
      }));
    } else if (!error) body.append(element('p', text('Загрузка уведомлений…', 'Loading notifications…')));
    const retry = button(text('Проверить снова', 'Check again'), 'retry', () => refresh(true));
    retry.disabled = writing;
    foot.append(retry);
    status.textContent = writing ? text('Сохраняем отметку прочтения…', 'Saving read state…') : message;
    if (inside && key && !focused.isConnected) {
      const replacement = findControl(key);
      const target = replacement && !replacement.disabled ? replacement : findControl('tab:' + view) || close;
      target.focus({preventScroll:true});
    }
    body.scrollTop = scroll;
  }
  function openPanel(next, trigger = bell) {
    opener = trigger;view = next;itemId = null;notify('');
    if (!dialog.open) dialog.showModal();
    render();body.scrollTop = 0;close.focus();
    if (next === 'storage') acknowledgeStorage();
    refresh();
  }
  function closePanel() {
    dialog.close();renderBell();
    (opener?.isConnected && !opener.hidden ? opener : bell).focus();
  }
  function acknowledgeStorage() {
    const row = storageIssue();
    if (row && receiptsAvailable() && !row.read_at && !error) mark([row.id]);
  }
  function openStorage() {
    switchView('storage');close.focus();acknowledgeStorage();refresh();
  }
  function openItem(row) {
    view = ['schema','storage'].includes(row.source) ? 'storage' : 'item';
    itemId = row.id;notify('');render();body.scrollTop = 0;close.focus();
    if (!row.resolved_at && receiptsAvailable() && !row.read_at && !error) mark([row.id]);
  }
  function accept(snapshot) {
    if (!snapshot || typeof snapshot.store_key !== 'string' || typeof snapshot.read_token !== 'string' ||
      !Array.isArray(snapshot.active) || !Array.isArray(snapshot.history) || (snapshot.receipts_available !== false && !Number.isInteger(snapshot.unread_count))) {
      throw new Error(text('Некорректный ответ сервера уведомлений.', 'Invalid notification server response.'));
    }
    if (data && data.store_key !== snapshot.store_key) { view = 'active';itemId = null;notify(''); }
    const next = JSON.stringify(snapshot);
    const changed = fingerprint !== next || Boolean(error);
    fingerprint = next;data = snapshot;lastChecked = new Date().toISOString();error = '';incompatible = null;
    document.documentElement.setAttribute('data-notifications-ready', '');
    const report = data.active.find(n => n.source === 'punisher');
    document.documentElement.setAttribute('data-notification-punisher', report?.details?.signature || '');
    if (changed) {
      const read = data.active.find(n => n.source === 'sanitizer' && n.read_at);
      const detail = receiptsAvailable() ? {readSanitizerAlert:read?.details?.alert_id || ''} : null;
      window.dispatchEvent(new CustomEvent('richi-notifications-updated', {detail}));
    }
    if (changed) render();
  }
  async function request(url, options, ctrl) {
    const timeout = setTimeout(() => ctrl.abort(), 9000);
    try {
      const response = await fetch(url, {...options, cache:'no-store', credentials:'same-origin', signal:ctrl.signal});
      if (!response.ok) {
        const problem = new Error(text('Сервер уведомлений вернул ошибку ', 'Notification server returned error ') + response.status + '.');
        problem.status = response.status;
        throw problem;
      }
      return await response.json();
    } finally { clearTimeout(timeout); }
  }
  function schedule() {
    clearTimeout(timer);
    if (!document.hidden) timer = setTimeout(refresh, pollInterval);
  }
  async function refresh(manual = false) {
    if (writing || (document.hidden && !manual) || (busyReading && !manual)) return;
    const serial = ++generation;
    controller?.abort();
    const ctrl = controller = new AbortController();
    busyReading = true;clearTimeout(timer);
    try {
      const snapshot = await request('/api/notifications', {}, ctrl);
      if (serial !== generation) return;
      accept(snapshot);
      if (manual) notify(text('Уведомления и доступность файлов проверены.', 'Notifications and file access checked.'));
    } catch (problem) {
      if (serial !== generation) return;
      const hadSnapshot = Boolean(data);
      data = null;fingerprint = '';itemId = null;view = 'active';incompatible = null;message = '';
      if (problem.status === 409) lastChecked = null;
      document.documentElement.removeAttribute('data-notifications-ready');
      document.documentElement.removeAttribute('data-notification-punisher');
      if (hadSnapshot || !error) window.dispatchEvent(new CustomEvent('richi-notifications-updated'));
      error = problem.status === 409 ? text('База workspace изменилась. Откройте карту этого workspace снова.', 'The workspace database changed. Reopen its map.')
        : problem.name === 'AbortError' ? text('Сервер не ответил вовремя.', 'The server did not respond in time.')
        : text('Не удалось обновить уведомления.', 'Could not refresh notifications.');
      render();
      if (problem.status === 404 || problem.status === 405) {
        try {
          const health = await request('/api/health', {}, ctrl);
          if (serial === generation && health?.application === 'project-memory-map' &&
              Array.isArray(health.capabilities) && !health.capabilities.includes('notifications')) {
            const args = health.store_arguments;
            const quote = value => /^[A-Za-z0-9_./:@%+=,-]+$/.test(value) ? value : "'" + value.replaceAll("'", "'\\''") + "'";
            const configCommand = Array.isArray(args) && args.length && args.every(a => typeof a === 'string')
              ? ['richi', ...args, 'config', 'show'].map(quote).join(' ') : '';
            incompatible = {workspace:health.workspace, runtime:health.runtime, configCommand};
            render();
          }
        } catch { /* Without a verified capability list the transport error remains. */ }
      }
    } finally {
      if (serial === generation) { busyReading = false;controller = null;schedule(); }
    }
  }
  async function mark(ids) {
    if (!receiptsAvailable() || writing || error || !ids.length) return false;
    writing = true;
    ++generation;controller?.abort();controller = null;busyReading = false;clearTimeout(timer);
    const scope = data.store_key;
    const ctrl = new AbortController();
    render();
    let reload = false;
    try {
      const snapshot = await request('/api/notifications/read', {method:'POST',
        headers:{'Content-Type':'application/json','X-Richi-Notifications-Token':data.read_token},
        body:JSON.stringify({store_key:scope, ids})}, ctrl);
      if (snapshot.store_key !== scope) throw new Error('Workspace changed');
      accept(snapshot);
      if (!receiptsAvailable()) return false;
      notify(text('Отметка прочтения сохранена.', 'Read state saved.'));
      try { localStorage.setItem(broadcastKey, JSON.stringify([scope,Date.now()])); } catch {}
      return true;
    } catch (problem) {
      reload = true;
      notify(problem.status === 403 || problem.status === 409
        ? text('Контекст обновился. Проверьте workspace и повторите действие.', 'The session changed. Check the workspace and try again.')
        : text('Не удалось подтвердить отметку прочтения. Обновляем состояние.', 'Could not confirm read state. Refreshing.'));
      return false;
    } finally {
      writing = false;render();
      if (reload) await refresh(); else schedule();
    }
  }
  dialog.addEventListener('cancel', event => { event.preventDefault();closePanel(); });
  dialog.addEventListener('keydown', event => {
    if (event.key !== 'Tab' || event.ctrlKey || event.altKey || event.metaKey) return;
    const stops = [...dialog.querySelectorAll('button:enabled, a[href], [tabindex="0"]')].filter(n => n.getClientRects().length);
    if (!stops.length) return;
    const first = stops[0], last = stops[stops.length - 1];
    if (event.shiftKey && document.activeElement === first) { event.preventDefault();last.focus(); }
    else if (!event.shiftKey && document.activeElement === last) { event.preventDefault();first.focus(); }
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(); else clearTimeout(timer); });
  window.addEventListener('focus', () => refresh());
  window.addEventListener('pageshow', () => refresh());
  window.addEventListener('storage', event => {
    if (event.key !== broadcastKey || !event.newValue) return;
    try { if (JSON.parse(event.newValue)[0] === data?.store_key) refresh(); } catch {}
  });
  let pendingViewedEpisode = null;
  window.addEventListener('richi-notifications-source-update', () => refresh());
  window.addEventListener('richi-punisher-viewed', event => {
    if (document.hidden || writing || error || !receiptsAvailable() || location.hash !== '#settings/punisher') return;
    const seen = event.detail;
    if (!seen || data.workspace !== seen.workspace) return;
    const row = data.active.find(n => n.source === 'punisher' && !n.read_at &&
      n.details.signature === seen.signature && n.details.checked_at === seen.checkedAt);
    if (!row || pendingViewedEpisode) return;
    pendingViewedEpisode = row.id;
    queueMicrotask(async () => {
      try {
        if (!document.hidden && location.hash === '#settings/punisher' && receiptsAvailable() &&
            data.active.some(n => n.id === row.id && !n.read_at)) await mark([row.id]);
      } finally { pendingViewedEpisode = null; }
    });
  });
  new MutationObserver(render).observe(document.documentElement,{attributes:true,attributeFilter:['lang']});
  renderBell();refresh();
})();
