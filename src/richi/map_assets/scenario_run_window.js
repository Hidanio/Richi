/* Shared Focused Scenario Run Window (<dialog id="run-dialog">) for /board, /tracker, /project, and /#scenarios. */
(function(){
  'use strict';

  // scenario-run-window-pure: begin.
  function rwShellQuote(v){
    const s=String(v??'');
    if(!s)return "''";
    if(/^[A-Za-z0-9_./:@%+,-]+$/.test(s))return s;
    return "'"+s.replace(/'/g,"'\"'\"'")+"'";
  }

  function sanitizeReturnFromHref(rawHref){
    if(typeof rawHref!=='string')return '';
    const trimmed=rawHref.trim();
    if(!trimmed||trimmed.length>600||/[\x00-\x1f\x7f]/.test(trimmed))return '';
    if(!trimmed.startsWith('/')||trimmed.startsWith('//'))return '';
    let parsed;
    try{parsed=new URL(trimmed,'http://localhost');}catch{return '';}
    if(parsed.origin!=='http://localhost')return '';
    if(!['/board','/tracker','/project'].includes(parsed.pathname))return '';
    parsed.searchParams.delete('run');
    parsed.hash='';
    const qs=parsed.searchParams.toString();
    return parsed.pathname+(qs?'?'+qs:'');
  }

  function describeReturnFromHref(cleanHref,lang='ru'){
    const safe=sanitizeReturnFromHref(cleanHref);
    if(!safe)return '';
    const en=lang==='en';
    const parsed=new URL(safe,'http://localhost');
    const proj=parsed.searchParams.get('project')||'';
    const ref=parsed.searchParams.get('ref')||'';
    const v=parsed.searchParams.get('view')||'';
    if(ref.startsWith('entry:')){
      return en?'← Back to task card':'← Вернуться к карточке задачи';
    }
    if(parsed.pathname==='/board'||v==='board'){
      return (en?'← Back to Board':'← Вернуться к Доске')+(proj?' · '+proj:'');
    }
    if(parsed.pathname==='/project'||v==='overview'||v==='knowledge'){
      return (en?'← Back to Project':'← Вернуться к проекту')+(proj?' · '+proj:'');
    }
    return (en?'← Back to Backlog':'← Вернуться к Бэклогу')+(proj?' · '+proj:'');
  }

  function computeRunStepSegments(steps,runStatus){
    const list=Array.isArray(steps)?steps:[];
    const total=list.length;
    let done=0,waiting=0,failed=0,blocked=0,active=0;
    for(const s of list){
      const st=s?.status||'pending';
      if(st==='done'||st==='skipped')done++;
      else if(st==='waiting_human')waiting++;
      else if(st==='failed')failed++;
      else if(st==='blocked')blocked++;
      else if(st==='claimed'||st==='running'||st==='ready')active++;
    }
    const isBlockedOnly=runStatus==='waiting'&&blocked>0&&waiting===0;
    const pct=n=>total>0?Math.round((n*1000)/total)/10:0;
    return {
      total,
      done,
      waiting,
      failed:failed+blocked,
      blocked,
      active,
      isBlockedOnly,
      displayStatus:isBlockedOnly?'blocked':(runStatus||'running'),
      donePct:pct(done),
      activePct:pct(active),
      waitingPct:pct(waiting),
      failedPct:pct(failed+blocked),
    };
  }

  function buildRunWindowAnswerCmd(runId,stepKey,chosenVal,commentVal,storeArgs,repoPath){
    const parts=['richi'];
    if(Array.isArray(storeArgs)){
      for(const a of storeArgs){if(typeof a==='string'&&a)parts.push(rwShellQuote(a));}
    }
    if(typeof repoPath==='string'&&repoPath.trim()){
      parts.push('--project-path',rwShellQuote(repoPath.trim()));
    }
    parts.push('scenario','answer',rwShellQuote(runId),rwShellQuote(stepKey));
    if(typeof commentVal==='string'&&commentVal.trim()){
      parts.push('--comment='+rwShellQuote(commentVal.trim()));
    }
    const valStr=String(chosenVal??'');
    if(valStr.startsWith('-'))parts.push('--');
    parts.push(rwShellQuote(valStr));
    return parts.join(' ');
  }

  function buildRunWindowChatPhrase(runId,stepKey,chosenVal,commentVal,lang='ru'){
    const c=typeof commentVal==='string'?commentVal.trim():'';
    if(lang==='en'){
      return 'Answer step '+stepKey+' of run '+runId+': '+chosenVal+(c?' ('+c+')':'');
    }
    return 'Ответь на шаг '+stepKey+' запуска '+runId+': '+chosenVal+(c?' ('+c+')':'');
  }
  // scenario-run-window-pure: end.

  const RW_WORDS={
    backBoard:['← Назад к доске','← Back to board'],
    backCard:['← К карточке задачи','← Back to task'],
    backBacklog:['← Назад к списку','← Back to list'],
    backRuns:['← К запускам','← Back to runs'],
    backReview:['← К ревью','← Back to review'],
    backLog:['← К журналу','← Back to log'],
    backScenarios:['← К сценариям','← Back to scenarios'],
    openScenarios:['Сценарии ↗','Scenarios ↗'],
    refresh:['↻ Обновить','↻ Refresh'],
    maximize:['Развернуть / свернуть окно','Maximize / restore window'],
    close:['Закрыть (Esc)','Close (Esc)'],
    loading:['Загружаем шаги, граф и находки запуска…','Loading run steps, graph, and findings…'],
    retry:['Повторить','Retry'],
    eyebrow:['ЗАПУСК СЦЕНАРИЯ','SCENARIO RUN'],
    baseline:['★ Эталон','★ Baseline'],
    stepsDone:['шагов выполнено','steps completed'],
    gateTitle:['⏳ Требуется ваш ответ: ','⏳ Action required: '],
    gateCommentPlaceholder:['Необязательный комментарий к решению…','Optional comment for your decision…'],
    gateCopyChat:['📋 Скопировать ответ для чата','📋 Copy reply for chat'],
    copied:['Скопировано ✓','Copied ✓'],
    cliTitle:['Команда для терминала (CLI)','Terminal command (CLI)'],
    copyCmd:['Скопировать CLI','Copy CLI'],
    failedBanner:['✕ Запуск остановлен на шаге: ','✕ Run stopped at step: '],
    jumpToStep:['Перейти к шагу ↓','Jump to step ↓'],
    tabExec:['Выполнение','Execution'],
    tabFindings:['Находки','Findings'],
    tabLog:['Журнал','Event log'],
    openShort:['откр.','open'],
    mapHeading:['Карта выполнения','Execution map'],
    runResults:['Результаты запуска','Run results'],
    observations:['Проверенные наблюдения','Verified observations'],
    moreObservations:['Остальные наблюдения','More observations'],
    fullOutcome:['Полный вывод','Full outcome'],
    noStepSummary:['Отдельный итог запуска не записан.','No run outcome was recorded.'],
    noArtifacts:['К шагам не приложены артефакты.','No artifacts attached to the steps.'],
    recordedEntry:['Открыть запись в знаниях','Open knowledge record'],
    resultData:['Данные шага','Step data'],
    memoryCards:['Карточки из памяти','Memory records'],currentRecord:['Открыть текущую карточку','Open current record'],
    cardSnapshot:['Карточка на момент шага (JSON)','Record as seen by this step (JSON)'],
    leadSnapshot:['Подсказка на момент шага (JSON)','Lead as seen by this step (JSON)'],
    measuredValues:['Замеры','Measurements'],
    recheckRecord:['Требует перепроверки','Needs rechecking'],
    planningLeads:['Похожие случаи для проверки','Planning leads to verify'],
    fullRecord:['Открыть текущую версию целиком','Open current version in full'],
    historicalLinks:['Ссылки открывают текущие версии. Они могли измениться после даты оценки.','Links open current versions. They may have changed since the evaluation date.'],
    planningCaution:['Сходство по словам. Прежде чем использовать вывод, проверьте полную запись, условия и источники.','Word matches only. Read the full record and verify its scope and sources before using a conclusion.'],
    planningOmitted:['Подсказок за пределами ответа','Planning leads omitted'],
    priorRuns:['Прошлые запуски','Previous runs'],reviewLessons:['Опыт ревью','Review lessons'],
    verifiedOn:['Дата проверки','Verified on'],validDays:['Срок актуальности, дней','Freshness period, days'],
    matchedTerms:['Совпали','Matched terms'],unmatchedTerms:['Не совпали','Unmatched terms'],
    loadData:['Загрузка…','Loading…'],
    stepChanged:['Состояние шага изменилось. Откройте данные ещё раз.','The step changed. Reopen its data.'],
    afterSteps:['После','After'],
    visGraph:['Граф','Graph'],
    visTimeline:['Таймлайн','Timeline'],
    visHide:['Скрыть','Hide'],
    findingsBanner:['Найдены замечания в этом запуске: ','Findings reported in this run: '],
    openFindingsBtn:['Открыть находки →','View findings →'],
    stepsHeading:['Шаги выполнения','Execution steps'],
    fltAll:['Все','All'],
    fltAttention:['Требуют внимания','Needs attention'],
    expandAll:['Развернуть все','Expand all'],
    collapseAll:['Свернуть готовые','Collapse done'],
    noStepsMatch:['Нет шагов под выбранный фильтр.','No steps match this filter.'],
    artifacts:['Артефакты:','Artifacts:'],
    answerLabel:['Ответ: ','Answer: '],
    reasonLabel:['Причина: ','Reason: '],
    attempts:['попыток: ','attempts: '],
    rejections:['отклонений: ','rejections: '],
    chatOwner:['чат: ','chat: '],
    blockStep:['🧩 кубик: ','🧩 block: '],
    blockSummary:['🧩 сводка кубика','🧩 block summary'],
    findingsEmpty:['В этом запуске нет структурированных находок ревью.','No structured review findings in this run.'],
    handoffFix:['📋 Промпт на исправление','📋 Copy fix prompt'],
    verdictBug:['Баг','Bug'],
    verdictNit:['Замечание','Nit'],
    verdictFp:['Ложное (FP)','False positive'],
    verdictFixed:['Исправлено','Fixed'],
    readonlyCliNote:['Режим чтения: скопируйте CLI-команду ниже или откройте карту через richi map.','Read-only mode: copy the CLI command below or open with richi map.'],
    logEmpty:['Событий запуска пока нет.','No run events recorded yet.'],
    logDetails:['Детали JSON','JSON details'],
    logClearBtn:['🧹 Очистить журнал','🧹 Clear log'],
    logCleared:['Журнал прогона очищен ✓','Run log cleared ✓'],
    logClearErr:['Не удалось очистить журнал прогона.','Failed to clear run log.'],
    logActiveProtected:['Активный прогон — очистка после завершения','Active run — clearable once finished'],
    logShowMore:['Показать ещё','Show more'],
    logShowing:['Показано ','Showing '],
    logOf:[' из ',' of '],
    logMoreCliHint:['Показаны последние 100 событий (до 200: richi scenario log --run ','Showing latest 100 events (up to 200: richi scenario log --run '],
    taskZone:['Задача Бэклога','Backlog Task'],
    taskCurrentOpen:['✓ Открыта под этим окном','✓ Open behind this window'],
    taskOpenCard:['↗ К задаче','↗ Open task'],
    taskChangeLink:['🔗 Сменить / отвязать','🔗 Change / unlink'],
    taskAttach:['🔗 Привязать к задаче','🔗 Link to task'],
    taskUnlinked:['Прогон не привязан к задаче Бэклога.','Run is not linked to a Backlog task.'],
    taskSiblings:['Все прогоны задачи','Task runs'],
    passportZone:['Паспорт прогона','Run Passport'],
    fldRunId:['ID запуска','Run ID'],
    fldRev:['Ревизия','Revision'],
    fldScope:['Область','Scope'],
    fldAgent:['Агент','Agent'],
    fldUpdated:['Обновлён','Updated'],
    scopeBuiltin:['Встроенный шаблон','Built-in template'],
    scopeGlobal:['Глобальный','Global'],
    scopeProject:['Проект: ','Project: '],
    graphNodeLink:['Узел артефактов на карте ↗','Provenance node on map ↗'],
    inputsZone:['Входные параметры','Run Inputs'],
    st_running:['Выполняется','Running'],
    st_waiting:['Ждёт ответа','Waiting'],
    st_waiting_human:['Ждёт ответа','Waiting for human'],
    st_paused:['На паузе','Paused'],
    st_done:['Завершён','Done'],
    st_skipped:['Пропущен','Skipped'],
    st_failed:['Ошибка','Failed'],
    st_cancelled:['Отменён','Cancelled'],
    st_blocked:['Заблокирован','Blocked'],
    st_claimed:['В работе','Claimed'],
    st_ready:['Готов','Ready'],
    st_pending:['Ожидает','Pending'],
    role_richi:['Система Richi','Richi runtime'],
    role_agent:['ИИ-агент','AI agent'],
    role_human:['Человек','Human'],
    storageBadge:['🗄 Хранилище','🗄 Storage'],
    linkModalTitle:['Привязка прогона к задаче','Link run to Backlog task'],
    linkTabExisting:['Выбрать существующую','Choose existing'],
    linkTabNew:['Создать новую задачу','Create new task'],
    linkSearchPlaceholder:['Поиск задачи по названию или ID…','Search task by title or ID…'],
    linkNewTitle:['Название задачи','Task title'],
    linkNewOutcome:['Ожидаемый результат','Expected outcome'],
    linkProject:['Проект','Project'],
    linkSave:['Привязать','Link task'],
    linkCreateAndSave:['Создать и привязать','Create & link'],
    linkUnlink:['Отвязать от задачи','Unlink task'],
    linkCancel:['Отмена','Cancel'],
    linkNoTasks:['Подходящих задач не найдено — переключитесь на создание новой.','No matching tasks — switch to Create new task.'],
  };

  const EDIT_SECRET_KEY='richi-map-edit-secret';
  const EDIT_HEADER='X-Richi-Map-Secret';

  const rwState={
    open:false,
    runId:'',
    lang:'ru',
    surface:'scenarios', // 'tracker' | 'scenarios'
    returnLabel:'',
    returnHref:'',
    openerEl:null,
    onMutate:null,
    mutated:false,
    maximized:false,
    activeTab:'exec', // 'exec' | 'findings' | 'log'
    logLimit:25,
    logNotice:'',
    visMode:'graph', // 'graph' | 'timeline' | 'hide'
    stepFilter:'all', // 'all' | 'attention'
    expandAllDone:false,
    focusedStepId:'',
    openSteps:new Set(),
    gateDrafts:new Map(), // (runId + '::' + stepKey) -> {chosen, comment}
    cliPreviewText:'',
    loading:false,
    error:'',
    payload:null,
    requestSeq:0,
    controller:null,
    pollTimer:null,
    storeArgs:null,
    siblingIds:[],
    siblingSource:'task', // 'caller' | 'task'
  };

  let healthPromise=null;

  function wt(key){
    const pair=RW_WORDS[key];
    if(!pair)return key;
    return pair[rwState.lang==='en'?1:0]||pair[0];
  }

  function el(tag,cls,txt){
    const node=document.createElement(tag);
    if(cls)node.className=cls;
    if(txt!==undefined&&txt!==null)node.textContent=String(txt);
    return node;
  }

  function editSecret(){
    try{return sessionStorage.getItem(EDIT_SECRET_KEY)||'';}catch{return '';}
  }

  function clearExpiredEditSecret(){
    try{sessionStorage.removeItem(EDIT_SECRET_KEY);}catch{}
    if(typeof window.richiClearExpiredEditSecret==='function'){
      window.richiClearExpiredEditSecret();
    }
  }

  function isMapPage(){
    return Boolean(document.getElementById('scenarios-panel'));
  }

  async function ensureStoreArgs(){
    if(Array.isArray(rwState.storeArgs))return rwState.storeArgs;
    if(typeof window.richiMapStoreArgs==='function'){
      const got=window.richiMapStoreArgs();
      if(Array.isArray(got)){rwState.storeArgs=got;return got;}
    }
    if(!healthPromise){
      healthPromise=fetch('/api/health',{cache:'no-store'})
        .then(r=>r.ok?r.json():null)
        .then(h=>Array.isArray(h?.store_arguments)?h.store_arguments:[])
        .catch(()=>[]);
    }
    rwState.storeArgs=await healthPromise;
    return rwState.storeArgs;
  }

  function fmtTime(iso){
    if(!iso)return '';
    const d=new Date(iso);
    if(Number.isNaN(d.valueOf()))return String(iso);
    return d.toLocaleString(rwState.lang==='en'?'en':'ru',{dateStyle:'medium',timeStyle:'short'});
  }

  function currentTrackerRelativeUrl(){
    const u=new URL(location.href);
    u.searchParams.delete('run');
    u.hash='';
    return u.pathname+(u.searchParams.toString()?'?'+u.searchParams.toString():'');
  }

  function computeDefaultReturnLabel(){
    if(isMapPage()){
      const sub=window.richiCurrentScenarioSubtab?window.richiCurrentScenarioSubtab():'runs';
      if(sub==='review')return wt('backReview');
      if(sub==='log')return wt('backLog');
      if(sub==='definitions'||sub==='blocks')return wt('backScenarios');
      return wt('backRuns');
    }
    const u=new URL(location.href);
    if(u.searchParams.get('ref'))return wt('backCard');
    if(u.pathname==='/board'||u.searchParams.get('view')==='board')return wt('backBoard');
    return wt('backBacklog');
  }

  function syncUrlWithRun(runId,mode='push'){
    if(mode==='none')return;
    if(isMapPage()){
      if(!runId&&!location.hash.startsWith('#scenarios'))return;
      const baseHash=location.hash.startsWith('#scenarios')?location.hash.split('?')[0]:'#scenarios';
      const rawQ=location.hash.includes('?')?location.hash.slice(location.hash.indexOf('?')+1):'';
      const hp=new URLSearchParams(rawQ);
      if(runId)hp.set('run',runId);
      else hp.delete('run');
      const nextHash=baseHash+(hp.toString()?'?'+hp.toString():'');
      if(nextHash===location.hash)return;
      if(mode==='push'){
        history.pushState(Object.assign({},history.state||{},{richiRunModal:true}),'',nextHash);
      }else{
        const nextState=Object.assign({},history.state||{});
        if(!runId)delete nextState.richiRunModal;
        history.replaceState(Object.keys(nextState).length?nextState:null,'',nextHash);
      }
    }else{
      const u=new URL(location.href);
      if(runId)u.searchParams.set('run',runId);
      else u.searchParams.delete('run');
      window.__richiActiveRunParam=runId||'';
      if(u.href===location.href)return;
      if(mode==='push'){
        history.pushState(Object.assign({},history.state||{},{richiRunModal:true}),'',u);
      }else{
        const nextState=Object.assign({},history.state||{});
        if(!runId)delete nextState.richiRunModal;
        history.replaceState(Object.keys(nextState).length?nextState:null,'',u);
      }
    }
  }

  function stopPolling(){
    if(rwState.pollTimer){clearInterval(rwState.pollTimer);rwState.pollTimer=null;}
  }

  function startPollingIfActive(){
    stopPolling();
    const st=rwState.payload?.run?.status;
    if(!rwState.open||!['running','waiting','paused'].includes(st))return;
    rwState.pollTimer=setInterval(()=>{
      if(!rwState.open||document.hidden||!rwState.runId)return;
      fetchRunPayload(rwState.runId,{quiet:true});
    },4000);
  }

  function ensureDialog(){
    let dlg=document.getElementById('run-dialog');
    if(!dlg){
      dlg=el('dialog','run-dialog');
      dlg.id='run-dialog';
      dlg.setAttribute('aria-labelledby','run-dialog-title');
      document.body.append(dlg);
    }
    if(!dlg.dataset.rwBound){
      dlg.dataset.rwBound='1';
      dlg.addEventListener('cancel',e=>{
        if(e.target!==dlg)return;
        e.preventDefault();
        closeScenarioRunWindow();
      });
      dlg.addEventListener('click',e=>{
        if(e.target===dlg)closeScenarioRunWindow();
      });
      dlg.addEventListener('keydown',e=>{
        if(e.altKey&&(e.key==='ArrowLeft'||e.key==='ArrowRight')&&rwState.siblingIds.length>1){
          const idx=rwState.siblingIds.indexOf(rwState.runId);
          if(idx>=0){
            const nextIdx=e.key==='ArrowLeft'?(idx-1+rwState.siblingIds.length)%rwState.siblingIds.length:(idx+1)%rwState.siblingIds.length;
            e.preventDefault();
            switchToSiblingRun(rwState.siblingIds[nextIdx]);
          }
        }
      });
    }
    return dlg;
  }

  function closeScenarioRunWindow(opts={}){
    const dlg=document.getElementById('run-dialog');
    stopPolling();
    if(rwState.controller){rwState.controller.abort();rwState.controller=null;}
    const wasOpen=rwState.open||Boolean(dlg?.open);
    rwState.open=false;
    rwState.runId='';
    if(dlg?.open)dlg.close();
    if(!opts.fromHistory&&wasOpen){
      if(!opts.replaceUrl&&history.state&&history.state.richiRunModal){
        window.__richiActiveRunParam='';
        history.back();
      }else{
        syncUrlWithRun('','replace');
      }
    }
    const opener=rwState.openerEl;
    rwState.openerEl=null;
    if(!opts.skipFocus&&opener&&typeof opener.focus==='function'&&document.contains(opener)){
      try{opener.focus({preventScroll:true});}catch{}
    }
    if(rwState.mutated&&typeof rwState.onMutate==='function'){
      const cb=rwState.onMutate;
      rwState.mutated=false;
      cb();
    }
  }

  function switchToSiblingRun(nextRunId){
    if(!nextRunId||nextRunId===rwState.runId)return;
    rwState.runId=nextRunId;
    rwState.payload=null;
    rwState.error='';
    rwState.focusedStepId='';
    rwState.openSteps.clear();
    rwState.cliPreviewText='';
    rwState.logLimit=25;
    rwState.logNotice='';
    syncUrlWithRun(nextRunId,'replace');
    fetchRunPayload(nextRunId,{quiet:false});
  }

  function payloadSignature(data){
    if(!data||!data.run)return '';
    const r=data.run;
    const fSig=(r.findings||[]).map(f=>[f.finding_id,f.verdict||'',f.resolution||''].join(':')).join('|');
    return [r.run_id,r.revision,r.status,r.is_baseline?'1':'0',r.user_task_id||'',(r.sibling_runs||[]).length,(data.log||[]).length,data.log_total||0,data.log_more?'1':'0',fSig].join('#');
  }

  async function fetchRunPayload(runId,{quiet=false}={}){
    if(!runId)return;
    if(!quiet&&rwState.controller)rwState.controller.abort();
    const seq=++rwState.requestSeq;
    if(!quiet){
      rwState.loading=true;
      rwState.error='';
      renderRunWindow();
    }
    const ctrl=new AbortController();
    const timer=setTimeout(()=>ctrl.abort(),20000);
    if(!quiet)rwState.controller=ctrl;
    try{
      await ensureStoreArgs();
      const resp=await fetch('/api/scenarios/run?id='+encodeURIComponent(runId),{cache:'no-store',signal:ctrl.signal});
      let body=null;try{body=await resp.json();}catch{body=null;}
      if(!resp.ok)throw new Error(body?.error||('HTTP '+resp.status));
      if(!body||!body.run)throw new Error('Unexpected response');
      if(seq!==rwState.requestSeq||rwState.runId!==runId)return;
      const prevSig=payloadSignature(rwState.payload);
      const nextSig=payloadSignature(body);
      rwState.payload=body;
      rwState.loading=false;
      rwState.error='';
      const sibs=Array.isArray(body.run.sibling_runs)?body.run.sibling_runs.map(s=>s.run_id).filter(Boolean):[];
      if(rwState.siblingSource==='task'){
        rwState.siblingIds=sibs.length>1?sibs:[];
      }
      if(typeof window.richiSyncLoadedRunDetail==='function'){
        window.richiSyncLoadedRunDetail(runId,body);
      }
      if(!quiet||prevSig!==nextSig){
        renderRunWindow({preserveScroll:quiet});
      }
      startPollingIfActive();
    }catch(err){
      if(err?.name==='AbortError'&&seq!==rwState.requestSeq)return;
      if(seq!==rwState.requestSeq)return;
      if(!quiet){
        rwState.loading=false;
        rwState.error=err?.name==='AbortError'?'Timeout (20s)':(err?.message||'Failed to load run');
        renderRunWindow();
      }
    }finally{
      clearTimeout(timer);
      if(rwState.controller===ctrl)rwState.controller=null;
    }
  }

  function renderBlueprintGraph(r){
    const defSteps=Array.isArray(r.definition_steps)&&r.definition_steps.length
      ?r.definition_steps
      :[...new Map((r.steps||[]).map(s=>[s.id,{id:s.id,title:s.title||s.id,type:s.type,needs:[]}])).values()];
    if(!defSteps.length)return null;
    const index=new Map(defSteps.map((step,i)=>[step.id,i]));
    const edges=[];
    for(const [to,step] of defSteps.entries()){
      for(const dependency of step.needs||[]){
        const from=index.get(dependency);
        if(from!==undefined&&from!==to)edges.push({from,to});
      }
    }
    const byStepId=new Map();
    for(const rs of (r.steps||[])){
      if(!byStepId.has(rs.id))byStepId.set(rs.id,[]);
      byStepId.get(rs.id).push(rs);
    }
    const rank={failed:6,blocked:5,waiting_human:4,claimed:3,running:3,ready:2,done:1,skipped:0,pending:-1};
    const aggStatus=rows=>{
      if(!rows.length)return 'pending';
      return rows.reduce((best,cur)=>(rank[cur.status]??-1)>(rank[best]??-1)?cur.status:best,rows[0].status);
    };

    const viewport=el('div','rw-graph-viewport');
    const surface=el('div','rw-dependencies');
    const laneEnds=[];
    edges.sort((a,b)=>Math.min(a.from,a.to)-Math.min(b.from,b.to));
    for(const {from,to} of edges){
      const start=Math.min(from,to),end=Math.max(from,to);
      let lane=laneEnds.findIndex(last=>last<=start);
      if(lane===-1)lane=laneEnds.length;
      laneEnds[lane]=end;
      const edge=el('span','rw-dependency'+(to<from?' is-up':''));
      edge.style.gridRow=(2*start+2)+' / '+(2*end+2);
      edge.style.marginLeft=(lane*9)+'px';
      edge.setAttribute('aria-hidden','true');
      surface.append(edge);
    }
    const gutter=laneEnds.length?laneEnds.length*9+12:0;
    surface.style.gridTemplateColumns=gutter+'px minmax(12em,1fr)';

    defSteps.forEach((ds,idx)=>{
      const rows=byStepId.get(ds.id)||[],st=aggStatus(rows);
      const node=el('button','scn-run-node st-'+st+(rwState.focusedStepId===ds.id?' is-focused':''));
      node.type='button';
      node.style.gridRow=(2*idx+1)+' / span 2';
      const num=el('span','scn-node-num','#'+(idx+1));
      const stTxt=rows.length>1
        ?(rows.filter(x=>x.status==='done'||x.status==='skipped').length+'/'+rows.length)
        :wt('st_'+st);
      const label=el('span','scn-node-title',rows[0]?.title||ds.title||ds.id);
      node.append(num,label,el('span','run-pill scn-status st-'+st,stTxt));
      const parents=(ds.needs||[]).filter(id=>index.has(id)).map(id=>'#'+(index.get(id)+1));
      if(parents.length)label.append(el('small','rw-dep-label',wt('afterSteps')+' '+parents.join(', ')));
      node.addEventListener('click',()=>{
        rwState.focusedStepId=ds.id;
        rwState.openSteps.add(ds.id);
        if(rwState.stepFilter==='attention'&&!['waiting_human','failed','blocked','claimed'].includes(st)){
          rwState.stepFilter='all';
        }
        renderRunWindow({preserveScroll:true});
        requestAnimationFrame(()=>{
          const dlg=document.getElementById('run-dialog');
          const target=dlg?[...dlg.querySelectorAll('[data-step-id]')].find(x=>x.dataset.stepId===ds.id):null;
          if(target){
            target.open=true;
            target.scrollIntoView({behavior:'smooth',block:'nearest'});
          }
        });
      });
      surface.append(node);
    });
    viewport.append(surface);
    return viewport;
  }

  function renderTimeline(r){
    const steps=Array.isArray(r.steps)?r.steps:[];
    const times=[];
    for(const s of steps){
      const a=s.started_at?Date.parse(s.started_at):NaN;
      const b=s.finished_at?Date.parse(s.finished_at):(['claimed','waiting_human'].includes(s.status)?Date.now():NaN);
      if(Number.isFinite(a))times.push(a);
      if(Number.isFinite(b))times.push(b);
    }
    const minT=times.length?Math.min(...times):0;
    const maxT=times.length?Math.max(...times):0;
    const span=Math.max(1000,maxT-minT);
    const fmtDur=ms=>{
      if(!Number.isFinite(ms)||ms<0)return '—';
      if(ms<1000)return Math.round(ms)+(rwState.lang==='en'?' ms':' мс');
      const sec=Math.round(ms/1000);
      if(sec<60)return sec+(rwState.lang==='en'?' s':' с');
      return Math.floor(sec/60)+(rwState.lang==='en'?'m ':'м ')+(sec%60)+(rwState.lang==='en'?'s':'с');
    };
    const box=el('div','scn-timeline');
    for(const s of steps){
      const row=el('div','scn-tl-row');
      const lbl=el('div','scn-tl-label');
      const tStr=String(s.title||s.key);
      lbl.append(el('span','',tStr));
      lbl.title=s.key||'';
      if(s.matrix&&Object.keys(s.matrix).length)lbl.append(el('small','rw-dep-label',s.key));
      const track=el('div','scn-tl-track');
      const a=s.started_at?Date.parse(s.started_at):NaN;
      const b=s.finished_at?Date.parse(s.finished_at):(Number.isFinite(a)&&['claimed','waiting_human'].includes(s.status)?Date.now():a);
      let dur='—';
      if(Number.isFinite(a)&&Number.isFinite(b)&&times.length){
        const leftPct=Math.max(0,Math.min(96,((a-minT)/span)*100));
        const widthPct=Math.max(3,Math.min(100-leftPct,(Math.max(b-a,200)/span)*100));
        const bar=el('div','scn-tl-bar st-'+s.status);
        bar.style.left=leftPct+'%';bar.style.width=widthPct+'%';
        track.append(bar);
        dur=fmtDur(b-a);
      }
      row.append(lbl,track,el('span','scn-tl-dur',dur));
      box.append(row);
    }
    return box;
  }

  function onArtifactClick(ev){
    if(isMapPage()&&ev.button===0&&!ev.metaKey&&!ev.ctrlKey&&!ev.shiftKey&&!ev.altKey){
      closeScenarioRunWindow({fromHistory:true,skipFocus:true});
    }
  }

  function artifactItem(uri,label,projectId){
    if(!uri.startsWith('richi://artifact/')&&!uri.startsWith('ra:'))return el('code','',label||uri);
    const params=new URLSearchParams({uri});
    if(projectId)params.set('project',projectId);
    const parts=uri.split('/');
    const name=parts[4]&&parts[5]==='versions'
      ?parts[4]+' · '+(parts[6]||'').slice(0,8)+(parts.length>7?' / '+parts.slice(7).join('/'):''):uri;
    const link=el('a','rw-artifact-link',label||name);
    link.title=uri;
    link.href=(isMapPage()?'#storage?':'/#storage?')+params.toString();
    link.addEventListener('click',onArtifactClick);
    return link;
  }

  function reportText(text,project,{cls='rw-step-text',...options}={}){
    if(!globalThis.RichiMarkdown)return el('div',cls,text);
    const box=el('div',cls);
    box.append(globalThis.RichiMarkdown.render(text,{project,language:rwState.lang,onArtifactClick,...options}));
    return box;
  }

  function recordedText(text,run,step){
    // The built-in incident record puts an authored result after the full gate reply.
    const incident=run.scope==='builtin'&&run.scenario_id==='incident-triage'&&
      step.type==='memory.record'&&step.id==='record_rca';
    const gate=incident&&run.steps.find(s=>s.id==='mitigate_gate'&&s.type==='gate'&&s.status==='done');
    return reportText(text,run.project_id,{
      recordedSummary:true,literalReply:gate?.summary&&'Mitigation selected: '+gate.summary,
    });
  }

  function stepSummary(step,project){
    // Keep literal human answers and generated memory excerpts intact.
    if(['gate','checklist','memory.brief','memory.recall','memory.record','scenario'].includes(step.type)){
      return el('div','rw-step-text',step.summary);
    }
    return reportText(step.summary,project);
  }

  function outcomeText(text,content){
    const fits=value=>Array.from(value).length<=900&&value.split('\n').length<=10;
    if(fits(text))return content;
    const fold=el('details');
    const first=text.trimStart().split(/\r?\n[ \t]*\r?\n/,1)[0];
    fold.append(el('summary','',wt('fullOutcome')),content);
    if(!fits(first))return fold;
    const section=el('div');
    const lead=el('p','rw-step-text',first);
    fold.addEventListener('toggle',()=>{lead.hidden=fold.open;});
    section.append(lead,fold);
    return section;
  }

  function runResults(run){
    const steps=run.steps||[];
    const records=steps.filter(step=>step.status==='done'&&step.record_ref);
    const decisions=steps.filter(step=>step.status==='done'&&step.verifies_record&&step.summary);
    const artifacts=new Map();
    for(const step of steps){
      for(const art of step.artifacts||[]){
        const uri=typeof art==='string'?art:art?.uri;
        if(!uri)continue;
        if(!artifacts.has(uri))artifacts.set(uri,{title:art.title,steps:[]});
        artifacts.get(uri).steps.push(step.title||step.key);
      }
    }
    if(!artifacts.size&&!records.length&&!decisions.length&&!['done','failed','cancelled'].includes(run.status))return null;
    const card=el('section','rw-zone-card');
    const head=el('div','rw-zone-head');
    head.append(el('h3','',wt('runResults')));
    const body=el('div','rw-zone-body rw-results');
    const hasSnapshot=records.length&&records.every(step=>step.recorded_summary);
    for(const gate of decisions){
      body.append(el('strong','',gate.title||gate.key),outcomeText(gate.summary,stepSummary(gate,run.project_id)));
    }
    if(!hasSnapshot){
      for(const step of steps){
        if(step.status==='done'&&step.verified_observations)appendObservations(body,step.verified_observations,run.project_id);
      }
    }
    if(!records.length&&!decisions.length){
      const step=steps.length===1&&steps[0];
      if(step&&step.status==='done'&&step.summary)body.append(el('strong','',step.title||step.key),outcomeText(step.summary,stepSummary(step,run.project_id)));
      else if(!artifacts.size)body.append(el('p','rw-muted-note',wt('noStepSummary')));
    }
    for(const step of records){
      if(step.recorded_summary){
        const content=recordedText(step.recorded_summary,run,step);
        body.append(outcomeText(step.recorded_summary,content));
      }
      const params=new URLSearchParams({ref:step.record_ref});
      if(run.project_id)params.set('project',run.project_id);
      const link=el('a','',wt('recordedEntry')+' · '+(step.title||step.key));
      link.href='/tracker?'+params;
      body.append(link);
    }
    if(artifacts.size){
      body.append(el('strong','',wt('artifacts')));
      for(const [uri,art] of artifacts){
        const row=el('div','rw-result-artifact');
        row.append(artifactItem(uri,art.title,run.project_id),el('small','',art.steps.join(' · ')));
        body.append(row);
      }
    }else{
      body.append(el('p','rw-muted-note',wt('noArtifacts')));
    }
    card.append(head,body);
    return card;
  }

  function appendObservations(body,observations,project){
    const items=observations.map(({observation,limitation})=>{
      const item=el('li');
      item.append(outcomeText(observation,reportText(observation,project)));
      if(limitation)item.append(reportText(limitation,project,{cls:'rw-muted-note'}));
      return item;
    });
    const list=el('ul','rw-observations');
    list.append(...items.slice(0,2));
    body.append(el('strong','',wt('observations')),list);
    if(items.length>2){
      const fold=el('details'),rest=el('ul','rw-observations');
      rest.append(...items.slice(2));
      fold.append(el('summary','',wt('moreObservations')+' ('+(items.length-2)+')'),rest);
      body.append(fold);
    }
  }

  function briefSnapshot(card,planning){
    const fold=el('details','rw-brief-snapshot');
    fold.append(el('summary','',wt(planning?'leadSnapshot':'cardSnapshot')));
    // Keep the entire saved projection, including the decision, citations and omission counts.
    fold.append(el('pre','rw-cli-pre',JSON.stringify(card,null,2)));
    return fold;
  }

  function briefRecords(cards,projectId,planning=false){
    const section=el('div');
    section.append(el('strong','',wt(planning?'planningLeads':'memoryCards')+' · '+cards.length));
    if(planning)section.append(el('p','rw-muted-note',wt('planningCaution')));
    for(const card of cards){
      const item=el('details');
      item.append(el('summary','',card.title||card.ref));
      if(card.needs_recheck){
        const reasons=card.recheck_reasons||[];
        item.append(el('div','rw-muted-note',[wt('recheckRecord'),...reasons].join(' · ')));
      }
      if(planning){
        const checks=[];
        if(card.verified_at)checks.push(wt('verifiedOn')+' · '+card.verified_at.slice(0,10));
        if(card.freshness?.ttl_days!=null)checks.push(wt('validDays')+' · '+card.freshness.ttl_days);
        if(checks.length)item.append(el('div','rw-muted-note',checks.join(' / ')));
        if(card.matched_terms?.length)item.append(el('p','rw-step-text',wt('matchedTerms')+' · '+card.matched_terms.join(', ')));
        if(card.unmatched_terms?.length)item.append(el('p','rw-step-text',wt('unmatchedTerms')+' · '+card.unmatched_terms.join(', ')));
      }
      if(card.summary_excerpt)item.append(el('p','rw-step-text',card.summary_excerpt));
      if(card.measurements?.length){
        const list=el('ul');
        for(const row of card.measurements){
          const value=el('li','rw-step-text',row.metric+' · '+row.value+' '+row.unit+' · '+row.sample);
          const citation=[row.source.reference,row.source.locator].filter(Boolean).join(' · ');
          value.append(el('div','rw-muted-note',citation));
          list.append(value);
        }
        const count=card.measurements.length, total=count+(card.measurements_omitted||0);
        item.append(el('strong','',wt('measuredValues')+' · '+(count<total?count+' / ':'')+total),list);
      }
      item.append(briefSnapshot(card,planning));
      if(/^(entry|entity|project):/.test(card.ref)){
        const link=el('a','',wt(planning?'fullRecord':'currentRecord')),params=new URLSearchParams({ref:card.ref});
        if(projectId&&card.project_ids?.includes(projectId))params.set('project',projectId);
        if(planning)params.set('full','1');
        link.href='/tracker?'+params;item.append(link);
      }else if(card.read_more){
        item.append(el('code','','richi '+card.read_more.command+' '+rwShellQuote(card.read_more.id)));
      }
      section.append(item);
    }
    return section;
  }

  // Only render narrative fields. Arbitrary output values can contain commands,
  // paths, code or JSON and must remain copyable exactly as reported.
  const reportFields=new Set([
    'summary','recorded_summary','report','markdown','result','details','conclusion',
    'verified_observations','hypotheses','kill_criteria','options','no_measurements_reason',
    'root_cause','mitigation_result','risks','open_risks','recommended_next','release_digest',
  ]);

  function stepData(run,step){
    const fold=el('details','rw-result-data');
    const body=el('div');
    fold.append(el('summary','',wt('resultData')),body);
    let loaded=false;
    fold.addEventListener('toggle',async()=>{
      if(!fold.open||loaded)return;
      loaded=true;
      body.textContent=wt('loadData');
      try{
        const params=new URLSearchParams({id:run.run_id,step:step.key});
        const resp=await fetch('/api/scenarios/run?'+params,{cache:'no-store'});
        const result=await resp.json();
        if(!resp.ok)throw Error(result.error||'HTTP '+resp.status);
        if(result.attempts!==step.attempts||result.status!==step.status){
          loaded=false;
          body.textContent=wt('stepChanged');
          if(rwState.open&&rwState.runId===run.run_id&&document.contains(fold)){
            await fetchRunPayload(run.run_id,{quiet:true});
          }
          return;
        }
        body.replaceChildren();
        const data=result.data||{},hasCards=step.type==='memory.brief'&&Array.isArray(data.cards);
        if(hasCards&&run.memory_mode==='as_of_commit'&&(data.cards.length||data.planning_leads?.length)){
          body.append(el('p','rw-muted-note',wt('historicalLinks')));
        }
        if(hasCards)body.append(briefRecords(data.cards,run.project_id));
        if(hasCards&&data.planning_leads?.length)body.append(briefRecords(data.planning_leads,run.project_id,true));
        if(hasCards&&data.planning_leads_omitted)body.append(el('small','rw-muted-note',wt('planningOmitted')+' · '+data.planning_leads_omitted));
        for(const [key,value] of Object.entries(data)){
          if(hasCards&&['cards','count','refs','untrusted_memory','planning_leads','planning_note','planning_leads_omitted'].includes(key))continue;
          if(hasCards&&Array.isArray(value)&&value.length===0)continue;
          const label=hasCards&&key==='past_runs'?wt('priorRuns'):hasCards&&key==='learnings'?wt('reviewLessons'):key;
          body.append(el('strong','',label));
          const isList=Array.isArray(value),values=isList?value:[value];
          const list=el(isList?'ul':'div');
          for(const item of values){
            if(typeof item==='string'&&reportFields.has(key)){
              const line=key==='recorded_summary'?recordedText(item,run,step):reportText(item,run.project_id);
              if(isList){const row=el('li');row.append(line);list.append(row);}
              else list.append(line);
            }else{
              list.append(el(isList?'li':'p','rw-step-text',typeof item==='string'?item:JSON.stringify(item,null,2)));
            }
          }
          body.append(list);
        }
      }catch(err){
        loaded=false;
        body.textContent=err.message;
      }
    });
    return fold;
  }

  async function submitInlineFindingTriage(r,finding,patch){
    const renderReadonlyCli=()=>{
      const args=['richi',...(rwState.storeArgs||[]).map(rwShellQuote),'scenario','feedback',rwShellQuote(r.run_id),'--finding='+rwShellQuote(finding.finding_id)];
      if(patch.verdict)args.push('--verdict',rwShellQuote(patch.verdict));
      if(patch.resolution)args.push('--resolution',rwShellQuote(patch.resolution));
      rwState.cliPreviewText=args.join(' ');
      renderRunWindow({preserveScroll:true});
    };
    const secret=editSecret();
    if(!secret||(r.run_kind||'prod')==='eval'){
      renderReadonlyCli();
      return;
    }
    const prevV=finding.verdict,prevR=finding.resolution;
    if(patch.verdict!==undefined)finding.verdict=patch.verdict;
    if(patch.resolution!==undefined)finding.resolution=patch.resolution;
    renderRunWindow({preserveScroll:true});
    try{
      const resp=await fetch('/api/scenarios/feedback',{
        method:'POST',
        headers:{'Content-Type':'application/json',[EDIT_HEADER]:secret},
        body:JSON.stringify({run_id:r.run_id,items:[Object.assign({finding_id:finding.finding_id},patch)]}),
      });
      const res=await resp.json().catch(()=>null);
      if(!resp.ok){
        if(resp.status===403||res?.code==='not_editing'){
          finding.verdict=prevV;
          finding.resolution=prevR;
          clearExpiredEditSecret();
          renderReadonlyCli();
          return;
        }
        throw new Error(res?.error||('HTTP '+resp.status));
      }
      rwState.mutated=true;
      fetchRunPayload(r.run_id,{quiet:true});
    }catch(err){
      finding.verdict=prevV;
      finding.resolution=prevR;
      rwState.error=err?.message||'Failed to save feedback';
      renderRunWindow({preserveScroll:true});
    }
  }

  async function openInlineLinkTaskModal(r){
    if(isMapPage()&&typeof window.openLinkRunTaskDialog==='function'){
      window.openLinkRunTaskDialog(r,()=>{
        rwState.mutated=true;
        fetchRunPayload(r.run_id,{quiet:false});
      });
      return;
    }
    // Self-contained task-link sub-dialog for tracker.html (/board, /tracker, /project)
    let tasksList=[];
    let projectsList=[];
    let canEdit=Boolean(editSecret());
    try{
      const snapResp=await fetch('/api/scenarios',{cache:'no-store',headers:editSecret()?{[EDIT_HEADER]:editSecret()}:{}});
      if(snapResp.ok){
        const snap=await snapResp.json();
        tasksList=Array.isArray(snap.tasks)?snap.tasks:[];
        projectsList=Array.isArray(snap.projects)?snap.projects:[];
        canEdit=snap.editing===true;
      }
    }catch{}

    const sub=el('dialog','rw-subdialog');
    sub.addEventListener('cancel',e=>{e.stopPropagation();});
    sub.addEventListener('close',()=>sub.remove());
    sub.addEventListener('click',e=>{if(e.target===sub)sub.close();});

    const head=el('div','rw-sub-head');
    head.append(el('h3','',wt('linkModalTitle')),el('code','',r.run_id));
    const body=el('div','rw-sub-body');
    const foot=el('div','rw-sub-foot');
    const errBox=el('div','rw-alert rw-alert-err');errBox.hidden=true;

    const scopedTasks=r.project_id
      ?tasksList.filter(t=>(t.project_ids||[t.project]).includes(r.project_id))
      :tasksList;
    let mode=scopedTasks.length?'existing':'new';
    let chosenTaskId=r.user_task_id||'';
    let searchQ='';
    let newTitle='';
    let newOutcome='';
    let selectedProj=r.project_id||(projectsList[0]?.id||'');
    let reqId='rw-link-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2,7);
    const rotateReq=()=>{reqId='rw-link-'+Date.now().toString(36)+'-'+Math.random().toString(36).slice(2,7);};

    const seg=el('div','scn-seg-switch');
    const bEx=el('button','scn-seg-btn',wt('linkTabExisting'));bEx.type='button';
    const bNew=el('button','scn-seg-btn',wt('linkTabNew'));bNew.type='button';
    seg.append(bEx,bNew);
    body.append(seg,errBox);

    const exPane=el('div','rw-sub-pane');
    const sInp=el('input','rw-input');sInp.type='search';sInp.placeholder=wt('linkSearchPlaceholder');
    const choiceList=el('div','rw-choice-list');
    exPane.append(sInp,choiceList);

    const newPane=el('div','rw-sub-pane');
    const pSel=el('select','rw-input');
    for(const p of projectsList)pSel.add(new Option((p.name||p.id)+' ('+p.id+')',p.id));
    if(r.project_id){pSel.value=r.project_id;pSel.disabled=true;}
    else pSel.value=selectedProj;
    pSel.addEventListener('change',()=>{selectedProj=pSel.value;rotateReq();syncSub();});
    const tInp=el('input','rw-input');tInp.type='text';tInp.placeholder=wt('linkNewTitle');tInp.maxLength=200;
    const oInp=el('textarea','rw-input');oInp.rows=2;oInp.placeholder=wt('linkNewOutcome');oInp.maxLength=2000;
    tInp.addEventListener('input',()=>{newTitle=tInp.value;rotateReq();syncSub();});
    oInp.addEventListener('input',()=>{newOutcome=oInp.value;rotateReq();syncSub();});
    const fProj=el('label','rw-field');fProj.append(el('span','',wt('linkProject')),pSel);
    const fTitle=el('label','rw-field');fTitle.append(el('span','',wt('linkNewTitle')),tInp);
    const fOut=el('label','rw-field');fOut.append(el('span','',wt('linkNewOutcome')),oInp);
    newPane.append(fProj,fTitle,fOut);

    const cliPre=el('pre','rw-cli-pre');
    if(!canEdit)body.append(el('div','rw-muted-note',wt('readonlyCliNote')));
    body.append(exPane,newPane,cliPre);

    const drawChoices=()=>{
      choiceList.replaceChildren();
      const q=searchQ.trim().toLowerCase();
      const filtered=scopedTasks.filter(t=>!q||[t.id,t.title,t.summary,t.project].some(v=>String(v||'').toLowerCase().includes(q)));
      if(!filtered.length){
        choiceList.append(el('div','rw-muted-note',wt('linkNoTasks')));
        return;
      }
      for(const t of filtered){
        const item=el('button','rw-choice-item'+(chosenTaskId===t.id?' is-selected':''));
        item.type='button';
        item.append(el('strong','',t.title||t.id),el('small','',[t.id,t.project,t.board_stage||t.work_state||''].filter(Boolean).join(' · ')));
        item.addEventListener('click',()=>{chosenTaskId=t.id;drawChoices();syncSub();});
        choiceList.append(item);
      }
    };
    sInp.addEventListener('input',()=>{searchQ=sInp.value;drawChoices();});

    const unlinkBtn=el('button','rw-btn rw-btn-danger',wt('linkUnlink'));unlinkBtn.type='button';
    unlinkBtn.hidden=!r.user_task_id||!canEdit;
    const cancelBtn=el('button','rw-btn',wt('linkCancel'));cancelBtn.type='button';
    cancelBtn.addEventListener('click',()=>sub.close());
    const saveBtn=el('button','rw-btn rw-btn-primary',wt('linkSave'));saveBtn.type='button';

    const buildCli=()=>{
      const base=['richi',...(rwState.storeArgs||[]).map(rwShellQuote),'scenario','link-task',rwShellQuote(r.run_id)];
      if(mode==='existing')base.push('--task='+rwShellQuote(chosenTaskId||'<task_id>'));
      else{
        base.push('--new-task='+rwShellQuote(newTitle.trim()||'<title>'));
        if(newOutcome.trim())base.push('--outcome='+rwShellQuote(newOutcome.trim()));
        if(!r.project_id&&selectedProj)base.push('--project='+rwShellQuote(selectedProj));
      }
      return base.join(' ');
    };

    const syncSub=()=>{
      bEx.setAttribute('aria-pressed',String(mode==='existing'));
      bNew.setAttribute('aria-pressed',String(mode==='new'));
      exPane.hidden=mode!=='existing';
      newPane.hidden=mode!=='new';
      saveBtn.textContent=mode==='new'?wt('linkCreateAndSave'):wt('linkSave');
      cliPre.textContent=buildCli();
      cliPre.hidden=canEdit;
      saveBtn.hidden=!canEdit;
      saveBtn.disabled=mode==='existing'?!chosenTaskId:(!newTitle.trim()||!(r.project_id||selectedProj));
    };
    bEx.addEventListener('click',()=>{mode='existing';drawChoices();syncSub();});
    bNew.addEventListener('click',()=>{mode='new';syncSub();});

    const doSubmit=async payload=>{
      errBox.hidden=true;
      saveBtn.disabled=true;unlinkBtn.disabled=true;
      try{
        const resp=await fetch('/api/scenarios',{
          method:'POST',
          headers:{'Content-Type':'application/json',[EDIT_HEADER]:editSecret()},
          body:JSON.stringify(Object.assign({action:'link_task',run_id:r.run_id},payload)),
        });
        const data=await resp.json().catch(()=>null);
        if(!resp.ok){
          if(resp.status===403||data?.code==='not_editing'){
            clearExpiredEditSecret();
            canEdit=false;
            unlinkBtn.hidden=true;
          }
          throw new Error(data?.error||('HTTP '+resp.status));
        }
        rwState.mutated=true;
        sub.close();
        closeSub();
        await fetchRunPayload(r.run_id,{quiet:false});
        const nextLinkBtn=ensureDialog().querySelector('[data-rw-focus-id="link-task-btn"]');
        if(nextLinkBtn&&typeof nextLinkBtn.focus==='function'){try{nextLinkBtn.focus({preventScroll:true});}catch{}}
      }catch(err){
        errBox.textContent=err?.message||'Failed';
        errBox.hidden=false;
        syncSub();unlinkBtn.disabled=false;
      }
    };
    saveBtn.addEventListener('click',()=>{
      if(mode==='existing')doSubmit({task_id:chosenTaskId});
      else doSubmit({new_task_title:newTitle.trim(),new_task_outcome:newOutcome.trim()||null,project:r.project_id||selectedProj,request_id:reqId});
    });
    unlinkBtn.addEventListener('click',()=>doSubmit({clear:true}));

    foot.append(unlinkBtn,cancelBtn,saveBtn);
    sub.append(head,body,foot);
    document.body.append(sub);
    drawChoices();syncSub();
    sub.showModal();
  }

  function renderRunWindow(opts={}){
    const dlg=ensureDialog();
    const prevStage=dlg.querySelector('.rw-main-stage');
    const prevWorkbench=dlg.querySelector('.rw-workbench');
    const prevRail=dlg.querySelector('.rw-context-rail');
    const savedScroll=opts.preserveScroll&&prevStage?prevStage.scrollTop:0;
    const savedWbScroll=opts.preserveScroll&&prevWorkbench?prevWorkbench.scrollTop:0;
    const savedRailScroll=opts.preserveScroll&&prevRail?prevRail.scrollTop:0;
    const activeEl=opts.preserveScroll?document.activeElement:null;
    const savedFocusId=(activeEl&&activeEl.dataset&&activeEl.dataset.rwFocusId)?activeEl.dataset.rwFocusId:'';
    const savedGateFocus=(activeEl&&activeEl.dataset&&activeEl.dataset.gateKey)
      ?{gateKey:activeEl.dataset.gateKey,selStart:activeEl.selectionStart,selEnd:activeEl.selectionEnd}
      :null;
    dlg.classList.toggle('is-maximized',Boolean(rwState.maximized));
    dlg.replaceChildren();

    const r=rwState.payload?.run||null;
    const steps=Array.isArray(r?.steps)?r.steps:[];
    const segs=computeRunStepSegments(steps,r?.status||'running');
    const waitingSteps=steps.filter(s=>s.status==='waiting_human');
    const failedSteps=steps.filter(s=>s.status==='failed'||s.status==='blocked');
    const findings=Array.isArray(r?.findings)?r.findings.filter(f=>f&&f.status!=='disproved'):[];
    const openFindings=findings.filter(f=>f.verdict!=='false_positive'&&f.resolution==='open');
    const highOpen=openFindings.filter(f=>f.severity==='P0'||f.severity==='P1');
    const logEntries=Array.isArray(rwState.payload?.log)?rwState.payload.log:[];

    // ── ZONE W1: Sticky Header ──
    const head=el('div','rw-header');
    const navRow=el('div','rw-header-top');
    const navLeft=el('div','rw-header-left');
    const backBtn=el('button','rw-back-btn',rwState.returnLabel||computeDefaultReturnLabel());
    backBtn.type='button';
    backBtn.addEventListener('click',()=>{
      const targetHref=rwState.returnHref;
      if(targetHref){
        closeScenarioRunWindow({replaceUrl:true,skipFocus:true});
        if(typeof window.richiNavigateReturn==='function')window.richiNavigateReturn(targetHref);
        else location.assign(targetHref);
        return;
      }
      closeScenarioRunWindow();
    });
    navLeft.append(backBtn);

    if(rwState.siblingIds.length>1){
      const curIdx=rwState.siblingIds.indexOf(rwState.runId);
      if(curIdx>=0){
        const stepper=el('div','rw-stepper');
        const prevBtn=el('button','rw-step-nav','◀');prevBtn.type='button';
        prevBtn.disabled=rwState.siblingIds.length<2;
        prevBtn.addEventListener('click',()=>switchToSiblingRun(rwState.siblingIds[(curIdx-1+rwState.siblingIds.length)%rwState.siblingIds.length]));
        const nextBtn=el('button','rw-step-nav','▶');nextBtn.type='button';
        nextBtn.addEventListener('click',()=>switchToSiblingRun(rwState.siblingIds[(curIdx+1)%rwState.siblingIds.length]));
        stepper.append(prevBtn,el('span','rw-stepper-pos',(curIdx+1)+' / '+rwState.siblingIds.length),nextBtn);
        navLeft.append(stepper);
      }
    }

    const navRight=el('div','rw-header-right');
    const refreshBtn=el('button','rw-btn rw-btn-sm',wt('refresh'));refreshBtn.type='button';
    refreshBtn.addEventListener('click',()=>fetchRunPayload(rwState.runId,{quiet:false}));
    navRight.append(refreshBtn);

    if(!isMapPage()&&rwState.runId){
      const scnHref='/#scenarios?'+new URLSearchParams({
        run:rwState.runId,
        from:currentTrackerRelativeUrl(),
      }).toString();
      const scnLink=el('a','rw-btn rw-btn-sm',wt('openScenarios'));
      scnLink.href=scnHref;
      navRight.append(scnLink);
    }

    const maxBtn=el('button','rw-icon-btn',rwState.maximized?'❐':'⤢');maxBtn.type='button';
    maxBtn.title=wt('maximize');maxBtn.setAttribute('aria-label',wt('maximize'));
    maxBtn.addEventListener('click',()=>{rwState.maximized=!rwState.maximized;dlg.classList.toggle('is-maximized',rwState.maximized);});
    const closeBtn=el('button','rw-icon-btn','×');closeBtn.type='button';
    closeBtn.title=wt('close');closeBtn.setAttribute('aria-label',wt('close'));
    closeBtn.addEventListener('click',()=>closeScenarioRunWindow());
    navRight.append(maxBtn,closeBtn);
    navRow.append(navLeft,navRight);
    head.append(navRow);

    const idRow=el('div','rw-identity-row');
    const titleBlock=el('div','rw-title-block');
    const eyebrow=el('div','rw-eyebrow');
    eyebrow.append(el('span','',wt('eyebrow')+(r?(' · '+r.scenario_id+' · v'+(r.scenario_version||1)):'')));
    if(r?.is_baseline)eyebrow.append(el('span','rw-badge rw-badge-accent',wt('baseline')));
    if(r?.run_kind&&r.run_kind!=='prod')eyebrow.append(el('span','rw-badge',r.run_kind));
    const h2=el('h2','rw-title',r?(r.scenario_title||r.scenario_id):rwState.runId);
    h2.id='run-dialog-title';
    titleBlock.append(eyebrow,h2);

    const statusBlock=el('div','rw-status-block');
    if(r){
      statusBlock.append(el('span','run-pill scn-status st-'+segs.displayStatus,wt('st_'+segs.displayStatus)));
      if(segs.total>0){
        const meterWrap=el('div','rw-seg-meter-wrap');
        const meter=el('div','rw-seg-meter');
        const addSeg=(pct,cls)=>{if(pct>0){const seg=el('i',cls);seg.style.width=pct+'%';meter.append(seg);}};
        addSeg(segs.donePct,'seg-done');
        addSeg(segs.activePct,'seg-active');
        addSeg(segs.waitingPct,'seg-waiting');
        addSeg(segs.failedPct,'seg-failed');
        meterWrap.append(meter,el('small','',segs.done+'/'+segs.total+' '+wt('stepsDone')));
        statusBlock.append(meterWrap);
      }
    }
    idRow.append(titleBlock,statusBlock);
    head.append(idRow);
    dlg.append(head);

    if(rwState.loading&&!r){
      const loadBox=el('div','rw-state-box');
      loadBox.append(el('p','',wt('loading')));
      dlg.append(loadBox);
      return;
    }
    if(rwState.error&&!r){
      const errBox=el('div','rw-state-box');
      errBox.append(el('div','rw-alert rw-alert-err',rwState.error));
      const retryBtn=el('button','rw-btn rw-btn-primary',wt('retry'));retryBtn.type='button';
      retryBtn.addEventListener('click',()=>fetchRunPayload(rwState.runId,{quiet:false}));
      errBox.append(retryBtn);
      dlg.append(errBox);
      return;
    }
    if(!r)return;

    // ── ZONE W2: Pinned Action Callouts (Waiting Human Gate or Failed Step) ──
    for(const ws of waitingSteps){
      const gateZone=el('div','rw-gate-banner');
      const gHead=el('div','rw-gate-head');
      gHead.append(el('strong','',wt('gateTitle')+(ws.title||ws.key)+' ('+ws.key+')'));
      gateZone.append(gHead);
      if(ws.gate?.question)gateZone.append(el('p','rw-gate-q',ws.gate.question));
      if(Array.isArray(ws.checklist?.items)&&ws.checklist.items.length){
        const itemsTxt=ws.checklist.items.map(it=>typeof it==='string'?it:(it?.text||'')).filter(Boolean).join(' · ');
        gateZone.append(el('div','rw-muted-note',itemsTxt));
      }
      const optsList=Array.isArray(ws.gate?.options)?ws.gate.options:[];
      const draftKey=r.run_id+'::'+ws.key;
      const savedDraft=rwState.gateDrafts.get(draftKey)||{
        chosen:optsList[0]||(ws.type==='checklist'?'done':'ok'),
        comment:'',
      };
      rwState.gateDrafts.set(draftKey,savedDraft);

      const controlsRow=el('div','rw-gate-controls');
      if(optsList.length){
        const chips=el('div','rw-opt-chips');
        optsList.forEach(opt=>{
          const ob=el('button','rw-opt-chip'+(savedDraft.chosen===opt?' is-active':''),opt);
          ob.type='button';
          ob.addEventListener('click',()=>{
            savedDraft.chosen=opt;
            chips.querySelectorAll('button').forEach(b=>b.classList.toggle('is-active',b===ob));
            syncGateText();
          });
          chips.append(ob);
        });
        controlsRow.append(chips);
      }
      if(ws.gate?.allow_comment!==false){
        const cInp=el('input','rw-input rw-gate-comment');
        cInp.type='text';
        cInp.dataset.gateKey=draftKey;
        cInp.placeholder=wt('gateCommentPlaceholder');
        cInp.value=savedDraft.comment;
        cInp.addEventListener('input',()=>{savedDraft.comment=cInp.value;syncGateText();});
        controlsRow.append(cInp);
      }
      gateZone.append(controlsRow);

      const actionRow=el('div','rw-gate-actions');
      const chatCode=el('code','rw-chat-preview');
      const copyChatBtn=el('button','rw-btn rw-btn-primary',wt('gateCopyChat'));copyChatBtn.type='button';
      copyChatBtn.addEventListener('click',async()=>{
        try{
          await navigator.clipboard.writeText(chatCode.textContent);
          copyChatBtn.textContent=wt('copied');
          setTimeout(()=>{copyChatBtn.textContent=wt('gateCopyChat');},1500);
        }catch{}
      });
      const cliDetails=el('details','rw-cli-fold');
      cliDetails.append(el('summary','',wt('cliTitle')));
      const cliWrap=el('div','rw-cli-wrap');
      const cliPre=el('pre','rw-cli-pre');
      const copyCliBtn=el('button','rw-btn rw-btn-sm',wt('copyCmd'));copyCliBtn.type='button';
      copyCliBtn.addEventListener('click',async()=>{
        try{
          await navigator.clipboard.writeText(cliPre.textContent);
          copyCliBtn.textContent=wt('copied');
          setTimeout(()=>{copyCliBtn.textContent=wt('copyCmd');},1500);
        }catch{}
      });
      cliWrap.append(cliPre,copyCliBtn);
      cliDetails.append(cliWrap);
      actionRow.append(chatCode,copyChatBtn,cliDetails);
      gateZone.append(actionRow);

      const syncGateText=()=>{
        chatCode.textContent=buildRunWindowChatPhrase(r.run_id,ws.key,savedDraft.chosen,savedDraft.comment,rwState.lang);
        cliPre.textContent=buildRunWindowAnswerCmd(r.run_id,ws.key,savedDraft.chosen,savedDraft.comment,rwState.storeArgs,r.repo_path);
      };
      syncGateText();
      dlg.append(gateZone);
    }

    if(!waitingSteps.length&&failedSteps.length){
      const fStep=failedSteps[0];
      const errZone=el('div','rw-fail-banner');
      errZone.append(
        el('span','',wt('failedBanner')+(fStep.title||fStep.key)+(fStep.reason?' — '+fStep.reason.slice(0,140):'')),
        (()=>{
          const jb=el('button','rw-btn rw-btn-sm',wt('jumpToStep'));jb.type='button';
          jb.addEventListener('click',()=>{
            rwState.activeTab='exec';
            rwState.focusedStepId=fStep.id;
            rwState.openSteps.add(fStep.id);
            renderRunWindow({preserveScroll:true});
            requestAnimationFrame(()=>{
              const target=[...dlg.querySelectorAll('[data-step-id]')].find(x=>x.dataset.stepId===fStep.id);
              if(target)target.scrollIntoView({behavior:'smooth',block:'nearest'});
            });
          });
          return jb;
        })()
      );
      dlg.append(errZone);
    }

    // ── BODY WORKBENCH: Left Stage (L1 ground + L2 cards) + Right Context Rail (300px) ──
    const workbench=el('div','rw-workbench');
    const mainStage=el('div','rw-main-stage');

    // Stage Segmented Switch
    const stageTop=el('div','rw-stage-toolbar');
    const stageSwitch=el('div','scn-seg-switch');
    const stageTabs=[
      ['exec',wt('tabExec')+' ('+segs.done+'/'+segs.total+')',false],
      ['findings',wt('tabFindings')+' ('+(openFindings.length?openFindings.length+' '+wt('openShort'):findings.length)+')',highOpen.length>0],
      ['log',wt('tabLog')+' ('+logEntries.length+(rwState.payload?.log_more?'+':'')+')',false],
    ];
    for(const [tKey,tLbl,hasAlert] of stageTabs){
      const tb=el('button','scn-seg-btn'+(hasAlert?' has-alert':''),tLbl);
      tb.type='button';
      tb.dataset.rwFocusId='tab:'+tKey;
      tb.setAttribute('aria-pressed',String(rwState.activeTab===tKey));
      tb.addEventListener('click',()=>{rwState.activeTab=tKey;renderRunWindow();});
      stageSwitch.append(tb);
    }
    stageTop.append(stageSwitch);
    mainStage.append(stageTop);

    if(rwState.error){
      mainStage.append(el('div','rw-alert rw-alert-err',rwState.error));
    }
    if(rwState.cliPreviewText){
      const pBox=el('div','rw-zone-card');
      pBox.append(el('div','rw-muted-note',wt('readonlyCliNote')),el('pre','rw-cli-pre',rwState.cliPreviewText));
      mainStage.append(pBox);
    }

    if(rwState.activeTab==='exec'){
      const results=runResults(r);
      if(results)mainStage.append(results);

      // Card A: Execution Map / Timeline
      if(steps.length||(r.definition_steps||[]).length){
        const mapCard=el('section','rw-zone-card');
        const mapHead=el('div','rw-zone-head');
        mapHead.append(el('h3','',wt('mapHeading')));
        const vSwitch=el('div','scn-seg-switch');
        for(const [vk,vl] of [['graph',wt('visGraph')],['timeline',wt('visTimeline')],['hide',wt('visHide')]]){
          const vb=el('button','scn-seg-btn',vl);vb.type='button';
          vb.setAttribute('aria-pressed',String(rwState.visMode===vk));
          vb.addEventListener('click',()=>{rwState.visMode=vk;renderRunWindow({preserveScroll:true});});
          vSwitch.append(vb);
        }
        mapHead.append(vSwitch);
        mapCard.append(mapHead);
        if(rwState.visMode!=='hide'){
          const mapBody=el('div','rw-zone-body');
          const graphEl=rwState.visMode==='timeline'?renderTimeline(r):(renderBlueprintGraph(r)||renderTimeline(r));
          if(graphEl)mapBody.append(graphEl);
          mapCard.append(mapBody);
        }
        mainStage.append(mapCard);
      }

      // 1-line Findings jump callout if open findings exist
      if(openFindings.length>0){
        const fCallout=el('div','rw-findings-strip'+(highOpen.length?' is-high':''));
        fCallout.append(
          el('span','',wt('findingsBanner')+openFindings.length+'/'+findings.length+(highOpen.length?' (P0/P1: '+highOpen.length+')':'')),
          (()=>{
            const fb=el('button','rw-btn rw-btn-sm',wt('openFindingsBtn'));fb.type='button';
            fb.addEventListener('click',()=>{rwState.activeTab='findings';renderRunWindow();});
            return fb;
          })()
        );
        mainStage.append(fCallout);
      }

      // Card B: Execution Steps with Priority Disclosure
      const stepsCard=el('section','rw-zone-card');
      const stepsHead=el('div','rw-zone-head');
      stepsHead.append(el('h3','',wt('stepsHeading')+' · '+segs.done+'/'+segs.total));
      const sTools=el('div','rw-inline-tools');
      const fPills=el('div','scn-filter-pills');
      const attnCount=steps.filter(s=>['waiting_human','failed','blocked','claimed'].includes(s.status)).length;
      for(const [fk,fl] of [['all',wt('fltAll')+' ('+steps.length+')'],['attention',wt('fltAttention')+' ('+attnCount+')']]){
        const fp=el('button','scn-filter-pill',fl);fp.type='button';
        fp.setAttribute('aria-pressed',String(rwState.stepFilter===fk));
        fp.addEventListener('click',()=>{rwState.stepFilter=fk;renderRunWindow({preserveScroll:true});});
        fPills.append(fp);
      }
      const expBtn=el('button','rw-btn rw-btn-sm',rwState.expandAllDone?wt('collapseAll'):wt('expandAll'));
      expBtn.type='button';
      expBtn.addEventListener('click',()=>{
        rwState.expandAllDone=!rwState.expandAllDone;
        if(!rwState.expandAllDone)rwState.openSteps.clear();
        renderRunWindow({preserveScroll:true});
      });
      sTools.append(fPills,expBtn);
      stepsHead.append(sTools);
      stepsCard.append(stepsHead);

      const stepsListEl=el('div','rw-steps-list');
      const visibleSteps=rwState.stepFilter==='attention'
        ?steps.filter(s=>['waiting_human','failed','blocked','claimed'].includes(s.status))
        :steps;
      if(!visibleSteps.length){
        stepsListEl.append(el('div','rw-muted-note',wt('noStepsMatch')));
      }
      visibleSteps.forEach((step,idx)=>{
        const needsAutoOpen=['waiting_human','failed','blocked','claimed'].includes(step.status);
        const isOpen=needsAutoOpen||rwState.expandAllDone||rwState.openSteps.has(step.id)||rwState.openSteps.has(step.key);
        const det=el('details','rw-step-card st-'+step.status+(rwState.focusedStepId===step.id?' is-focused':''));
        det.dataset.stepId=step.id;
        det.open=isOpen;
        det.addEventListener('toggle',()=>{
          if(det.open)rwState.openSteps.add(step.key);
          else rwState.openSteps.delete(step.key);
        });

        const sum=el('summary','rw-step-summary');
        sum.dataset.rwFocusId='step:'+step.key;
        const sLeft=el('div','rw-step-left');
        const matrixTag=step.matrix&&typeof step.matrix==='object'&&Object.keys(step.matrix).length
          ?' ['+Object.entries(step.matrix).map(([k,v])=>k+'='+String(v)).join(', ')+']':'';
        sLeft.append(
          el('span','rw-step-caret','▸'),
          el('strong','',(step.title||step.id)+matrixTag)
        );
        if(step.block_parent)sLeft.append(el('span','rw-badge',wt('blockStep')+step.block_parent));
        else if(step.type==='scenario')sLeft.append(el('span','rw-badge rw-badge-accent',wt('blockSummary')));
        else if(step.type==='storage')sLeft.append(el('span','rw-badge',wt('storageBadge')));
        const summary=step.planning_lead_count
          ?wt('memoryCards')+' · '+step.memory_card_count+' / '+wt('planningLeads')+' · '+step.planning_lead_count
          :step.summary;
        if(!det.open&&summary){
          sLeft.append(el('span','rw-step-preview','— '+summary.slice(0,80)+(summary.length>80?'…':'')));
        }
        const sRight=el('div','rw-step-right');
        sRight.append(el('span','run-pill scn-status st-'+step.status,wt('st_'+step.status)));
        sum.append(sLeft,sRight);
        det.append(sum);

        const sBody=el('div','rw-step-body');
        const metaRow=el('div','rw-meta-inline');
        metaRow.append(
          el('code','',step.key),
          el('span','',step.type),
          el('span','',wt('role_'+(step.executor?.role||'agent')))
        );
        if(step.attempts)metaRow.append(el('span','',wt('attempts')+step.attempts));
        if(step.rejections)metaRow.append(el('span','',wt('rejections')+step.rejections));
        if(step.claimed_by_chat)metaRow.append(el('span','',wt('chatOwner')+step.claimed_by_chat.slice(0,36)));
        sBody.append(metaRow);
        if(summary)sBody.append(step.planning_lead_count?el('div','rw-step-text',summary):stepSummary(step,r.project_id));
        if(step.answer!==undefined&&String(step.answer)!==String(step.summary||'')){
          sBody.append(el('div','rw-muted-note',wt('answerLabel')+String(step.answer)));
        }
        if(step.reason){
          sBody.append(el('div','rw-alert rw-alert-err',wt('reasonLabel')+step.reason));
        }
        if(Array.isArray(step.artifacts)&&step.artifacts.length){
          const artRow=el('div','rw-meta-inline');
          artRow.append(el('strong','',wt('artifacts')));
          for(const art of step.artifacts){
            const uri=typeof art==='string'?art:(art?.uri||'');
            if(!uri)continue;
            artRow.append(artifactItem(uri,art?.title,r.project_id));
          }
          sBody.append(artRow);
        }
        if(step.has_result_data)sBody.append(stepData(r,step));
        det.append(sBody);
        stepsListEl.append(det);
      });
      stepsCard.append(stepsListEl);
      mainStage.append(stepsCard);
    }else if(rwState.activeTab==='findings'){
      const fCard=el('section','rw-zone-card');
      const fHead=el('div','rw-zone-head');
      fHead.append(el('h3','',wt('tabFindings')+' · '+findings.length));
      if(openFindings.length){
        const handoffBtn=el('button','rw-btn rw-btn-primary rw-btn-sm',wt('handoffFix')+' ('+openFindings.length+')');
        handoffBtn.type='button';
        handoffBtn.addEventListener('click',async()=>{
          const lines=[
            rwState.lang==='en'?'Fix the following review findings from Richi:':'Исправь следующие подтверждённые находки из Richi:',
            '',
          ];
          openFindings.forEach((f,i)=>{
            const loc=(f.file||'(no-file)')+(f.line?':'+f.line:'');
            lines.push((i+1)+'. ['+(f.severity||'P2')+'] '+loc+' — '+(f.title||f.finding_id)+' (run '+r.run_id+', '+f.finding_id+')');
            if(f.evidence)lines.push('   '+f.evidence);
          });
          try{
            await navigator.clipboard.writeText(lines.join('\n'));
            handoffBtn.textContent=wt('copied');
            setTimeout(()=>{handoffBtn.textContent=wt('handoffFix')+' ('+openFindings.length+')';},1500);
          }catch{}
        });
        fHead.append(handoffBtn);
      }
      fCard.append(fHead);
      const fBody=el('div','rw-findings-list');
      if(!findings.length){
        fBody.append(el('div','rw-muted-note',wt('findingsEmpty')));
      }
      for(const f of findings){
        const resolved=f.resolution!=='open'||f.verdict==='false_positive';
        const fc=el('article','scn-finding-card sev-'+(f.severity||'P2')+(resolved?' is-resolved':''));
        const fh=el('div','scn-finding-head');
        const fl=el('div','scn-finding-left');
        fl.append(el('span','scn-sev-pill sev-'+(f.severity||'P2'),f.severity||'P2'));
        const loc=(f.file||'(—)')+(f.line?':'+f.line:'');
        const locBtn=el('button','scn-file-btn',loc);locBtn.type='button';
        locBtn.addEventListener('click',async()=>{
          try{await navigator.clipboard.writeText(loc);locBtn.textContent=wt('copied');setTimeout(()=>{locBtn.textContent=loc;},1200);}catch{}
        });
        fl.append(locBtn,el('strong','',f.title||f.finding_id));
        fh.append(fl,el('code','',f.finding_id));
        fc.append(fh);
        if(f.evidence)fc.append(el('pre','scn-finding-ev',f.evidence));
        if((r.run_kind||'prod')!=='eval'){
          const tBar=el('div','scn-triage-bar');
          const tBtns=el('div','scn-triage-btns');
          const reopen=f.resolution==='wont_fix'?{resolution:'open'}:{};
          const addTBtn=(lbl,pressed,patch)=>{
            const b=el('button','scn-triage-btn',lbl);b.type='button';
            b.setAttribute('aria-pressed',String(Boolean(pressed)));
            b.addEventListener('click',()=>submitInlineFindingTriage(r,f,patch));
            tBtns.append(b);
          };
          addTBtn(wt('verdictBug'),f.verdict==='actionable_bug',Object.assign({verdict:'actionable_bug'},reopen));
          addTBtn(wt('verdictNit'),f.verdict==='valid_nit',Object.assign({verdict:'valid_nit'},reopen));
          addTBtn(wt('verdictFp'),f.verdict==='false_positive',{verdict:'false_positive',resolution:'wont_fix'});
          addTBtn(f.resolution==='fixed'?(wt('verdictFixed')+' ✓'):wt('verdictFixed'),f.resolution==='fixed',{resolution:f.resolution==='fixed'?'open':'fixed'});
          tBar.append(tBtns);
          fc.append(tBar);
        }
        fBody.append(fc);
      }
      fCard.append(fBody);
      mainStage.append(fCard);
    }else{
      const lCard=el('section','rw-zone-card');
      const lHead=el('div','rw-zone-head');
      const logTotal=Number.isFinite(rwState.payload?.log_total)?rwState.payload.log_total:logEntries.length;
      lHead.append(el('h3','',wt('tabLog')+' · '+logTotal));
      const isRunActive=['running','waiting','paused'].includes(r.status);
      if(logEntries.length>0&&isRunActive){
        lHead.append(el('small','rw-muted-note',wt('logActiveProtected')));
      }else if(logEntries.length>0&&editSecret()){
        const clearBtn=el('button','rw-btn rw-btn-sm',wt('logClearBtn'));
        clearBtn.type='button';
        clearBtn.addEventListener('click',async()=>{
          clearBtn.disabled=true;
          try{
            const resp=await fetch('/api/scenarios',{
              method:'POST',
              headers:{'Content-Type':'application/json',[EDIT_HEADER]:editSecret()},
              body:JSON.stringify({action:'clear_log',run_id:r.run_id}),
            });
            const resData=await resp.json().catch(()=>null);
            if(!resp.ok){
              if(resp.status===403||resData?.code==='not_editing')clearExpiredEditSecret();
              throw new Error(resData?.error||('HTTP '+resp.status));
            }
            rwState.mutated=true;
            rwState.logLimit=25;
            rwState.logNotice=wt('logCleared');
            if(rwState.payload){
              rwState.payload.log=[];
              rwState.payload.log_total=Number(resData?.remaining)||0;
              rwState.payload.log_more=false;
            }
            renderRunWindow({preserveScroll:true});
            fetchRunPayload(r.run_id,{quiet:true});
          }catch(err){
            rwState.error=err?.message||wt('logClearErr');
            renderRunWindow({preserveScroll:true});
          }
        });
        lHead.append(clearBtn);
      }
      lCard.append(lHead);
      const lBody=el('div','rw-log-list');
      if(rwState.logNotice){
        lBody.append(el('div','rw-muted-note',rwState.logNotice));
      }
      if(!logEntries.length&&!rwState.logNotice){
        lBody.append(el('div','rw-muted-note',wt('logEmpty')));
      }
      const pageLimit=Math.max(25,Number(rwState.logLimit)||25);
      const visLog=logEntries.slice(0,pageLimit);
      for(const ev of visLog){
        const row=el('div','scn-log-row');
        const rh=el('div','scn-log-head');
        const rl=el('div','rw-meta-inline');
        rl.append(el('strong','',ev.action||'event'));
        if(ev.step_key)rl.append(el('code','',ev.step_key));
        if(ev.agent)rl.append(el('span','',ev.agent));
        rh.append(rl,el('small','',fmtTime(ev.at)));
        row.append(rh);
        if(ev.detail&&typeof ev.detail==='object'&&Object.keys(ev.detail).length){
          const fold=el('details');
          fold.append(el('summary','',wt('logDetails')),el('pre','',JSON.stringify(ev.detail,null,2)));
          row.append(fold);
        }
        lBody.append(row);
      }
      if(logEntries.length>visLog.length){
        const moreBar=el('div','rw-inline-tools');
        moreBar.style.justifyContent='space-between';
        moreBar.append(el('small','rw-muted-note',wt('logShowing')+visLog.length+wt('logOf')+logEntries.length));
        const moreBtn=el('button','rw-btn rw-btn-sm',wt('logShowMore')+' ('+Math.min(25,logEntries.length-visLog.length)+')');
        moreBtn.type='button';
        moreBtn.addEventListener('click',()=>{rwState.logLimit=pageLimit+25;renderRunWindow({preserveScroll:true});});
        moreBar.append(moreBtn);
        lBody.append(moreBar);
      }else if(rwState.payload?.log_more){
        lBody.append(el('small','rw-muted-note',wt('logMoreCliHint')+rwShellQuote(r.run_id)+' --entries 200)'));
      }
      lCard.append(lBody);
      mainStage.append(lCard);
    }

    // ── ZONE W4: Right Context Rail (300px) ──
    const rail=el('aside','rw-context-rail');

    // Card C1: Backlog Task Context
    if((r.run_kind||'prod')!=='eval'){
      const taskCard=el('section','rw-zone-card rw-rail-card');
      taskCard.append(el('div','rw-rail-label',wt('taskZone')));
      if(r.user_task_id){
        const ut=r.user_task||{};
        const tTitle=ut.title||r.user_task_id;
        const tProj=ut.project||'';
        const tStage=ut.board_stage||ut.work_state||ut.tracker_state||'';
        taskCard.append(el('strong','rw-task-title',tTitle));
        const tMeta=el('div','rw-meta-inline');
        const taskCode=el('code','',r.user_task_id);
        taskCode.title=r.user_task_id;
        tMeta.append(taskCode);
        if(tProj)tMeta.append(el('span','rw-badge',tProj));
        if(tStage)tMeta.append(el('span','rw-badge rw-badge-accent',tStage));
        taskCard.append(tMeta);

        const currentRef=!isMapPage()?new URL(location.href).searchParams.get('ref'):'';
        const isSameCard=currentRef===('entry:'+r.user_task_id);
        const tActs=el('div','rw-rail-actions');
        if(isSameCard){
          const sameBtn=el('button','rw-btn rw-btn-sm',wt('taskCurrentOpen'));sameBtn.type='button';
          sameBtn.addEventListener('click',()=>closeScenarioRunWindow());
          tActs.append(sameBtn);
        }else{
          const q=new URLSearchParams({ref:'entry:'+r.user_task_id});
          if(tProj)q.set('project',tProj);
          const tLink=el('a','rw-btn rw-btn-sm rw-btn-primary',wt('taskOpenCard'));
          tLink.href='/tracker?'+q.toString();
          tActs.append(tLink);
        }
        const changeBtn=el('button','rw-btn rw-btn-sm',wt('taskChangeLink'));changeBtn.type='button';
        changeBtn.dataset.rwFocusId='link-task-btn';
        changeBtn.addEventListener('click',()=>openInlineLinkTaskModal(r));
        tActs.append(changeBtn);
        taskCard.append(tActs);

        // Sibling runs list inside C1 when >1
        const sibObjects=Array.isArray(r.sibling_runs)?r.sibling_runs:[];
        if(sibObjects.length>1){
          const sibWrap=el('div','rw-siblings-box');
          sibWrap.append(el('div','rw-rail-sublabel',wt('taskSiblings')+' ('+sibObjects.length+')'));
          for(const sr of sibObjects.slice(0,6)){
            const sb=el('button','rw-sibling-item'+(sr.run_id===r.run_id?' is-current':''));
            sb.type='button';
            const stKey=sr.display_status||sr.status;
            sb.append(
              el('span','rw-sibling-title',(sr.scenario_title||sr.scenario_id)+' · v'+(sr.scenario_version||1)+(sr.is_baseline?' ★':'')),
              el('span','run-pill scn-status st-'+stKey,wt('st_'+stKey))
            );
            sb.addEventListener('click',()=>switchToSiblingRun(sr.run_id));
            sibWrap.append(sb);
          }
          taskCard.append(sibWrap);
        }
      }else{
        taskCard.append(el('p','rw-muted-note',wt('taskUnlinked')));
        const attachBtn=el('button','rw-btn rw-btn-sm rw-btn-primary',wt('taskAttach'));attachBtn.type='button';
        attachBtn.dataset.rwFocusId='link-task-btn';
        attachBtn.addEventListener('click',()=>openInlineLinkTaskModal(r));
        taskCard.append(attachBtn);
      }
      rail.append(taskCard);
    }

    // Card C2: Run Passport
    const passCard=el('section','rw-zone-card rw-rail-card');
    passCard.append(el('div','rw-rail-label',wt('passportZone')));
    const dl=el('div','rw-kv-list');
    const addKv=(k,vNode)=>{
      const row=el('div','rw-kv-row');
      row.append(el('span','rw-kv-k',k),vNode);
      dl.append(row);
    };
    const idBtn=el('button','scn-file-btn',r.run_id);idBtn.type='button';idBtn.title=r.run_id;
    idBtn.addEventListener('click',async()=>{
      try{await navigator.clipboard.writeText(r.run_id);idBtn.textContent=wt('copied');setTimeout(()=>{idBtn.textContent=r.run_id;},1200);}catch{}
    });
    addKv(wt('fldRunId'),idBtn);
    addKv(wt('fldRev'),el('span','','rev '+r.revision));
    const scopeTxt=r.scope==='builtin'
      ?(wt('scopeBuiltin')+(r.project_id?' · '+r.project_id:''))
      :(r.scope==='project'?(wt('scopeProject')+(r.project_name||r.project_id)):wt('scopeGlobal'));
    addKv(wt('fldScope'),el('span','',scopeTxt));
    if(r.created_by_agent)addKv(wt('fldAgent'),el('code','',r.created_by_agent));
    if(r.updated_at)addKv(wt('fldUpdated'),el('span','',fmtTime(r.updated_at)));
    passCard.append(dl);

    if(r.task_entry_id){
      const provLink=el('a','rw-prov-link',wt('graphNodeLink'));
      const mapPrefix=isMapPage()?'#map':'/#map';
      provLink.href=r.project_id?(mapPrefix+'?'+new URLSearchParams({project:r.project_id}).toString()):mapPrefix;
      if(isMapPage()&&typeof window.richiFocusRunGraphNode==='function'){
        provLink.addEventListener('click',e=>{
          e.preventDefault();
          const tid=r.task_entry_id,st=r.status;
          closeScenarioRunWindow({replaceUrl:true,skipFocus:true});
          window.richiFocusRunGraphNode(tid,st);
        });
      }
      passCard.append(provLink);
    }
    rail.append(passCard);

    // Card C3: Inputs
    const inpEntries=r.inputs&&typeof r.inputs==='object'?Object.entries(r.inputs):[];
    if(inpEntries.length){
      const inpCard=el('section','rw-zone-card rw-rail-card');
      inpCard.append(el('div','rw-rail-label',wt('inputsZone')));
      const idl=el('div','rw-kv-list');
      for(const [ik,iv] of inpEntries){
        const row=el('div','rw-kv-row');
        const kCode=el('code','rw-kv-k',ik);kCode.title=ik;
        row.append(kCode,el('code','rw-kv-v',typeof iv==='object'?JSON.stringify(iv):String(iv)));
        idl.append(row);
      }
      inpCard.append(idl);
      rail.append(inpCard);
    }

    workbench.append(mainStage,rail);
    dlg.append(workbench);

    if(savedScroll>0){
      const nextStage=dlg.querySelector('.rw-main-stage');
      if(nextStage)nextStage.scrollTop=savedScroll;
    }
    if(savedWbScroll>0){
      const nextWb=dlg.querySelector('.rw-workbench');
      if(nextWb)nextWb.scrollTop=savedWbScroll;
    }
    if(savedRailScroll>0){
      const nextRail=dlg.querySelector('.rw-context-rail');
      if(nextRail)nextRail.scrollTop=savedRailScroll;
    }
    if(savedGateFocus){
      const nextInp=[...dlg.querySelectorAll('.rw-gate-comment')].find(x=>x.dataset&&x.dataset.gateKey===savedGateFocus.gateKey);
      if(nextInp&&typeof nextInp.focus==='function'){
        try{
          nextInp.focus({preventScroll:true});
          if(typeof nextInp.setSelectionRange==='function'&&typeof savedGateFocus.selStart==='number'){
            nextInp.setSelectionRange(savedGateFocus.selStart,savedGateFocus.selEnd??savedGateFocus.selStart);
          }
        }catch{}
      }
    }else if(savedFocusId){
      const nextEl=[...dlg.querySelectorAll('[data-rw-focus-id]')].find(x=>x.dataset&&x.dataset.rwFocusId===savedFocusId);
      if(nextEl&&typeof nextEl.focus==='function'){
        try{nextEl.focus({preventScroll:true});}catch{}
      }
    }
  }

  function openScenarioRunWindow(runId,opts={}){
    if(!runId)return;
    const cleanId=String(runId).trim();
    if(!cleanId)return;
    const dlg=ensureDialog();
    const wasAlreadyOpen=rwState.open&&dlg.open;
    rwState.open=true;
    rwState.runId=cleanId;
    rwState.lang=opts.lang||document.documentElement.lang||'ru';
    rwState.surface=isMapPage()?'scenarios':'tracker';
    rwState.returnHref=opts.returnHref?sanitizeReturnFromHref(opts.returnHref):'';
    rwState.returnLabel=opts.returnLabel||(rwState.returnHref?describeReturnFromHref(rwState.returnHref,rwState.lang):'');
    if(!wasAlreadyOpen){
      rwState.openerEl=opts.openerEl||(document.activeElement instanceof HTMLElement?document.activeElement:null);
      rwState.mutated=false;
    }
    if(typeof opts.onMutate==='function')rwState.onMutate=opts.onMutate;
    rwState.activeTab=opts.initialTab||'exec';
    rwState.logLimit=25;
    rwState.logNotice='';
    rwState.focusedStepId=opts.highlightStepId||'';
    rwState.openSteps.clear();
    if(opts.highlightStepId)rwState.openSteps.add(opts.highlightStepId);
    rwState.cliPreviewText='';
    const callerSibs=Array.isArray(opts.siblingIds)?opts.siblingIds.filter(Boolean):[];
    rwState.siblingIds=callerSibs;
    rwState.siblingSource=callerSibs.length>1?'caller':'task';

    if(opts.preloadedDetail&&opts.preloadedDetail.run?.run_id===cleanId){
      rwState.payload=opts.preloadedDetail;
      rwState.loading=false;
      rwState.error='';
    }else if(rwState.payload?.run?.run_id!==cleanId){
      rwState.payload=null;
    }

    if(!opts.fromUrlSync){
      syncUrlWithRun(cleanId,wasAlreadyOpen?'replace':'push');
    }
    renderRunWindow();
    if(!dlg.open)dlg.showModal();
    fetchRunPayload(cleanId,{quiet:Boolean(rwState.payload?.run?.run_id===cleanId)});
  }

  function syncRunWindowFromLocation(){
    if(isMapPage())return; // map.html coordinates via applyScenariosHashParams
    const runParam=(new URL(location.href).searchParams.get('run')||'').trim();
    window.__richiActiveRunParam=runParam;
    if(runParam&&(!rwState.open||rwState.runId!==runParam)){
      openScenarioRunWindow(runParam,{fromUrlSync:true});
    }else if(!runParam&&rwState.open){
      closeScenarioRunWindow({fromHistory:true});
    }
  }

  window.addEventListener('popstate',()=>{
    if(!isMapPage())syncRunWindowFromLocation();
  });

  if(document.readyState==='loading'){
    document.addEventListener('DOMContentLoaded',()=>{if(!isMapPage())syncRunWindowFromLocation();});
  }else if(!isMapPage()){
    syncRunWindowFromLocation();
  }

  window.openScenarioRunWindow=openScenarioRunWindow;
  window.closeScenarioRunWindow=closeScenarioRunWindow;
  window.sanitizeReturnFromHref=sanitizeReturnFromHref;
  window.describeReturnFromHref=describeReturnFromHref;
})();
