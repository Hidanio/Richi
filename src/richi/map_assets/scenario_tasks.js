'use strict';
  // scenario-tasks-pure: begin. No DOM here: tests/test_scenario_task_linking.py runs these lines under Node.
  const SCN_TASK_STAGE_LABEL={
    in_progress:'В работе',
    planned:'Запланировано',
    backlog:'В бэклоге',
    done:'Завершено',
    implemented:'Реализовано',
    merged:'Слито',
    released:'Выпущено',
    blocked:'Заблокировано',
  };

  function scenarioTaskShellQuote(value){
    const text=String(value??'');
    return /^[A-Za-z0-9_./:@%+,-]+$/.test(text)?text:"'"+text.replace(/'/g,"'\"'\"'")+"'";
  }

  function scenarioLinkTaskCommand(runId,opts={},storeArgs=[]){
    const cleanRun=String(runId||'').trim();
    const parts=['richi',...((Array.isArray(storeArgs)?storeArgs:[]).map(scenarioTaskShellQuote)),'scenario','link-task',scenarioTaskShellQuote(cleanRun)];
    if(opts&&opts.clear){
      parts.push('--clear');
      return parts.join(' ');
    }
    if(opts&&typeof opts.newTaskTitle==='string'&&opts.newTaskTitle.trim()){
      parts.push('--new-task='+scenarioTaskShellQuote(opts.newTaskTitle.trim()));
      if(typeof opts.newTaskOutcome==='string'&&opts.newTaskOutcome.trim()){
        parts.push('--outcome='+scenarioTaskShellQuote(opts.newTaskOutcome.trim()));
      }
      if(typeof opts.project==='string'&&opts.project.trim()){
        parts.push('--project='+scenarioTaskShellQuote(opts.project.trim()));
      }
      return parts.join(' ');
    }
    const taskId=String(opts?.taskId||'').trim();
    parts.push('--task='+scenarioTaskShellQuote(taskId));
    if(typeof opts?.project==='string'&&opts.project.trim()){
      parts.push('--project='+scenarioTaskShellQuote(opts.project.trim()));
    }
    return parts.join(' ');
  }

  function scenarioRunIsBlockedOnly(run){
    return Boolean(run&&run.status==='waiting'&&(run.step_counts?.blocked||0)>0&&!(run.step_counts?.waiting_human||0));
  }

  function scenarioFilterLinkableTasks(tasks,projectFilter='',query=''){
    const items=Array.isArray(tasks)?tasks:[];
    const proj=String(projectFilter||'').trim();
    const q=String(query||'').normalize('NFKC').toLowerCase().trim();
    const words=q?q.split(/\s+/).filter(Boolean):[];
    return items.filter(task=>{
      if(!task||typeof task.id!=='string'||!task.id)return false;
      const projs=Array.isArray(task.project_ids)?task.project_ids:(task.project?[task.project]:[]);
      if(proj&&!projs.includes(proj))return false;
      if(!words.length)return true;
      const hay=[task.id,task.title,task.summary,...projs,task.board_stage,task.work_state].map(v=>String(v||'').normalize('NFKC').toLowerCase()).join(' ');
      return words.every(w=>hay.includes(w));
    });
  }

  function scenarioGroupRunsByTask(runs,tasks,opts={}){
    const runList=Array.isArray(runs)?runs:[];
    const taskList=Array.isArray(tasks)?tasks:[];
    const includeEmpty=Boolean(opts&&opts.includeEmptyTasks);
    const scopeProject=String(opts?.projectFilter||'').trim();
    const onlyTaskId=String(opts?.taskFilterId||'').trim();
    const taskMap=new Map();
    for(const t of taskList){
      if(t&&typeof t.id==='string'&&t.id)taskMap.set(t.id,t);
    }
    const buckets=new Map();
    const unlinkedRuns=[];
    const evalRuns=[];
    const ensureBucket=(taskId,fallbackRun=null)=>{
      if(buckets.has(taskId))return buckets.get(taskId);
      const t=taskMap.get(taskId)||null;
      const stage=t?(t.board_stage||t.work_state||t.tracker_state||''):(fallbackRun?.user_task_stage||'');
      const project=t?(t.project||(Array.isArray(t.project_ids)&&t.project_ids[0])||''):(fallbackRun?.user_task_project||fallbackRun?.project_id||'');
      const b={
        taskId,
        task:t,
        title:t?.title||fallbackRun?.user_task_title||taskId,
        summary:t?.summary||'',
        stage,
        project,
        projectIds:t&&Array.isArray(t.project_ids)?t.project_ids:(project?[project]:[]),
        runs:[],
        stats:{total:0,waiting:0,failed:0,active:0,done:0,stepsDone:0,stepsTotal:0,latestAt:''},
      };
      buckets.set(taskId,b);
      return b;
    };

    for(const run of runList){
      if(!run)continue;
      if(onlyTaskId){
        if(run.user_task_id!==onlyTaskId)continue;
      }
      if((run.run_kind||'prod')==='eval'){
        evalRuns.push(run);
        continue;
      }
      const utid=typeof run.user_task_id==='string'?run.user_task_id.trim():'';
      if(!utid){
        unlinkedRuns.push(run);
        continue;
      }
      const b=ensureBucket(utid,run);
      b.runs.push(run);
      b.stats.total+=1;
      const c=run.step_counts||{};
      b.stats.stepsTotal+=Number(c.total)||0;
      b.stats.stepsDone+=(Number(c.done)||0)+(Number(c.skipped)||0);
      const isWait=(c.waiting_human||0)>0&&['running','waiting'].includes(run.status);
      const isErr=run.status==='failed'||scenarioRunIsBlockedOnly(run);
      if(isWait)b.stats.waiting+=1;
      else if(isErr)b.stats.failed+=1;
      else if(['running','waiting','paused'].includes(run.status))b.stats.active+=1;
      else if(run.status==='done')b.stats.done+=1;
      const upd=String(run.updated_at||run.created_at||'');
      if(upd>b.stats.latestAt)b.stats.latestAt=upd;
    }

    if(includeEmpty){
      for(const t of taskList){
        if(!t||!t.id||buckets.has(t.id))continue;
        if(onlyTaskId&&t.id!==onlyTaskId)continue;
        const projs=Array.isArray(t.project_ids)?t.project_ids:(t.project?[t.project]:[]);
        if(scopeProject&&projs.length&&!projs.includes(scopeProject))continue;
        const b=ensureBucket(t.id,null);
        b.stats.latestAt=String(t.updated_at||'');
      }
    }

    const urgencyScore=b=>{
      if(b.stats.waiting>0)return 4;
      if(b.stats.failed>0)return 3;
      if(b.stats.active>0)return 2;
      if(b.stats.total>0)return 1;
      return 0;
    };

    const taskGroups=[...buckets.values()].sort((a,b)=>{
      const ua=urgencyScore(a),ub=urgencyScore(b);
      if(ua!==ub)return ub-ua;
      if(a.stats.latestAt!==b.stats.latestAt)return b.stats.latestAt.localeCompare(a.stats.latestAt);
      return String(a.title).localeCompare(String(b.title),'ru');
    });

    return {taskGroups,unlinkedRuns,evalRuns};
  }
  // scenario-tasks-pure: end.

  const expandedScenarioTasks=new Set();
  let unlinkedGroupCollapsed=false;
  let evalGroupExpanded=false;
  const SCN_RETURN_STORAGE_KEY='richi-scn-return';

  function saveReturnBridge(rawFrom){
    if(typeof window.sanitizeReturnFromHref!=='function')return '';
    const clean=window.sanitizeReturnFromHref(rawFrom);
    if(!clean)return '';
    try{sessionStorage.setItem(SCN_RETURN_STORAGE_KEY,clean);}catch{}
    return clean;
  }

  function readReturnBridge(){
    try{
      const raw=sessionStorage.getItem(SCN_RETURN_STORAGE_KEY)||'';
      return typeof window.sanitizeReturnFromHref==='function'?window.sanitizeReturnFromHref(raw):'';
    }catch{return '';}
  }

  function clearReturnBridge(){
    try{sessionStorage.removeItem(SCN_RETURN_STORAGE_KEY);}catch{}
  }

  function renderScenariosReturnBridge(root){
    const backHref=readReturnBridge();
    if(!backHref)return;
    const label=(typeof window.describeReturnFromHref==='function'&&window.describeReturnFromHref(backHref,'ru'))||'← Вернуться к задачам';
    const bar=make('div','scn-return-bar');
    const backLink=make('a','scn-return-btn',label);
    backLink.href=backHref;
    const right=make('div','rule-actions');
    right.append(
      make('span','scn-return-hint','Вы перешли сюда из трекера задач'),
      toolButton('× Скрыть',()=>{clearReturnBridge();renderScenarios();},'small')
    );
    bar.append(backLink,right);
    root.append(bar);
  }

  function trackerTaskHref(taskId,projectId=''){
    const q=new URLSearchParams({ref:'entry:'+taskId});
    if(projectId)q.set('project',projectId);
    return '/tracker?'+q.toString();
  }

  function applyScenariosHashParams(){
    if(!location.hash.startsWith('#scenarios'))return;
    const rawQuery=location.hash.includes('?')?location.hash.slice(location.hash.indexOf('?')+1):'';
    if(!rawQuery){
      if(typeof window.closeScenarioRunWindow==='function'&&document.getElementById('run-dialog')?.open){
        window.closeScenarioRunWindow({fromHistory:true});
      }
      return;
    }
    const params=new URLSearchParams(rawQuery);
    const runId=(params.get('run')||'').trim();
    const taskId=(params.get('task')||'').trim();
    const rawForTask=(params.get('for_task')||'').trim();
    const forTask=rawForTask.startsWith('task:scenario-')?'':rawForTask;
    const scnId=(params.get('scenario')||'').trim();
    const proj=(params.get('project')||'').trim();
    const rawFrom=(params.get('from')||'').trim();
    const savedFrom=rawFrom?saveReturnBridge(rawFrom):'';
    if(rawFrom){
      params.delete('from');
      const cleanedHash='#scenarios'+(params.toString()?'?'+params.toString():'');
      history.replaceState(history.state||null,'',cleanedHash);
    }
    if(!runId&&typeof window.closeScenarioRunWindow==='function'&&document.getElementById('run-dialog')?.open){
      window.closeScenarioRunWindow({fromHistory:true});
    }
    const applyRoute=()=>{
      const pf=$('project-filter');
      if(runId){
        if(!['runs','review','log'].includes(scenariosState.subtab)){
          scenariosState.subtab='runs';
        }
        scenariosState.selectedRunId=runId;
        scenariosState.pinnedDeepLinkRunId=runId;
        renderScenarios();
        if(typeof window.openScenarioRunWindow==='function'){
          const effectiveFrom=savedFrom||readReturnBridge();
          const retLbl=effectiveFrom&&typeof window.describeReturnFromHref==='function'?window.describeReturnFromHref(effectiveFrom,'ru'):'';
          window.openScenarioRunWindow(runId,{
            fromUrlSync:true,
            returnHref:effectiveFrom,
            returnLabel:retLbl,
            preloadedDetail:scenariosState.runDetail?.run?.run_id===runId?scenariosState.runDetail:null,
            onMutate:()=>loadScenarios(),
          });
        }else{
          loadScenarioRun(runId);
        }
      }else if(taskId&&!taskId.startsWith('task:scenario-')){
        const alreadySame=scenariosState.subtab==='runs'&&(scenariosState.runsGroupMode||'tasks')==='tasks'&&scenariosState.taskFilterId===taskId;
        scenariosState.subtab='runs';
        scenariosState.runsGroupMode='tasks';
        scenariosState.runFilter='all';
        scenariosState.taskFilterId=taskId;
        scenariosState.scope='';
        if(pf&&state.mode==='scenarios')pf.value='';
        expandedScenarioTasks.add(taskId);
        if(!alreadySame)renderScenarios();
      }else if(forTask){
        scenariosState.subtab='definitions';
        scenariosState.forTaskId=forTask;
        scenariosState.forTaskProject=proj;
        scenariosState.category=scnId==='engineering-research'?'research':'all';
        if(scnId)scenariosState.query=scnId;
        scenariosState.scope='';
        if(pf&&state.mode==='scenarios')pf.value='';
        const searchBox=$('search');
        if(scnId&&searchBox&&state.mode==='scenarios')searchBox.value=scnId;
        renderScenarios();
      }else if(proj){
        scenariosState.scope='project:'+proj;
        if(pf&&state.mode==='scenarios')pf.value='project:'+proj;
        renderScenarios();
      }
    };
    if(scenariosState.editing&&typeof confirmLeaveScenarioEditor==='function'){
      confirmLeaveScenarioEditor(applyRoute,'перейти');
    }else{
      applyRoute();
    }
  }

  function resolveKnownTask(taskId){
    if(!taskId)return null;
    const found=list(scenariosState.data?.tasks).find(t=>t&&t.id===taskId);
    if(found)return found;
    if(scenariosState.runDetail?.run?.user_task?.id===taskId)return scenariosState.runDetail.run.user_task;
    const fromRun=list(scenariosState.data?.runs).find(r=>r&&r.user_task_id===taskId);
    if(fromRun){
      return {
        id:taskId,
        title:fromRun.user_task_title||taskId,
        board_stage:fromRun.user_task_stage||'',
        project:fromRun.user_task_project||fromRun.project_id||'',
        project_ids:fromRun.project_id?[fromRun.project_id]:[],
      };
    }
    return null;
  }

  function renderForTaskSelectionBanner(root){
    const tid=scenariosState.forTaskId;
    if(!tid)return;
    const task=resolveKnownTask(tid);
    const banner=make('div','scn-for-task-banner');
    const copy=make('div','scn-for-task-copy');
    copy.append(
      make('strong','','📋 Запуск для задачи: '+(task?.title||tid)),
      make('span','scn-muted-note','Нажмите «▶ Запустить» на любом подходящем сценарии или шаблоне ниже — параметр --task '+tid+' и тема задачи подставятся автоматически.')
    );
    const acts=make('div','rule-actions');
    const backHref=trackerTaskHref(tid,scenariosState.forTaskProject||task?.project||'');
    const backLink=make('a','small',undefined);backLink.href=backHref;backLink.textContent='↗ К задаче в Бэклоге';
    acts.append(
      backLink,
      toolButton('× Сбросить привязку',()=>{scenariosState.forTaskId='';scenariosState.forTaskProject='';renderScenarios();},'small')
    );
    banner.append(copy,acts);
    root.append(banner);
  }

  function openLinkRunTaskDialog(run,onSuccessCb=null){
    const rid=run.run_id||run.id;
    const curTaskId=run.user_task_id||'';
    const curTask=curTaskId?resolveKnownTask(curTaskId):null;
    const panel=ruleDialog(
      curTaskId?'Привязка запуска к задаче':'Привязать запуск к задаче',
      (run.scenario_title||run.scenario_id)+' · '+rid
    );
    const {dialog,body,foot}=panel;
    const allTasks=list(scenariosState.data?.tasks);
    const initialTasks=scenarioFilterLinkableTasks(allTasks,run.project_id||'','');
    const projEntries=scenarioProjectNames();
    let mode=initialTasks.length?'existing':'new';
    let selectedTaskId=curTaskId||'';
    let searchQuery='';
    let selectedProject=run.project_id||(scenariosState.scope.startsWith('project:')?scenariosState.scope.slice(8):(projEntries[0]?.[0]||''));
    let newTitle=curTask?'':((run.scenario_title||run.scenario_id)+': ');
    let newOutcome='';
    let busy=false;
    const nextModalReqId=()=>(typeof crypto!=='undefined'&&typeof crypto.randomUUID==='function')?('scn-ui-'+crypto.randomUUID().replace(/-/g,'')):'';
    let modalReqId=nextModalReqId();

    if(curTaskId){
      const curBox=make('div','scn-current-task-box');
      curBox.append(
        make('span','','Сейчас привязан к задаче: '),
        make('strong','',curTask?.title||curTaskId),
        document.createTextNode(' '),
        make('code','',curTaskId)
      );
      body.append(curBox);
    }

    const modeTabs=make('div','scn-seg-switch');
    const tabExisting=toolButton('Выбрать задачу из Бэклога',()=>{mode='existing';syncView();},'scn-seg-btn');
    const tabNew=toolButton('+ Создать новую задачу и привязать',()=>{mode='new';syncView();},'scn-seg-btn');
    modeTabs.append(tabExisting,tabNew);
    body.append(modeTabs);

    const existingPane=make('div','scn-link-pane');
    const searchIn=make('input');searchIn.type='search';searchIn.placeholder='Поиск по названию или ID задачи…';
    searchIn.addEventListener('input',()=>{searchQuery=searchIn.value;renderChoices();updateCliPreview();});
    existingPane.append(ruleField(
      run.project_id?('Задачи проекта «'+run.project_id+'»'):'Задачи рабочего пространства',
      searchIn,
      'Кликните по задаче, чтобы привязать к ней этот прогон.'
    ));
    const choiceList=make('div','scn-task-choice-list');
    existingPane.append(choiceList);

    const newPane=make('div','scn-link-pane');
    let projCtrl;
    if(run.project_id){
      projCtrl=make('div','rule-readonly',run.project_id);
    }else{
      const sel=make('select');
      sel.add(new Option('— выберите проект —',''));
      for(const [pid,pname] of projEntries)sel.add(new Option(pname+' ('+pid+')',pid));
      sel.value=selectedProject;
      sel.addEventListener('change',()=>{selectedProject=sel.value;modalReqId=nextModalReqId();updateCliPreview();syncButtons();});
      projCtrl=sel;
    }
    const titleIn=make('input');titleIn.type='text';titleIn.maxLength=2000;titleIn.value=newTitle;
    titleIn.placeholder='Например: Разобрать замечания ревью по авторизации';
    titleIn.addEventListener('input',()=>{newTitle=titleIn.value;modalReqId=nextModalReqId();updateCliPreview();syncButtons();});
    const outcomeIn=make('textarea');outcomeIn.rows=2;outcomeIn.maxLength=8000;outcomeIn.value=newOutcome;
    outcomeIn.placeholder='Необязательно: какой результат считается завершением задачи';
    outcomeIn.addEventListener('input',()=>{newOutcome=outcomeIn.value;modalReqId=nextModalReqId();updateCliPreview();});
    newPane.append(
      ruleField('Проект Бэклога *',projCtrl,'Новая задача появится в Бэклоге выбранного проекта с этим привязанным прогоном.'),
      ruleField('Название задачи *',titleIn),
      ruleField('Ожидаемый результат',outcomeIn)
    );

    body.append(existingPane,newPane);

    const errBox=make('div','rule-error');errBox.hidden=true;
    body.append(errBox);

    const cliFold=make('details','tools-fold');
    cliFold.open=!rulesState.editing;
    cliFold.append(make('summary','',rulesState.editing?'Эквивалентная команда для терминала (CLI)':'Команда для терминала (страница открыта в режиме чтения)'));
    const cliInner=make('div');cliInner.style.marginTop='8px';
    const showCmd=ruleCommandBox(cliInner,scenarioCommandHint('Команда привязывает прогон к задаче'));
    cliFold.append(cliInner);
    body.append(cliFold);

    const renderChoices=()=>{
      choiceList.replaceChildren();
      const projMatches=scenarioFilterLinkableTasks(allTasks,run.project_id||'','');
      const matches=scenarioFilterLinkableTasks(allTasks,run.project_id||'',searchQuery);
      if(!matches.length){
        const empty=make('div','tools-inline-note',projMatches.length?'Подходящих задач не найдено — переключитесь на «+ Создать новую задачу».':'В этом проекте ещё нет задач в Бэклоге — создайте новую задачу во второй вкладке.');
        choiceList.append(empty);
        return;
      }
      for(const t of matches.slice(0,40)){
        const row=toolButton('',()=>{selectedTaskId=t.id;renderChoices();updateCliPreview();syncButtons();},'scn-task-choice'+(selectedTaskId===t.id?' is-selected':''));
        row.setAttribute('aria-pressed',String(selectedTaskId===t.id));
        const head=make('div','scn-run-top');
        head.append(make('strong','',t.title||t.id));
        const stg=t.board_stage||t.work_state||t.tracker_state||'';
        if(stg)head.append(make('span','scn-pill-badge count',SCN_TASK_STAGE_LABEL[stg]||stg));
        const meta=make('div','rule-meta');
        meta.append(make('code','',t.id));
        if(t.project)meta.append(make('span','','проект: '+t.project));
        row.append(head,meta);
        choiceList.append(row);
      }
    };

    const currentPayload=()=>{
      if(mode==='new'){
        return {
          action:'link_task',
          run_id:rid,
          new_task_title:newTitle.trim(),
          ...(newOutcome.trim()?{new_task_outcome:newOutcome.trim()}:{}),
          ...(selectedProject?{project:selectedProject}:{}),
          ...(modalReqId?{request_id:modalReqId}:{}),
        };
      }
      return {
        action:'link_task',
        run_id:rid,
        task_id:selectedTaskId.trim(),
        ...(run.project_id?{project:run.project_id}:{}),
      };
    };

    const updateCliPreview=()=>{
      if(mode==='new'){
        showCmd(scenarioLinkTaskCommand(rid,{newTaskTitle:newTitle.trim()||'<НАЗВАНИЕ_ЗАДАЧИ>',newTaskOutcome:newOutcome.trim(),project:selectedProject},state.mapStore));
      }else{
        showCmd(scenarioLinkTaskCommand(rid,{taskId:selectedTaskId||'<ID_ЗАДАЧИ>',project:run.project_id||''},state.mapStore));
      }
    };

    const canSubmit=()=>{
      if(busy||!rulesState.editing)return false;
      if(mode==='new')return Boolean(newTitle.trim()&&(run.project_id||selectedProject));
      return Boolean(selectedTaskId&&selectedTaskId!==curTaskId);
    };

    const submitPayload=async(payload,outcomeLabel)=>{
      if(busy)return;
      busy=true;errBox.hidden=true;syncButtons();
      try{
        const res=await sendScenarioChange(payload);
        if(res.user_task_id){
          expandedScenarioTasks.add(res.user_task_id);
        }
        scenariosState.selectedRunId=rid;
        scenariosState.outcome=outcomeLabel;
        dialog.close();
        await loadScenarios();
        if(scenariosState.subtab==='runs')await loadScenarioRun(rid);
        if(typeof onSuccessCb==='function')onSuccessCb(res);
      }catch(err){
        const keyMsg=typeof editKeyProblem==='function'?editKeyProblem(err):'';
        if(keyMsg){
          if(payload.clear)showCmd(scenarioLinkTaskCommand(rid,{clear:true},state.mapStore));
          else updateCliPreview();
          cliFold.open=true;
          saveBtn.hidden=!rulesState.editing;
          errBox.textContent=keyMsg;
        }else{
          errBox.textContent=err?.message||'Не удалось сохранить привязку к задаче.';
        }
        errBox.hidden=false;
      }finally{
        busy=false;syncButtons();
      }
    };

    const cancelBtn=toolButton('Отмена',()=>dialog.close(),'');
    const unlinkBtn=toolButton('Отвязать от задачи',()=>{
      if(!rulesState.editing){
        showCmd(scenarioLinkTaskCommand(rid,{clear:true},state.mapStore));
        cliFold.open=true;
        return;
      }
      submitPayload({action:'link_task',run_id:rid,clear:true},'Прогон «'+rid+'» отвязан от задачи.');
    },'danger');
    unlinkBtn.hidden=!curTaskId;

    const saveBtn=toolButton('Привязать',()=>{
      const p=currentPayload();
      const label=mode==='new'
        ?('Создана задача «'+p.new_task_title+'» и привязан прогон «'+rid+'».')
        :('Прогон «'+rid+'» привязан к задаче «'+p.task_id+'».');
      submitPayload(p,label);
    },'primary');
    saveBtn.hidden=!rulesState.editing;

    const syncButtons=()=>{
      saveBtn.textContent=busy?'Сохраняем…':(mode==='new'?'Создать задачу и привязать':'Привязать к задаче');
      saveBtn.disabled=!canSubmit();
      unlinkBtn.disabled=busy;
    };

    const syncView=()=>{
      tabExisting.setAttribute('aria-pressed',String(mode==='existing'));
      tabNew.setAttribute('aria-pressed',String(mode==='new'));
      existingPane.hidden=mode!=='existing';
      newPane.hidden=mode!=='new';
      if(mode==='existing')renderChoices();
      updateCliPreview();
      syncButtons();
    };

    foot.append(unlinkBtn,cancelBtn,saveBtn);
    syncView();
    dialog.showModal();
  }

  function renderScenarioRunCardCompact(run,opts={}){
    const rid=run.run_id||run.id;
    const isBlocked=scenarioRunIsBlockedOnly(run);
    const dispStatus=isBlocked?'blocked':run.status;
    const dispLabel=isBlocked?'Заблокирован (ошибка)':(SCN_STATUS_LABEL[run.status]||run.status);
    const counts=run.step_counts||{},total=counts.total||0,done=(counts.done||0)+(counts.skipped||0);
    const hasWaitingGate=(counts.waiting_human||0)>0&&['running','waiting'].includes(run.status);
    const siblingIds=Array.isArray(opts.siblingIds)?opts.siblingIds:[];

    const openModal=openerEl=>{
      scenariosState.pinnedDeepLinkRunId='';
      scenariosState.selectedRunId=rid;
      if(typeof window.openScenarioRunWindow==='function'){
        window.openScenarioRunWindow(rid,{
          openerEl,
          siblingIds,
          preloadedDetail:scenariosState.runDetail?.run?.run_id===rid?scenariosState.runDetail:null,
          onMutate:()=>loadScenarios(),
        });
      }else{
        loadScenarioRun(rid);
      }
    };

    const wrap=make('div','scn-run-row-card'+(rid===scenariosState.selectedRunId?' is-active':'')+(hasWaitingGate?' is-waiting':'')+(dispStatus==='failed'||dispStatus==='blocked'?' is-failed':''));
    const mainBtn=toolButton('',e=>openModal(e.currentTarget),'scn-run-row-main');
    mainBtn.setAttribute('aria-pressed',String(rid===scenariosState.selectedRunId));

    const colIdentity=make('div','scn-run-col-id');
    const titleLine=make('div','scn-run-title-line');
    titleLine.append(make('strong','',(run.scenario_title||run.scenario_id)+' · v'+(run.scenario_version||1)+(run.is_baseline?' ★':'')));
    if(run.run_kind&&run.run_kind!=='prod'){
      titleLine.append(make('span','scn-pill-badge '+(run.run_kind==='eval'?'tpl':'count'),run.run_kind));
    }
    const subMeta=make('div','scn-run-submeta');
    subMeta.append(make('code','',rid));
    if(run.project_id)subMeta.append(make('span','','· '+run.project_id));
    if(opts.showTaskBadge&&run.user_task_id){
      subMeta.append(make('span','scn-pill-badge count','📋 '+cut(run.user_task_title||run.user_task_id,36)));
    }
    colIdentity.append(titleLine,subMeta);

    const colProg=make('div','scn-run-col-prog');
    const prog=make('div','scn-progress'),fill=make('i');
    fill.style.width=(total?Math.round(done*100/total):0)+'%';
    prog.append(fill);
    const stepInfo=make('div','scn-run-submeta');
    stepInfo.append(make('span','',done+'/'+total+' шагов'));
    if(counts.waiting_human)stepInfo.append(make('span','scn-inline-warn','⏳ ждёт ответа: '+counts.waiting_human));
    if(counts.failed)stepInfo.append(make('span','scn-inline-err','✕ ошибок: '+counts.failed));
    else if(counts.blocked)stepInfo.append(make('span','scn-inline-err','! блок: '+counts.blocked));
    colProg.append(prog,stepInfo);

    const colStatus=make('div','scn-run-col-status');
    colStatus.append(make('span','scn-status st-'+dispStatus,dispLabel));
    if(run.updated_at)colStatus.append(make('small','',dateText(run.updated_at)));

    mainBtn.append(colIdentity,colProg,colStatus);
    wrap.append(mainBtn);

    const actCol=make('div','scn-run-col-actions');
    if(hasWaitingGate){
      actCol.append(toolButton('⏳ Ответить',e=>{e.stopPropagation();openModal(e.currentTarget);},'small scn-btn-primary'));
    }else{
      actCol.append(toolButton('Открыть ⤢',e=>{e.stopPropagation();openModal(e.currentTarget);},'small primary'));
    }
    if((run.run_kind||'prod')!=='eval'){
      actCol.append(toolButton(
        opts.prominentLinkButton?'🔗 Привязать к задаче':(run.user_task_id?'🔗 Задача':'🔗 Привязать'),
        e=>{e.stopPropagation();openLinkRunTaskDialog(run);},
        opts.prominentLinkButton?'small primary':'small'
      ));
    }
    wrap.append(actCol);
    return wrap;
  }

  function renderRunsGroupedByTaskColumn(col,filteredRuns){
    const scopeProject=scenariosState.scope.startsWith('project:')?scenariosState.scope.slice(8):'';
    const grouped=scenarioGroupRunsByTask(
      filteredRuns,
      list(scenariosState.data?.tasks),
      {
        includeEmptyTasks:Boolean(scenariosState.showEmptyTasks),
        projectFilter:scopeProject,
        taskFilterId:scenariosState.taskFilterId||'',
      }
    );

    if(scenariosState.taskFilterId){
      const tInfo=resolveKnownTask(scenariosState.taskFilterId);
      const pillBar=make('div','scn-task-filter-bar');
      pillBar.append(
        make('span','','Фильтр по задаче: '),
        make('strong','',tInfo?.title||scenariosState.taskFilterId),
        toolButton('Показать все задачи',()=>{scenariosState.taskFilterId='';renderScenarios();},'small')
      );
      col.append(pillBar);
    }

    if(!grouped.taskGroups.length&&!grouped.unlinkedRuns.length&&!grouped.evalRuns.length){
      col.append(make('div','tools-inline-note','Нет запусков или задач, подходящих под выбранный фильтр.'));
      return;
    }

    // Auto-expand the task containing the currently selected run, or the first active/waiting task on first render
    const selectedRunObj=filteredRuns.find(r=>(r.run_id||r.id)===scenariosState.selectedRunId);
    if(selectedRunObj?.user_task_id&&!expandedScenarioTasks.has('closed:'+selectedRunObj.user_task_id)){
      expandedScenarioTasks.add(selectedRunObj.user_task_id);
    }else if(!expandedScenarioTasks.size&&grouped.taskGroups.length){
      expandedScenarioTasks.add(grouped.taskGroups[0].taskId);
    }

    for(const grp of grouped.taskGroups){
      const isOpen=expandedScenarioTasks.has(grp.taskId);
      const det=make('details','scn-task-group'+(grp.stats.waiting?' has-waiting':'')+(grp.stats.failed?' has-failed':''));
      det.open=isOpen;
      det.addEventListener('toggle',()=>{
        if(det.open){
          expandedScenarioTasks.add(grp.taskId);
          expandedScenarioTasks.delete('closed:'+grp.taskId);
        }else{
          expandedScenarioTasks.delete(grp.taskId);
          expandedScenarioTasks.add('closed:'+grp.taskId);
        }
      });
      const sum=make('summary','scn-task-group-summary');
      const headTop=make('div','scn-task-group-top');
      const titleWrap=make('span','scn-task-group-title');
      titleWrap.append(make('span','scn-task-caret','▸'),make('strong','',grp.title));
      headTop.append(titleWrap,make('span','scn-pill-badge count',grp.stats.total+' зап.'));
      const badges=make('div','scn-task-group-badges');
      if(grp.project)badges.append(make('span','scn-pill-badge','проект: '+grp.project));
      if(grp.stage)badges.append(make('span','scn-pill-badge count',SCN_TASK_STAGE_LABEL[grp.stage]||grp.stage));
      if(grp.stats.waiting)badges.append(make('span','scn-status st-waiting','⏳ '+grp.stats.waiting+' ждёт ответа'));
      if(grp.stats.failed)badges.append(make('span','scn-status st-failed','✕ '+grp.stats.failed+' с ошибкой'));
      if(grp.stats.active)badges.append(make('span','scn-status st-running','● '+grp.stats.active+' в работе'));
      if(grp.stats.done&&!grp.stats.waiting&&!grp.stats.failed)badges.append(make('span','scn-status st-done','✓ '+grp.stats.done+' завершено'));
      sum.append(headTop,badges);
      if(grp.stats.stepsTotal>0){
        const prog=make('div','scn-progress');
        const fill=make('i');fill.style.width=Math.round(grp.stats.stepsDone*100/grp.stats.stepsTotal)+'%';
        prog.append(fill);sum.append(prog);
      }
      det.append(sum);

      const body=make('div','scn-task-group-body');
      const taskActs=make('div','scn-task-group-actions');
      const trackerLink=make('a','small','↗ Открыть задачу в Бэклоге');
      trackerLink.href=trackerTaskHref(grp.taskId,grp.project);
      const runAnotherBtn=toolButton('▶ Запустить сценарий',()=>{
        scenariosState.forTaskId=grp.taskId;
        scenariosState.forTaskProject=grp.project||'';
        scenariosState.subtab='definitions';
        scenariosState.scope='';
        const pf=$('project-filter');if(pf)pf.value='';
        renderScenarios();
      },'small');
      taskActs.append(trackerLink,runAnotherBtn);
      body.append(taskActs);

      if(!grp.runs.length){
        body.append(make('div','tools-inline-note','По этой задаче ещё нет запусков — нажмите «▶ Запустить сценарий», чтобы привязать первый прогон.'));
      }else{
        const grpRunIds=grp.runs.map(x=>x.run_id||x.id).filter(Boolean);
        for(const run of grp.runs){
          body.append(renderScenarioRunCardCompact(run,{prominentLinkButton:false,siblingIds:grpRunIds}));
        }
      }
      det.append(body);
      col.append(det);
    }

    if(grouped.unlinkedRuns.length){
      const unDet=make('details','scn-task-group is-unlinked');
      unDet.open=!unlinkedGroupCollapsed||!grouped.taskGroups.length;
      unDet.addEventListener('toggle',()=>{unlinkedGroupCollapsed=!unDet.open;});
      const unSum=make('summary','scn-task-group-summary');
      const unTop=make('div','scn-task-group-top');
      const unTitle=make('span','scn-task-group-title');
      unTitle.append(make('span','scn-task-caret','▸'),make('strong','','Запуски без привязки к задаче'));
      unTop.append(unTitle,make('span','scn-pill-badge count',grouped.unlinkedRuns.length+' зап.'));
      unSum.append(unTop,make('div','tools-inline-note','Не засоряют Бэклог — привяжите нужные прогоны к задаче в 1 клик.'));
      unDet.append(unSum);
      const unBody=make('div','scn-task-group-body');
      for(const run of grouped.unlinkedRuns){
        unBody.append(renderScenarioRunCardCompact(run,{prominentLinkButton:true}));
      }
      unDet.append(unBody);
      col.append(unDet);
    }

    if(grouped.evalRuns.length){
      const evDet=make('details','scn-task-group is-eval');
      evDet.open=evalGroupExpanded||(!grouped.taskGroups.length&&!grouped.unlinkedRuns.length);
      evDet.addEventListener('toggle',()=>{evalGroupExpanded=evDet.open;});
      const evSum=make('summary','scn-task-group-summary');
      const evTop=make('div','scn-task-group-top');
      const evTitle=make('span','scn-task-group-title');
      evTitle.append(make('span','scn-task-caret','▸'),make('strong','','Эталонные прогоны (eval)'));
      evTop.append(evTitle,make('span','scn-pill-badge tpl',String(grouped.evalRuns.length)));
      evSum.append(evTop);
      evDet.append(evSum);
      const evBody=make('div','scn-task-group-body');
      for(const run of grouped.evalRuns){
        evBody.append(renderScenarioRunCardCompact(run,{prominentLinkButton:false}));
      }
      evDet.append(evBody);
      col.append(evDet);
    }
  }

  function renderRunDetailTaskBanner(r){
    if(!r||(r.run_kind||'prod')==='eval')return null;
    const box=make('div','scn-run-task-banner'+(r.user_task_id?' is-linked':' is-unlinked'));
    const info=make('div','scn-run-task-info');
    const acts=make('div','rule-actions');
    if(r.user_task_id){
      const ut=r.user_task||resolveKnownTask(r.user_task_id);
      const title=ut?.title||r.user_task_id;
      const stg=ut?.board_stage||ut?.work_state||ut?.tracker_state||'';
      const proj=ut?.project||'';
      info.append(
        make('span','tools-eyebrow','Задача Бэклога'),
        make('strong','',title)
      );
      const meta=make('div','rule-meta');
      meta.append(make('code','',r.user_task_id));
      if(proj)meta.append(make('span','','проект: '+proj));
      if(stg)meta.append(make('span','scn-pill-badge count',SCN_TASK_STAGE_LABEL[stg]||stg));
      info.append(meta);
      const trackerLink=make('a','small primary','↗ Открыть в Бэклоге');
      trackerLink.href=trackerTaskHref(r.user_task_id,proj);
      acts.append(
        trackerLink,
        toolButton('🔗 Сменить / отвязать',()=>openLinkRunTaskDialog(r),'small')
      );
    }else{
      info.append(
        make('strong','','Прогон пока не привязан к задаче Бэклога'),
        make('span','tools-inline-note','Привяжите его к существующей задаче или создайте новую — прогон аккуратно появится внутри карточки задачи.')
      );
      acts.append(toolButton('🔗 Привязать к задаче',()=>openLinkRunTaskDialog(r),'small primary'));
    }
    box.append(info,acts);
    return box;
  }

  window.openLinkRunTaskDialog=openLinkRunTaskDialog;
  window.renderScenariosReturnBridge=renderScenariosReturnBridge;
