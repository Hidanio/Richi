'use strict';
(function () {
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function copyText(btn, text, idleLabel) {
    if (!navigator.clipboard) return;
    navigator.clipboard.writeText(text).then(function () {
      btn.textContent = 'Скопировано ✓';
      setTimeout(function () { btn.textContent = idleLabel; }, 1500);
    }).catch(function () {});
  }

  const ARCH_DETAILS = {
    agents: {
      title: '1. ИИ-агенты, изоляция Workspaces и хуки сессий (#agents)',
      body: 'Каждый чат в Claude Code, Codex, Cursor или Antigravity имеет свой стабильный ID и явно привязывается к выбранному workspace (richi chat bind). Вы можете параллельно держать открытыми рабочий монорепозиторий и личный проект в соседних окнах — их базы знаний и правила физически изолированы.',
      cmd: 'richi workspace list  ·  richi agents --status  ·  richi chat current --with-rules .',
      href: '/#agents',
      linkText: 'Открыть вкладку «Агенты» ↗'
    },
    graph: {
      title: '2. Граф знаний с карантином гипотез и Git-доказательствами (#map)',
      body: 'Узлы памяти делятся на проверенные (confirmed), карантинные (hypothesis) и заменённые (superseded). При записи через sources capture Richi фиксирует коммит и SHA-256 фрагмента кода, а оптимистичная блокировка expected_updated_at (CAS) не даёт двум параллельным агентам затереть правки друг друга.',
      cmd: 'richi --project-path . sources capture --project <id> --path src/app.py  ·  richi entry get <id>',
      href: '/#map',
      linkText: 'Открыть Граф знаний (#map) ↗'
    },
    search: {
      title: '3. Энциклопедия проектных понятий, Инструменты и двуязычный поиск',
      body: 'Энциклопедия (#encyclopedia) привязывает доменные термины (concept) к конкретным проектам через связь used_in, устраняя путаницу омонимов между сервисами. Поиск recall --also понимает русскую и английскую морфологию, раскрывает соседей по графу и (опционально) использует полностью локальный семантический индекс.',
      cmd: 'richi recall "идемпотентность вебхуков" --also "webhook idempotency" --limit 8',
      href: '/#encyclopedia',
      linkText: 'Открыть Энциклопедию (#encyclopedia) ↗'
    },
    rules: {
      title: '4. Постоянные правила, привязка скиллов и стиль письма (#rules)',
      body: 'Карточки памяти — это свидетельства прошлого, но НЕ приказы. Единственное, чему агент обязан подчиняться как инструкции — ваши правила (#rules), которые автоматически загружаются на старте чата и после /compact, умеют проверять имена веток и назначать нужный скилл (use_skill).',
      cmd: 'richi rules show  ·  richi rules add snake-branches --global --text "Имена веток только в snake_case"',
      href: '/#rules',
      linkText: 'Открыть Правила (#rules) ↗'
    },
    scenarios: {
      title: '5. Бэклог, Канбан-доска и визуальные DAG-сценарии (/board, #scenarios)',
      body: 'Мысли на лету попадают в /tracker, превращаются в задачи на доске /board, а к задаче привязываются многошаговые DAG-сценарии, где шаги делят между собой Richi (память), ИИ-агент (анализ, код, субагенты в чистом контексте) и Человек (шлюзы gate и чек-листы), собираемые из готовых Кубиков.',
      cmd: 'richi tracker add "Обновить API" --outcome "..."  ·  richi scenario run feature-development',
      href: '/#scenarios',
      linkText: 'Открыть витрину Сценариев ↗'
    },
    review: {
      title: '6. Центр ревью, защита от выдуманных багов и Golden Evals',
      body: 'Проверка findings_grounded математически сверяет каждый найденный ревьюером файл и номер строки с реальным Git-деревом, а no_dirty_git гарантирует неизменность файлов. В Центре ревью ложное срабатывание одним кликом запоминается (--remember-pattern), чтобы будущие прогоны не повторяли шум.',
      cmd: 'richi scenario review-hub  ·  richi scenario fork <run_id> --from <step>  ·  richi scenario eval review',
      href: '/#scenarios',
      linkText: 'Открыть Центр ревью в Сценариях ↗'
    },
    hygiene: {
      title: '7. Хранители чистоты: Каратель, Санитар и безопасный cleanup',
      body: 'Richi следит за собственным здоровьем: Каратель (punisher) находит карточки, чьи файлы в Git ушли вперёд; Санитар (sanitizer) мониторит диск и забытые папки экспериментов; а временные git worktree удаляются через cleanup apply строго по токену вашего подтверждения.',
      cmd: 'richi punisher  ·  richi sanitizer status  ·  richi scenario run workspace-hygiene',
      href: '/#scenarios',
      linkText: 'Посмотреть системные сценарии чистки ↗'
    }
  };

  const CONTOURS = [
    {
      tag: '01 · Workspaces & Агенты',
      title: 'Параллельная работа в нескольких агентах без каши в контексте',
      problem: 'Вы открыли рабочий проект в Cursor, а вечером запустили Claude Code в личном репозитории — без изоляции заметки и правила смешиваются.',
      solution: 'Richi разделяет хранилища по именованным workspaces и привязывает конкретный ID чата к нужному workspace.',
      example: '# Привязать текущий чат к рабочему пространству:\nrichi chat bind work-monorepo --with-rules .\n\n# Проверить статус всех агентов на компьютере:\nrichi agents --status',
      href: '/#agents',
      cta: 'Вкладка «Агенты» ↗'
    },
    {
      tag: '02 · Граф и Энциклопедия',
      title: 'Одно слово в двух микросервисах больше не путает модель',
      problem: 'В сервисе оплаты «Slot» — это 24-часовой холд на карте, а в сервисе расписания «Slot» — 15-минутное окно записи.',
      solution: 'В Энциклопедии (#encyclopedia) каждое понятие (concept) связывается ребром used_in со своим проектом, а архитектурные решения привязываются к коммитам Git.',
      example: '# Захватить проверенный фрагмент кода в Git:\nrichi --project-path . sources capture \\\n  --project billing --path src/holds.py\n\n# Посмотреть карточку со всеми источниками:\nrichi entry get decision:billing-hold-slot',
      href: '/#encyclopedia',
      cta: 'Открыть Энциклопедию ↗'
    },
    {
      tag: '03 · Поиск и Аналитика',
      title: 'Спросили по-русски — нашли английский ADR и влияние git diff',
      problem: 'Часть карточек записана на английском, часть на русском, а перед рефакторингом нужно быстро понять, какие инварианты задевает текущий diff.',
      solution: 'recall --also одновременно прогоняет синонимы на двух языках, раскрывает соседей графа, а команда brief собирает сводку по файлам вашей ветки.',
      example: '# Двуязычный поиск с раскрытием связей:\nrichi recall "повторная отправка платежа" \\\n  --also "payment retry idempotency" --limit 8\n\n# Сводка знаний вокруг текущей задачи:\nrichi --project-path . brief "ретраи вебхуков"',
      href: '/#map',
      cta: 'Исследовать на Графе ↗'
    },
    {
      tag: '04 · Правила и Скиллы',
      title: 'Стандарты команды соблюдаются даже после сжатия контекста',
      problem: 'В длинном треде агент забывает про запрет префикса codex/ в ветках, пишет отчёты канцеляритом или добавляет себя в Co-authored-by.',
      solution: 'Постоянные правила (#rules) автоматически перечитываются хуками при старте и после /compact, проверяют ветки и подключают нужный скилл.',
      example: '# Проверить имя ветки перед git checkout -b:\nrichi --project-path . rules check branch-name feat_onboarding\n\n# Посмотреть действующие правила проекта и чата:\nrichi --project-path . rules show',
      href: '/#rules',
      cta: 'Настроить Правила ↗'
    },
    {
      tag: '05 · Доска, Сценарии и Ревью',
      title: 'Многоэтапная разработка и ревью с защитой от выдуманных строк',
      problem: 'Одиночный промпт «сделай фичу и проверь» пропускает регрессии или выдаёт ложные замечания по несуществующим строкам.',
      solution: 'DAG-сценарии разделяют шаги автора и независимого критика в чистых контекстах, проверяют отчёты через findings_grounded и копят память о ложных тревогах.',
      example: '# Запустить полный цикл фичи или ревью архитектуры:\nrichi --project-path . scenario run feature-development \\\n  --input "feature=Экспорт отчётов"\nrichi --project-path . scenario run architecture-review',
      href: '/board',
      cta: 'Открыть Доску /board ↗'
    },
    {
      tag: '06 · Чистка и Самообслуживание',
      title: 'Чистый диск, свежие карточки и безопасное удаление worktree',
      problem: 'После десятков экспериментов на диске копятся временные клоны и старые журналы, а часть ранних карточек устаревает.',
      solution: 'Каратель сверяет карточки с Git, Санитар находит забытые папки экспериментов, а 3 встроенных системных сценария приводят всё в порядок под вашим контролем.',
      example: '# Проверить свежесть знаний и гигиену диска:\nrichi scenario run knowledge-validation\nrichi scenario run knowledge-curation\nrichi scenario run workspace-hygiene',
      href: '/#scenarios',
      cta: 'Полка «Обслуживание Richi» ↗'
    }
  ];

  const ONBOARDING_STEPS_GUIDE = [
    { id: 'check_workspace_memory', num: 1, title: 'Состояние памяти', section: '#hero', hint: 'Richi автоматически проверяет, есть ли уже записи и проекты в вашем workspace.' },
    { id: 'welcome_and_live_radar', num: 2, title: 'Живой радар + этот сайт', section: '#architecture', hint: 'Агент проверяет подключённых агентов, открывает этот мини-сайт и показывает устройство Richi.' },
    { id: 'choose_tour_style', num: 3, title: 'Выбор маршрута', section: '#architecture', hint: 'Выберите в чате: пошаговый интерактив с микро-опытами, быстрая шпаргалка или сразу к настройке!', options: [
      ['interactive_walkthrough', 'Пошаговый интерактив с живыми примерами (рекомендуется)'],
      ['quick_cheatsheet', 'Экспресс-шпаргалка на 1 экран'],
      ['jump_to_practice', 'Сразу перейти к подключению репозитория']
    ] },
    { id: 'tour_memory_and_graph', num: 4, title: 'Акт 1: Память и поиск', section: '#lifecycle', hint: 'Смотрите раздел «Карантин и Git» ниже: агент запускает живой recall и показывает защиту от галлюцинаций.' },
    { id: 'memory_checkpoint', num: 5, title: 'Выбор фокуса Акта 2', section: '#contours', hint: 'Выберите в чате, на чём сделать акцент дальше, или задайте любой вопрос в комментарии!', options: [
      ['focus_scenarios_and_review', 'Сценарии, Кубики и Центр ревью'],
      ['focus_rules_and_backlog', 'Правила, скиллы и Доска задач /board'],
      ['focus_maintenance_and_cleanup', 'Самоочистка: Каратель, Санитар и cleanup'],
      ['skip_to_practice', 'Всё понятно — сразу к практике!']
    ] },
    { id: 'tour_workflows_and_hygiene', num: 6, title: 'Акт 2: Правила и Сценарии', section: '#contours', hint: 'Смотрите 6 карточек контуров ниже: агент разбирает выбранный фокус на вашем реальном workspace.' },
    { id: 'choose_hands_on', num: 7, title: 'Выбор живой миссии', section: '#playground', hint: 'Финальная развилка! Выберите практическое действие (или завершите без изменений):', options: [
      ['mini_quest_and_save_card', 'Мини-квест + зажечь первую confirmed-карточку на графе'],
      ['connect_current_repo', 'Подключить мой Git-репозиторий (project add)'],
      ['create_first_rule_or_task', 'Создать первое правило или задачу на доске'],
      ['connect_agents_and_skills', 'Подключить остальных ИИ-агентов'],
      ['finish_clean', 'Завершить онбординг без записей в базу']
    ] },
    { id: 'execute_hands_on', num: 8, title: 'Стартовая миссия', section: '#playground', hint: 'Агент помогает выполнить выбранное практическое действие шаг за шагом.' },
    { id: 'record_cheatsheet', num: 9, title: 'Первая карточка на графе', section: '#hero', hint: 'Richi сохраняет вашу первую подтверждённую карточку-памятку — откройте /#map, чтобы увидеть её!' }
  ];

  const SHELVES = [
    {
      title: '🧭 Знакомство и старт (onboarding)',
      system: false,
      items: [
        ['onboarding', 'Интерактивный квест по возможностям Richi (работает сразу после установки без Git)'],
        ['project-onboarding', 'Изучение существующего репозитория и сборка первичной базы знаний']
      ]
    },
    {
      title: '🚀 Разработка и релизы (development)',
      system: false,
      items: [
        ['feature-development', 'Полный цикл фичи: контекст → дизайн → код и тесты → независимое ревью → память'],
        ['spec-feature', 'Быстрое согласование спецификации до написания кода'],
        ['pr-ready', 'Контрольная проверка тестов и diff перед открытием PR'],
        ['release-notes', 'Сборка релизных заметок и чек-лист выпуска']
      ]
    },
    {
      title: '🔎 Ревью кода и архитектуры (review)',
      system: false,
      items: [
        ['pre-commit-review', 'Лёгкая самопроверка локального diff за 1–2 минуты'],
        ['review', 'Параллельное многоаспектное ревью PR или ветки'],
        ['deep-review', '7-этапное исследовательское ревью с критиками и дебатами'],
        ['bug-hunt', 'Целенаправленная охота на баги с попыткой опровержения'],
        ['architecture-review', 'Системный аудит границ модулей, связности и рисков масштаба']
      ]
    },
    {
      title: '🧪 Исследования и инциденты (research)',
      system: false,
      items: [
        ['engineering-research', 'Гипотезы, критерии отказа, замеры с cleanup и фиксация решения'],
        ['incident-triage', 'Разбор сбоя и поиск первопричины (RCA) без догадок'],
        ['baseline-check', 'Сравнение текущих метрик с закреплённым эталоном']
      ]
    },
    {
      title: '⚙ Обслуживание самого Richi (system)',
      system: true,
      items: [
        ['knowledge-validation', 'Сверка карточек с текущим кодом и Git через Каратель'],
        ['knowledge-curation', 'Разбор карантина гипотез, склейка дубликатов и гигиена графа'],
        ['workspace-hygiene', 'Очистка старых worktree экспериментов, базы и журналов через Санитар']
      ]
    },
    {
      title: '🧩 Готовые переиспользуемые Кубики (Blocks)',
      system: false,
      items: [
        ['block-context-preflight', 'Входной кубик: сводка памяти + оценка рисков в 1 узел'],
        ['block-human-signoff', 'Финальный кубик: подтверждение человеком + запись confirmed в память']
      ]
    }
  ];

  function initArchInfographic() {
    const detailBox = document.getElementById('arch-detail');
    const nodes = Array.from(document.querySelectorAll('.svg-node[data-arch]'));
    function selectArch(key) {
      const info = ARCH_DETAILS[key] || ARCH_DETAILS.agents;
      nodes.forEach(function (n) {
        n.classList.toggle('is-selected', n.getAttribute('data-arch') === key);
      });
      detailBox.replaceChildren();
      detailBox.append(
        el('h3', '', info.title),
        el('p', '', info.body)
      );
      const cmdRow = el('div', 'ob-cmd-bar');
      cmdRow.append(el('code', '', info.cmd));
      const link = el('a', 'ob-btn small primary', info.linkText);
      link.href = info.href;
      cmdRow.append(link);
      detailBox.append(cmdRow);
    }
    nodes.forEach(function (n) {
      const k = n.getAttribute('data-arch');
      n.addEventListener('click', function () { selectArch(k); });
      n.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') {
          ev.preventDefault();
          selectArch(k);
        }
      });
    });
    selectArch('agents');
  }

  function renderContours() {
    const grid = document.getElementById('contours-grid');
    grid.replaceChildren();
    CONTOURS.forEach(function (c) {
      const card = el('article', 'ob-contour-card');
      const top = el('div', 'ob-contour-top');
      top.append(
        el('span', 'ob-contour-tag', c.tag),
        el('h3', '', c.title),
        el('p', '', 'Проблема: ' + c.problem),
        el('p', '', 'Как решает Richi: ' + c.solution)
      );
      const ex = el('div', 'ob-example-box');
      ex.append(el('div', 'ob-example-title', 'Живой пример'), el('pre', '', c.example));
      const foot = el('div', 'ob-pill-row');
      const a = el('a', 'ob-btn small', c.cta);
      a.href = c.href;
      const cp = el('button', 'ob-btn small', 'Скопировать команды');
      cp.type = 'button';
      cp.addEventListener('click', function () { copyText(cp, c.example, 'Скопировать команды'); });
      foot.append(a, cp);
      card.append(top, ex, foot);
      grid.append(card);
    });
  }

  function initLabs() {
    // Lab 1: Lifecycle simulator
    const lab1 = document.getElementById('lab-lifecycle');
    let st = 'hypothesis';
    function drawLab1() {
      lab1.replaceChildren();
      lab1.append(el('h3', '', 'Лаборатория 1 · Симулятор статуса карточки'));
      const row = el('div', 'ob-pill-row');
      [['hypothesis', '🧪 hypothesis'], ['confirmed', '✓ confirmed'], ['superseded', '↻ superseded']].forEach(function (pair) {
        const b = el('button', 'ob-btn small', pair[1]);
        b.type = 'button';
        b.setAttribute('aria-pressed', String(st === pair[0]));
        b.addEventListener('click', function () { st = pair[0]; drawLab1(); });
        row.append(b);
      });
      const out = el('div', 'ob-example-box');
      if (st === 'hypothesis') {
        out.append(
          el('div', 'ob-example-title', 'В карантине — обычный recall НЕ выдаёт'),
          el('pre', '', '{\n  "id": "decision:webhook-retry",\n  "knowledge_state": "hypothesis",\n  "sources": [],\n  "recall_default_visible": false\n}')
        );
      } else if (st === 'confirmed') {
        out.append(
          el('div', 'ob-example-title', 'Проверено кодом — активно в recall'),
          el('pre', '', '{\n  "id": "decision:webhook-retry",\n  "knowledge_state": "confirmed",\n  "verified_at": "2026-12-06",\n  "sources": [{"path": "src/webhook.py", "commit": "8f3a1c2"}],\n  "recall_default_visible": true\n}')
        );
      } else {
        out.append(
          el('div', 'ob-example-title', 'Заменено версией v2 (история сохранена)'),
          el('pre', '', 'decision:webhook-retry-v2 (confirmed)\n  └── supersedes ──▶ decision:webhook-retry (superseded)\n# Агент видит только актуальную v2, но может прочитать историю!')
        );
      }
      lab1.append(row, out);
    }
    drawLab1();

    // Lab 2: Live branch rule validator
    const lab2 = document.getElementById('lab-branch');
    lab2.append(
      el('h3', '', 'Лаборатория 2 · Тестер правила имени ветки'),
      el('p', '', 'Проверьте, как правило проекта (snake_case без префикса codex/) мгновенно ловит ошибки до создания ветки:')
    );
    const inp = el('input', 'ob-input');
    inp.type = 'text';
    inp.value = 'codex/new-feature';
    inp.spellcheck = false;
    const quickRow = el('div', 'ob-pill-row');
    ['codex/new-feature', 'feature_onboarding_site', 'fix-hyphen-name'].forEach(function (sample) {
      const b = el('button', 'ob-btn small', sample);
      b.type = 'button';
      b.addEventListener('click', function () { inp.value = sample; syncBranch(); });
      quickRow.append(b);
    });
    const verd = el('div', 'ob-verdict');
    function syncBranch() {
      const v = inp.value.trim();
      if (!v) {
        verd.className = 'ob-verdict err';
        verd.textContent = '✕ Укажите имя ветки';
      } else if (v.startsWith('codex/')) {
        verd.className = 'ob-verdict err';
        verd.textContent = '✕ Заблокировано forbid_prefix: префикс codex/ запрещён правилом';
      } else if (!/^[a-z0-9_]+$/.test(v)) {
        verd.className = 'ob-verdict err';
        verd.textContent = '✕ Заблокировано format: используйте строчные буквы, цифры и подчёркивания (_)';
      } else {
        verd.className = 'ob-verdict ok';
        verd.textContent = '✓ Ветка «' + v + '» прошла проверку rules check branch-name!';
      }
    }
    inp.addEventListener('input', syncBranch);
    syncBranch();
    lab2.append(inp, quickRow, verd);

    // Lab 3: Scenario Recommender
    const lab3 = document.getElementById('lab-picker');
    const GOALS = [
      { label: 'Подключить существующий репо', id: 'project-onboarding', why: 'Изучит точки входа, команды сборки/тестов, модули и термины и соберёт стартовую карту знаний.', cmd: 'richi --project-path . scenario run project-onboarding' },
      { label: 'Реализовать новую фичу', id: 'feature-development', why: 'Проведёт от контекста и утверждения дизайна до тестов, независимого ревью diff и обновления памяти.', cmd: 'richi --project-path . scenario run feature-development --input "feature=..."' },
      { label: 'Проверить архитектуру / PR', id: 'architecture-review', why: 'Параллельно проверит границы модулей и риски надёжности с отсевом ложных тревог критиком.', cmd: 'richi --project-path . scenario run architecture-review' },
      { label: 'Проверить гипотезу / бенчмарк', id: 'engineering-research', why: 'Задаст критерии отказа, отследит временные папки через cleanup и запишет взвешенное решение.', cmd: 'richi scenario run engineering-research --input "question=..."' },
      { label: 'Почистить сам Richi', id: 'workspace-hygiene', why: 'Проверит свежесть карточек (knowledge-validation) и безопасно очистит старые worktree и журналы.', cmd: 'richi scenario run workspace-hygiene' }
    ];
    let gIdx = 0;
    function drawLab3() {
      lab3.replaceChildren();
      lab3.append(el('h3', '', 'Лаборатория 3 · Подборщик сценария под задачу'));
      const row = el('div', 'ob-pill-row');
      GOALS.forEach(function (g, idx) {
        const b = el('button', 'ob-btn small', g.label);
        b.type = 'button';
        b.setAttribute('aria-pressed', String(idx === gIdx));
        b.addEventListener('click', function () { gIdx = idx; drawLab3(); });
        row.append(b);
      });
      const cur = GOALS[gIdx];
      const box = el('div', 'ob-example-box');
      box.append(
        el('div', 'ob-example-title', 'Рекомендуемый шаблон: ' + cur.id),
        el('p', '', cur.why),
        el('pre', '', cur.cmd)
      );
      const cp = el('button', 'ob-btn small primary', 'Скопировать команду запуска');
      cp.type = 'button';
      cp.addEventListener('click', function () { copyText(cp, cur.cmd, 'Скопировать команду запуска'); });
      lab3.append(row, box, cp);
    }
    drawLab3();
  }

  function renderShelves() {
    const grid = document.getElementById('shelves-grid');
    grid.replaceChildren();
    SHELVES.forEach(function (sh) {
      const box = el('div', 'ob-shelf-box' + (sh.system ? ' is-system' : ''));
      box.append(el('h4', '', sh.title));
      const list = el('div', 'ob-tpl-list');
      sh.items.forEach(function (pair) {
        const item = el('div', 'ob-tpl-item');
        item.append(el('code', '', pair[0]), el('span', '', pair[1]));
        list.append(item);
      });
      box.append(list);
      grid.append(box);
    });
  }

  function renderCompanion(activeRun, runDetail, storeArgs) {
    const host = document.getElementById('live-run-companion');
    host.replaceChildren();
    const storePrefix = Array.isArray(storeArgs) && storeArgs.length ? (' ' + storeArgs.join(' ')) : '';

    if (!activeRun) {
      host.classList.remove('is-waiting');
      const head = el('div', 'ob-live-head');
      head.append(
        el('span', 'ob-live-badge', '🧭 Готов к запуску с вашим ИИ-агентом'),
        el('span', 'ob-stat-sub', 'Этот мини-сайт автоматически синхронизируется с запущенным сценарием onboarding!')
      );
      const desc = el('p', '', 'Напишите своему ИИ-агенту (Claude Code, Codex, Cursor или Antigravity) фразу ниже — он запустит пошаговый сценарий onboarding, проверит вашу установку и проведёт вас прямо по разделам и инфографике этой страницы:');
      desc.style.margin = '0';
      desc.style.fontSize = '14px';

      const chatPhrase = 'Запусти сценарий onboarding и проведи меня по шагам с пояснениями';
      const cliCmd = 'richi' + storePrefix + ' scenario run onboarding';

      const bar1 = el('div', 'ob-cmd-bar');
      bar1.append(el('code', '', '💬 В чате агента: «' + chatPhrase + '»'));
      const b1 = el('button', 'ob-btn small primary', 'Скопировать для чата');
      b1.type = 'button';
      b1.addEventListener('click', function () { copyText(b1, chatPhrase, 'Скопировать для чата'); });
      bar1.append(b1);

      const bar2 = el('div', 'ob-cmd-bar');
      bar2.append(el('code', '', '$ ' + cliCmd));
      const b2 = el('button', 'ob-btn small', 'Скопировать CLI');
      b2.type = 'button';
      b2.addEventListener('click', function () { copyText(b2, cliCmd, 'Скопировать CLI'); });
      bar2.append(b2);

      host.append(head, desc, bar1, bar2);
      return;
    }

    const stepRows = Array.isArray(runDetail && runDetail.steps) ? runDetail.steps : [];
    const byId = new Map();
    stepRows.forEach(function (r) { byId.set(r.step_id || r.id, r); });

    const isWaiting = activeRun.status === 'waiting';
    host.classList.toggle('is-waiting', isWaiting);

    const head = el('div', 'ob-live-head');
    head.append(
      el('span', 'ob-live-badge', isWaiting ? '⏳ Ждёт вашего выбора в чате' : (activeRun.status === 'done' ? '✓ Квест онбординга завершён' : '● Живой прогон онбординга активен')),
      el('code', 'ob-stat-sub', activeRun.id)
    );
    host.append(head);

    const track = el('div', 'ob-step-track');
    let currentGuide = null;
    ONBOARDING_STEPS_GUIDE.forEach(function (g) {
      const row = byId.get(g.id);
      const st = row ? row.status : 'pending';
      let cls = 'ob-step-chip';
      if (st === 'done') cls += ' st-done';
      else if (st === 'waiting_human' || st === 'waiting') { cls += ' st-waiting'; if (!currentGuide) currentGuide = g; }
      else if (st === 'running' || st === 'claimed') { cls += ' st-active'; if (!currentGuide) currentGuide = g; }
      else if (st === 'skipped') cls += ' st-skipped';
      const chip = el('div', cls);
      chip.append(
        el('span', '', '#' + g.num + (st === 'done' ? ' ✓' : st === 'waiting_human' ? ' ⏳' : st === 'claimed' ? ' ▶' : '')),
        el('span', '', g.title)
      );
      track.append(chip);
    });
    if (!currentGuide) {
      currentGuide = activeRun.status === 'done' ? ONBOARDING_STEPS_GUIDE[ONBOARDING_STEPS_GUIDE.length - 1] : ONBOARDING_STEPS_GUIDE[1];
    }
    host.append(track);

    const curBox = el('div', 'ob-cmd-bar');
    const left = el('div', '');
    left.append(
      el('strong', '', 'Текущий фокус — Шаг #' + currentGuide.num + ' «' + currentGuide.title + '»: '),
      el('span', '', currentGuide.hint)
    );
    const jump = el('a', 'ob-btn small primary', '↓ К инфографике шага');
    jump.href = currentGuide.section;
    curBox.append(left, jump);
    host.append(curBox);

    if (isWaiting && Array.isArray(currentGuide.options)) {
      const optBox = el('div', 'ob-pill-row');
      currentGuide.options.forEach(function (pair) {
        const optKey = pair[0], optLabel = pair[1];
        const b = el('button', 'ob-btn small', optLabel + ' (' + optKey + ')');
        b.type = 'button';
        const ansCmd = 'Ответь на шаг ' + currentGuide.id + ' вариантом ' + optKey;
        b.addEventListener('click', function () { copyText(b, ansCmd, optLabel + ' (' + optKey + ')'); });
        optBox.append(b);
      });
      host.append(optBox);
    }
  }

  let pollTimer = null;
  async function loadLiveState() {
    try {
      const params = new URLSearchParams(window.location.search);
      const requestedRunId = params.get('run') || '';
      const [scnResp, agResp, rulesResp] = await Promise.all([
        fetch('/api/scenarios'),
        fetch('/api/tracker/agents'),
        fetch('/api/rules')
      ]);
      const scn = scnResp.ok ? await scnResp.json() : null;
      const ag = agResp.ok ? await agResp.json() : null;
      const rl = rulesResp.ok ? await rulesResp.json() : null;

      if (scn) {
        document.getElementById('stat-ws').textContent = scn.workspace || 'default';
        document.getElementById('stat-ws-sub').textContent = 'Схема хранилища v' + (scn.schema_version || '?');
        const pCnt = Array.isArray(scn.projects) ? scn.projects.length : 0;
        const rCnt = rl && Array.isArray(rl.rules) ? rl.rules.length : 0;
        document.getElementById('stat-proj-rules').textContent = pCnt + ' пр. · ' + rCnt + ' правил';
        document.getElementById('stat-proj-sub').textContent = pCnt ? 'Готово к работе с кодом' : 'Можно подключить первый Git-репозиторий';
        const uScn = Array.isArray(scn.scenarios) ? scn.scenarios.length : 0;
        const bScn = Array.isArray(scn.builtin_templates) ? scn.builtin_templates.length : 19;
        document.getElementById('stat-scenarios').textContent = bScn + ' шаблонов' + (uScn ? (' + ' + uScn + ' своих') : '');
      }
      if (ag && Array.isArray(ag.agents)) {
        const connected = ag.agents.filter(function (a) { return a.connection === 'configured'; });
        const detected = ag.agents.filter(function (a) { return a.detected; });
        document.getElementById('stat-agents').textContent = connected.length + ' подкл. / ' + detected.length + ' найдено';
        document.getElementById('stat-agents-sub').textContent = connected.length
          ? connected.map(function (a) { return a.name; }).join(', ')
          : 'Подключите через richi setup';
      }

      const runs = scn && Array.isArray(scn.runs) ? scn.runs : [];
      let targetRun = null;
      if (requestedRunId) {
        targetRun = runs.find(function (r) { return r.id === requestedRunId; }) || null;
      }
      if (!targetRun) {
        targetRun = runs.find(function (r) {
          return r.scenario_id === 'onboarding' && (r.status === 'running' || r.status === 'waiting');
        }) || null;
      }

      let runDetail = null;
      if (targetRun) {
        const detResp = await fetch('/api/scenarios/run?id=' + encodeURIComponent(targetRun.id));
        if (detResp.ok) runDetail = await detResp.json();
      }
      const storeArgs = scn && scn.workspace && scn.workspace !== 'default' ? ['--workspace', scn.workspace] : [];
      renderCompanion(targetRun, runDetail, storeArgs);

      if (pollTimer) { clearTimeout(pollTimer); pollTimer = null; }
      if (targetRun && (targetRun.status === 'running' || targetRun.status === 'waiting')) {
        pollTimer = setTimeout(loadLiveState, 3000);
      }
    } catch (_err) {
      renderCompanion(null, null, []);
    }
  }

  initArchInfographic();
  renderContours();
  initLabs();
  renderShelves();
  loadLiveState();
})();
