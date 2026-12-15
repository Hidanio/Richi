'use strict';

function taskCheckpointTabs(el,record,page){
  const area=node('section',undefined,'task-progress'),tabs=node('div',undefined,'progress-tabs');
  area.id='checkpoints';
  function tab(label,selected,mode,focus){
    const url=new URL(location.href);
    clearCheckpointQuery(url);
    url.hash=mode?'checkpoints':'';
    if(mode)url.searchParams.set('checkpoints',mode);
    if(focus)url.searchParams.set('checkpoint_impact',focus);
    const a=link(label,url);
    if(selected)a.setAttribute('aria-current','page');
    return a;
  }
  tabs.append(tab(t('checkpointCard'),page.summary),tab(t('checkpointTree'),!page.summary,'tree'));
  area.append(tabs);
  if(!page.summary)area.append(checkpointSection(record,page));
  else if(page.latest){
    const last=page.latest,strip=node('div',undefined,'progress-strip');
    const badge=last.status==='in_progress'?t('in_progress')+' · '+page.active_count:t('checkpointLast');
    strip.append(node('span',badge,'checkpoint-badge'),tab(last.topic+' · '+last.stage,false,'tree',last.id));
    if(page.attention_count)strip.append(node('span',t('checkpointRecheck')+' · '+page.attention_count,'checkpoint-badge warn'));
    strip.append(node('span',t('checkpointPoints')+' · '+page.total+'   '+t('checkpointBranches')+' · '+page.branch_count,'meta'));
    area.append(strip);
  }
  el.append(area);
  return !page.summary;
}

