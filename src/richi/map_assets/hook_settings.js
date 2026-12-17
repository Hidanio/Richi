'use strict';

const loadHookSettings=(()=>{
  const url='/api/checkpoint-hooks';
  const root=$('hooks-list'),feedback=$('hooks-status'),retry=$('hooks-retry');
  const modes=new Map([['off','Выкл.'],['remind','Напоминать'],['once','Ещё один ход']]);
  const drafts=new Map();
  let request=0,saving=false;

  function statusText(item){
    if(item.status==='not_configured')return 'Не подключён';
    if(item.status==='conflict'||!modes.has(item.mode))return 'Не удалось проверить';
    if(item.status==='repair_required')return 'Обновите хуки · '+modes.get(item.mode);
    return item.mode==='off'?'Хуки выключены':item.mode==='once'?'Дополнительный ход разрешён':'Без дополнительного хода';
  }

  function hookRow(item,editing){
    const row=make('div','hook-row'),title=make('div','hook-agent');
    const {agent,name,mode,status}=item;
    const repair=status==='repair_required';
    const connected=(status==='configured'||repair)&&modes.has(mode);
    const saved=make('span','hook-state',statusText(item));
    title.append(make('strong','',name),saved);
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
    const note=make('div','hook-note');
    note.id='hooks-note-'+agent;
    note.setAttribute('aria-live','polite');
    choices.setAttribute('aria-describedby',note.id);
    let selected=drafts.get(agent)?.selected||mode;
    function update(){
      const changed=selected!==mode;
      submit.disabled=!editing||(!changed&&!repair);
      submit.classList.toggle('primary',!submit.disabled);
      const text=[];
      saved.textContent=changed?'Сохранено · '+modes.get(mode):statusText(item);
      if(selected==='once'&&(changed||repair))text.push('Возможен дополнительный платный вызов модели.');
      if(agent==='codex'&&selected!=='off')text.push('Подтвердите доверие к командам в меню /hooks в Codex.');
      note.textContent=text.join(' ');
      note.hidden=!note.textContent;
    }
    for(const [value,label] of modes){
      const choice=make('label'),input=make('input');
      input.type='radio';
      input.name='mode';
      input.value=value;
      input.checked=value===selected;
      input.addEventListener('change',()=>{
        if(!input.checked)return;
        selected=value;
        if(selected===mode)drafts.delete(agent);
        else drafts.set(agent,{selected,expected:mode});
        update();
      });
      choice.append(input,make('span','',label));
      choices.append(choice);
    }
    choices.disabled=!editing;
    form.append(choices);
    if(editing)form.append(submit);
    form.addEventListener('submit',event=>{
      event.preventDefault();
      if(!saving&&editing&&!submit.disabled&&!mapStoreChanged)save(item,selected);
    });
    row.append(form,note);
    update();
    return row;
  }

  function render(data,message='',focusAgent=''){
    if(!Array.isArray(data?.agents)||!data.agents.length)throw new Error('Empty hook settings');
    const editing=data.editing===true&&Boolean(ruleSecret);
    if(!editing)drafts.clear();
    if(data.agents.some(item=>item.status==='recovery_required')){
      drafts.clear();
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
    const rows=data.agents.map(item=>hookRow(item,editing));
    root.replaceChildren(...rows);
    root.removeAttribute('aria-busy');
    $('hooks-guide').hidden=false;
    $('hooks-access').hidden=editing;
    feedback.textContent=message.trim();
    if(focusAgent&&state.mode==='settings'&&settingsSection()==='hooks'){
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
    root.replaceChildren();
    root.setAttribute('aria-busy','true');
    retry.hidden=true;
    $('hooks-access').hidden=true;
    $('hooks-guide').hidden=true;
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
      render(data,'Режим для '+item.name+' сохранён. Откройте новый чат.',focus);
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
