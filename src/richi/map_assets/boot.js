'use strict';
  $('settings-link').addEventListener('click',event=>{
    if(event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
    event.preventDefault();
    setMode('settings');
    $('settings-heading').focus();
  });
  for(const id of ['indexes-link','writing-link','hooks-link','punisher-link','punisher-open','sanitizer-link','sanitizer-open']){
    $(id).addEventListener('click',event=>{
      if(event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
      event.preventDefault();
      const hash=event.currentTarget.hash;
      if(location.hash!==hash)history.pushState({fromRichiView:true},'',hash);
      applyToolsLocation();
      if(id==='sanitizer-open'&&!$('sanitizer-handoff').hidden){navigateDisk('growth');$('sanitizer-alert-heading').focus();}
      else $(settingsSection()==='indexes'?'settings-heading':settingsSection()+'-heading').focus();
    });
  }
  $('settings-back').addEventListener('click',()=>{
    if(history.state?.fromRichiView)history.back();else setMode('map');
    $('settings-link').focus();
  });
  for(const mode of viewModes){const tab=$(mode+'-tab');tab.addEventListener('click',()=>{
    if(mode==='scenarios'&&state.mode==='scenarios'&&scenariosState.editing){closeScenarioEditor();return;}
    setMode(mode);
  });tab.addEventListener('keydown',event=>{
    if(!['ArrowLeft','ArrowRight','Home','End'].includes(event.key))return;event.preventDefault();const index=viewModes.indexOf(mode),next=event.key==='Home'?0:event.key==='End'?viewModes.length-1:(index+(event.key==='ArrowLeft'?-1:1)+viewModes.length)%viewModes.length;setMode(viewModes[next]);$(viewModes[next]+'-tab').focus();
  });}
  window.addEventListener('keydown',event=>{
    if((event.metaKey||event.ctrlKey)&&!event.shiftKey&&event.key.toLowerCase()==='z'&&state.mode==='scenarios'&&scenariosState.editing){
      const tag=document.activeElement?.tagName;
      if(tag==='INPUT'||tag==='TEXTAREA'||tag==='SELECT'||document.activeElement?.isContentEditable)return;
      if(scenariosState.editing.undoStack.length){event.preventDefault();undoScenarioEdit();}
    }
  });
  window.addEventListener('beforeunload',event=>{
    if(scenariosState.editing?.dirty){event.preventDefault();event.returnValue='';}
  });
  function activateStorageWhenReady(){
    if(globalThis.RichiStorage){globalThis.RichiStorage.activate(location.hash);return;}
    if(state.storageReadyWaiting)return;
    state.storageReadyWaiting=true;
    const run=()=>{if(!state.storageReadyWaiting)return;state.storageReadyWaiting=false;if(state.mode==='storage')globalThis.RichiStorage?.activate(location.hash);};
    window.addEventListener('richi-storage-ready',run,{once:true});
    window.addEventListener('DOMContentLoaded',run,{once:true});
  }
  globalThis.RichiMapHost={
    onAuthLost(){setMapEditing(false,true);},
    onStoreChanged(){reconnectPunisher();},
    setStatusNote(note){state.storageNote=note;if(state.mode==='storage')$('data-note').textContent=note;},
    navigateSettings(hash){
      if(location.hash!==hash)history.pushState({fromRichiView:true},'',hash);
      applyToolsLocation();
      $(settingsSection()==='indexes'?'settings-heading':settingsSection()+'-heading')?.focus();
    }
  };
  $('storage-admin-link')?.addEventListener('click',event=>{
    if(event.button!==0||event.ctrlKey||event.metaKey||event.shiftKey||event.altKey)return;
    event.preventDefault();
    if(location.hash!=='#storage?tab=admin')history.pushState({fromRichiView:true},'','#storage?tab=admin');
    applyToolsLocation();
  });
  window.addEventListener('richi-notifications-updated',()=>{
    updatePunisherNotice();acknowledgeVisibleReport();
  });
  window.addEventListener('popstate',applyToolsLocation);
  window.addEventListener('hashchange',applyToolsLocation);
  window.addEventListener('hashchange',redeemRuleTicket);
  redeemRuleTicket();showIntro();applyToolsLocation();loadGraph();
