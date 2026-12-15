'use strict';

// Each side topic has one immutable origin. Dependencies are shown in the inspector only.
function checkpointLanes(points){
  const main=[],byId=new Map(),topics=new Map();
  for(const point of points){
    const entry={point,children:[],parent:byId.get(point.branch_from)};
    if(!point.branch_from)main.push(entry);
    else{
      if(!entry.parent)throw Error('Missing branch origin');
      if(!topics.has(point.topic)){
        const lane=[];
        topics.set(point.topic,lane);
        entry.parent.children.push(lane);
      }
      topics.get(point.topic).push(entry);
    }
    byId.set(point.id,entry);
  }
  return {main,byId};
}

// Place rightmost forks first. The space to the left of each incoming stem
// is free for shorter branches, without crossing an existing line.
const treeRow=166,treeInset=12;
function checkpointLayout(main,open,card=228){
  const step=card+42,indent=card<200?38:54;
  const pending=[main],rows=[],nodes=new Map(),lanes=[],nextRow=new Map();
  let width=0;
  while(pending.length){
    const lane=pending.pop(),parent=lane[0].parent;
    const x=parent?parent.x+indent:treeInset;
    const end=x+(lane.length-1)*step+card;
    let row=parent?(nextRow.get(parent)||parent.row+1):0;
    while(rows[row]&&end+10>rows[row].left){
      rows[row].left=Math.min(rows[row].left,parent.x+23);
      row++;
    }
    if(!rows[row])rows.push({lanes:[]});
    const y=row*treeRow+treeInset;
    const track={lane,x,y,parent};
    rows[row].lanes.push(track);rows[row].left=parent?parent.x+23:x;
    lanes.push(track);
    if(parent)nextRow.set(parent,row+1);
    lane.forEach((entry,index)=>{
      Object.assign(entry,{x:x+index*step,y,row,index,lane});
      nodes.set(entry.point.id,entry);
      if(open.has(entry.point.id)){
        for(let i=entry.children.length-1;i>=0;i--)pending.push(entry.children[i]);
      }
    });
    width=Math.max(width,end+treeInset);
  }
  const lastHasFork=rows[rows.length-1].lanes.some(({lane})=>lane.some(entry=>entry.children.length));
  const height=(rows.length-1)*treeRow+2*treeInset+112+(lastHasFork?44:0);
  return {rows,lanes,nodes,width,height,step,card};
}

function nearestCheckpoint(layout,row,x){
  let nearest;
  for(const {lane,x:left} of layout.rows[row]?.lanes||[]){
    const index=Math.max(0,Math.min(lane.length-1,Math.round((x-left)/layout.step)));
    const entry=lane[index];
    if(!nearest||Math.abs(entry.x-x)<Math.abs(nearest.x-x))nearest=entry;
  }
  return nearest;
}

async function checkpointDiagram(host,state,page,panelRoute,collapse,keyboard){
  const title=node('div',undefined,'tree-toolbar'),count=node('span',undefined,'meta');
  const close=button(t('checkpointCollapseAll')+' ×',collapse);
  close.classList.add('path-collapse-all');
  title.append(node('strong',t('checkpointDiagram')),count,close);
  const content=node('div',undefined,'tree-content');
  host.append(title,content);
  const store=data.store_id;
  async function request(params){
    const q=new URLSearchParams({ref:'entry:'+page.task,project:page.project,...params});
    const result=await jsonRequest('/api/tracker/card?'+q,{headers:headers()});
    if(result.store_id!==store||result.checkpoints?.project!==page.project)throw Error('Changed checkpoint scope');
    return result.checkpoints;
  }
  async function loadTree(){
    try{
      // Appending can supersede an earlier point. Editing evidence can flag an offscreen topic.
      const cached=state.points?.length===page.revision_count&&state.validity===page.diagram_validity;
      const points=cached?state.points:[];
      while(points.length<page.revision_count){
        count.textContent=t('loading')+' '+points.length+' / '+page.revision_count;
        const batch=await request({checkpoints:'diagram',checkpoint_offset:points.length});
        if(!host.isConnected)return;
        if(!batch.diagram||!batch.items.length||batch.items[0].number!==points.length+1)throw Error('Incomplete tree');
        points.push(...batch.items.slice(0,page.revision_count-points.length));
      }
      state.points=points;
      state.validity=page.diagram_validity;
      const model=checkpointLanes(points);
      if(!state.open){
        state.open=new Set();
        for(let entry=model.byId.get(state.anchor);entry;entry=entry.parent)state.open.add(entry.point.id);
      }
      if(state.all)for(const entry of model.byId.values())if(entry.children.length)state.open.add(entry.point.id);
      drawCheckpointDiagram({host,content,count,state,model,page,panelRoute,request,keyboard});
      if(host.dataset.restoreFocus&&document.activeElement===document.body){
        const same=Array.from(host.querySelectorAll('[data-checkpoint]')).find(el=>el.dataset.checkpoint===host.dataset.restoreFocus);
        (same||close).focus({preventScroll:true});
      }
    }catch{
      content.replaceChildren(node('span',t('failed'),'warning'),button(t('retry'),loadTree));
      const origin=page.items.find(p=>p.id===state.anchor);
      if(origin?.branches.length)content.append(branchChoices(origin,panelRoute));
    }
  }
  await loadTree();
}

