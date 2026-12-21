'use strict';
  // scenario-blocks-pure: begin. No DOM here: tests run these lines under Node alongside scenarios-pure.
  function scenarioIsBlock(item){
    const def=item?.definition&&typeof item.definition==='object'?item.definition:item;
    return listFallback(def?.tags).some(t=>String(t||'').trim().toLowerCase()==='block');
  }
  function listFallback(v){return Array.isArray(v)?v:[];}
  function scenarioRewriteOuterStepRefs(step,redirects){
    const copy=JSON.parse(JSON.stringify(step));
    scenarioRewriteStepRefs(copy,'steps',redirects);
    return copy;
  }
  function scenarioCanReplaceSubgraph(steps,selectedIds){
    const sel=new Set(listFallback(selectedIds));
    const items=listFallback(steps);
    if(!sel.size)return {ok:false,reason:'Выберите хотя бы один шаг.'};
    if(sel.size>=items.length)return {ok:true};
    const ancByStep=new Map(items.map(s=>[s.id,scenarioAncestors(items,s.id)]));
    for(const u of items){
      if(u.type==='memory.record'&&u.params?.evidence_from&&sel.has(u.id)!==sel.has(u.params.evidence_from)){
        return {ok:false,reason:'Включите шаг записи и его источник артефактов evidence_from в один кубик.'};
      }
      if(sel.has(u.id))continue;
      if(u.type==='memory.record'&&u.params?.verified_by&&sel.has(u.params.verified_by)){
        return {ok:false,reason:'Невыбранный шаг «'+(u.title||u.id)+'» проверяется через verified_by выбранным шагом «'+u.params.verified_by+'» — включите оба шага в кубик или снимите замену.'};
      }
      const uAnc=ancByStep.get(u.id)||new Set();
      const hasSelAncestor=[...sel].some(sid=>uAnc.has(sid));
      if(!hasSelAncestor)continue;
      const hasSelDescendant=[...sel].some(sid=>(ancByStep.get(sid)||new Set()).has(u.id));
      if(hasSelDescendant){
        return {ok:false,reason:'Между выбранными шагами находится невыбранный шаг «'+(u.title||u.id)+'» — сжатие в один блок создало бы цикл.'};
      }
    }
    return {ok:true};
  }
  function scenarioExtractBlockFromSteps(rawDraft,selectedIds,meta={}){
    const draft=scenarioNormalizeDraft(rawDraft);
    const selSet=new Set(listFallback(selectedIds));
    const chosen=draft.steps.filter(s=>selSet.has(s.id));
    if(!chosen.length)throw new Error('Выберите хотя бы один шаг для сохранения в кубик.');
    if(chosen.some(s=>s.type==='memory.record'&&s.params?.evidence_from&&!selSet.has(s.params.evidence_from))){
      throw new Error('Включите в кубик шаг с артефактами для evidence_from.');
    }

    const blockInputs={};
    const callBindings={};
    const externalNeedSet=new Set();
    for(const st of chosen){
      for(const n of listFallback(st.needs)){
        if(!selSet.has(n))externalNeedSet.add(n);
      }
    }

    const ensureUpstreamInput=(extStepId,field,shapingFilter='')=>{
      const srcKey=extStepId+'.'+(field||'summary')+(shapingFilter?('|'+shapingFilter):'');
      const rawName=('from_'+extStepId+'_'+(field||'summary')).toLowerCase().replace(/[^a-z0-9_]+/g,'_').replace(/^[^a-z]+/,'').slice(0,44)||'upstream_data';
      let inName=rawName,c=2;
      while((draft.inputs&&draft.inputs[inName])||(blockInputs[inName]&&blockInputs[inName]._srcKey!==srcKey)){
        inName=rawName.slice(0,40)+'_'+c++;
      }
      if(!blockInputs[inName]){
        const srcStep=draft.steps.find(x=>x.id===extStepId);
        blockInputs[inName]={
          type:'text',
          title:'Данные из «'+(srcStep?.title||extStepId)+'»',
          required:true,
          _srcKey:srcKey,
        };
        callBindings[inName]='{{steps.'+extStepId+'.'+(field||'summary')+(shapingFilter?(' | '+shapingFilter):'')+'}}';
        externalNeedSet.add(extStepId);
      }
      return inName;
    };

    const scanAndRewriteText=(txt,requireShell=false)=>{
      let out='';
      for(const pt of scenarioParseTokens(String(txt??''))){
        if(pt.type!=='token'){out+=pt.value;continue;}
        if(pt.root==='inputs'&&draft.inputs&&draft.inputs[pt.target]){
          if(!blockInputs[pt.target]){
            blockInputs[pt.target]=JSON.parse(JSON.stringify(draft.inputs[pt.target]));
            callBindings[pt.target]='{{inputs.'+pt.target+'}}';
          }
          out+=pt.raw;
          continue;
        }
        if(pt.root==='steps'&&!selSet.has(pt.target)){
          const rawFlts=String(pt.filter||'').split('|').map(s=>s.trim()).filter(Boolean);
          const hasShell=rawFlts.length&&rawFlts[rawFlts.length-1]==='shell';
          const shaping=(hasShell?rawFlts.slice(0,-1):rawFlts).join(' | ');
          const inName=ensureUpstreamInput(pt.target,pt.field||'summary',shaping);
          const innerFlt=(requireShell||hasShell)?' | shell':'';
          out+='{{inputs.'+inName+innerFlt+'}}';
          continue;
        }
        out+=pt.raw;
      }
      return out;
    };

    const scanCond=cond=>{
      const s=String(cond||'').trim();
      if(!s)return '';
      for(const m of s.matchAll(/\binputs\.([a-z][a-z0-9_]*)\b/g)){
        const nm=m[1];
        if(draft.inputs&&draft.inputs[nm]&&!blockInputs[nm]){
          blockInputs[nm]=JSON.parse(JSON.stringify(draft.inputs[nm]));
          callBindings[nm]='{{inputs.'+nm+'}}';
        }
      }
      if(/\bsteps\.([a-z][a-z0-9_-]*)\b/.test(s)){
        const hasExt=[...s.matchAll(/\bsteps\.([a-z][a-z0-9_-]*)\b/g)].some(m=>!selSet.has(m[1]));
        if(hasExt)return '';
      }
      return s;
    };

    const extractedSteps=chosen.map(orig=>{
      const st=JSON.parse(JSON.stringify(orig));
      st.needs=listFallback(st.needs).filter(n=>selSet.has(n));
      if(st.title)st.title=scanAndRewriteText(st.title,false);
      if(st.if){
        const cleanedIf=scanCond(st.if);
        if(cleanedIf)st.if=cleanedIf;else delete st.if;
      }
      const p=st.params||{};
      if(st.type==='instruction'&&p.text!==undefined)p.text=scanAndRewriteText(p.text,false);
      else if(st.type==='skill'&&p.instruction!==undefined)p.instruction=scanAndRewriteText(p.instruction,false);
      else if(st.type==='command'){
        if(p.command!==undefined)p.command=scanAndRewriteText(p.command,true);
        if(p.cwd!==undefined)p.cwd=scanAndRewriteText(p.cwd,false);
      }else if(st.type==='storage'){
        if(p.text!==undefined)p.text=scanAndRewriteText(p.text,false);
        if(p.artifact_id!==undefined)p.artifact_id=scanAndRewriteText(p.artifact_id,false);
        if(p.artifact_type!==undefined)p.artifact_type=scanAndRewriteText(p.artifact_type,false);
      }else if(st.type==='gate'&&p.question!==undefined)p.question=scanAndRewriteText(p.question,false);
      else if(st.type==='checklist'&&Array.isArray(p.items)){
        p.items=p.items.map(it=>Object.assign({},it,{text:scanAndRewriteText(it.text||'',false)}));
      }else if(st.type==='memory.recall'&&p.query!==undefined)p.query=scanAndRewriteText(p.query,false);
      else if(st.type==='memory.brief'&&p.question!==undefined)p.question=scanAndRewriteText(p.question,false);
      else if(st.type==='memory.record'){
        if(p.title!==undefined)p.title=scanAndRewriteText(p.title,false);
        if(p.summary!==undefined)p.summary=scanAndRewriteText(p.summary,false);
        if(p.entry_id!==undefined)p.entry_id=scanAndRewriteText(p.entry_id,false);
        if(p.verified_by&&!selSet.has(p.verified_by)){
          delete p.verified_by;
          if(p.knowledge_state==='confirmed')p.knowledge_state='hypothesis';
        }
      }else if(st.type==='compare'){
        if(p.step&&!selSet.has(p.step)){
          st.type='instruction';
          st.params={text:'Сравнить метрики с эталоном'};
        }else if(p.baseline_run!==undefined){
          p.baseline_run=scanAndRewriteText(p.baseline_run,false);
        }
      }else if(st.type==='condition'&&p.expr!==undefined){
        p.expr=scanCond(p.expr)||'true';
      }else if(st.type==='scenario'&&p.inputs&&typeof p.inputs==='object'){
        for(const [ik,iv] of Object.entries(p.inputs)){
          if(typeof iv==='string')p.inputs[ik]=scanAndRewriteText(iv,false);
        }
      }
      if(st.matrix&&typeof st.matrix==='object'){
        for(const [mk,mv] of Object.entries(st.matrix)){
          if(typeof mv==='string'){
            const mToks=scenarioParseTokens(mv);
            const only=mToks.length===1&&mToks[0].type==='token'?mToks[0]:null;
            if(only&&only.root==='inputs'&&draft.inputs&&draft.inputs[only.target]){
              if(!blockInputs[only.target]){
                blockInputs[only.target]=JSON.parse(JSON.stringify(draft.inputs[only.target]));
                callBindings[only.target]='{{inputs.'+only.target+'}}';
              }
            }else if(only&&only.root==='steps'&&!selSet.has(only.target)){
              externalNeedSet.add(only.target);
              st.matrix[mk]=['default'];
            }
          }
        }
      }
      if(Array.isArray(st.checks)){
        st.checks=st.checks.map(chk=>chk&&chk.kind==='file_exists'&&typeof chk.path==='string'
          ?Object.assign({},chk,{path:scanAndRewriteText(chk.path,false)})
          :chk);
      }
      return st;
    });

    for(const v of Object.values(blockInputs))delete v._srcKey;
    const rawTags=Array.isArray(meta.tags)?meta.tags:[];
    const mergedTags=[...new Set(['block',...rawTags.map(t=>String(t||'').trim()).filter(Boolean)])];
    const blockDef=scenarioNormalizeDraft({
      format:'richi-scenario',
      format_version:1,
      id:String(meta.id||'reusable-block').trim(),
      title:String(meta.title||chosen[0].title||'Новый кубик').trim(),
      description:String(meta.description||'').trim(),
      tags:mergedTags,
      inputs:blockInputs,
      steps:extractedSteps,
      layout:{positions:scenarioAutoLayout(extractedSteps)},
    });
    const canReplace=scenarioCanReplaceSubgraph(draft.steps,selectedIds);
    return {blockDef,externalNeeds:[...externalNeedSet],callBindings,canReplace};
  }
  function scenarioReplaceStepsWithBlock(rawDraft,selectedIds,blockStepId,blockDef,callBindings={},scope=''){
    const draft=scenarioNormalizeDraft(rawDraft);
    const check=scenarioCanReplaceSubgraph(draft.steps,selectedIds);
    if(!check.ok)throw new Error(check.reason);
    const selSet=new Set(listFallback(selectedIds));
    const externalNeeds=[];
    for(const st of draft.steps){
      if(!selSet.has(st.id))continue;
      for(const n of listFallback(st.needs)){
        if(!selSet.has(n)&&!externalNeeds.includes(n))externalNeeds.push(n);
      }
    }
    const used=new Set(draft.steps.filter(s=>!selSet.has(s.id)).map(s=>s.id));
    let finalId=String(blockStepId||'block_step').toLowerCase().replace(/[^a-z0-9_-]+/g,'_').replace(/^[^a-z]+/,'').slice(0,44)||'block_step';
    if(used.has(finalId)){
      let i=2;while(used.has(finalId.slice(0,42)+'_'+i))i++;
      finalId=finalId.slice(0,42)+'_'+i;
    }
    const params={scenario:blockDef.id};
    if(scope&&['global','project','builtin'].includes(scope))params.scope=scope;
    if(callBindings&&Object.keys(callBindings).length)params.inputs=Object.assign({},callBindings);
    const blockNode={id:finalId,type:'scenario',title:blockDef.title||blockDef.id,needs:externalNeeds,params};

    const redirectMap=new Map([...selSet].map(sid=>[sid,finalId]));
    const nextSteps=[];
    let inserted=false,firstPos=null;
    for(const st of draft.steps){
      if(selSet.has(st.id)){
        if(!firstPos&&draft.layout?.positions?.[st.id])firstPos=draft.layout.positions[st.id];
        if(!inserted){nextSteps.push(blockNode);inserted=true;}
        continue;
      }
      let cp=JSON.parse(JSON.stringify(st));
      if(Array.isArray(cp.needs)&&cp.needs.some(n=>selSet.has(n))){
        const m=[];
        for(const n of cp.needs){
          const mapped=selSet.has(n)?finalId:n;
          if(!m.includes(mapped))m.push(mapped);
        }
        cp.needs=m;
      }
      cp=scenarioRewriteOuterStepRefs(cp,redirectMap);
      nextSteps.push(cp);
    }
    draft.steps=nextSteps;
    if(draft.layout?.positions){
      for(const sid of selSet)delete draft.layout.positions[sid];
      draft.layout.positions[finalId]=firstPos||{x:SCN_PAD,y:SCN_PAD};
    }
    return {draft:scenarioNormalizeDraft(draft),blockStepId:finalId};
  }
  function scenarioSummarizeImportSurface(def){
    const steps=listFallback(def?.steps);
    const commands=[],skills=[],instructions=[],storageSteps=[],prompts=[],memoryReads=[],memoryRecords=[],subScenarios=[],conditions=[],checks=new Set();
    for(const st of steps){
      const p=st.params||{};
      if(st.if)conditions.push({stepId:st.id,kind:'if',expr:String(st.if)});
      if(st.matrix&&typeof st.matrix==='object'&&Object.keys(st.matrix).length){
        conditions.push({stepId:st.id,kind:'matrix',expr:JSON.stringify(st.matrix)});
      }
      if(st.type==='command'){
        commands.push({stepId:st.id,command:String(p.command||''),cwd:p.cwd?String(p.cwd):''});
      }else if(st.type==='skill'){
        const allSk=[p.skill?.default,...Object.values(p.skill?.per_agent||{})].filter(Boolean);
        skills.push({stepId:st.id,skill:allSk.join(' / ')||'?',instruction:String(p.instruction||'')});
      }else if(st.type==='instruction'){
        instructions.push({stepId:st.id,text:String(p.text||''),preview:String(p.text||'').slice(0,240)});
      }else if(st.type==='storage'){
        storageSteps.push({
          stepId:st.id,
          text:String(p.text||''),
          preview:String(p.text||'').slice(0,240),
          artifactId:p.artifact_id?String(p.artifact_id):'',
          artifactType:p.artifact_type?String(p.artifact_type):'',
        });
      }else if(st.type==='gate'){
        prompts.push({stepId:st.id,kind:'gate',text:String(p.question||'')});
      }else if(st.type==='checklist'){
        prompts.push({stepId:st.id,kind:'checklist',text:listFallback(p.items).map(x=>x?.text||'').join('; ')});
      }else if(st.type==='memory.recall'){
        memoryReads.push({stepId:st.id,kind:'memory.recall',query:String(p.query||'')});
      }else if(st.type==='memory.brief'){
        memoryReads.push({stepId:st.id,kind:'memory.brief',query:String(p.question||''),forPlanning:p.for_planning===true});
      }else if(st.type==='memory.record'){
        memoryRecords.push({
          stepId:st.id,kind:p.kind||'decision',state:p.knowledge_state||'hypothesis',
          verifiedBy:p.verified_by||'',evidenceFrom:p.evidence_from||'',
          entryId:p.entry_id||'',title:p.title||'',summary:p.summary||'',
        });
      }else if(st.type==='scenario'){
        subScenarios.push({stepId:st.id,scenario:p.scenario||'?',scope:p.scope||'',inputs:p.inputs||{}});
      }else if(st.type==='condition'){
        conditions.push({stepId:st.id,kind:'condition',expr:String(p.expr||'')});
      }
      for(const c of listFallback(st.checks))if(c&&c.kind)checks.add(c.kind);
    }
    const secrets=Object.entries(def?.inputs||{}).filter(([,s])=>s?.type==='secret').map(([k])=>k);
    const requiresTrust=Boolean(
      steps.length||commands.length||skills.length||instructions.length||storageSteps.length||prompts.length
      ||memoryReads.length||memoryRecords.length||subScenarios.length
      ||conditions.length||secrets.length||checks.size||def?.run_title
    );
    return {
      commands,skills,instructions,storageSteps,prompts,memoryReads,memoryRecords,
      subScenarios,conditions,secrets,checks:[...checks].sort(),requiresTrust,
    };
  }
  function scenarioImportRecordText(record){
    const header='['+record.stepId+'] '+record.kind+' · state='+record.state
      +(record.verifiedBy?' (verified_by: '+record.verifiedBy+')':'');
    const evidence=record.evidenceFrom
      ?'При записи Richi перенесёт ссылки на артефакты и связанные с ними замеры из успешных отчётов шага «'+record.evidenceFrom+'» (evidence_from).'
      :'';
    return [header,evidence,record.entryId,record.title,record.summary].filter(Boolean).join('\n');
  }
  function scenarioImportCommands(def,opts={}){
    const id=String(def?.id||'block').trim()||'block';
    const fileName=String(opts.fileName||(id+(scenarioIsBlock(def)?'.richi-block.json':'.richi-scenario.json')));
    const scopeFlags=opts.scope==='project'&&opts.projectId
      ?['--project',scnShellQuote(opts.projectId)]
      :['--global'];
    const storeFlags=listFallback(opts.mapStore).map(scnShellQuote);
    const base=['richi',...storeFlags,'scenario','import',scnShellQuote(fileName),...scopeFlags];
    const inspectCmd=[...base,'--inspect'].join(' ');
    const applyFlags=opts.replace?['--replace']:[];
    const trustHex=opts.sha256&&/^[0-9a-f]{64}$/i.test(opts.sha256)?opts.sha256:'<SHA256_FROM_INSPECT>';
    const trustCmd=[...base,...applyFlags,'--trust-sha256',trustHex].join(' ');
    return inspectCmd+'\n'+trustCmd;
  }
  function scenarioBuildPortableBundle(recordOrDef,opts={}){
    const raw=recordOrDef?.definition&&typeof recordOrDef.definition==='object'?recordOrDef.definition:recordOrDef;
    const def=scenarioNormalizeDraft(raw);
    if(opts.ensureBlockTag){
      const cur=listFallback(def.tags);
      if(!cur.some(t=>String(t).toLowerCase()==='block'))def.tags=['block',...cur];
    }
    return def;
  }
  function scenarioParsePortableBundle(rawText){
    let parsed;
    try{parsed=JSON.parse(String(rawText||''));}
    catch(err){throw new Error('Некорректный JSON: '+err.message);}
    if(!parsed||typeof parsed!=='object'||Array.isArray(parsed)){
      throw new Error('Ожидается JSON-объект определения сценария или кубика.');
    }
    const candidate=(parsed.definition&&typeof parsed.definition==='object'&&!Array.isArray(parsed.definition))
      ?parsed.definition
      :parsed;
    if(candidate.format!==undefined&&candidate.format!=='richi-scenario'){
      throw new Error('Неизвестный формат «'+String(candidate.format)+'» (ожидается richi-scenario).');
    }
    if(!Array.isArray(candidate.steps)||!candidate.steps.length){
      throw new Error('В JSON отсутствует непустой список шагов steps.');
    }
    const def=scenarioNormalizeDraft(candidate);
    const err=scenarioValidateDraft(def);
    if(err)throw new Error(err);
    return {definition:def,surface:scenarioSummarizeImportSurface(def)};
  }
  // scenario-blocks-pure: end.
  async function unpackEditorBlock(ed,draft,stepId,target,isOpen){
    const original=JSON.stringify(ed.draft),scope=ed.scope,project=ed.project_id;
    const response=await fetch('/api/scenarios/inline',{
      method:'POST',headers:{'Content-Type':'application/json'},
      body:JSON.stringify({draft:scenarioNormalizeDraft(draft),step:stepId,target,project:ed.project_id||null}),
    });
    const data=await response.json();
    if(!response.ok)throw new Error(data.error||('HTTP '+response.status));
    if(scenariosState.editing!==ed||!isOpen())return [];
    if(ed.scope!==scope||ed.project_id!==project||JSON.stringify(ed.draft)!==original)throw new Error('Черновик изменился. Повторите разворачивание кубика.');
    const known=new Set(draft.steps.filter(s=>s.id!==stepId).map(s=>s.id));
    const inserted=data.draft.steps.filter(s=>!known.has(s.id)).map(s=>s.id);
    pushScenarioUndo(ed);
    ed.draft=data.draft;
    ensureDraftPositions(ed.draft);
    scenariosState.selectedStepId=inserted[0];
    scenariosState.lintResult=null;
    markScenarioDirty(ed);
    return inserted;
  }


  function allScenarioCatalogEntries(){
    const stored=list(scenariosState.data?.scenarios);
    const builtins=list(scenariosState.data?.builtin_templates);
    return {stored,builtins,all:[...stored,...builtins]};
  }
  function scenarioBlockReference(item){
    return {scenario:item.id,scope:item.builtin?'builtin':item.scope};
  }
  function isScenarioVisibleInContext(item,contextScope='',contextProject=''){
    if(!item)return false;
    if(item.builtin||item.scope==='builtin'||item.scope==='global')return true;
    if(item.scope==='project'){
      if(contextScope==='global')return false;
      if(contextScope==='project')return Boolean(contextProject)&&item.project_id===contextProject;
      if(contextProject)return item.project_id===contextProject;
      return false;
    }
    return false;
  }
  function resolveScenarioTargetRecord(scenarioId,reqScope='',contextScope='',contextProject=''){
    const sid=String(scenarioId||'').trim();
    if(!sid)return null;
    const {stored,builtins}=allScenarioCatalogEntries();
    const retiredMap=typeof scenariosState!=='undefined'?scenariosState?.data?.platform?.retired_builtins:null;
    const retiredHit=()=>{
      const r=retiredMap&&retiredMap[sid];
      return r&&r.legacy_definition?{id:sid,scope:'builtin',builtin:true,retired:true,hint:r.hint||'',definition:r.legacy_definition}:null;
    };
    if(reqScope==='builtin')return builtins.find(x=>x.id===sid)||retiredHit();
    if(reqScope==='global')return stored.find(x=>x.id===sid&&x.scope==='global')||null;
    const effScope=contextScope||(scenariosState.scope.startsWith('project:')?'project':'global');
    const effProj=effScope==='project'?(contextProject||(scenariosState.scope.startsWith('project:')?scenariosState.scope.slice(8):'')):'';
    if(reqScope==='project'){
      if(!effProj)return null;
      return stored.find(x=>x.id===sid&&x.scope==='project'&&x.project_id===effProj)||null;
    }
    if(effProj){
      const projHit=stored.find(x=>x.id===sid&&x.scope==='project'&&x.project_id===effProj);
      if(projHit)return projHit;
    }
    return stored.find(x=>x.id===sid&&x.scope==='global')||builtins.find(x=>x.id===sid)||retiredHit();
  }
  function downloadTextFile(filename,content){
    const blob=new Blob([content],{type:'application/json;charset=utf-8'});
    const href=URL.createObjectURL(blob);
    const a=make('a');
    a.href=href;a.download=filename;a.hidden=true;
    document.body.append(a);
    a.click();
    setTimeout(()=>{a.remove();URL.revokeObjectURL(href);},250);
  }
  function openBlockExportDialog(item){
    const def=scenarioBuildPortableBundle(item,{ensureBlockTag:scenarioIsBlock(item)});
    const jsonText=JSON.stringify(def,null,2)+'\n';
    const fileName=(def.id||'block')+(scenarioIsBlock(def)?'.richi-block.json':'.richi-scenario.json');
    const panel=ruleDialog('Экспорт JSON: '+(def.title||def.id),scenarioScopeText(item)+' · '+def.id);
    const {dialog,body,foot}=panel;
    body.append(make('p','tools-inline-note','Переносимый JSON в стандартном формате richi-scenario (v'+def.format_version+'). Его можно скачать файлом, отправить коллеге, положить в репозиторий или импортировать в другой workspace через вкладку «Кубики» либо команду richi scenario import.'));
    const actRow=make('div','rule-actions');
    const dlBtn=toolButton('⬇ Скачать '+fileName,()=>{
      downloadTextFile(fileName,jsonText);
      announce('Файл '+fileName+' скачан');
    },'small scn-btn-primary');
    const copyBtn=toolButton('Скопировать JSON',async()=>{
      try{await navigator.clipboard.writeText(jsonText);copyBtn.textContent='Скопировано ✓';setTimeout(()=>copyBtn.textContent='Скопировать JSON',1500);}
      catch{copyBtn.textContent='Выделите текст ниже';}
    },'small');
    actRow.append(dlBtn,copyBtn);
    body.append(actRow);
    const ta=make('textarea','scn-json-modal-ta');
    ta.readOnly=true;ta.spellcheck=false;ta.value=jsonText;
    body.append(ta);
    const cliFold=make('details','tools-fold');
    cliFold.append(make('summary','','Команды терминала (экспорт и импорт с проверкой SHA-256)'));
    const cliBox=make('div');cliBox.style.display='grid';cliBox.style.gap='8px';cliBox.style.marginTop='8px';
    const expCmd=['richi',...list(state.mapStore).map(scnShellQuote),'scenario','export',scnShellQuote(def.id),...(item.builtin?['--builtin']:item.scope==='global'?['--global']:item.project_id?['--project',scnShellQuote(item.project_id)]:[]),'--out',scnShellQuote(fileName)].join(' ');
    const impCmds=scenarioImportCommands(def,{
      fileName,
      scope:item.scope==='project'?'project':'global',
      projectId:item.project_id||'',
      mapStore:state.mapStore,
      sha256:item.sha256||'',
    });
    const showExp=ruleCommandBox(cliBox,scenarioCommandHint('1. Экспорт в файл и 2-шаговый импорт с проверкой SHA-256'));
    showExp(expCmd+'\n'+impCmds);
    cliFold.append(cliBox);
    body.append(cliFold);
    foot.append(toolButton('Закрыть',()=>dialog.close(),'primary'));
    dialog.showModal();dlBtn.focus();
  }
  function openBlockImportDialog(defaultAsBlock=true){
    const panel=ruleDialog(defaultAsBlock?'Импорт кубика (JSON)':'Импорт сценария или кубика (JSON)','Загрузите файл .json или вставьте код заготовки');
    const {dialog,form,body,foot}=panel;
    const fileRow=make('div','scn-import-drop');
    const fileIn=make('input');fileIn.type='file';fileIn.accept='.json,application/json';
    const fileHint=make('div','tools-inline-note','Выберите файл .json (экспортированный кубик, сценарий или пакет из каталога) либо вставьте JSON ниже.');
    fileRow.append(fileIn,fileHint);
    body.append(fileRow);

    const ta=make('textarea','scn-json-modal-ta');
    ta.placeholder='{\n  "format": "richi-scenario",\n  "format_version": 1,\n  "id": "my-block",\n  "title": "Мой кубик",\n  "tags": ["block"],\n  "steps": [...]\n}';
    ta.spellcheck=false;
    body.append(ruleField('Содержимое JSON',ta));

    const metaGrid=make('div','scn-meta-grid');
    const idInp=make('input');idInp.type='text';idInp.placeholder='Заполнится из JSON';idInp.spellcheck=false;
    const scopeSel=make('select');
    scopeSel.add(new Option('Глобально (весь workspace)','global'));
    for(const [pid,pname] of scenarioProjectNames())scopeSel.add(new Option('Проект · '+pname,'project:'+pid));
    if(scenariosState.scope.startsWith('project:'))scopeSel.value=scenariosState.scope;
    const catSel=make('select');
    const importCats=scenarioResolveCategories(scenariosState.data?.custom_categories,[...list(scenariosState.data?.scenarios),...list(scenariosState.data?.builtin_templates)]);
    catSel.add(new Option('— Из JSON / без категории —','__auto__'));
    catSel.add(new Option('Без категории',''));
    for(const c of importCats.engineering)catSel.add(new Option((c.icon?c.icon+' ':'')+c.title,c.id));
    if(importCats.system)catSel.add(new Option('⚙ '+importCats.system.title,importCats.system.id));
    for(const c of importCats.custom)catSel.add(new Option('🏷 '+c.title,c.id));
    const catFieldWrap=ruleField('Категория сценария',catSel);
    catFieldWrap.hidden=Boolean(defaultAsBlock);
    metaGrid.append(ruleField('ID при сохранении',idInp),ruleField('Область сохранения',scopeSel),catFieldWrap);
    body.append(metaGrid);

    const blockTagLbl=make('label','check-label'),blockTagCb=make('input');
    blockTagCb.type='checkbox';blockTagCb.checked=Boolean(defaultAsBlock);
    blockTagLbl.append(blockTagCb,document.createTextNode('Пометить тегом block (показывать на вкладке «Кубики» и в быстрой палитре вставок)'));
    body.append(blockTagLbl);

    const replaceLbl=make('label','check-label'),replaceCb=make('input');
    replaceCb.type='checkbox';replaceCb.checked=false;
    replaceLbl.append(replaceCb,document.createTextNode('Обновить существующий сценарий/кубик, если такой ID уже занят в выбранной области'));
    replaceLbl.hidden=true;
    body.append(replaceLbl);

    const previewBox=make('div','scn-import-preview');previewBox.hidden=true;
    body.append(previewBox);

    const trustAckLbl=make('label','check-label'),trustAckCb=make('input');
    trustAckCb.type='checkbox';trustAckCb.checked=false;
    trustAckLbl.append(trustAckCb,document.createTextNode('Я проверил все команды, промпты, записи в память и вложенные кубики в этом JSON'));
    trustAckLbl.hidden=true;
    body.append(trustAckLbl);

    const problem=ruleProblem(body),showCmd=ruleCommandBox(body,scenarioCommandHint('2-шаговый импорт через CLI (--inspect → --trust-sha256)'));

    let parsedState=null,idManuallyEdited=false,loadedFileName='';
    const findExisting=(sid,scVal)=>{
      const isProj=scVal.startsWith('project:'),pid=isProj?scVal.slice(8):null;
      return list(scenariosState.data?.scenarios).find(s=>s.id===sid&&s.scope===(isProj?'project':'global')&&(s.project_id||null)===pid)||null;
    };
    const buildEditedDef=()=>{
      if(!parsedState)return null;
      const def=scenarioClone(parsedState.definition);
      const targetId=idInp.value.trim()||def.id;
      if(targetId)def.id=targetId;
      if(blockTagCb.checked&&!scenarioIsBlock(def))def.tags=['block',...list(def.tags)];
      else if(!blockTagCb.checked&&!scenarioIsBlock(parsedState.definition))def.tags=list(def.tags).filter(t=>String(t).toLowerCase()!=='block');
      if(!scenarioIsBlock(def)&&catSel.value!=='__auto__'){
        if(catSel.value)def.category=catSel.value;
        else delete def.category;
      }
      return scenarioNormalizeDraft(def);
    };
    const appendSurfaceDetail=(parent,label,items)=>{
      if(!items.length)return;
      const wrap=make('div');wrap.style.display='grid';wrap.style.gap='4px';wrap.style.marginTop='4px';
      wrap.append(make('strong','tools-inline-note',label));
      for(const txt of items){
        const pre=make('pre','scn-code-inline');
        pre.style.margin='0';pre.style.whiteSpace='pre-wrap';pre.style.wordBreak='break-word';pre.style.fontSize='12px';
        pre.textContent=txt;
        wrap.append(pre);
      }
      parent.append(wrap);
    };
    const refreshPreview=()=>{
      problem('');previewBox.replaceChildren();
      const raw=ta.value.trim();
      if(!raw){parsedState=null;previewBox.hidden=true;replaceLbl.hidden=true;trustAckLbl.hidden=true;return;}
      try{
        const res=scenarioParsePortableBundle(raw);
        parsedState=res;
        if(!idManuallyEdited)idInp.value=res.definition.id;
        const targetId=idInp.value.trim()||res.definition.id;
        const existing=findExisting(targetId,scopeSel.value);
        replaceLbl.hidden=!existing;
        if(!existing)replaceCb.checked=false;
        const surf=res.surface,def=res.definition;
        catFieldWrap.hidden=blockTagCb.checked||scenarioIsBlock(def);
        previewBox.hidden=false;
        trustAckLbl.hidden=!rulesState.editing||!surf.requiresTrust;
        const head=make('div','scn-run-top');
        head.append(
          make('strong','',(surf.requiresTrust?'⚠ Проверьте поверхность безопасности: «':'✓ Проверено: «')+(def.title||targetId)+'»'),
          make('span','scn-pill-badge count',plural(def.steps.length,['шаг','шага','шагов']))
        );
        previewBox.append(head);
        const inKeys=Object.keys(def.inputs||{});
        if(def.category&&!scenarioIsBlock(def))previewBox.append(make('div','scn-muted-note','Категория в JSON: '+def.category));
        if(inKeys.length)previewBox.append(make('div','scn-muted-note','Входные параметры: '+inKeys.join(', ')));
        if(surf.secrets.length)previewBox.append(make('div','scn-muted-note','Секретные входы: '+surf.secrets.join(', ')));
        if(surf.checks.length)previewBox.append(make('div','scn-muted-note','Проверки отчётов: '+surf.checks.join(', ')));
        if(surf.subScenarios.length){
          appendSurfaceDetail(previewBox,'Вложенные кубики / сценарии ('+surf.subScenarios.length+'):',
            surf.subScenarios.map(s=>'['+s.stepId+'] '+s.scenario+(s.scope?' (scope: '+s.scope+')':'')+'\n'+JSON.stringify(s.inputs,null,2)));
          const rMap=scenariosState?.data?.platform?.retired_builtins;
          const ctxIsProj=scopeSel.value.startsWith('project:');
          const ctxScope=ctxIsProj?'project':'global',ctxProj=ctxIsProj?scopeSel.value.slice(8):'';
          const priorSet=new Set(
            (existing&&replaceCb.checked?list(existing.definition?.steps):[])
              .filter(st=>st&&st.type==='scenario')
              .map(st=>st.id+'::'+(st.params?.scope||'')+'::'+(st.params?.scenario||''))
          );
          const retiredSubNotes=[];
          for(const s of surf.subScenarios){
            if(priorSet.has(s.stepId+'::'+(s.scope||'')+'::'+s.scenario))continue;
            const rec=resolveScenarioTargetRecord(s.scenario,s.scope||'',ctxScope,ctxProj);
            if(rec?.retired){
              retiredSubNotes.push('«'+s.stepId+'» → '+s.scenario+': '+(rec.hint||'выведен из библиотеки'));
            }else if(!rec&&(!s.scope||s.scope==='builtin')&&rMap?.[s.scenario]){
              retiredSubNotes.push('«'+s.stepId+'» → '+s.scenario+': '+(rMap[s.scenario].hint||'выведен из библиотеки'));
            }
          }
          if(retiredSubNotes.length){
            toolWarning(previewBox,'Пакет ссылается на выведенный из библиотеки встроенный шаблон ('+retiredSubNotes.join('; ')+'). Сохранение нового определения будет отклонено — нажмите «Открыть в конструкторе» ниже, чтобы развернуть кубик или заменить шаг.');
          }
        }
        if(surf.commands.length){
          appendSurfaceDetail(previewBox,'Консольные команды ('+surf.commands.length+', без сокращений):',
            surf.commands.map(c=>'['+c.stepId+'] '+c.command+(c.cwd?'  # cwd: '+c.cwd:'')));
        }
        if(surf.skills.length){
          appendSurfaceDetail(previewBox,'Вызовы скиллов ('+surf.skills.length+'):',
            surf.skills.map(s=>'['+s.stepId+'] '+s.skill+(s.instruction?'\n'+s.instruction:'')));
        }
        if(surf.instructions.length){
          appendSurfaceDetail(previewBox,'Инструкции агенту ('+surf.instructions.length+'):',
            surf.instructions.map(i=>'['+i.stepId+'] '+i.text));
        }
        if(surf.storageSteps.length){
          appendSurfaceDetail(previewBox,'Операции с Хранилищем артефактов ('+surf.storageSteps.length+'):',
            surf.storageSteps.map(s=>'['+s.stepId+(s.artifactId?' · id='+s.artifactId:'')+(s.artifactType?' · type='+s.artifactType:'')+'] '+s.text));
        }
        if(surf.prompts.length){
          appendSurfaceDetail(previewBox,'Вопросы и чек-листы человеку ('+surf.prompts.length+'):',
            surf.prompts.map(p=>'['+p.stepId+' · '+p.kind+'] '+p.text));
        }
        if(surf.memoryRecords.length){
          appendSurfaceDetail(previewBox,'Запись в память знаний ('+surf.memoryRecords.length+'):',
            surf.memoryRecords.map(scenarioImportRecordText));
        }
        if(surf.memoryReads.length){
          appendSurfaceDetail(previewBox,'Чтение памяти ('+surf.memoryReads.length+'):',
            surf.memoryReads.map(m=>'['+m.stepId+' · '+m.kind+(m.forPlanning?' · подсказки для плана':'')+'] '+m.query));
        }
        if(surf.conditions.length){
          appendSurfaceDetail(previewBox,'Условия и матрицы ('+surf.conditions.length+'):',
            surf.conditions.map(c=>'['+c.stepId+' · '+c.kind+'] '+c.expr));
        }
        if(existing)previewBox.append(make('div','tools-inline-note','⚠ В выбранной области уже есть «'+targetId+'» (v'+existing.version+'). Включите галочку замены выше или измените ID.'));
      }catch(err){
        parsedState=null;previewBox.hidden=true;replaceLbl.hidden=true;trustAckLbl.hidden=true;
        problem(err.message);
      }
    };
    fileIn.addEventListener('change',async()=>{
      const f=fileIn.files&&fileIn.files[0];if(!f)return;
      if(f.size>512*1024){problem('Файл превышает лимит 512 КБ.');return;}
      idManuallyEdited=false;trustAckCb.checked=false;loadedFileName=f.name||'';
      ta.value=await f.text();
      refreshPreview();
    });
    ta.addEventListener('input',()=>{trustAckCb.checked=false;refreshPreview();});
    idInp.addEventListener('input',()=>{idManuallyEdited=true;refreshPreview();});
    scopeSel.addEventListener('change',refreshPreview);
    replaceCb.addEventListener('change',refreshPreview);
    catSel.addEventListener('change',refreshPreview);
    blockTagCb.addEventListener('change',()=>{catFieldWrap.hidden=blockTagCb.checked;refreshPreview();});

    const cancel=toolButton('Отмена',()=>dialog.close());
    const dlEditedBtn=toolButton('⬇ Скачать JSON',()=>{
      refreshPreview();
      const def=buildEditedDef();
      if(!def)return;
      const fname=(def.id||'block')+(scenarioIsBlock(def)?'.richi-block.json':'.richi-scenario.json');
      downloadTextFile(fname,JSON.stringify(def,null,2)+'\n');
      loadedFileName=fname;
      announce('Подготовленный файл '+fname+' скачан');
    });
    const openCanvasBtn=toolButton('Открыть в конструкторе',()=>{
      refreshPreview();
      const def=buildEditedDef();
      if(!def)return;
      const isProj=scopeSel.value.startsWith('project:'),pid=isProj?scopeSel.value.slice(8):'';
      const existing=replaceCb.checked?findExisting(def.id,scopeSel.value):null;
      dialog.close();
      openScenarioEditorWithDraft(def,{scope:isProj?'project':'global',project_id:pid,existing,returnSubtab:defaultAsBlock?'blocks':'definitions'});
    });
    const submit=make('button','scn-btn-primary',rulesState.editing?'Импортировать и сохранить':'Показать команду CLI');
    submit.type='submit';
    foot.append(cancel,dlEditedBtn,openCanvasBtn,submit);

    const renderImportCli=(def,isProj,pid,existing)=>{
      const fname=loadedFileName||((def.id||'block')+(scenarioIsBlock(def)?'.richi-block.json':'.richi-scenario.json'));
      showCmd(scenarioImportCommands(def,{
        fileName:fname,
        scope:isProj?'project':'global',
        projectId:pid,
        replace:Boolean(existing),
        mapStore:state.mapStore,
      }));
    };

    form.addEventListener('submit',async event=>{
      event.preventDefault();
      refreshPreview();
      if(!parsedState){if(!ta.value.trim())problem('Выберите JSON-файл или вставьте JSON заготовки.');return;}
      const def=buildEditedDef();
      const targetId=def.id;
      if(!SCN_ID_RE.test(targetId)){problem('Некорректный ID сценария/кубика.');return;}
      const isProj=scopeSel.value.startsWith('project:'),pid=isProj?scopeSel.value.slice(8):'';
      const existing=findExisting(targetId,scopeSel.value);
      if(existing&&!replaceCb.checked){
        problem('ID «'+targetId+'» уже существует в выбранной области. Отметьте галочку замены или укажите новый ID.');
        return;
      }
      if(!rulesState.editing){
        renderImportCli(def,isProj,pid,existing);
        return;
      }
      if(parsedState.surface.requiresTrust&&!trustAckCb.checked){
        problem('Подтвердите галочкой выше, что вы проверили команды, инструкции и вложенные кубики перед импортом.');
        return;
      }
      const request=existing
        ?{action:'update',id:targetId,scope:isProj?'project':'global',expected_updated_at:existing.updated_at,definition:def,source:'map-import'}
        :{action:'add',scope:isProj?'project':'global',definition:def,source:'map-import'};
      if(isProj)request.project=pid;
      await saveFromForm(panel,submit,{
        busy:'Импортируем…',
        send:()=>sendScenarioChange(request),
        explain:err=>editKeyProblem(err)||err.message,
        problem,
        saved:()=>{
          scenariosState.outcome=(scenarioIsBlock(def)?'Кубик':'Сценарий')+' «'+def.id+'» импортирован.';
          announce(scenariosState.outcome);
          loadScenarios();
        },
        failed:async err=>{if(err.code==='conflict'){await loadScenarios();return 'Запись изменилась параллельно — повторите импорт.';}return '';},
        lost:msg=>{scenariosState.error=msg;renderScenarios();},
        commands:()=>{renderImportCli(def,isProj,pid,existing);renderScenarios();},
        label:()=>{submit.textContent=rulesState.editing?'Импортировать и сохранить':'Показать команду CLI';},
      });
    });
    dialog.showModal();
  }
  function openScenarioEditorWithDraft(def,opts={}){
    const prep=raw=>{
      const d=scenarioNormalizeDraft(scenarioClone(raw));
      if(!d.inputs||typeof d.inputs!=='object')d.inputs={};
      if(!Array.isArray(d.tags))d.tags=[];
      ensureDraftPositions(d);
      return d;
    };
    const existing=opts.existing||null;
    const clean=prep(def);
    if(existing)clean.id=existing.id;
    const baseDef=existing?prep(existing.definition):scenarioClone(clean);
    const scope=existing?existing.scope:(opts.scope||'global');
    const projectId=existing?(existing.project_id||''):(opts.project_id||'');
    scenariosState.editing={
      mode:existing?'update':'add',
      fromCopy:!existing,
      returnSubtab:opts.returnSubtab||(scenarioIsBlock(clean)?'blocks':'definitions'),
      idTouched:existing?true:Boolean(clean.id),
      baselineIdTouched:existing?true:Boolean(clean.id),
      invalidFields:new Map(),
      original:existing,
      scope,
      project_id:projectId,
      expected_updated_at:existing?(existing.updated_at||null):null,
      draft:clean,
      baseline:baseDef,
      baselineScope:scope,
      baselineProject:projectId,
      undoStack:[],
      dirty:existing?scenarioDraftChanged(clean,baseDef):true,
    };
    scenariosState.selectedStepId=clean.steps[0]?.id||'';
    scenariosState.saveError='';scenariosState.commandText='';scenariosState.showJson=false;
    scenariosState.cameraFitNeeded=true;scenariosState.lintResult=null;
    scenariosState.subtab='definitions';
    renderScenarios();
    syncScenarioTabBadge();
  }
  function openNewBlockEditor(){
    const baseScope=scenariosState.scope.startsWith('project:')?'project':'global';
    const baseProject=scenariosState.scope.startsWith('project:')?scenariosState.scope.slice(8):'';
    const def={
      format:'richi-scenario',format_version:1,
      id:uniqueScenarioId('block-preset'),
      title:'Новый кубик',
      description:'Переиспользуемая заготовка шагов для вставки в сценарии.',
      tags:['block'],
      inputs:{
        focus:{type:'string',title:'Область / контекст',default:'текущая задача'},
      },
      steps:[
        {id:'prepare',type:'memory.brief',title:'1. Подтянуть контекст из памяти',needs:[],params:{question:'{{inputs.focus}}',limit:8,include_past_runs:true}},
        {id:'act',type:'instruction',title:'2. Выполнить шаг заготовки',needs:['prepare'],params:{text:'С учётом контекста ({{steps.prepare.summary}}) выполни проверку по теме «{{inputs.focus}}».'}},
      ],
    };
    ensureDraftPositions(def);
    scenariosState.editing={
      mode:'add',
      fromCopy:false,
      returnSubtab:'blocks',
      idTouched:false,
      baselineIdTouched:false,
      invalidFields:new Map(),
      original:null,
      scope:baseScope,
      project_id:baseProject,
      expected_updated_at:null,
      draft:def,
      baseline:scenarioClone(def),
      baselineScope:baseScope,
      baselineProject:baseProject,
      undoStack:[],
      dirty:false,
    };
    scenariosState.selectedStepId=def.steps[0]?.id||'';
    scenariosState.saveError='';scenariosState.commandText='';scenariosState.showJson=false;
    scenariosState.cameraFitNeeded=true;scenariosState.lintResult=null;
    scenariosState.subtab='definitions';
    renderScenarios();
    syncScenarioTabBadge();
  }
  function openInsertBlockDialog(ed,afterStepId=''){
    const def=ed.draft;
    const panel=ruleDialog('Вставить кубик или под-сценарий','Выберите готовую заготовку — вставьте одним узлом или разверните в отдельные шаги');
    const {dialog,body,foot}=panel;
    const searchIn=make('input');searchIn.type='search';searchIn.placeholder='Поиск по названию, ID, тегу или шагам…';searchIn.autocomplete='off';
    body.append(searchIn);
    const listWrap=make('div','scn-block-picker-list');
    body.append(listWrap);

    const anchorId=afterStepId||(list(def.steps).some(s=>s.id===scenariosState.selectedStepId)?scenariosState.selectedStepId:(def.steps[def.steps.length-1]?.id||''));
    const insertLinked=item=>{
      const targetDef=item.definition||{};
      pushScenarioUndo(ed);
      const stepId=uniqueStepId(def.steps,'block_'+item.id.replace(/[^a-zA-Z0-9]+/g,'_'));
      const defaultInputs={};
      for(const [inName,spec] of Object.entries(targetDef.inputs||{})){
        if(def.inputs&&def.inputs[inName])defaultInputs[inName]='{{inputs.'+inName+'}}';
        else if(spec?.default!==undefined)defaultInputs[inName]=spec.default;
      }
      const params=scenarioBlockReference(item);
      if(Object.keys(defaultInputs).length)params.inputs=defaultInputs;
      const newStep={
        id:stepId,
        type:'scenario',
        title:targetDef.title||item.id,
        needs:anchorId?[anchorId]:[],
        params,
      };
      def.steps.push(newStep);
      const posMap=ensureDraftPositions(def);
      const anchorPos=anchorId&&posMap[anchorId]?posMap[anchorId]:{x:SCN_PAD,y:SCN_PAD};
      posMap[stepId]={x:anchorPos.x+(anchorId?SCN_NODE_W+SCN_COL_GAP:0),y:anchorPos.y};
      scenariosState.selectedStepId=stepId;
      scenariosState.lintResult=null;
      markScenarioDirty(ed);
      dialog.close();
      announce('Добавлен кубик «'+(targetDef.title||item.id)+'»');
      renderScenarios();
    };
    const insertUnpacked=async item=>{
      const target=item.definition||{};
      const draft=JSON.parse(JSON.stringify(def));
      const id=uniqueStepId(draft.steps,item.id.replace(/[^a-zA-Z0-9]+/g,'_'));
      const params=scenarioBlockReference(item);
      draft.steps.push({id,type:'scenario',title:target.title||item.id,needs:anchorId?[anchorId]:[],params});
      const positions=ensureDraftPositions(draft);
      const anchor=positions[anchorId]||{x:SCN_PAD,y:SCN_PAD};
      positions[id]={x:anchor.x+(anchorId?SCN_NODE_W+SCN_COL_GAP:0),y:anchor.y};
      try{
        const inserted=await unpackEditorBlock(ed,draft,id,target,()=>dialog.open);
        if(!inserted.length)return;
        dialog.close();
        announce('Развёрнуто '+plural(inserted.length,['шаг','шага','шагов'])+' из «'+(target.title||item.id)+'»');
        renderScenarios();
      }catch(err){
        problem.textContent=err.message;
      }
    };
    const problem=make('div','tools-error');
    problem.setAttribute('role','alert');
    body.append(problem);

    const renderList=()=>{
      listWrap.replaceChildren();
      const q=normalized(searchIn.value);
      const {all}=allScenarioCatalogEntries();
      const candidates=all.filter(item=>{
        if(!isScenarioVisibleInContext(item,ed.scope,ed.project_id||''))return false;
        if(item.id===def.id&&!item.builtin&&item.scope===ed.scope&&(item.project_id||'')===(ed.project_id||''))return false;
        if(!q)return true;
        const d=item.definition||{};
        const hay=[item.id,d.title,d.description,...list(d.tags),...list(d.steps).map(s=>s.title||s.id)].map(normalized).join(' ');
        return q.split(/\s+/).filter(Boolean).every(w=>hay.includes(w));
      }).sort((a,b)=>{
        const ab=scenarioIsBlock(a)?0:1,bb=scenarioIsBlock(b)?0:1;
        if(ab!==bb)return ab-bb;
        return String(a.definition?.title||a.id).localeCompare(String(b.definition?.title||b.id),'ru');
      });
      if(!candidates.length){
        listWrap.append(make('div','tools-inline-note','Подходящих кубиков и сценариев не найдено.'));
        return;
      }
      for(const item of candidates){
        const d=item.definition||{},meta=typeof scenarioDisplayMeta==='function'?scenarioDisplayMeta(item):{title:d.title||item.id,description:d.description||''},isBlk=scenarioIsBlock(item),stepsCnt=list(d.steps).length;
        const card=make('div','scn-block-pick-row');
        const main=make('div','scn-block-pick-main');
        const top=make('div','scn-node-head-left');
        top.append(
          make('span','scn-pill-badge '+(isBlk?'project':'count'),isBlk?'🧩 Кубик':'Сценарий'),
          make('strong','',meta.title||d.title||item.id),
          make('code','scn-card-id',item.id),
          make('span','scn-muted-note',scenarioScopeText(item)+' · '+plural(stepsCnt,['шаг','шага','шагов']))
        );
        main.append(top);
        if(meta.description)main.append(make('div','scn-muted-note',cut(meta.description,140)));
        const inNames=Object.keys(d.inputs||{});
        if(inNames.length)main.append(make('div','scn-muted-note','Входы: '+inNames.join(', ')));
        const acts=make('div','rule-actions');
        acts.append(
          toolButton('Вставить блоком',()=>insertLinked(item),'small scn-btn-primary'),
          toolButton('Развернуть шагами',()=>insertUnpacked(item),'small')
        );
        card.append(main,acts);
        listWrap.append(card);
      }
    };
    searchIn.addEventListener('input',renderList);
    renderList();
    foot.append(toolButton('Закрыть',()=>dialog.close()));
    dialog.showModal();searchIn.focus();
  }
  function openSaveAsBlockDialog(ed,preselectedStepIds=[]){
    const def=ed.draft,steps=list(def.steps);
    if(!steps.length)return;
    const chosen=new Set(preselectedStepIds.length?preselectedStepIds:(scenariosState.selectedStepId?[scenariosState.selectedStepId]:[steps[0].id]));
    const panel=ruleDialog('Сохранить шаги как переиспользуемый кубик','Выберите один или несколько шагов — они сохранятся на вкладке «Кубики»');
    const {dialog,form,body,foot}=panel;

    const stepsBox=make('div','scn-needs-grid');
    steps.forEach((st,idx)=>{
      const lbl=make('label','scn-needs-item'),cb=make('input');
      cb.type='checkbox';cb.checked=chosen.has(st.id);
      cb.addEventListener('change',()=>{
        if(cb.checked)chosen.add(st.id);else chosen.delete(st.id);
        syncExtractionPreview();
      });
      lbl.append(cb,document.createTextNode('#'+(idx+1)+' '+cut(prettyStepLabel(st),34)+' ('+(SCN_STEP_META[st.type]?.label||st.type)+')'));
      stepsBox.append(lbl);
    });
    body.append(ruleField('Какие шаги включить в кубик',stepsBox));

    const firstStep=steps.find(s=>chosen.has(s.id))||steps[0];
    const defaultTitle=(chosen.size===1?(prettyStepLabel(firstStep).replace(/^\d+\.\s*/,'')):('Блок: '+(def.title||def.id))).slice(0,120);
    const titleInp=make('input');titleInp.type='text';titleInp.value=defaultTitle;
    const idInp=make('input');idInp.type='text';idInp.spellcheck=false;
    idInp.value=uniqueScenarioId('block-'+(typeof ruleSlug==='function'&&ruleSlug(defaultTitle)||firstStep.id.replace(/_/g,'-')));
    let idTouched=false;
    titleInp.addEventListener('input',()=>{
      if(!idTouched&&typeof ruleSlug==='function'){
        const sl=ruleSlug(titleInp.value);
        if(sl)idInp.value=uniqueScenarioId('block-'+sl);
      }
      syncExtractionPreview();
    });
    idInp.addEventListener('input',()=>{idTouched=true;syncExtractionPreview();});

    const scopeSel=make('select');
    scopeSel.add(new Option('Глобально (во всех проектах workspace)','global'));
    for(const [pid,pname] of scenarioProjectNames())scopeSel.add(new Option('Только проект · '+pname,'project:'+pid));
    if(ed.scope==='project'&&ed.project_id)scopeSel.value='project:'+ed.project_id;
    const descInp=make('input');descInp.type='text';descInp.placeholder='Кратко: что делает этот кубик и когда его вставлять';

    const metaGrid=make('div','scn-meta-grid');
    metaGrid.append(ruleField('Название кубика',titleInp),ruleField('ID кубика',idInp),ruleField('Область хранения',scopeSel));
    body.append(metaGrid,ruleField('Описание (необязательно)',descInp));

    const replaceWrap=make('label','check-label'),replaceCb=make('input');
    replaceCb.type='checkbox';replaceCb.checked=false;
    replaceWrap.append(replaceCb,document.createTextNode('Сразу заменить выбранные шаги на текущем холсте этим кубиком'));
    body.append(replaceWrap);

    const previewNote=make('div','tools-inline-note');
    body.append(previewNote);
    const problem=ruleProblem(body),showCmd=ruleCommandBox(body,scenarioCommandHint('Команда создания кубика'));

    let currentExtract=null;
    const syncExtractionPreview=()=>{
      problem('');
      if(!chosen.size){currentExtract=null;replaceCb.disabled=true;previewNote.textContent='Отметьте хотя бы один шаг выше.';return;}
      try{
        const orderedIds=steps.filter(s=>chosen.has(s.id)).map(s=>s.id);
        const ext=scenarioExtractBlockFromSteps(def,orderedIds,{
          id:idInp.value.trim()||'block-custom',
          title:titleInp.value.trim()||'Новый кубик',
          description:descInp.value.trim(),
          tags:['block'],
        });
        currentExtract={...ext,orderedIds};
        replaceCb.disabled=!ext.canReplace.ok;
        if(!ext.canReplace.ok)replaceCb.checked=false;
        const inKeys=Object.keys(ext.blockDef.inputs||{});
        previewNote.textContent='В кубик войдёт '+plural(orderedIds.length,['шаг','шага','шагов'])
          +(inKeys.length?(' · авто-входы: '+inKeys.join(', ')):' · без входных параметров')
          +(!ext.canReplace.ok?(' · '+ext.canReplace.reason):'');
      }catch(err){
        currentExtract=null;problem(err.message);
      }
    };
    descInp.addEventListener('input',syncExtractionPreview);
    syncExtractionPreview();

    const cancel=toolButton('Отмена',()=>dialog.close());
    const submit=make('button','scn-btn-primary',rulesState.editing?'Сохранить кубик':'Показать команду');
    submit.type='submit';
    foot.append(cancel,submit);

    form.addEventListener('submit',async event=>{
      event.preventDefault();
      syncExtractionPreview();
      if(!currentExtract)return;
      const bDef=currentExtract.blockDef;
      const isProj=scopeSel.value.startsWith('project:'),pid=isProj?scopeSel.value.slice(8):'';
      const vErr=scenarioValidateDraft(bDef,{
        scope:isProj?'project':'global',
        projectId:pid,
        knownScenarios:allScenarioCatalogEntries().all,
        retiredBuiltins:scenariosState.data?.platform?.retired_builtins||null,
        priorDefinition:null,
      });
      if(vErr){problem(vErr);return;}
      if(ed.scope==='global'&&isProj&&replaceCb.checked){
        problem('Глобальный сценарий не может ссылаться на проектный кубик — выберите глобальную область для кубика или снимите галочку замены.');
        return;
      }
      if(ed.scope==='project'&&isProj&&pid!==(ed.project_id||'')&&replaceCb.checked){
        problem('Сценарий проекта «'+(ed.project_id||'')+'» не может ссылаться на кубик другого проекта «'+pid+'» — выберите текущий проект, глобальную область или снимите галочку замены.');
        return;
      }
      const request={action:'add',scope:isProj?'project':'global',definition:bDef,source:'extract-block'};
      if(isProj)request.project=pid;
      if(!rulesState.editing){showCmd(scenarioApplyCommand(request,state.mapStore));return;}
      await saveFromForm(panel,submit,{
        busy:'Сохраняем…',
        send:()=>sendScenarioChange(request),
        explain:err=>editKeyProblem(err)||err.message,
        problem,
        saved:async()=>{
          if(replaceCb.checked&&currentExtract.canReplace.ok){
            pushScenarioUndo(ed);
            const rep=scenarioReplaceStepsWithBlock(ed.draft,currentExtract.orderedIds,'block_'+bDef.id.replace(/[^a-zA-Z0-9]+/g,'_'),bDef,currentExtract.callBindings);
            ed.draft=rep.draft;
            ensureDraftPositions(ed.draft);
            scenariosState.selectedStepId=rep.blockStepId;
            scenariosState.lintResult=null;
            markScenarioDirty(ed);
          }
          scenariosState.outcome='Кубик «'+bDef.id+'» сохранён и доступен для вставки.';
          announce(scenariosState.outcome);
          await loadScenarios();
          renderScenarios();
        },
        failed:async err=>{if(err.code==='conflict')return 'Кубик с ID «'+bDef.id+'» уже существует — укажите другой ID.';return '';},
        lost:msg=>{scenariosState.error=msg;renderScenarios();},
        commands:()=>{showCmd(scenarioApplyCommand(request,state.mapStore));},
        label:()=>{submit.textContent=rulesState.editing?'Сохранить кубик':'Показать команду';},
      });
    });
    dialog.showModal();titleInp.focus();
  }
  function renderScenarioBlockInspector(ed,step,helpers){
    const {box,def,createRichPromptEditor,bindTextUndo,setActivePrompt}=helpers;
    const p=step.params||(step.params={scenario:''});
    if(!p.inputs||typeof p.inputs!=='object'||Array.isArray(p.inputs))p.inputs={};

    const pickerWrap=make('div','scn-skill-picker');
    const searchIn=make('input');searchIn.type='search';searchIn.placeholder='Поиск кубика или сценария по названию / ID…';searchIn.autocomplete='off';searchIn.spellcheck=false;
    const listBox=make('div','scn-skill-list');
    const renderChoices=()=>{
      listBox.replaceChildren();
      const q=normalized(searchIn.value);
      const {all}=allScenarioCatalogEntries();
      const selected=resolveScenarioTargetRecord(p.scenario,p.scope,ed.scope,ed.project_id);
      const items=all.filter(it=>{
        if(!isScenarioVisibleInContext(it,ed.scope,ed.project_id||''))return false;
        if(it.id===def.id&&!it.builtin&&it.scope===ed.scope&&(it.project_id||'')===(ed.project_id||''))return false;
        if(!q)return true;
        const d=it.definition||{};
        return [it.id,d.title,d.description,...list(d.tags)].map(normalized).join(' ').includes(q);
      }).sort((a,b)=>{
        const ab=scenarioIsBlock(a)?0:1,bb=scenarioIsBlock(b)?0:1;
        if(ab!==bb)return ab-bb;
        return String(a.definition?.title||a.id).localeCompare(String(b.definition?.title||b.id),'ru');
      });
      for(const it of items.slice(0,40)){
        const d=it.definition||{},chosen=it===selected;
        const btn=make('button','scn-skill-item');btn.type='button';
        btn.setAttribute('aria-pressed',String(chosen));
        const head=make('div','scn-skill-item-head');
        head.append(
          make('strong','',(chosen?'✓ ':'')+(scenarioIsBlock(it)?'🧩 ':'')+(d.title||it.id)),
          make('span','scn-node-badge',scenarioScopeText(it)+' · '+plural(list(d.steps).length,['шаг','шага','шагов']))
        );
        btn.append(head);
        if(d.description)btn.append(make('div','scn-skill-item-desc',cut(d.description,110)));
        btn.addEventListener('click',()=>{
          pushScenarioUndo(ed);
          Object.assign(p,scenarioBlockReference(it));
          if(!step.title||step.title==='Кубик / под-сценарий'||step.title===step.id)step.title=d.title||it.id;
          scenariosState.lintResult=null;
          markScenarioDirty(ed);
          renderScenarios();
        });
        listBox.append(btn);
      }
      if(!listBox.childElementCount){
        listBox.append(make('div','tools-inline-note','Ничего не найдено. Введите ID ниже вручную или создайте заготовку на вкладке «Кубики».'));
      }
    };
    searchIn.addEventListener('input',renderChoices);
    renderChoices();
    pickerWrap.append(searchIn,listBox);
    box.append(ruleField('Какой кубик или сценарий запускать',pickerWrap));

    const manualRow=make('div','rule-field-row');
    const idManual=make('input');idManual.type='text';idManual.value=p.scenario||'';idManual.placeholder='block-context-preflight';idManual.spellcheck=false;
    const ensureManualUndo=bindTextUndo(idManual);
    idManual.addEventListener('input',()=>{ensureManualUndo();p.scenario=idManual.value.trim();scenariosState.lintResult=null;markScenarioDirty(ed);});
    const scopeSel=make('select');
    scopeSel.add(new Option('Авто (проект → global → встроенный)',''));
    scopeSel.add(new Option('Глобальный (global)','global'));
    scopeSel.add(new Option('Проектный (project)','project'));
    scopeSel.add(new Option('Встроенный шаблон (builtin)','builtin'));
    scopeSel.value=p.scope||'';
    scopeSel.addEventListener('change',()=>{
      pushScenarioUndo(ed);
      if(scopeSel.value)p.scope=scopeSel.value;else delete p.scope;
      scenariosState.lintResult=null;markScenarioDirty(ed);renderScenarios();
    });
    manualRow.append(ruleField('ID кубика / сценария',idManual),ruleField('Область разрешения',scopeSel));
    box.append(manualRow);

    const targetRec=resolveScenarioTargetRecord(p.scenario,p.scope||'',ed.scope,ed.project_id);
    if(!targetRec){
      if(p.scenario){
        const rMap=scenariosState?.data?.platform?.retired_builtins;
        const rInfo=(!p.scope||p.scope==='builtin')&&rMap?rMap[p.scenario]:null;
        if(rInfo){
          toolWarning(box,'Встроенный сценарий «'+p.scenario+'» выведен из библиотеки: '+(rInfo.hint||'выберите актуальный шаблон выше.'));
        }else{
          toolWarning(box,'Кубик или сценарий «'+p.scenario+'» пока не найден в текущем workspace. Импортируйте его на вкладке «Кубики» или выберите существующий выше.');
        }
      }
      return;
    }

    if(targetRec.retired){
      toolWarning(box,'Кубик «'+targetRec.id+'» выведен из встроенной библиотеки: '+(targetRec.hint||'разверните его в обычные шаги на холсте кнопкой ниже.'));
    }
    const tDef=targetRec.definition||{};
    const tInputs=Object.entries(tDef.inputs||{});
    if(tInputs.length){
      const inWrap=make('div','rule-field');
      inWrap.append(make('span','field-label','Входные параметры кубика ('+tInputs.length+')'));
      const inGrid=make('div');inGrid.style.display='grid';inGrid.style.gap='10px';
      let firstPromptSet=false;
      for(const [inName,spec] of tInputs){
        const curVal=p.inputs[inName];
        const label=(spec.title||inName)+(spec.required?' *':'')+' ('+spec.type+')';
        const hint=spec.description||(spec.default!==undefined?('По умолчанию: '+JSON.stringify(spec.default)):'');
        if(spec.type==='secret'){
          const secSel=make('select');
          secSel.add(new Option('— не передавать —',''));
          for(const [pk,ps] of Object.entries(def.inputs||{})){
            if(ps?.type==='secret')secSel.add(new Option('Секрет сценария: '+(ps.title||pk)+' ({{inputs.'+pk+'}})','{{inputs.'+pk+'}}'));
          }
          secSel.value=typeof curVal==='string'?curVal:'';
          secSel.addEventListener('change',()=>{
            pushScenarioUndo(ed);
            if(secSel.value)p.inputs[inName]=secSel.value;else delete p.inputs[inName];
            markScenarioDirty(ed);
          });
          inGrid.append(ruleField(label,secSel,hint||'Секретный вход кубика можно связать только с секретным входом родительского сценария.'));
          continue;
        }
        const rich=createRichPromptEditor(
          curVal===undefined?'':(typeof curVal==='string'?curVal:JSON.stringify(curVal)),
          {singleLine:spec.type!=='text',forbidSecret:true,placeholder:spec.default!==undefined?('По умолчанию: '+String(spec.default)):'Введите значение или нажмите @ для подстановки шага…'},
          val=>{
            const trimmed=val.trim();
            if(val===''){delete p.inputs[inName];return;}
            if(!trimmed.includes('{{')){
              if(spec.type==='boolean'&&(trimmed==='true'||trimmed==='false')){p.inputs[inName]=(trimmed==='true');return;}
              if(spec.type==='number'&&trimmed!==''&&Number.isFinite(Number(trimmed))){p.inputs[inName]=Number(trimmed);return;}
              if(spec.type==='multiselect'&&trimmed.startsWith('[')){
                try{const arr=JSON.parse(trimmed);if(Array.isArray(arr)){p.inputs[inName]=arr;return;}}catch{}
              }
            }
            p.inputs[inName]=val;
          }
        );
        if(!firstPromptSet){setActivePrompt(rich);firstPromptSet=true;}
        inGrid.append(ruleField(label,rich.el,hint));
      }
      inWrap.append(inGrid);
      box.append(inWrap);
    }else{
      box.append(make('div','tools-inline-note','Этот кубик не требует входных параметров — он готов к запуску сразу.'));
    }

    // Inner steps preview + Unpack / Open actions
    const previewCard=make('div','scn-block-preview-card');
    const pHead=make('div','scn-run-top');
    pHead.append(
      make('strong','','Внутри кубика: '+plural(list(tDef.steps).length,['шаг','шага','шагов'])),
      make('span','tools-inline-note',scenarioScopeText(targetRec))
    );
    previewCard.append(pHead);
    const pSteps=make('div','scn-card-steps');
    list(tDef.steps).slice(0,6).forEach((cs,i)=>{
      const row=make('div','scn-card-step');
      row.append(
        make('span','scn-card-step-num role-'+scenarioStepRole(cs.type),String(i+1)),
        make('span','scn-card-step-name',prettyStepLabel(cs).replace(/^\d+\.\s*/,'')),
        make('span','scn-card-step-tag',SCN_STEP_META[cs.type]?.label||cs.type)
      );
      pSteps.append(row);
    });
    if(list(tDef.steps).length>6)pSteps.append(make('div','scn-card-id','+ ещё '+(tDef.steps.length-6)));
    previewCard.append(pSteps);

    const pActs=make('div','rule-actions');
    pActs.append(toolButton('Развернуть в шаги на холсте',async ()=>{
      try{
        const inserted=await unpackEditorBlock(ed,ed.draft,step.id,tDef,()=>true);
        if(!inserted.length)return;
        announce('Кубик развёрнут в '+plural(inserted.length,['шаг','шага','шагов']));
        renderScenarios();
      }catch(err){
        scenariosState.saveError=err.message;renderScenarios();
      }
    },'small primary'));
    if(!targetRec.retired){
      pActs.append(toolButton(targetRec.builtin?'Открыть копию кубика':'Редактировать сам кубик',()=>{
        confirmLeaveScenarioEditor(()=>{
          if(targetRec.builtin)openScenarioEditor({copyFrom:targetRec,returnSubtab:'blocks'});
          else openScenarioEditor({record:targetRec,returnSubtab:'blocks'});
        },'открыть кубик');
      },'small'));
    }
    previewCard.append(pActs);
    box.append(previewCard);
  }
  function renderBlockCard(item){
    const def=item.definition||{},steps=list(def.steps),card=make('article','scn-card scn-block-card'+(item.builtin?' is-builtin':''));
    const meta=typeof scenarioDisplayMeta==='function'?scenarioDisplayMeta(item):{title:def.title||item.id,description:def.description||'',stepTitle:s=>prettyStepLabel(s)};
    const openEdit=()=>item.builtin?openScenarioEditor({copyFrom:item,returnSubtab:'blocks'}):openScenarioEditor({record:item,returnSubtab:'blocks'});
    const preview=make('div','scn-card-preview');
    preview.title='Открыть кубик в визуальном конструкторе';
    preview.tabIndex=0;preview.setAttribute('role','button');
    preview.append(renderScenarioMiniSvg(def,{stepLabel:meta.stepTitle}));
    const pBadges=make('div','scn-card-preview-badges');
    const scopeCls=item.builtin?'tpl':(item.scope==='project'?'project':'global');
    pBadges.append(
      make('span','scn-pill-badge '+scopeCls,'🧩 '+(item.builtin?'Встроенный кубик':scenarioScopeText(item))),
      make('span','scn-pill-badge count',plural(steps.length,['шаг','шага','шагов'])+(!item.builtin&&item.version?' · v'+item.version:''))
    );
    preview.append(pBadges);
    preview.addEventListener('click',openEdit);
    preview.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();openEdit();}});
    card.append(preview);

    const body=make('div','scn-card-body');
    body.append(make('div','scn-card-title',meta.title||def.title||item.id));
    if(meta.description)body.append(mapMarkdown(meta.description,item.project_id,'scn-card-desc'));
    const inKeys=Object.keys(def.inputs||{});
    if(inKeys.length){
      const inRow=make('div','scn-flow');
      inRow.append(make('span','scn-muted-note','Входы:'));
      for(const k of inKeys.slice(0,5))inRow.append(make('code','scn-card-id',k));
      if(inKeys.length>5)inRow.append(make('span','scn-muted-note','+'+(inKeys.length-5)));
      body.append(inRow);
    }
    const stepBox=make('div','scn-card-steps');
    steps.slice(0,5).forEach((step,idx)=>{
      const role=scenarioStepRole(step.type),row=make('div','scn-card-step');
      row.append(make('span','scn-card-step-num role-'+role,String(idx+1)));
      row.append(make('span','scn-card-step-name',meta.stepTitle(step).replace(/^\d+\.\s*/,'')));
      const tag=SCN_STEP_META[step.type]?.label||step.type;
      row.append(make('span','scn-card-step-tag',tag));
      stepBox.append(row);
    });
    if(steps.length>5)stepBox.append(make('div','scn-card-id','+ ещё '+plural(steps.length-5,['шаг','шага','шагов'])));
    body.append(stepBox);
    card.append(body);

    const footer=make('div','scn-card-footer');
    footer.append(toolButton(item.builtin?'Настроить копию':'Конструктор',openEdit,'small scn-btn-primary'));
    footer.append(toolButton('⬇ Экспорт JSON',()=>openBlockExportDialog(item),'small'));
    if(item.builtin&&item.shadowed){
      footer.append(make('span','scn-card-id','есть копия'));
    }
    const more=make('details','scn-card-more');
    const moreSum=make('summary','scn-card-more-btn','⋯');moreSum.title='Дополнительные действия';moreSum.setAttribute('aria-label','Дополнительные действия');
    const moreMenu=make('div','scn-card-more-menu');
    if(!item.builtin){
      moreMenu.append(toolButton('Дублировать кубик',()=>{more.open=false;openScenarioEditor({copyFrom:item,returnSubtab:'blocks'});},'small'));
      moreMenu.append(toolButton('Удалить…',()=>{more.open=false;openScenarioRemoval(item);},'small danger'));
    }else{
      moreMenu.append(toolButton('Клонировать в мои кубики',()=>{more.open=false;openScenarioEditor({copyFrom:item,returnSubtab:'blocks'});},'small'));
    }
    more.append(moreSum,moreMenu);
    if(typeof bindScenarioMoreMenu==='function')bindScenarioMoreMenu(more,moreSum,moreMenu);
    footer.append(more);
    card.append(footer);
    return card;
  }
  function renderScenarioBlocksCatalog(root){
    const storedBlocks=list(scenariosState.data?.scenarios).filter(it=>scenarioIsBlock(it)&&scenarioMatchesFilter(it,{ignoreCategory:true}));
    const builtinBlocks=list(scenariosState.data?.builtin_templates).filter(it=>scenarioIsBlock(it)&&scenarioMatchesFilter(it,{ignoreCategory:true}));

    const bar=make('div','scn-catalog-bar');
    bar.append(make('p','','Кубики — переиспользуемые заготовки из одного или нескольких шагов (тег block). Вставляйте их в любой сценарий единым узлом, разворачивайте в шаги на холсте, выгружайте в переносимый JSON и импортируйте готовые блоки из файлов или каталогов.'));
    const barActs=make('div','rule-actions');
    barActs.append(
      toolButton('⬆ Импорт JSON',()=>openBlockImportDialog(true),'small'),
      keyed(toolButton('+ Новый кубик',openNewBlockEditor,'scn-btn-primary'),'scn-block-add')
    );
    bar.append(barActs);
    root.append(bar);

    if(scenariosState.scope!=='builtin'){
      toolSection(root,'Ваши кубики и заготовки',storedBlocks.length);
      if(!storedBlocks.length){
        const empty=make('div','tools-empty');
        empty.append(
          ruleMark('rule'),
          make('h3','','Сохранённых кубиков пока нет'),
          make('p','','Создайте кубик с нуля, импортируйте .json файл или сохраните любой шаг / связку шагов прямо из конструктора сценария кнопкой «📦 В кубики».')
        );
        const eActs=make('div','rule-actions');
        eActs.style.justifyContent='center';
        eActs.append(
          toolButton('+ Создать кубик',openNewBlockEditor,'scn-btn-primary'),
          toolButton('⬆ Импорт JSON',()=>openBlockImportDialog(true),'small')
        );
        empty.append(eActs);
        root.append(empty);
      }else{
        const grid=make('div','scn-cards-grid');
        storedBlocks.forEach(item=>grid.append(renderBlockCard(item)));
        root.append(grid);
      }
    }
    if(builtinBlocks.length||scenariosState.scope===''||scenariosState.scope==='builtin'){
      toolSection(root,'Встроенные кубики-заготовки',builtinBlocks.length);
      if(builtinBlocks.length){
        const grid=make('div','scn-cards-grid');
        builtinBlocks.forEach(item=>grid.append(renderBlockCard(item)));
        root.append(grid);
      }
    }
  }
