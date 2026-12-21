'use strict';

const loadHookSettings=(()=>{
  const url='/api/checkpoint-hooks';
  const root=$('hooks-list'),feedback=$('hooks-status'),retry=$('hooks-retry');
  const permissions=$('hooks-permissions');
  const modes=new Map([
    ['off','Хуки выключены'],
    ['remind','Только подсказка агенту'],
    ['once','Подсказка и проверка в конце'],
  ]);
  const descriptions={
    off:'Хуки не напоминают о чекпоинтах. Подсказка в правилах проекта остаётся.',
    remind:'Во время работы Richi может напомнить агенту записать важный результат в чекпоинт. Дополнительного вызова модели нет.',
    once:'Помимо подсказок, Richi может попросить агента проверить, нужен ли чекпоинт, если к концу ответа остался неучтённый результат. Возможен дополнительный платный вызов модели. Лимит — один раз за 10 минут для каждого чата агента в каждом рабочем пространстве.',
  };
  const drafts=new Map();
  let request=0,saving=false;

  const hooksEnabled=item=>item.status==='configured'&&modes.has(item.mode)&&item.mode!=='off';

  function showPermissions(agents){
    permissions.replaceChildren();
    const enabled=agents.filter(hooksEnabled);
    if(!enabled.length)return;
    permissions.append(make('strong','','Проверьте разрешения на запуск хуков'));
    const codex=enabled.some(item=>item.agent==='codex');
    if(codex){
      permissions.append('В Codex откройте ',make('code','','/hooks'),
        ' или Settings → Hooks и подтвердите доверие к проверенным командам Richi. ');
    }
    if(enabled.some(item=>item.agent!=='codex')){
      permissions.append(codex?'Если другой агент':'Если агент',
        ' запросит разрешение, проверьте команды Richi и подтвердите их запуск. ');
    }
    permissions.append('После смены режима откройте новый чат.');
  }

  function statusText(item){
    if(item.status==='not_configured')return 'Не подключён';
    if(item.status==='conflict'||!modes.has(item.mode))return 'Не удалось проверить';
    if(item.status==='repair_required')return 'Обновите хуки · '+modes.get(item.mode);
    return modes.get(item.mode);
  }

  function hookRow(item,editing,expanded){
    const row=make('details','hook-row'),title=make('summary','hook-agent');
    const {agent,name,mode,status}=item;
    row.setAttribute('name','checkpoint-agents');
    row.dataset.agent=agent;
    row.open=agent===expanded;
    const repair=status==='repair_required';
    const connected=(status==='configured'||repair)&&modes.has(mode);
    const pending=make('span','hook-pending','Не сохранено');
    pending.hidden=true;
    title.append(make('strong','',name),pending,make('span','hook-state',statusText(item)));
    row.append(title);
    if(!connected){
      const hint=make('div','hook-command');
      const command='richi setup --agent '+agent;
      hint.append(status==='not_configured'?'Подключить в терминале':'Проверить настройки',
        make('code','',command+(status==='conflict'?' --status':'')));
      row.append(hint);
      return row;
    }
    const form=make('form','hook-form'),choices=make('fieldset','hook-choices');
    choices.setAttribute('aria-label','Режим для '+name);
    const submit=make('button','',repair?'Обновить':'Сохранить');
    submit.type='submit';
    submit.setAttribute('aria-label',submit.textContent+' режим для '+name);
    const actions=make('div','hook-actions'),note=make('div','hook-note');
    note.id='hooks-note-'+agent;
    note.setAttribute('aria-live','polite');
    choices.setAttribute('aria-describedby',note.id);
    let selected=drafts.get(agent)?.selected||mode;
    function update(){
      const changed=selected!==mode;
      submit.disabled=!editing||(!changed&&!repair);
      submit.classList.toggle('primary',!submit.disabled);
      pending.hidden=!changed;
      note.hidden=selected==='off'||(submit.disabled&&!hooksEnabled(item));
      if(note.hidden)note.textContent='';
      else if(agent==='codex')note.textContent=submit.disabled
        ?'Проверьте разрешения Richi в /hooks или Settings → Hooks. После смены режима откройте новый чат.'
        :'После сохранения проверьте разрешения в /hooks.';
      else note.textContent='Если агент запросит разрешение, проверьте команды Richi.';
    }
    for(const [value,label] of modes){
      const choice=make('label'),input=make('input');
      input.type='radio';
      input.name='mode';
      input.value=value;
      input.checked=value===selected;
      input.addEventListener('change',()=>{
        if(!input.checked)return;
        feedback.textContent='';
        selected=value;
        if(selected===mode)drafts.delete(agent);
        else drafts.set(agent,{selected,expected:mode});
        update();
      });
      const copy=make('span','hook-copy');
      copy.append(make('strong','',label),make('span','',descriptions[value]));
      choice.append(input,copy);
      choices.append(choice);
    }
    choices.disabled=!editing;
    actions.append(note);
    if(editing)actions.append(submit);
    form.append(choices,actions);
    form.addEventListener('submit',event=>{
      event.preventDefault();
      if(!saving&&editing&&!submit.disabled&&!mapStoreChanged)save(item,selected);
    });
    row.append(form);
    update();
    return row;
  }

  let expanded='';
  function rememberExpanded(){
    if(root.childElementCount)expanded=root.querySelector('.hook-row[open]')?.dataset.agent||'';
  }

  function render(data,message='',focusAgent=''){
    if(!Array.isArray(data?.agents)||!data.agents.length)throw new Error('Empty hook settings');
    const editing=data.editing===true&&Boolean(ruleSecret);
    if(!editing)drafts.clear();
    if(data.agents.some(item=>item.status==='recovery_required')){
      drafts.clear();
      permissions.replaceChildren();
      root.replaceChildren();
      root.removeAttribute('aria-busy');
      feedback.textContent='Настройка Richi была прервана. Выполните в терминале команду для восстановления и обновите список.';
      feedback.append(' ',make('code','','richi status'));
      $('hooks-guide').hidden=true;
      retry.hidden=false;
      return;
    }
    const changed=[];
    for(const item of data.agents){
      const draft=drafts.get(item.agent);
      if(draft&&(draft.expected!==item.mode||!['configured','repair_required'].includes(item.status))){
        drafts.delete(item.agent);
        changed.push(item.name);
      }
    }
    if(changed.length)message+=' Текущий режим изменился. Проверьте выбор для '+changed.join(', ')+'.';
    rememberExpanded();
    const rows=data.agents.map(item=>hookRow(item,editing,expanded));
    root.replaceChildren(...rows);
    root.removeAttribute('aria-busy');
    $('hooks-guide').hidden=false;
    $('hooks-access').hidden=editing;
    feedback.textContent=message.trim();
    showPermissions(data.agents);
    if(focusAgent&&expanded===focusAgent&&state.mode==='settings'&&settingsSection()==='hooks'){
      rows[data.agents.findIndex(item=>item.agent===focusAgent)]?.querySelector('input:checked')?.focus({preventScroll:true});
    }
  }

  function problem(error,agent,mode){
    if(error.code==='unsupported')return 'Установленная версия Richi не поддерживает настройку хуков. Обновите программу запуска Richi. Одного режима dev недостаточно.';
    if(error.code==='stale')return 'Режим изменили в другом окне. Проверьте текущий выбор.';
    if(error.code==='busy')return 'Идёт другая настройка. Повторите попытку чуть позже.';
    if(error.code==='not_configured')return 'Подключение изменилось. Проверьте настройки агента.';
    if(error.code==='recovery_required')return 'Предыдущая настройка прервана. Выполните в терминале richi status.';
    if(error.code==='conflict'&&agent)return 'Проверьте причину отказа в терминале. Команда не изменит настройки. '+
      'richi setup --agent '+agent+' --checkpoint-hooks '+mode+' --dry-run';
    return '';
  }

  async function load(message=''){
    if(saving||mapStoreChanged)return;
    const token=++request,version=ruleKeyVersion;
    rememberExpanded();
    root.replaceChildren();
    root.setAttribute('aria-busy','true');
    retry.hidden=true;
    $('hooks-access').hidden=true;
    $('hooks-guide').hidden=true;
    permissions.replaceChildren();
    feedback.textContent='Проверяем подключения…';
    try{
      const data=await readMapData(url);
      if(token!==request||mapStoreChanged)return;
      if(version!==ruleKeyVersion)return load(message);
      render(data,message);
    }catch(error){
      if(token!==request)return;
      const reason=problem(error)||'Не удалось проверить режимы хуков.';
      feedback.textContent=message&&message!==reason?message+' '+reason:reason;
      retry.hidden=false;
      root.removeAttribute('aria-busy');
    }
  }

  async function save(item,mode){
    const version=ruleKeyVersion;
    saving=true;
    ++request;
    root.setAttribute('aria-busy','true');
    const restore=root.contains(document.activeElement);
    root.querySelectorAll('fieldset,button').forEach(control=>{control.disabled=true;});
    feedback.textContent='Сохраняем режим для '+item.name+'…';
    let reload='';
    try{
      const data=await sendMapChange(url,{agent:item.agent,mode,expected:item.mode});
      const saved=data.agents?.find(agent=>agent.agent===item.agent);
      if(version!==ruleKeyVersion||saved?.mode!==mode||saved.status!=='configured')throw new Error('Unconfirmed change');
      drafts.delete(item.agent);
      const focus=restore&&document.activeElement===document.body?item.agent:'';
      const next=data.agents.some(hooksEnabled)?'':' Откройте новый чат.';
      render(data,'Режим для '+item.name+' сохранён.'+next,focus);
    }catch(error){
      if(error.code!=='busy')drafts.delete(item.agent);
      reload=editKeyProblem(error)||problem(error,item.agent,mode)||'Не удалось подтвердить сохранение. Проверьте текущий режим.';
    }finally{
      saving=false;
    }
    if(reload)await load(reload);
  }

  retry.addEventListener('click',()=>load());
  return load;
})();