// The URL identifies the open panel, even when a live update moves it across pages.
const timelineViews=new Map();
let activeDiagram;
function checkpointTimeline(section,record,page,route,panelRoute){
  const key=JSON.stringify([data?.store_id,page.project,record.native_id,page.lane?.topic,page.offset]);
  const state=timelineViews.get(key)||{};
  timelineViews.set(key,state);
  const title=node('div',undefined,'path-heading');
  if(page.lane){
    title.append(route(t('checkpointMain'),'tree'),node('span','/'),
      panelRoute(t('checkpointLineBack')+' #'+page.lane.origin_number,{jump:page.lane.origin_id}),node('span','/'));
  }
  title.append(node('strong',page.lane?.topic||t('checkpointMain')));
  const end=page.total-page.offset;
  const start=end-page.items.length+1,range=node('span',start+'–'+end+' / '+page.total,'meta');
  title.append(range);
  const line=node('ol',undefined,'decision-path'),inspector=node('div',undefined,'path-inspector');
  line.setAttribute('aria-label',page.lane?.topic||t('checkpointMain'));
  inspector.id='point-inspector';inspector.hidden=true;
  const narrow=()=>globalThis.matchMedia?.('(max-width: 700px)').matches;
  const arrows=node('div',undefined,'path-arrows');
  const controls=[];
  let active;
  function step(label,arrow,dir){
    const b=button(arrow,()=>line.scrollBy({left:dir*Math.max(200,line.clientWidth*0.75)}));
    b.setAttribute('aria-label',t(label));b.title=t(label);arrows.append(b);
    return b;
  }
  const left=step('checkpointLeft','←',-1),right=step('checkpointRight','→',1);
  function updateScroll(){
    if(active?.branch)return;
    const max=line.scrollWidth-line.clientWidth;
    arrows.hidden=max<=1;
    left.disabled=line.scrollLeft<2;right.disabled=line.scrollLeft>=max-2;
    const rail=line.getBoundingClientRect();
    const visible=Array.from(line.children, (el,i)=>{
      const rect=el.getBoundingClientRect(),center=rect.left+rect.width/2;
      return center>=rail.left&&center<=rail.right?i+start:null;
    }).filter(n=>n!==null);
    if(visible.length)range.textContent=visible[0]+'–'+visible[visible.length-1]+' / '+page.total;
    if(!narrow())state.left=line.scrollLeft;
  }
  line.onscroll=updateScroll;
  if(page.offset)title.append(route(t('checkpointLast'),'tree',{start:0}));
  title.append(arrows);section.append(title,line,inspector);

  function placePanel(){
    if(active&&!active.branch&&narrow())active.item.append(inspector);
    else line.after(inspector);
  }
  function select(control,restore=false,keyboard=false){
    if(active){
      active.btn.setAttribute('aria-expanded','false');
      active.btn.removeAttribute('id');
      active.item.classList.remove('chosen');
    }
    active=control===active?null:control;
    inspector.replaceChildren();inspector.hidden=!active;
    section.classList.toggle('diagram-active',Boolean(active?.branch));
    if(!active?.branch)activeDiagram=null;
    if(!restore){
      const url=new URL(location.href);
      url.searchParams.set('checkpoints','tree');
      url.searchParams.delete('checkpoint_pick');url.searchParams.delete('checkpoint_impact');url.searchParams.delete('checkpoint_expand');
      if(active?.all)url.searchParams.set('checkpoint_expand','all');
      if(active)url.searchParams.set(active.branch?'checkpoint_pick':'checkpoint_impact',active.point.id);
      url.searchParams.set('checkpoint_offset',String(page.offset));
      if(page.lane)url.searchParams.set('checkpoint_lane',page.lane.id);
      else url.searchParams.delete('checkpoint_lane');
      history.replaceState(history.state,'',url);
      readTarget='/api/tracker/card?'+cardRequest();
    }
    if(!active)return;
    const {item,point,btn,branch}=active;
    if(!branch)btn.id='checkpoint-selected';
    item.classList.add('chosen');btn.setAttribute('aria-expanded','true');
    const collapse=()=>{
      select(control);
      if(branch&&!narrow())line.scrollLeft=state.left??line.scrollWidth;
      btn.focus();
    };
    inspector.onkeydown=e=>{if(e.key==='Escape'){e.preventDefault();collapse();}};
    if(branch){
      placePanel();
      const scope=JSON.stringify([data.store_id,page.project,record.native_id,point.id,!!control.all]);
      if(activeDiagram?.scope!==scope)activeDiagram={scope,anchor:point.id,all:!!control.all};
      const host=node('div',undefined,'tree-host');
      inspector.append(host);
      globalThis.requestAnimationFrame?.(()=>{
        if(host.isConnected)checkpointDiagram(host,activeDiagram,page,panelRoute,collapse,keyboard);
      });
      return;
    }
    const close=button(t('checkpointClose')+' ×',collapse);
    close.classList.add('path-close');
    const body=checkpointEntry(point,record.native_id,page,panelRoute);
    if(point.base||!point.current)body.append(route(t('checkpointTopic'),'history',{topic:point.topic}));
    inspector.append(close,body);placePanel();
    if(!restore)btn.scrollIntoView({block:'nearest',inline:'nearest'});
    if(keyboard)close.focus();
  }
  function toggle(item,point,branch){
    const control={item,point,branch};
    const btn=button('',event=>select(control,false,event?.detail===0));
    control.btn=btn;controls.push(control);
    btn.className=branch?'path-fork':'path-point';
    btn.dataset.checkpoint=(branch?'branch:':'point:')+point.id;
    btn.setAttribute('aria-controls',inspector.id);btn.setAttribute('aria-expanded','false');
    if(branch){
      const count=point.branches.length;
      btn.textContent=t('checkpointBranches')+' · '+count;
      btn.setAttribute('aria-label',t('checkpointBranches')+' · '+count+' · '+point.topic);
      if(point.branches.some(p=>p.needs_recheck))btn.append(node('span',t('checkpointRecheck'),'checkpoint-badge warn'));
    }else{
      const meta=node('span',undefined,'path-point-meta');
      meta.append(node('span','#'+point.number),node('span',checkpointStatus(point.status),'path-status'));
      btn.append(meta,node('strong',point.topic),node('span',point.stage,'path-stage'),node('span',point.summary,'path-excerpt'));
      btn.onkeydown=e=>{
        const index=page.items.indexOf(point),step={ArrowLeft:index-1,ArrowRight:index+1,Home:0,End:page.items.length-1}[e.key];
        if(step==null)return;
        e.preventDefault();controls.find(c=>!c.branch&&c.point===page.items[step])?.btn.focus();
      };
      if(point.current===false)btn.append(node('span',t('checkpointPrevious'),'checkpoint-badge'));
      if(point.needs_recheck)btn.append(node('span',t('checkpointRecheck'),'checkpoint-badge warn'));
      btn.title=point.summary;
    }
    item.append(btn);
    return control;
  }
  for(const point of page.items){
    const item=node('li',undefined,'mark-'+point.status);
    line.append(item);toggle(item,point,false);
    if(point.branches.length)toggle(item,point,true);
  }
  const query=new URL(location.href).searchParams;
  const focus=query.get('checkpoint_impact'),fork=query.get('checkpoint_pick');
  const sameTask=query.get('ref')==='entry:'+record.native_id&&(!query.has('project')||query.get('project')===page.project);
  let selected=sameTask&&controls.find(c=>c.branch?c.point.id===fork:c.point.id===focus);
  if(page.branch_count||page.total>20){
    const anchor=page.items.find(p=>p.id===(fork||focus))||page.items[page.items.length-1];
    const all={item:title,point:anchor,branch:true,all:true};
    all.btn=button(t('checkpointWholeTree'),event=>select(all,false,event?.detail===0));
    all.btn.classList.add('path-expand-all');
    all.btn.setAttribute('aria-controls',inspector.id);all.btn.setAttribute('aria-expanded','false');
    title.append(all.btn);
    if(sameTask&&fork&&query.get('checkpoint_expand')==='all')selected=all;
  }
  if(selected)select(selected,true);
  // The card is still detached during drawRead. Measure after mounting.
  globalThis.requestAnimationFrame?.(()=>{
    if(!line.isConnected)return;
    if(!narrow())line.scrollLeft=state.left??line.scrollWidth;
    if(selected&&!selected.branch&&!narrow()){
      const box=selected.item.getBoundingClientRect(),rail=line.getBoundingClientRect();
      if(box.left<rail.left||box.right>rail.right)line.scrollLeft+=box.left-rail.left;
    }
    updateScroll();
    if(globalThis.ResizeObserver){
      const observer=new ResizeObserver(()=>{
        if(!line.isConnected){observer.disconnect();return;}
        if(active&&!active.branch&&narrow()!==(inspector.parentElement===active.item))placePanel();
        updateScroll();
      });
      observer.observe(line);
    }
  });
}