function drawCheckpointDiagram({host,content,count,state,model,page,panelRoute,request,keyboard}){
  const viewport=node('div',undefined,'tree-viewport'),surface=node('div',undefined,'tree-surface');
  const tools=node('div',undefined,'tree-tools'),inspect=node('div',undefined,'tree-inspector');
  const overview=node('canvas',undefined,'tree-overview');
  overview.title=t('checkpointPan');overview.width=360;overview.height=96;
  viewport.tabIndex=0;
  viewport.setAttribute('role','region');viewport.setAttribute('aria-label',t('checkpointDiagram'));
  viewport.append(surface);
  const expand=button(t('checkpointExpandAll'),()=>{
    state.all=true;
    for(const entry of model.byId.values())if(entry.children.length)state.open.add(entry.point.id);
    relayout();
  });
  const locate=node('form',undefined,'tree-locate'),label=node('label',t('checkpointLocate'));
  const input=node('input');input.type='number';input.min=1;input.max=state.points.length;input.required=true;
  const go=node('button','→','action');go.type='submit';go.setAttribute('aria-label',t('checkpointLocate'));
  label.append(input);locate.append(label,go);
  locate.onsubmit=e=>{
    e.preventDefault();
    const point=state.points[input.valueAsNumber-1];
    if(!point)return;
    for(let entry=model.byId.get(point.id).parent;entry;entry=entry.parent)state.open.add(entry.point.id);
    relayout();jump(model.byId.get(point.id));
  };
  tools.append(expand,locate,overview);
  const frame=node('div',undefined,'tree-frame');
  let nearby;
  const returnToTree=button('',()=>jump(nearby));
  returnToTree.classList.add('tree-nearest');
  frame.append(viewport,returnToTree);
  content.replaceChildren(tools,frame,inspect);
  const mounted=new Map();
  let layout;
  const cardWidth=()=>Math.min(228,Math.max(138,viewport.clientWidth-64));
  function relayout(){
    layout=checkpointLayout(model.main,state.open,cardWidth());
    const {width,height,nodes,lanes,step,card}=layout;
    surface.style.setProperty('--tree-card',card+'px');
    viewport.dataset.count=String(nodes.size);
    count.textContent=t('checkpointPoints')+' · '+nodes.size+' / '+state.points.length;
    expand.hidden=nodes.size===state.points.length;
    surface.style.width=width+'px';surface.style.height=height+'px';
    viewport.style.height=(height+4)+'px';
    if(state.selected&&!nodes.has(state.selected))clearDetails();
    // One horizontal line per lane and one elbow per child, independent of lane length.
    const edges=node('div',undefined,'tree-edges');
    edges.setAttribute('aria-hidden','true');
    const edge=(x,y,w,h,kind)=>{
      const el=node('div',undefined,kind);
      Object.assign(el.style,{left:x+'px',top:y+'px',width:w+'px',height:h+'px'});
      edges.append(el);
    };
    for(const {lane,x,y,parent} of lanes){
      if(lane.length>1)edge(x+4,y+29,(lane.length-1)*step,0,'tree-rail');
      if(parent)edge(parent.x+23,parent.y+126,x-parent.x-20,y-parent.y-96,'tree-elbow');
    }
    surface.replaceChildren(edges);mounted.clear();
    render();
  }

  function jump(entry,focus=true){
    if(!entry)return;
    const gap=viewport.clientWidth-layout.card;
    viewport.scrollLeft=entry.x-(gap<100?treeInset:gap/2);
    viewport.scrollTop=entry.y-Math.max(treeInset,(viewport.clientHeight-treeRow)/2);
    render();
    if(focus)mounted.get(entry.point.id)?.querySelector('.path-point').focus({preventScroll:true});
  }
  function toggle(entry){
    const id=entry.point.id;
    if(state.open.has(id)){state.open.delete(id);state.all=false;}
    else state.open.add(id);
    relayout();
    if(state.open.has(id)){
      const child=entry.children[0][0];
      if(child.y+112>viewport.scrollTop+viewport.clientHeight||child.x+layout.card>viewport.scrollLeft+viewport.clientWidth){
        if(child.y-entry.y+112>viewport.clientHeight)return jump(child);
        jump(entry,false);
      }
    }
    mounted.get(id)?.querySelector('.path-fork').focus({preventScroll:true});
  }
  function clearDetails(){
    mounted.get(state.selected)?.querySelector('.path-point').setAttribute('aria-expanded','false');
    state.selected=null;host.refreshSelected=null;inspect.replaceChildren();
  }
  async function details(entry,focus=false){
    const p=entry.point,id=p.id;
    clearDetails();state.selected=id;
    mounted.get(id)?.querySelector('.path-point').setAttribute('aria-expanded','true');
    const back=()=>{
      clearDetails();jump(entry);
      mounted.get(id)?.scrollIntoView({block:'nearest',inline:'nearest'});
    };
    const close=button(t('checkpointClose')+' ×',back);
    const head=node('div',undefined,'tree-tools'),body=node('div');
    head.append(panelRoute(t('checkpointInLane')+' #'+p.number,{jump:id}),close);
    body.append(node('span',t('loading'),'meta'));
    inspect.append(head,body);
    inspect.onkeydown=e=>{
      if(e.key==='Escape'){e.stopPropagation();e.preventDefault();back();}
    };
    if(focus)close.focus();
    let previous;
    async function refresh(){
      try{
        const result=await request({checkpoints:'tree',checkpoint_impact:id});
        if(!body.isConnected)return;
        const point=result.items.find(row=>row.id===id);
        const snapshot=JSON.stringify([point,result.impact]);
        if(previous===snapshot)return;
        const initial=previous===undefined;
        previous=snapshot;
        if(point.current!==p.current||point.needs_recheck!==p.needs_recheck){
          Object.assign(p,{current:point.current,needs_recheck:point.needs_recheck});
          const target=mounted.get(id)?.querySelector('.path-point');
          if(target)labelPoint(target,p);
        }
        const updated=checkpointEntry(point,page.task,result,(label,opts)=>panelRoute(label,opts,result));
        const expanded=Array.from(body.querySelectorAll('details'),el=>el.open);
        body.replaceChildren(updated);
        body.querySelectorAll('details').forEach((el,i)=>{if(expanded[i])el.open=true;});
        if(initial&&focus!==null){
          const top=inspect.getBoundingClientRect().top;
          if(top>innerHeight-200)window.scrollBy(0,top-innerHeight+200);
        }
      }catch{
        if(!body.isConnected)return;
        host.refreshSelected=null;
        body.replaceChildren(node('span',t('failed'),'warning'),button(t('retry'),()=>details(entry,true)));
      }
    }
    await refresh();
    if(body.isConnected&&previous!==undefined)host.refreshSelected=refresh;
  }
  function labelPoint(point,p){
    const previous=p.current===false?t('checkpointPrevious'):'';
    const warning=p.needs_recheck?t('checkpointRecheck'):'';
    point.title=[p.topic,p.stage,previous,warning,p.summary].filter(Boolean).join('\n');
    const meta=node('span',undefined,'path-point-meta');
    meta.append(node('span','#'+p.number),node('span',checkpointStatus(p.status),'path-status'));
    point.replaceChildren(meta,node('strong',p.topic),node('span',previous||p.stage,'path-stage'),
      node('span',warning||p.summary,warning?'path-excerpt warning':'path-excerpt'));
  }
  function makeCard(entry){
    const p=entry.point,box=node('div',undefined,'tree-node mark-'+p.status);
    const point=button('',event=>{
      if(state.selected===p.id)clearDetails();
      else details(entry,event.detail===0);
    });
    point.className='path-point';point.dataset.checkpoint='tree:'+p.id;
    point.setAttribute('aria-expanded',String(state.selected===p.id));
    labelPoint(point,p);
    point.onkeydown=e=>{
      const {lane,index:i}=entry;
      const dir={ArrowUp:-1,ArrowDown:1}[e.key];
      const pos={ArrowLeft:i-1,ArrowRight:i+1,Home:0,End:lane.length-1}[e.key];
      const next=dir?nearestCheckpoint(layout,entry.row+dir,entry.x):lane[pos];
      if(next){e.preventDefault();jump(next);}
    };
    box.append(point);
    if(entry.children.length){
      const fork=button('',()=>toggle(entry));
      fork.className='path-fork';fork.dataset.checkpoint='fork:'+p.id;
      const open=state.open.has(p.id);
      fork.textContent=(open?'− ':'+ ')+t('checkpointBranches')+' · '+entry.children.length;
      fork.setAttribute('aria-expanded',String(open));
      fork.setAttribute('aria-label',t('checkpointSidePaths')+' #'+p.number+' · '+entry.children.length);
      box.append(fork);
    }
    box.style.left=entry.x+'px';box.style.top=entry.y+'px';
    return box;
  }

  // Render only the viewport and a one-card margin. A focused control survives scrolling.
  function render(){
    const left=viewport.scrollLeft,top=viewport.scrollTop,w=viewport.clientWidth,h=viewport.clientHeight;
    state.left=left;state.top=top;
    const keep=new Set();
    const {width,height,lanes,step}=layout;
    let visible=false;
    const first=Math.max(0,Math.floor(top/treeRow)-1);
    for(let i=first;i<layout.rows.length&&i<Math.ceil((top+h)/treeRow)+1;i++){
      for(const {x,lane} of layout.rows[i].lanes){
        const start=Math.max(0,Math.floor((left-x)/step)-1);
        const end=Math.min(lane.length,Math.ceil((left+w-x)/step)+1);
        for(let j=start;j<end;j++){
          const entry=lane[j],id=entry.point.id;
          keep.add(id);
          if(entry.x+layout.card>left&&entry.x<left+w&&entry.y+112>top&&entry.y<top+h)visible=true;
          if(mounted.has(id))continue;
          const el=makeCard(entry);
          surface.append(el);mounted.set(id,el);
        }
      }
    }
    for(const [id,el] of mounted){
      if(!keep.has(id)&&!el.contains(document.activeElement)){el.remove();mounted.delete(id);}
    }
    returnToTree.hidden=visible;
    if(!visible){
      const row=Math.min(layout.rows.length-1,Math.floor((top+h/2)/treeRow));
      nearby=nearestCheckpoint(layout,row,left+w/2-layout.card/2);
      returnToTree.textContent=t('checkpointNearby')+' #'+nearby.point.number;
    }
    overview.hidden=width<=w&&height<=h;
    locate.hidden=state.points.length<12;
    tools.hidden=overview.hidden&&locate.hidden&&expand.hidden;
    if(overview.hidden)return;
    const ctx=overview.getContext('2d'),sx=(overview.width-16)/width,sy=(overview.height-16)/height;
    ctx.clearRect(0,0,overview.width,overview.height);
    ctx.save();ctx.translate(8,8);
    ctx.strokeStyle=getComputedStyle(viewport).getPropertyValue('--muted');
    ctx.lineWidth=2;
    ctx.beginPath();
    for(const {lane,x,y,parent} of lanes){
      const mid=(y+60)*sy;
      if(parent){
        ctx.moveTo((parent.x+24)*sx,(parent.y+60)*sy);
        ctx.lineTo((parent.x+24)*sx,mid);
      }else ctx.moveTo(x*sx,mid);
      ctx.lineTo(Math.max(x*sx+3,(x+(lane.length-1)*step+layout.card)*sx),mid);
    }
    ctx.stroke();
    ctx.fillStyle=ctx.strokeStyle=getComputedStyle(viewport).getPropertyValue('--accent');
    const box=[left*sx,top*sy,Math.min(overview.width-16,Math.max(6,w*sx)),Math.min(overview.height-16,Math.max(6,h*sy))];
    ctx.globalAlpha=.18;ctx.fillRect(...box);ctx.globalAlpha=1;ctx.lineWidth=3;ctx.strokeRect(...box);
    ctx.restore();
  }
  overview.onclick=event=>{
    const x=(event.offsetX/overview.clientWidth*overview.width-8)/(overview.width-16);
    const y=(event.offsetY/overview.clientHeight*overview.height-8)/(overview.height-16);
    const row=Math.max(0,Math.min(layout.rows.length-1,Math.floor(y*layout.height/treeRow)));
    jump(nearestCheckpoint(layout,row,x*layout.width-layout.card/2));
  };
  const {left,top,selected}=state;
  relayout();
  if(left!=null){viewport.scrollLeft=left;viewport.scrollTop=top;render();}
  else if(!state.all)jump(model.byId.get(state.anchor),false);
  if(selected&&layout.nodes.has(selected))details(layout.nodes.get(selected),null);
  if(keyboard){
    const origin=model.byId.get(state.anchor);
    jump(state.all?model.main[0]:origin.children[0]?.[0]||origin);
  }
  viewport.onscroll=render;
  const observer=new ResizeObserver(()=>{
    if(!viewport.isConnected)observer.disconnect();
    else if(cardWidth()!==layout.card){
      const target=nearestCheckpoint(layout,Math.floor(viewport.scrollTop/treeRow),viewport.scrollLeft);
      relayout();jump(target,false);
    }else render();
  });
  observer.observe(viewport);
}
