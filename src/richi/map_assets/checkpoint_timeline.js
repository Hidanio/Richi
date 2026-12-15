'use strict';

// The tracker renders one page at a time. A branch started on an earlier page
// still links to the revision that owns it, even when that revision is hidden.
function checkpointTimeline(section,page,panelRoute){
  const trunk=node('ol',undefined,'point-line'),lanes=new Map(),origins=new Map();
  if(page.items.length){
    const legend=node('div',t('checkpointMain'),'point-legend');
    if(page.branch_count)legend.append(node('span',t('checkpointBranches')+' · '+page.branch_count));
    section.append(legend,trunk);
  }
  return (point,row)=>{
    const item=node('li',undefined,'mark-'+point.status);
    let lane=trunk;
    if(point.branch_from){
      lane=lanes.get(point.topic);
      if(!lane){
        const origin=origins.get(point.branch_from);
        lane=node('ol',undefined,'point-line branch');
        lane.setAttribute('aria-label',t('checkpointBranch')+' #'+point.origin_number);
        if(origin)origin.append(lane);
        else{const stub=node('li',undefined,'point-stub');stub.append(lane);trunk.append(stub);}
        lanes.set(point.topic,lane);
      }
      if(!lane.children.length)item.append(panelRoute(t('checkpointBranch')+' #'+point.origin_number,{jump:point.branch_from}));
    }
    origins.set(point.id,item);item.append(row);lane.append(item);
  };
}

const expandedPoints=new Set();
function timelineImpact(row,point,task,page,panelLink){
  const target=page.impact?.target.id===point.id,key=JSON.stringify([page.project,task,point.id]);
  const slot=node('div',undefined,'point-impact');
  slot.setAttribute('aria-live','polite');row.append(slot);
  row.open=target||expandedPoints.has(key);
  if(target)row.id='checkpoint-selected';
  let loading=false,initial=target&&page.impact;
  async function show(){
    if(loading)return;
    loading=true;slot.replaceChildren(node('span',t('loading'),'meta'));
    try{
      const q=new URLSearchParams({ref:'entry:'+task,project:page.project,checkpoint_impact:point.id});
      const impact=initial||(await jsonRequest('/api/tracker/card?'+q,{headers:headers()})).checkpoints.impact;
      initial=null;
      slot.replaceChildren(renderCheckpointImpactPanel(impact,task,page.project,null,panelLink));
    }catch{
      slot.replaceChildren(node('span',t('failed'),'warning'),button(t('retry'),show));
    }finally{loading=false;}
  }
  row.ontoggle=()=>{
    if(row.isConnected===false)return;
    if(row.open){expandedPoints.add(key);show();return;}
    expandedPoints.delete(key);
    if(target&&page.impact){
      const url=new URL(location.href);
      url.searchParams.delete('checkpoint_impact');
      url.searchParams.set('checkpoint_offset',String(page.offset));
      history.replaceState(null,'',url);
      page.impact=null;
      if(cardRef)readTarget='/api/tracker/card?'+cardRequest();
    }
  };
}
