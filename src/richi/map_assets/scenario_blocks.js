'use strict';
  // scenario-blocks-pure: begin. No DOM here: tests run these lines under Node alongside scenarios-pure.
  function scenarioIsBlock(item){
    const def=item?.definition&&typeof item.definition==='object'?item.definition:item;
    return listFallback(def?.tags).some(t=>String(t||'').trim().toLowerCase()==='block');
  }
  function listFallback(v){return Array.isArray(v)?v:[];}
  function scenarioMakeBlockId(prefix,innerId,usedIds){
    const pClean=String(prefix||'block').toLowerCase().replace(/[^a-z0-9_-]+/g,'_').replace(/^[^a-z]+/,'')||'b';
    const iClean=String(innerId||'step').toLowerCase().replace(/[^a-z0-9_-]+/g,'_').replace(/^[^a-z]+/,'')||'s';
    const direct=(pClean+'__'+iClean).slice(0,48).replace(/[_-]+$/,'');
    if(SCN_STEP_ID_RE.test(direct)&&!usedIds.has(direct)){
      usedIds.add(direct);
      return direct;
    }
    let hash=2166136261;
    const seed=pClean+'/'+iClean;
    for(let i=0;i<seed.length;i++){
      hash^=seed.charCodeAt(i);
      hash=Math.imul(hash,16777619)>>>0;
    }
    const h6=hash.toString(16).padStart(6,'0').slice(0,6);
    const base=(pClean.slice(0,18).replace(/[_-]+$/,'')||'b')+'_'+h6+'__'+(iClean.slice(0,20).replace(/[_-]+$/,'')||'s');
    const trimmed=base.slice(0,48).replace(/[_-]+$/,'');
    if(SCN_STEP_ID_RE.test(trimmed)&&!usedIds.has(trimmed)){
      usedIds.add(trimmed);
      return trimmed;
    }
    for(let n=2;n<1000;n++){
      const sfx='_'+n;
      const cand=trimmed.slice(0,48-sfx.length).replace(/[_-]+$/,'')+sfx;
      if(SCN_STEP_ID_RE.test(cand)&&!usedIds.has(cand)){
        usedIds.add(cand);
        return cand;
      }
    }
    return 'b_'+h6;
  }
  function scenarioEscapeLiteralBraces(str){
    return String(str??'').replace(/(\\*)(\{\{|\}\})/g,(_,slashes,braces)=>{
      const k=slashes.length;
      if(braces==='{{')return '\\'.repeat(2*k+1)+'{{';
      return k>0?('\\'.repeat(2*k)+'}}'):'}}';
    });
  }
  function scenarioExtractDefaultFilter(filterStr){
    const raw=String(filterStr||'').trim();
    if(!raw)return {found:false,value:''};
    const m=raw.match(/(?:^|\|\s*)default\s*\(\s*("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|-?\d+(?:\.\d+)?|true|false|null)\s*\)/);
    if(!m)return {found:false,value:''};
    const arg=m[1];
    if((arg.startsWith('"')&&arg.endsWith('"'))||(arg.startsWith("'")&&arg.endsWith("'"))){
      const inner=arg.slice(1,-1).replace(/\\(["'\\nt])/g,(_,c)=>c==='n'?'\n':c==='t'?'\t':c);
      return {found:true,value:inner};
    }
    if(arg==='true')return {found:true,value:'true'};
    if(arg==='false')return {found:true,value:'false'};
    if(arg==='null')return {found:true,value:''};
    return {found:true,value:arg};
  }
  function scenarioFormatCondNumber(v){
    if(!Number.isFinite(v))return '0';
    if(v===0)return '0';
    const sign=v<0?'-':'';
    const av=Math.abs(v);
    if(Number.isInteger(v)&&String(av).length<=16)return String(v);
    if(av>=1e16)return sign+'9999999999999999';
    const wholeLen=av>=1?String(Math.trunc(av)).length:1;
    const places=Math.max(1,Math.min(16,16-Math.max(0,wholeLen-1)));
    const fixed=av.toFixed(places).replace(/\.?0+$/,'');
    return (fixed&&fixed!=='0')?(sign+fixed):'0';
  }
  function scenarioRewriteTextForUnpack(text,bindings,idMap,requireShell=false){
    const parts=scenarioParseTokens(String(text??''));
    if(!parts.some(p=>p.type==='token'))return String(text??'');
    let out='';
    for(const pt of parts){
      if(pt.type!=='token'){out+=pt.value;continue;}
      if(pt.root==='steps'&&idMap&&idMap.has(pt.target)){
        const rest=pt.field?('.'+pt.field):'';
        const flt=pt.filter?(' | '+pt.filter):'';
        out+='{{steps.'+idMap.get(pt.target)+rest+flt+'}}';
        continue;
      }
      if(pt.root==='inputs'&&bindings&&bindings.has(pt.target)){
        const b=bindings.get(pt.target);
        if(b.kind==='expr'){
          const extra=pt.field?('.'+pt.field):'';
          let flt=[b.filter,pt.filter].filter(Boolean).join(' | ');
          if(requireShell&&!/(^|\|\s*)shell\s*$/.test(flt))flt=flt?(flt+' | shell'):'shell';
          out+='{{'+b.path+extra+(flt?' | '+flt:'')+'}}';
          continue;
        }
        if(b.kind==='composite'){
          if(requireShell||/(^|\|\s*)shell\s*$/.test(pt.filter)){
            for(const sub of scenarioParseTokens(b.raw)){
              if(sub.type==='text'){
                if(sub.value)out+=scenarioEscapeLiteralBraces(scnShellQuote(sub.value));
              }else{
                const hasSh=/(^|\|\s*)shell\s*$/.test(sub.filter);
                out+=hasSh?sub.raw:('{{'+sub.expr+' | shell}}');
              }
            }
          }else{
            out+=b.raw;
          }
          continue;
        }
        if(b.kind==='literal'){
          const valStr=Array.isArray(b.value)?b.value.join(', '):String(b.value??'');
          const quoted=(requireShell||/(^|\|\s*)shell\s*$/.test(pt.filter))?scnShellQuote(valStr):valStr;
          out+=scenarioEscapeLiteralBraces(quoted);
          continue;
        }
        if(b.kind==='unbound'){
          const defFlt=scenarioExtractDefaultFilter(pt.filter);
          if(defFlt.found){
            const valStr=String(defFlt.value??'');
            const quoted=(requireShell||/(^|\|\s*)shell\s*$/.test(pt.filter))?scnShellQuote(valStr):valStr;
            out+=scenarioEscapeLiteralBraces(quoted);
          }else if(b.hoistedName){
            const extra=pt.field?('.'+pt.field):'';
            let flt=pt.filter||'';
            if(requireShell&&!/(^|\|\s*)shell\s*$/.test(flt))flt=flt?(flt+' | shell'):'shell';
            out+='{{inputs.'+b.hoistedName+extra+(flt?' | '+flt:'')+'}}';
          }else{
            const quoted=(requireShell||/(^|\|\s*)shell\s*$/.test(pt.filter))?scnShellQuote(''):'';
            out+=scenarioEscapeLiteralBraces(quoted);
          }
          continue;
        }
      }
      out+=pt.raw;
    }
    return out;
  }
  function scenarioRewriteCondForUnpack(cond,bindings,idMap){
    let src=String(cond||'').trim();
    if(!src)return '';
    if(idMap){
      src=src.replace(/\bsteps\.([a-z][a-z0-9_-]*)\b/g,(m,sid)=>idMap.has(sid)?('steps.'+idMap.get(sid)):m);
    }
    if(bindings){
      src=src.replace(/\binputs\.([a-z][a-z0-9_]*)\b/g,(m,iname)=>{
        if(!bindings.has(iname))return 'null';
        const b=bindings.get(iname);
        if(b.kind==='unbound')return b.hoistedName?('inputs.'+b.hoistedName):'null';
        if(b.kind==='expr'&&!b.filter)return b.path;
        if(b.kind==='literal'){
          const v=b.value;
          if(v===null||v===undefined)return 'null';
          if(typeof v==='boolean')return v?'true':'false';
          if(typeof v==='number'&&Number.isFinite(v))return scenarioFormatCondNumber(v);
          if(Array.isArray(v))return '['+v.map(x=>JSON.stringify(String(x))).join(', ')+']';
          return JSON.stringify(String(v));
        }
        return m;
      });
    }
    return src;
  }
  function scenarioRewriteOuterStepRefs(st,redirectMap){
    const tmp=JSON.parse(JSON.stringify(st));
    if(tmp.title)tmp.title=scenarioRewriteTextForUnpack(tmp.title,null,redirectMap,false);
    if(tmp.if)tmp.if=scenarioRewriteCondForUnpack(tmp.if,null,redirectMap);
    const p=tmp.params||{};
    for(const k of ['text','instruction','command','cwd','question','query','title','summary','entry_id','baseline_run']){
      if(typeof p[k]==='string')p[k]=scenarioRewriteTextForUnpack(p[k],null,redirectMap,k==='command');
    }
    if(Array.isArray(p.items))p.items=p.items.map(it=>Object.assign({},it,{text:scenarioRewriteTextForUnpack(it.text||'',null,redirectMap,false)}));
    if(tmp.type==='compare'&&p.step&&redirectMap.has(p.step))p.step=redirectMap.get(p.step);
    if(tmp.type==='condition'&&typeof p.expr==='string')p.expr=scenarioRewriteCondForUnpack(p.expr,null,redirectMap);
    if(tmp.type==='scenario'&&p.inputs&&typeof p.inputs==='object'){
      for(const [ik,iv] of Object.entries(p.inputs)){
        if(typeof iv==='string')p.inputs[ik]=scenarioRewriteTextForUnpack(iv,null,redirectMap,false);
      }
    }
    if(tmp.matrix&&typeof tmp.matrix==='object'){
      for(const [mk,mv] of Object.entries(tmp.matrix)){
        if(typeof mv==='string')tmp.matrix[mk]=scenarioRewriteTextForUnpack(mv,null,redirectMap,false);
      }
    }
    if(Array.isArray(tmp.checks)){
      tmp.checks=tmp.checks.map(chk=>chk&&chk.kind==='file_exists'&&typeof chk.path==='string'
        ?Object.assign({},chk,{path:scenarioRewriteTextForUnpack(chk.path,null,redirectMap,false)})
        :chk);
    }
    return tmp;
  }
  function scenarioChildSinkIds(steps){
    const items=listFallback(steps);
    const depended=new Set();
    for(const st of items)for(const n of listFallback(st.needs))depended.add(n);
    const sinks=items.filter(st=>!depended.has(st.id)).map(st=>st.id);
    return sinks.length?sinks:(items.length?[items[items.length-1].id]:[]);
  }
  function scenarioUnpackBlockStep(rawDraft,stepId,rawTargetDef){
    const draft=scenarioNormalizeDraft(rawDraft);
    const idx=draft.steps.findIndex(s=>s.id===stepId);
    if(idx<0)throw new Error('Шаг «'+stepId+'» не найден.');
    const blockStep=draft.steps[idx];
    if(blockStep.type!=='scenario')throw new Error('Шаг «'+stepId+'» не является кубиком (scenario).');
    const targetDef=scenarioNormalizeDraft(rawTargetDef);
    if(!targetDef.steps.length)throw new Error('В выбранном кубике нет шагов для разворачивания.');

    if(!draft.inputs||typeof draft.inputs!=='object')draft.inputs={};
    const passed=(blockStep.params&&typeof blockStep.params.inputs==='object'&&!Array.isArray(blockStep.params.inputs))?blockStep.params.inputs:{};
    const bindings=new Map();
    for(const [k,spec] of Object.entries(targetDef.inputs||{})){
      if(Object.prototype.hasOwnProperty.call(passed,k)&&!(spec?.type==='secret'&&passed[k]==='')){
        const rv=passed[k];
        if(typeof rv==='string'){
          const toks=scenarioParseTokens(rv);
          const onlyTok=toks.length===1&&toks[0].type==='token'?toks[0]:null;
          if(!toks.some(t=>t.type==='token'))bindings.set(k,{kind:'literal',value:rv});
          else if(onlyTok)bindings.set(k,{kind:'expr',path:onlyTok.path,filter:onlyTok.filter,raw:rv});
          else bindings.set(k,{kind:'composite',raw:rv});
        }else{
          bindings.set(k,{kind:'literal',value:rv});
        }
      }else if(spec&&spec.default!==undefined){
        bindings.set(k,{kind:'literal',value:spec.default});
      }else if(spec&&spec.required){
        let hoisted=k;
        if(draft.inputs[hoisted]&&draft.inputs[hoisted].type!==spec.type){
          const base=(stepId+'_'+k).toLowerCase().replace(/[^a-z0-9_]+/g,'_').replace(/^[^a-z]+/,'').slice(0,42)||'blk_input';
          hoisted=base;let seq=2;
          while(draft.inputs[hoisted])hoisted=base.slice(0,38)+'_'+seq++;
        }
        if(!draft.inputs[hoisted])draft.inputs[hoisted]=JSON.parse(JSON.stringify(spec));
        bindings.set(k,{kind:'unbound',spec,hoistedName:hoisted});
      }else{
        bindings.set(k,{kind:'unbound',spec:spec||{},hoistedName:''});
      }
    }

    const usedIds=new Set(draft.steps.filter(s=>s.id!==stepId).map(s=>s.id));
    const idMap=new Map();
    for(const cs of targetDef.steps){
      idMap.set(cs.id,scenarioMakeBlockId(stepId,cs.id,usedIds));
    }

    const rewriteStepFields=(st,useBindings)=>{
      const cp=JSON.parse(JSON.stringify(st));
      const bMap=useBindings?bindings:null;
      if(cp.title)cp.title=scenarioRewriteTextForUnpack(cp.title,bMap,idMap,false);
      if(cp.if)cp.if=scenarioRewriteCondForUnpack(cp.if,bMap,idMap);
      const p=cp.params||{};
      if(cp.type==='instruction'&&p.text!==undefined)p.text=scenarioRewriteTextForUnpack(p.text,bMap,idMap,false);
      else if(cp.type==='skill'&&p.instruction!==undefined)p.instruction=scenarioRewriteTextForUnpack(p.instruction,bMap,idMap,false);
      else if(cp.type==='command'){
        if(p.command!==undefined)p.command=scenarioRewriteTextForUnpack(p.command,bMap,idMap,true);
        if(p.cwd!==undefined)p.cwd=scenarioRewriteTextForUnpack(p.cwd,bMap,idMap,false);
      }else if(cp.type==='gate'&&p.question!==undefined)p.question=scenarioRewriteTextForUnpack(p.question,bMap,idMap,false);
      else if(cp.type==='checklist'&&Array.isArray(p.items)){
        p.items=p.items.map(it=>Object.assign({},it,{text:scenarioRewriteTextForUnpack(it.text||'',bMap,idMap,false)}));
      }else if(cp.type==='memory.recall'&&p.query!==undefined)p.query=scenarioRewriteTextForUnpack(p.query,bMap,idMap,false);
      else if(cp.type==='memory.brief'&&p.question!==undefined)p.question=scenarioRewriteTextForUnpack(p.question,bMap,idMap,false);
      else if(cp.type==='memory.record'){
        if(p.title!==undefined)p.title=scenarioRewriteTextForUnpack(p.title,bMap,idMap,false);
        if(p.summary!==undefined)p.summary=scenarioRewriteTextForUnpack(p.summary,bMap,idMap,false);
        if(p.entry_id!==undefined)p.entry_id=scenarioRewriteTextForUnpack(p.entry_id,bMap,idMap,false);
        if(p.verified_by&&idMap.has(p.verified_by))p.verified_by=idMap.get(p.verified_by);
      }else if(cp.type==='compare'){
        if(p.step&&idMap.has(p.step))p.step=idMap.get(p.step);
        if(p.baseline_run!==undefined)p.baseline_run=scenarioRewriteTextForUnpack(p.baseline_run,bMap,idMap,false);
      }else if(cp.type==='condition'&&p.expr!==undefined){
        p.expr=scenarioRewriteCondForUnpack(p.expr,bMap,idMap);
      }else if(cp.type==='scenario'&&p.inputs&&typeof p.inputs==='object'){
        const nextIn={};
        for(const [ik,iv] of Object.entries(p.inputs)){
          nextIn[ik]=typeof iv==='string'?scenarioRewriteTextForUnpack(iv,bMap,idMap,false):iv;
        }
        p.inputs=nextIn;
      }
      if(cp.matrix&&typeof cp.matrix==='object'){
        const nextMat={};
        for(const [mk,mv] of Object.entries(cp.matrix)){
          if(typeof mv==='string'){
            const mToks=scenarioParseTokens(mv);
            if(mToks.length===1&&mToks[0].type==='token'&&mToks[0].root==='inputs'&&bMap&&bMap.has(mToks[0].target)){
              const mb=bMap.get(mToks[0].target);
              if(mb.kind==='literal'&&Array.isArray(mb.value))nextMat[mk]=[...mb.value];
              else if(mb.kind==='expr')nextMat[mk]='{{'+mb.path+'}}';
              else nextMat[mk]=mv;
            }else{
              nextMat[mk]=scenarioRewriteTextForUnpack(mv,bMap,idMap,false);
            }
          }else{
            nextMat[mk]=mv;
          }
        }
        cp.matrix=nextMat;
      }
      if(Array.isArray(cp.checks)){
        cp.checks=cp.checks.map(chk=>chk&&chk.kind==='file_exists'&&typeof chk.path==='string'
          ?Object.assign({},chk,{path:scenarioRewriteTextForUnpack(chk.path,bMap,idMap,false)})
          :chk);
      }
      cp.params=p;
      return cp;
    };

    const parentNeeds=listFallback(blockStep.needs);
    const parentIf=String(blockStep.if||'').trim();
    const unpacked=targetDef.steps.map(cs=>{
      const rw=rewriteStepFields(cs,true);
      rw.id=idMap.get(cs.id);
      const cNeeds=listFallback(cs.needs);
      rw.needs=cNeeds.length?cNeeds.map(n=>idMap.get(n)):[...parentNeeds];
      if(parentIf){
        rw.if=rw.if?('('+parentIf+') and ('+rw.if+')'):parentIf;
      }
      return rw;
    });

    const sinkIds=scenarioChildSinkIds(targetDef.steps).map(sid=>idMap.get(sid));
    const primarySinkId=sinkIds[sinkIds.length-1];
    const outerMap=new Map([[stepId,primarySinkId]]);

    const nextSteps=[];
    draft.steps.forEach((st,i)=>{
      if(i===idx){nextSteps.push(...unpacked);return;}
      let cp=JSON.parse(JSON.stringify(st));
      if(listFallback(cp.needs).includes(stepId)){
        const merged=[];
        for(const n of cp.needs){
          if(n===stepId){for(const sk of sinkIds)if(!merged.includes(sk))merged.push(sk);}
          else if(!merged.includes(n))merged.push(n);
        }
        cp.needs=merged;
      }
      cp=scenarioRewriteOuterStepRefs(cp,outerMap);
      nextSteps.push(cp);
    });

    draft.steps=nextSteps;
    if(!draft.layout||typeof draft.layout!=='object')draft.layout={};
    if(!draft.layout.positions||typeof draft.layout.positions!=='object')draft.layout.positions={};
    const anchor=draft.layout.positions[stepId]||{x:SCN_PAD,y:SCN_PAD};
    delete draft.layout.positions[stepId];
    const subAuto=scenarioAutoLayout(unpacked);
    let minSubX=Infinity,minSubY=Infinity;
    for(const u of unpacked){
      const sp=subAuto[u.id]||{x:SCN_PAD,y:SCN_PAD};
      if(sp.x<minSubX)minSubX=sp.x;
      if(sp.y<minSubY)minSubY=sp.y;
    }
    if(!Number.isFinite(minSubX)){minSubX=0;minSubY=0;}
    for(const u of unpacked){
      const sp=subAuto[u.id]||{x:SCN_PAD,y:SCN_PAD};
      draft.layout.positions[u.id]={x:Math.round(anchor.x+(sp.x-minSubX)),y:Math.round(anchor.y+(sp.y-minSubY))};
    }
    return {draft:scenarioNormalizeDraft(draft),insertedIds:unpacked.map(u=>u.id),primarySinkId};
  }
  function scenarioCanReplaceSubgraph(steps,selectedIds){
    const sel=new Set(listFallback(selectedIds));
    const items=listFallback(steps);
    if(!sel.size)return {ok:false,reason:'Выберите хотя бы один шаг.'};
    if(sel.size>=items.length)return {ok:true};
    const ancByStep=new Map(items.map(s=>[s.id,scenarioAncestors(items,s.id)]));
    for(const u of items){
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
    const commands=[],skills=[],instructions=[],prompts=[],memoryReads=[],memoryRecords=[],subScenarios=[],conditions=[],checks=new Set();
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
      }else if(st.type==='gate'){
        prompts.push({stepId:st.id,kind:'gate',text:String(p.question||'')});
      }else if(st.type==='checklist'){
        prompts.push({stepId:st.id,kind:'checklist',text:listFallback(p.items).map(x=>x?.text||'').join('; ')});
      }else if(st.type==='memory.recall'){
        memoryReads.push({stepId:st.id,kind:'memory.recall',query:String(p.query||'')});
      }else if(st.type==='memory.brief'){
        memoryReads.push({stepId:st.id,kind:'memory.brief',query:String(p.question||'')});
      }else if(st.type==='memory.record'){
        memoryRecords.push({stepId:st.id,kind:p.kind||'decision',state:p.knowledge_state||'hypothesis',verifiedBy:p.verified_by||''});
      }else if(st.type==='scenario'){
        subScenarios.push({stepId:st.id,scenario:p.scenario||'?',scope:p.scope||''});
      }else if(st.type==='condition'){
        conditions.push({stepId:st.id,kind:'condition',expr:String(p.expr||'')});
      }
      for(const c of listFallback(st.checks))if(c&&c.kind)checks.add(c.kind);
    }
    const secrets=Object.entries(def?.inputs||{}).filter(([,s])=>s?.type==='secret').map(([k])=>k);
    const requiresTrust=Boolean(
      commands.length||skills.length||instructions.length||prompts.length
      ||memoryReads.length||memoryRecords.length||subScenarios.length
      ||conditions.length||secrets.length||checks.size||def?.run_title
    );
    return {
      commands,skills,instructions,prompts,memoryReads,memoryRecords,
      subScenarios,conditions,secrets,checks:[...checks].sort(),requiresTrust,
    };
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
    if(candidate.format_version!==undefined&&candidate.format_version!==1){
      throw new Error('Версия формата '+String(candidate.format_version)+' не поддерживается (нужна 1).');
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

  function allScenarioCatalogEntries(){
    const stored=list(scenariosState.data?.scenarios);
    const builtins=list(scenariosState.data?.builtin_templates);
    return {stored,builtins,all:[...stored,...builtins]};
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
    if(reqScope==='builtin')return builtins.find(x=>x.id===sid)||null;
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
    return stored.find(x=>x.id===sid&&x.scope==='global')||builtins.find(x=>x.id===sid)||null;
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
    body.append(make('p','tools-inline-note','Переносимый JSON в стандартном формате richi-scenario (v1). Его можно скачать файлом, отправить коллеге, положить в репозиторий или импортировать в другой workspace через вкладку «Кубики» либо команду richi scenario import.'));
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
    metaGrid.append(ruleField('ID при сохранении',idInp),ruleField('Область сохранения',scopeSel));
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
        const surf=res.surface,def=res.definition;
        previewBox.hidden=false;
        trustAckLbl.hidden=!rulesState.editing||!surf.requiresTrust;
        const head=make('div','scn-run-top');
        head.append(
          make('strong','',(surf.requiresTrust?'⚠ Проверьте поверхность безопасности: «':'✓ Проверено: «')+(def.title||targetId)+'»'),
          make('span','scn-pill-badge count',plural(def.steps.length,['шаг','шага','шагов']))
        );
        previewBox.append(head);
        const inKeys=Object.keys(def.inputs||{});
        if(inKeys.length)previewBox.append(make('div','tools-inline-note','Входные параметры: '+inKeys.join(', ')));
        if(surf.secrets.length)previewBox.append(make('div','tools-inline-note','Секретные входы: '+surf.secrets.join(', ')));
        if(surf.checks.length)previewBox.append(make('div','tools-inline-note','Проверки отчётов: '+surf.checks.join(', ')));
        if(surf.subScenarios.length){
          appendSurfaceDetail(previewBox,'Вложенные кубики / сценарии ('+surf.subScenarios.length+'):',
            surf.subScenarios.map(s=>'['+s.stepId+'] '+s.scenario+(s.scope?' (scope: '+s.scope+')':'')));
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
        if(surf.prompts.length){
          appendSurfaceDetail(previewBox,'Вопросы и чек-листы человеку ('+surf.prompts.length+'):',
            surf.prompts.map(p=>'['+p.stepId+' · '+p.kind+'] '+p.text));
        }
        if(surf.memoryRecords.length){
          appendSurfaceDetail(previewBox,'Запись в память знаний ('+surf.memoryRecords.length+'):',
            surf.memoryRecords.map(m=>'['+m.stepId+'] '+m.kind+' · state='+m.state+(m.verifiedBy?' (verified_by: '+m.verifiedBy+')':'')));
        }
        if(surf.memoryReads.length){
          appendSurfaceDetail(previewBox,'Чтение памяти ('+surf.memoryReads.length+'):',
            surf.memoryReads.map(m=>'['+m.stepId+' · '+m.kind+'] '+m.query));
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
    blockTagCb.addEventListener('change',refreshPreview);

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
      dialog.close();
      openScenarioEditorWithDraft(def,{scope:scopeSel.value.startsWith('project:')?'project':'global',project_id:scopeSel.value.startsWith('project:')?scopeSel.value.slice(8):'',returnSubtab:defaultAsBlock?'blocks':'definitions'});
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
    const clean=scenarioClone(def);
    if(!clean.inputs||typeof clean.inputs!=='object')clean.inputs={};
    if(!Array.isArray(clean.tags))clean.tags=[];
    ensureDraftPositions(clean);
    const scope=opts.scope||'global',projectId=opts.project_id||'';
    scenariosState.editing={
      mode:'add',
      fromCopy:true,
      returnSubtab:opts.returnSubtab||(scenarioIsBlock(clean)?'blocks':'definitions'),
      idTouched:Boolean(clean.id),
      baselineIdTouched:Boolean(clean.id),
      invalidFields:new Map(),
      original:null,
      scope,
      project_id:projectId,
      expected_updated_at:null,
      draft:clean,
      baseline:scenarioClone(clean),
      baselineScope:scope,
      baselineProject:projectId,
      undoStack:[],
      dirty:true,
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
      const params={scenario:item.id};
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
    const insertUnpacked=item=>{
      const targetDef=item.definition||{};
      pushScenarioUndo(ed);
      const tempId=uniqueStepId(def.steps,item.id.replace(/[^a-zA-Z0-9]+/g,'_'));
      const params={scenario:item.id};
      def.steps.push({id:tempId,type:'scenario',title:targetDef.title||item.id,needs:anchorId?[anchorId]:[],params});
      const posMap=ensureDraftPositions(def);
      const anchorPos=anchorId&&posMap[anchorId]?posMap[anchorId]:{x:SCN_PAD,y:SCN_PAD};
      posMap[tempId]={x:anchorPos.x+(anchorId?SCN_NODE_W+SCN_COL_GAP:0),y:anchorPos.y};
      const res=scenarioUnpackBlockStep(def,tempId,targetDef);
      ed.draft=res.draft;
      ensureDraftPositions(ed.draft);
      scenariosState.selectedStepId=res.insertedIds[0]||scenariosState.selectedStepId;
      scenariosState.lintResult=null;
      markScenarioDirty(ed);
      dialog.close();
      announce('Развёрнуто '+plural(res.insertedIds.length,['шаг','шага','шагов'])+' из «'+(targetDef.title||item.id)+'»');
      renderScenarios();
    };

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
        const d=item.definition||{},isBlk=scenarioIsBlock(item),stepsCnt=list(d.steps).length;
        const card=make('div','scn-block-pick-row');
        const main=make('div','scn-block-pick-main');
        const top=make('div','scn-node-head-left');
        top.append(
          make('span','scn-pill-badge '+(isBlk?'project':'count'),isBlk?'🧩 Кубик':'Сценарий'),
          make('strong','',d.title||item.id),
          make('code','scn-card-id',item.id),
          make('span','tools-inline-note',scenarioScopeText(item)+' · '+plural(stepsCnt,['шаг','шага','шагов']))
        );
        main.append(top);
        if(d.description)main.append(make('div','tools-inline-note',cut(d.description,140)));
        const inNames=Object.keys(d.inputs||{});
        if(inNames.length)main.append(make('div','tools-inline-note','Входы: '+inNames.join(', ')));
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
      const vErr=scenarioValidateDraft(bDef);
      if(vErr){problem(vErr);return;}
      const isProj=scopeSel.value.startsWith('project:'),pid=isProj?scopeSel.value.slice(8):'';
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
      const items=all.filter(it=>{
        if(!isScenarioVisibleInContext(it,ed.scope,ed.project_id||''))return false;
        if(it.id===def.id&&!it.builtin&&!p.scope)return false;
        if(p.scope==='builtin'&&!it.builtin)return false;
        if(p.scope==='global'&&(it.builtin||it.scope!=='global'))return false;
        if(p.scope==='project'&&(it.builtin||it.scope!=='project'||it.project_id!==(ed.project_id||'')))return false;
        if(!q)return true;
        const d=it.definition||{};
        return [it.id,d.title,d.description,...list(d.tags)].map(normalized).join(' ').includes(q);
      }).sort((a,b)=>{
        const ab=scenarioIsBlock(a)?0:1,bb=scenarioIsBlock(b)?0:1;
        if(ab!==bb)return ab-bb;
        return String(a.definition?.title||a.id).localeCompare(String(b.definition?.title||b.id),'ru');
      });
      for(const it of items.slice(0,40)){
        const d=it.definition||{},chosen=p.scenario===it.id;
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
          p.scenario=it.id;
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
        toolWarning(box,'Кубик или сценарий «'+p.scenario+'» пока не найден в текущем workspace. Импортируйте его на вкладке «Кубики» или выберите существующий выше.');
      }
      return;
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
    pActs.append(toolButton('Развернуть в шаги на холсте',()=>{
      try{
        pushScenarioUndo(ed);
        const res=scenarioUnpackBlockStep(ed.draft,step.id,tDef);
        ed.draft=res.draft;
        ensureDraftPositions(ed.draft);
        scenariosState.selectedStepId=res.insertedIds[0]||ed.draft.steps[0]?.id||'';
        scenariosState.lintResult=null;
        markScenarioDirty(ed);
        announce('Кубик развёрнут в '+plural(res.insertedIds.length,['шаг','шага','шагов']));
        renderScenarios();
      }catch(err){
        scenariosState.saveError=err.message;renderScenarios();
      }
    },'small primary'));
    pActs.append(toolButton(targetRec.builtin?'Открыть копию кубика':'Редактировать сам кубик',()=>{
      confirmLeaveScenarioEditor(()=>{
        if(targetRec.builtin)openScenarioEditor({copyFrom:targetRec,returnSubtab:'blocks'});
        else openScenarioEditor({record:targetRec,returnSubtab:'blocks'});
      },'открыть кубик');
    },'small'));
    previewCard.append(pActs);
    box.append(previewCard);
  }
  function renderBlockCard(item){
    const def=item.definition||{},steps=list(def.steps),card=make('article','scn-card scn-block-card');
    const openEdit=()=>item.builtin?openScenarioEditor({copyFrom:item,returnSubtab:'blocks'}):openScenarioEditor({record:item,returnSubtab:'blocks'});
    const preview=make('div','scn-card-preview');
    preview.title='Открыть кубик в визуальном конструкторе';
    preview.append(renderScenarioMiniSvg(def));
    const pBadges=make('div','scn-card-preview-badges');
    const scopeCls=item.builtin?'tpl':(item.scope==='project'?'project':'global');
    pBadges.append(
      make('span','scn-pill-badge '+scopeCls,'🧩 '+(item.builtin?'Встроенный кубик':scenarioScopeText(item))),
      make('span','scn-pill-badge count',plural(steps.length,['шаг','шага','шагов'])+(!item.builtin&&item.version?' · v'+item.version:''))
    );
    preview.append(pBadges);
    preview.addEventListener('click',openEdit);
    card.append(preview);

    const body=make('div','scn-card-body');
    body.append(make('div','scn-card-title',def.title||item.id));
    if(def.description)body.append(make('div','scn-card-desc',def.description));
    const inKeys=Object.keys(def.inputs||{});
    if(inKeys.length){
      const inRow=make('div','rule-meta');
      inRow.append(make('span','tools-inline-note','Входы:'));
      for(const k of inKeys.slice(0,5))inRow.append(make('code','',k));
      if(inKeys.length>5)inRow.append(make('span','tools-inline-note','+'+(inKeys.length-5)));
      body.append(inRow);
    }
    const stepBox=make('div','scn-card-steps');
    steps.slice(0,5).forEach((step,idx)=>{
      const role=scenarioStepRole(step.type),row=make('div','scn-card-step');
      row.append(make('span','scn-card-step-num role-'+role,String(idx+1)));
      row.append(make('span','scn-card-step-name',prettyStepLabel(step).replace(/^\d+\.\s*/,'')));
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
    const extra=make('div','scn-card-footer-extra');
    if(!item.builtin){
      extra.append(toolButton('Копия',()=>openScenarioEditor({copyFrom:item,returnSubtab:'blocks'}),'small'));
      extra.append(toolButton('Удалить',()=>openScenarioRemoval(item),'small danger'));
    }else if(item.shadowed){
      extra.append(make('span','scn-card-id','переопределён'));
    }
    footer.append(extra);
    card.append(footer);
    return card;
  }
  function renderScenarioBlocksCatalog(root){
    const storedBlocks=list(scenariosState.data?.scenarios).filter(it=>scenarioIsBlock(it)&&scenarioMatchesFilter(it));
    const builtinBlocks=list(scenariosState.data?.builtin_templates).filter(it=>scenarioIsBlock(it)&&scenarioMatchesFilter(it));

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