function branchChoices(point,panelRoute){
  const box=node('div',undefined,'path-branches');
  box.append(node('h4',t('checkpointSidePaths')+' #'+point.number+' · '+point.topic));
  const options=node('div',undefined,'branch-options');
  for(const branch of point.branches){
    const a=panelRoute('',{jump:branch.id});
    a.className='mark-'+branch.status;
    a.append(node('strong',branch.topic+' ↗'),node('span',checkpointStatus(branch.status)+' · '+t('checkpointPoints')+' '+branch.count,'path-status'),
      node('span',branch.summary,'path-excerpt'));
    if(branch.child_count)a.append(node('span',t('checkpointNested')+' · '+branch.child_count,'meta'));
    if(branch.needs_recheck)a.append(node('span',t('checkpointRecheck'),'checkpoint-badge warn'));
    options.append(a);
  }
  box.append(options);return box;
}

function timelineImpact(point,task,page,panelLink){
  const store=data.store_id;
  const slot=node('div',undefined,'point-impact');
  slot.setAttribute('aria-live','polite');
  async function show(){
    slot.replaceChildren(node('span',t('loading'),'meta'));
    try{
      const q=new URLSearchParams({ref:'entry:'+task,project:page.project,checkpoint_impact:point.id});
      let impact=page.impact;
      if(impact?.target.id!==point.id){
        const result=await jsonRequest('/api/tracker/card?'+q,{headers:headers()});
        const details=result.checkpoints;
        if(result.store_id!==store||details?.project!==page.project||details.task!==task||
           details.impact?.target.id!==point.id)throw Error('Changed checkpoint scope');
        impact=details.impact;
      }
      const rows=impact.affected_checkpoints;
      slot.replaceChildren(node('strong',t('checkpointDependents')+' · '+rows.length));
      if(!rows.length)slot.append(node('span',t('checkpointNoDependents'),'meta'));
      for(const row of rows.slice(0,5)){
        const p=row.checkpoint,summary=node('div',undefined,'path-dependent');
        const relation=[t(row.chain.length===2?'checkpointDirect':'checkpointIndirect')];
        if(row.chain[0]!==point.id)relation.push(t('checkpointEarlier'));
        if(!p.current)relation.push(t('checkpointPrevious'));
        summary.append(panelLink(p.topic+' · '+checkpointStatus(p.status),{jump:p.id}),node('span',relation.join(' · '),'meta'));
        slot.append(summary);
      }
      if(impact.task_decision_card?.needs_review)slot.append(node('span',t('checkpointCardReview'),'warning'));
      if(rows.length||impact.related_records.length||impact.task_decision_card?.needs_review){
        const all=node('details');
        all.dataset.checkpointFold='impact';
        all.append(node('summary',t('checkpointAllImpact')));
        all.ontoggle=()=>{
          if(all.open&&all.children.length===1)all.append(renderCheckpointImpactPanel(impact,task,page.project,null,panelLink));
        };
        slot.append(all);
      }
    }catch{slot.replaceChildren(node('span',t('failed'),'warning'),button(t('retry'),show));}
  }
  show();return slot;
}
