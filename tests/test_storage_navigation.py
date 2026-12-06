"""Navigation across projects and recovery of exact artifact routes."""

import shutil
import unittest

from richi import memory

try:
    import test_storage_panel as panel
except ModuleNotFoundError:
    from tests import test_storage_panel as panel


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS logic tests")
class StorageNavigationTests(unittest.TestCase):
    run_storage_panel_script = panel.StoragePanelLogicTests.run_storage_panel_script

    def test_file_suggestions_distinguish_directories_and_keep_keyboard_choice_in_view(self):
        self.run_storage_panel_script(r"""
          const base = fetch;
          const paths = ['north/summary.csv', 'south/summary.csv'];
          globalThis.fetch = async (url, init) => new URL(url, 'http://localhost').pathname === '/api/artifacts/suggest'
            ? {ok: true, json: async () => ({suggestions: paths.map(path => ({
                kind: 'file', label: 'summary.csv', path, title: 'Regions', version: 2,
                artifact_id: 'bench', file_uri: v2 + '/' + path, matched_version_uri: v2,
              }))})}
            : base(url, init);
          await RichiStorage.activate('#storage');
          const input = document.getElementById('st-search-input');
          await input.dispatchAsync('input', {target: {value: 'summary.csv'}});
          await new Promise(resolve => setTimeout(resolve, 150));
          const list = document.getElementById('st-search-options');
          const options = list.childNodes;
          assert.deepEqual(options.map(row => findNode(row, node => node.tag === 'strong').textContent), paths);
          list.scrollTop = 0;
          list.clientHeight = 75;
          options.forEach((row, index) => { row.offsetTop = 60 * index; row.offsetHeight = 60; });
          const press = key => input.dispatchAsync('keydown', {key, preventDefault() {}});
          await press('ArrowUp');
          assert.equal(input.attrs['aria-activedescendant'], options[1].attrs.id);
          assert.equal(list.scrollTop, 45);
          await press('ArrowDown');
          assert.equal(input.attrs['aria-activedescendant'], options[0].attrs.id);
          assert.equal(list.scrollTop, 0);
        """)

    def test_search_return_keeps_a_historical_hit_outside_the_loaded_cards(self):
        self.run_storage_panel_script(r"""
          const base = fetch;
          const target = v1 + '/metrics.json';
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/storage/tree') return {ok:true,json:async()=>({cards:[],truncated:true})};
            if (pathname === '/api/artifacts/list') return {ok:true,json:async()=>q.has('count')?{count:70}:{
              rows:[{artifact_id:'report',title:'Report',matched_version_uri:reportV2}],has_more:true}};
            if (pathname === '/api/artifacts/suggest') {
              assert.equal(q.get('all_versions'),'1');
              return {ok:true,json:async()=>({suggestions:[{kind:'file',artifact_id:'bench',path:'metrics.json',
                title:'Bench',version:1,matched_version_uri:v1,file_uri:target}]})};
            }
            return base(url,init);
          };
          history.replaceState = history.pushState = (s,_title,url)=>{history.state=s;location.hash=url;};
          await RichiStorage.activate(location.hash);
          await document.getElementById('st-search-input').dispatchAsync('input',{target:{value:'metrics'}});
          const wait = ()=>new Promise(resolve=>setTimeout(resolve,150));
          await wait();
          const origin = {url:location.hash,state:history.state};
          assert.ok(!mount.textContent.includes('Совпадений нет'));
          await findNode(mount,n=>n.attrs.role==='option' && n.textContent.includes('metrics.json')).dispatchAsync('click');
          const reader = location.hash;
          history.replaceState(origin.state,'',origin.url);
          await RichiStorage.activate(location.hash);
          await wait();
          assert.equal(document.getElementById('st-search-options'),null);
          const hit = ()=>findNode(mount,n=>n.tag==='button' && n.textContent.includes('metrics.json') && n.textContent.includes('v1'));
          assert.ok(hit());
          await findNode(mount,n=>n.tag==='button' && n.textContent.includes('☰ Список')).dispatchAsync('click');
          assert.ok(!mount.textContent.includes('Совпадений нет'));
          await hit().dispatchAsync('click');
          assert.equal(location.hash,reader);
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'),v1);
        """)

    def test_catalog_search_survives_back_from_a_file_suggestion(self):
        self.run_storage_panel_script(r"""
          const scope = {project:'search', task:'task:regression', role:'produced'};
          const entries = [{url: '#storage?' + new URLSearchParams(scope), state: {host: 'map'}}];
          const fallback = fetch, suggestionScopes = [];
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/suggest') {
              suggestionScopes.push(Object.fromEntries(Object.keys(scope).map(key => [key,searchParams.get(key)])));
            }
            return fallback(url, init);
          };
          let index = 0;
          history.replaceState = (state, _title, url) => {
            entries[index] = {state, url}; history.state = state; location.hash = url;
          };
          history.pushState = (state, title, url) => {
            entries.splice(++index); history.replaceState(state, title, url);
          };
          const visit = async i => {
            index = i; history.state = entries[i].state; location.hash = entries[i].url;
            await RichiStorage.activate(location.hash);
          };
          const search = () => document.getElementById('st-search-input');
          await visit(0);
          await search().dispatchAsync('input', {target: {value:'report.html'}});
          await new Promise(resolve => setTimeout(resolve, 150));
          const option = findNode(mount, n => n.attrs.role === 'option' && n.textContent.includes('report.html'));
          assert.ok(option);
          assert.deepEqual(suggestionScopes, [scope], 'Suggestions use the same project, task and role as the catalog');
          const origin = index;
          await option.dispatchAsync('click');
          const reader = index;
          assert.ok(reader > origin);
          assert.match(findNode(mount, n => n.tag === 'iframe').srcdoc, /Отчёт HTML/);
          await visit(origin);
          assert.equal(search().value, 'report.html', 'Back restores the query of the original catalog visit');
          assert.ok(findNode(mount, n => n.className === 'st-tree-main is-leaf' && n.attrs.title?.includes('report.html')));
          assert.equal(findNode(mount, n => n.className === 'st-tree-main is-leaf' && n.attrs.title?.includes('metrics.json')), null);
          await findNode(mount, n => n.tag === 'button' && n.textContent.includes('☰ Список')).dispatchAsync('click');
          await new Promise(resolve => setTimeout(resolve, 150));
          assert.match(findNode(mount, n => n.className === 'st-card-row')?.textContent || '', /Замеры/,
            'The flat list also restores a match found only by filename');
          assert.equal(findNode(mount, n => n.attrs.role === 'option'), null, 'Back keeps the suggestion menu closed');
          assert.equal(history.state.host, 'map');
          assert.ok(!location.hash.includes('report.html'));
          await visit(reader);
          assert.match(findNode(mount, n => n.tag === 'iframe').srcdoc, /Отчёт HTML/);
          assert.equal(search().value, '');
          await visit(origin);
          await search().dispatchAsync('input', {target: {value:''}});
          await visit(reader); await visit(origin);
          assert.equal(search().value, '', 'Clearing the query updates that visit');
          await search().dispatchAsync('input', {target: {value:'metrics'}});
          entries.push({url:entries[origin].url, state:null});
          await visit(entries.length - 1);
          assert.equal(search().value, '', 'A copied link starts an independent catalog visit');
        """)

    def test_cached_file_search_respects_edition_scope_in_both_explorer_modes(self):
        self.run_storage_panel_script(r"""
          const base = fetch;
          const task = 'task:compare';
          const fact = (role, task_id = task) => ({task_id, project_id:'search', role});
          const old = 'archive/field-notes.csv', latest = 'current.csv';
          const usedOnly = 'early-used.csv', generalFile = 'middle-general.csv';
          const response = data => ({ok:true,json:async()=>data});
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/artifacts/suggest') return response({suggestions:[]});
            if (pathname === '/api/storage/tree') {
              const general = q.has('general');
              const tasks = general ? [[fact('used')],[],[fact('produced')]] :
                [[fact('produced'),fact('used','another-task')],[fact('produced')],[fact('produced'),fact('used')]];
              const paths = general ? [usedOnly,generalFile,latest] : [old,old,latest];
              return response({cards:[{artifact_id:'bench',title:'Field-notes',latest_version:3,latest_version_uri:v2,
                versions:paths.map((path,i)=>({version:i+1,version_uri:[v1,reportV1,v2][i],tasks:tasks[i],
                  files:[{path,size_bytes:12}],matched_in_scope:general ? i===1 : i===2 || q.get('role')==='produced'}))}]});
            }
            if (pathname === '/api/artifacts/list' && !q.has('count')) return response({rows:[
              {artifact_id:'bench',title:'Field-notes',matched_version_uri:q.has('general') ? reportV1 : v2}]});
            return base(url,init);
          };
          const button = text=>findNode(mount,n=>n.tag==='button' && n.textContent.includes(text));
          const walk = n=>[n,...n.childNodes.flatMap(walk)];
          const check = async (scope, query, paths) => {
            location.hash='#storage?'+new URLSearchParams(scope);
            await RichiStorage.activate(location.hash);
            await button('⑂ Дерево').dispatchAsync('click');
            await document.getElementById('st-search-input').dispatchAsync('input',{target:{value:query}});
            if (!query) await button('+ Всё').dispatchAsync('click');
            const leaves=walk(mount).filter(n=>n.className==='st-tree-main is-leaf').map(n=>n.attrs.title?.split(' (')[0]);
            await button('☰ Список').dispatchAsync('click');
            const row = findNode(mount,n=>n.className==='st-card-row');
            assert.deepEqual({tree:[...new Set(leaves)].sort(),list:Boolean(row)},
              {tree:[...paths].sort(),list:Boolean(paths.length)},JSON.stringify([scope,query]));
          };
          const scoped={project:'search',task,role:'used'};
          await check(scoped,old,[]);
          await check(scoped,'Field-notes',[latest]); // Card title and the excluded historical filename both match.
          await check(scoped,'',[old,latest]);        // Browsing the card still offers its full history.
          await check({...scoped,role:'produced'},old,[old]);
          await check({project:'search',task},old,[old]);
          await check({project:'search'},old,[old]);
          await check({},old,[old]);
          const general={project:'search',scope:'general'};
          await check(general,usedOnly,[usedOnly]);
          await check(general,generalFile,[generalFile]);
          await check(general,latest,[]);
          await check(general,'Field-notes',[usedOnly,generalFile]);
        """)

    def test_flat_search_combines_loaded_paths_and_matches_beyond_the_tree(self):
        self.run_storage_panel_script(r"""
          const base = fetch;
          let remoteOnly = false;
          globalThis.fetch = async (url, init) => {
            const {pathname} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/suggest' && !remoteOnly) {
              return {ok:true, json:async () => ({suggestions:[]})};
            }
            if (pathname === '/api/storage/tree' && remoteOnly) {
              return {ok:true, json:async () => ({cards:[], truncated:true})};
            }
            return base(url, init);
          };
          history.replaceState = (state, _title, url) => {history.state = state; location.hash = url;};
          const search = () => document.getElementById('st-search-input');
          await RichiStorage.activate(location.hash);
          await findNode(mount, n => n.tag === 'button' && n.textContent.includes('☰ Список')).dispatchAsync('click');
          await search().dispatchAsync('input', {target:{value:'report.html'}});
          const wait = () => new Promise(resolve => setTimeout(resolve, 150));
          const row = () => findNode(mount, n => n.className === 'st-card-row')?.textContent || '';
          await wait();
          assert.match(row(), /Замеры/, 'A loaded manifest matches even when the suggestion service returns no hits');
          remoteOnly = true;
          await RichiStorage.refresh();
          await RichiStorage.activate(location.hash);
          await wait();
          assert.match(row(), /Замеры/, 'Restoring the visit refetches remote hits for cards outside the loaded tree');
          assert.equal(findNode(mount, n => n.attrs.role === 'option'), null);
        """)

    def test_refresh_rechecks_visible_and_dismissed_suggestions_after_role_revocation(self):
        self.run_storage_panel_script(r"""
          const base = fetch, calls = [];
          const scope = {project:'search',task:'task:regression',role:'used',type:'report'};
          const path='archive/evidence.csv', newPath='archive/evidence-new.csv';
          const hit = (path,version)=>{
            const uri='richi://artifact/store1/archived/versions/uid'+version;
            return {kind:'file',artifact_id:'archived',title:'Archive',version,path,matched_version_uri:uri,file_uri:uri+'/'+path};
          };
          const oldHit=hit(path,1), retained=hit(newPath,2);
          let hits=[], pending;
          globalThis.fetch=async (url,init)=>{
            const {pathname,searchParams:q}=new URL(url,'http://localhost');
            if(pathname==='/api/storage/tree' && q.get('project')==='search'){
              const tree=await (await base(url,init)).json();
              return {ok:true,json:async()=>({...tree,truncated:true})}; // The archived card is outside the tree page.
            }
            if(pathname==='/api/artifacts/suggest'){
              calls.push(Object.fromEntries(q));
              const results=hits;
              if(pending){ const pause=pending; pending=null; await pause; } // Ignore abort to exercise late responses.
              return {ok:true,json:async()=>({suggestions:results})};
            }
            return base(url,init);
          };
          const route='#storage?'+new URLSearchParams(scope);
          const wait=()=>new Promise(resolve=>setTimeout(resolve,130));
          const search=()=>document.getElementById('st-search-input');
          const input=value=>search().dispatchAsync('input',{target:{value}});
          const row=name=>findNode(mount,n=>n.tag==='button' && n.className.startsWith('st-suggest-item') && n.textContent.includes(name));
          location.hash=route;
          await RichiStorage.activate(route);
          for(const open of [true,false]){
            hits=[oldHit,retained];
            await input('archive/evidence'); await wait();
            if(!open) await search().dispatchAsync('keydown',{key:'Escape',preventDefault(){}});
            assert.ok(row(path));
            const count=calls.length;
            hits=[retained];
            await RichiStorage.refresh(); await wait();
            assert.equal(calls.length,count+1,'Refresh must recheck the scoped prefix');
            assert.deepEqual(calls.at(-1),{...scope,prefix:'archive/evidence',all_versions:'1',limit:'8'});
            assert.equal(row(path),null);
            assert.ok(row(newPath));
            assert.equal(search().attrs['aria-expanded'],String(open));
            hits=[];
            await RichiStorage.refresh(); await wait();
            assert.equal(row(newPath),null);
            assert.equal(search().attrs['aria-expanded'],'false');
          }
          for(const action of ['edit','navigate']){
            const count=calls.length;
            hits=[oldHit];
            let release;
            pending=new Promise(resolve=>{release=resolve});
            const refreshing=RichiStorage.refresh(); await wait();
            assert.equal(calls.length,count+1);
            if(action==='edit'){
              hits=[retained]; await input(newPath); await wait();
            } else {
              location.hash='#storage?project=other'; await RichiStorage.activate(location.hash);
            }
            release(); await refreshing; await wait();
            assert.equal(row(path),null);
            assert.equal(search().value,action==='edit'?newPath:'');
            assert.equal(Boolean(row(newPath)),action==='edit');
          }
        """)

    def test_scoped_refresh_tracks_the_current_task_use_after_revocation(self):
        self.run_storage_panel_script(r"""
          const base = fetch, reads = [];
          const scope = {project:'search',task:'task:regression',role:'used'};
          const route = '#storage?' + new URLSearchParams(scope);
          let match = v1;
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/artifacts/list' && !q.has('count')) {
              for (const [k,v] of Object.entries(scope)) assert.equal(q.get(k),v);
              return {ok:true,json:async()=>({rows:match ? [{artifact_id:'bench',matched_version_uri:match}] : []})};
            }
            if (pathname === '/api/storage/tree' && !match) return {ok:true,json:async()=>({cards:[]})};
            if (pathname === '/api/artifacts/content') reads.push(q.get('uri'));
            return base(url,init);
          };
          const selected = () => findNode(mount, n=>n.attrs['aria-label']==='Выбор версии артефакта')?.value;
          location.hash = route;
          await RichiStorage.activate(route);
          assert.equal(selected(),v1);
          match = null;
          await RichiStorage.refresh();
          assert.match(mount.textContent,/В этом разделе нет материалов/);
          assert.equal(selected(),undefined);
          assert.deepEqual(reads,[v1+'/metrics.json']);
          match = v2;
          await RichiStorage.refresh();
          assert.equal(selected(),v2);
          assert.deepEqual(reads,[v1+'/metrics.json',v2+'/metrics.json']);
          assert.equal(location.hash,route);
          match = v1;
          await RichiStorage.refresh();
          assert.equal(selected(),v1,'A changed task use can also arrive without an intervening empty page');
          match = v2;
          const exact = route + '&uri=' + encodeURIComponent(v1) + '&file=metrics.json';
          location.hash = exact;
          await RichiStorage.activate(exact);
          await RichiStorage.refresh();
          assert.equal(selected(),v1,'An explicitly opened historical version remains pinned');
        """)

    def test_selecting_a_file_during_manifest_refresh_keeps_the_newer_file(self):
        for control in ('selector', 'tree', 'mobile'):
            with self.subTest(control=control):
                self.run_storage_panel_script("const control = " + repr(control) + ";\n" + r"""
                  const base = fetch, reads = [];
                  mount.clientWidth = control === 'mobile' ? 360 : 1280;
                  location.hash = '#storage?' + new URLSearchParams({project:'search',uri:v2,file:'metrics.json'});
                  await RichiStorage.activate(location.hash);
                  let release;
                  globalThis.fetch = async (url, init) => {
                    const {pathname,searchParams:q} = new URL(url,'http://localhost');
                    if (pathname === '/api/artifacts/show' && !q.has('section') && q.get('uri') === v2)
                      await new Promise(resolve=>{ release=resolve; });
                    if (pathname === '/api/artifacts/content') reads.push(q.get('uri'));
                    return base(url,init);
                  };
                  const refreshing = RichiStorage.refresh();
                  await new Promise(setImmediate);
                  assert.equal(typeof release,'function');
                  const selector = () => findNode(mount,n=>n.className === 'st-file-switcher');
                  if (control === 'selector') {
                    await selector().dispatchAsync('change',{target:{value:'report.html'}});
                  } else {
                    const button = findNode(mount,n=>n.tag === 'button' && (control === 'mobile'
                      ? n.className === 'st-file-pill' && n.attrs.title === 'report.html'
                      : n.className === 'st-tree-main is-leaf' && n.attrs.title?.startsWith('report.html (')));
                    assert.ok(button,control);
                    await button.dispatchAsync('click');
                  }
                  const chosenHash = location.hash;
                  assert.equal(new URLSearchParams(chosenHash.split('?')[1]).get('file'),'report.html');
                  release(); await refreshing;
                  assert.equal(location.hash,chosenHash);
                  assert.equal(selector().value,'report.html');
                  assert.deepEqual(reads,[v2+'/report.html']);
                """)

    def test_switching_comparison_controls_preserves_references_and_scoped_edition_labels(self):
        self.run_storage_panel_script(r"""
          const fallback=fetch, calls=[], next=()=>new Promise(setImmediate);
          const aliases={'ra:111':v1,'ra:222':v2};
          globalThis.fetch=async (url,init)=>{
            const {pathname,searchParams:q}=new URL(url,'http://localhost');
            if(pathname!=='/api/artifacts/diff') return fallback(url,init);
            const before=q.get('before'), after=q.get('after_version');
            calls.push([before,after]);
            const left=aliases[before]||before, right=aliases[after]||after;
            return {ok:true,json:async()=>({artifact_id:'bench',card_title:'Bench',before_uri:left,after_uri:right,
              before_version:left===v1?1:2,after_version:right===v1?1:2,files:[],uses:[]})};
          };
          const field=side=>document.getElementById('st-diff-'+side);
          const values=()=>[field('before').value,field('after').value];
          const click=text=>findNode(mount,n=>n.tag==='button' && n.textContent===text).dispatchAsync('click');
          const edit=(side,value)=>field(side).dispatchAsync(field(side).tag==='select'?'change':'input',{target:{value}});
          const label=side=>findNode(mount,n=>n.tag==='label' && n.attrs.for==='st-diff-'+side).textContent;
          const open=async hash=>{location.hash=hash;await RichiStorage.activate(hash);await next();};
          await open('#storage?'+new URLSearchParams({tab:'diff',project:'search',before:'ra:111',after:'ra:222',input:'card'}));
          await click('Ввести ссылки');await click('⇄');
          assert.match(label('before'),/v2/);assert.match(label('after'),/v1/);
          await edit('before','ra:222'); await edit('after','ra:111');
          await click('Выбрать версии карточки');
          assert.deepEqual(values(),[v2,v1],'Selectors resolve the edited direction');
          await click('Ввести ссылки');
          assert.deepEqual(values(),['ra:222','ra:111'],'Changing representation keeps the exact typed references');
          assert.match(label('before'),/v2/);assert.match(label('after'),/v1/);
          await edit('after','ra:unknown');assert.doesNotMatch(label('after'),/v[0-9]/);
          await click('Выбрать версии карточки');assert.deepEqual(values(),[v2,'ra:unknown']);
          await click('Ввести ссылки');assert.deepEqual(values(),['ra:222','ra:unknown']);
          await edit('after','ra:111');await click('Выбрать версии карточки');
          await edit('before',v1);await click('Ввести ссылки');
          assert.deepEqual(values(),[v1,'ra:111'],'A real selector change edits only the chosen side');
          assert.equal(calls.length,1);
        """)

    def test_tab_reentry_shares_only_the_submitted_comparison_and_never_a_local_draft(self):
        self.run_storage_panel_script(r"""
          const fallback=fetch, calls=[], next=()=>new Promise(setImmediate);
          globalThis.fetch=async (url,init)=>{
            const {pathname,searchParams:q}=new URL(url,'http://localhost');
            if(pathname==='/api/artifacts/diff') calls.push([q.get('before'),q.get('after_version')]);
            return fallback(url,init);
          };
          const field=side=>document.getElementById('st-diff-'+side);
          const edit=(side,value)=>field(side).dispatchAsync('input',{target:{value}});
          const values=()=>[field('before').value,field('after').value];
          const open=async hash=>{location.hash=hash;await RichiStorage.activate(hash);await next();};
          const tab=async text=>{
            await findNode(mount,n=>n.attrs.role==='tab' && n.textContent.startsWith(text)).dispatchAsync('click');
            await next();
          };
          const address=()=>{const q=new URLSearchParams(location.hash.split('?')[1]);return [q.get('before'),q.get('after')];};
          await open('#storage?'+new URLSearchParams({tab:'diff',project:'search',before:'ra:111',after:'ra:222',input:'manual'}));
          await edit('before','ra:222');await edit('after','ra:111');
          await tab('Проводник');await tab('Сравнение');
          assert.deepEqual(values(),['ra:222','ra:111']);
          assert.deepEqual(address(),['ra:111','ra:222'],'A tab switch must not publish the draft');
          assert.equal(calls.length,1);
          await open(location.hash);
          assert.deepEqual(calls[1],['ra:111','ra:222'],'Reopening the address reads only the confirmed pair');
          await open('#storage?tab=diff&input=manual');
          await edit('before','ra:222');await edit('after','');
          await tab('Проводник');await tab('Сравнение');
          assert.deepEqual(address(),[null,null]);assert.deepEqual(values(),['ra:222','']);
          await open(location.hash);assert.deepEqual(values(),['','']);assert.equal(calls.length,2);
        """)

    def test_refresh_preserves_an_existing_comparison_draft_until_submit(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, calls = [], turn = () => new Promise(setImmediate);
          let fail = false;
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname !== '/api/artifacts/diff') return fallback(url,init);
            const before=q.get('before'), after=q.get('after_version');
            calls.push([before,after]);
            if (fail) return {ok:false,status:503,json:async()=>({error:'Comparison unavailable'})};
            return {ok:true,json:async()=>({artifact_id:'bench',card_title:'Bench',before_uri:before,after_uri:after,
              before_version:before===v1?1:2,after_version:after===v1?1:2,files:[],uses:[]})};
          };
          const field = side => document.getElementById('st-diff-' + side);
          for (const mode of ['card','manual']) {
            calls.length=0;
            location.hash='#storage?'+new URLSearchParams({tab:'diff',project:'search',before:v1,after:v2,input:mode});
            await RichiStorage.activate(location.hash); await turn();
            assert.equal(field('before').tag,mode==='card'?'select':'input');
            const address=location.hash;
            fail=true; await RichiStorage.refresh();
            assert.match(mount.textContent,/Comparison unavailable/);
            fail=false; await RichiStorage.refresh();
            assert.deepEqual(calls,[[v1,v2],[v1,v2],[v1,v2]],'Refresh retries the submitted pair after failure');
            await field('before').dispatchAsync(mode==='card'?'change':'input',{target:{value:v2}});
            const toggle = findNode(mount, n => n.tag === 'button' && n.textContent ===
              (mode === 'card' ? 'Ввести ссылки' : 'Выбрать версии карточки'));
            await toggle.dispatchAsync('click');
            assert.equal(location.hash,address,'Switching input mode cannot publish an unsubmitted pair');
            await RichiStorage.refresh();
            assert.deepEqual(calls,[[v1,v2],[v1,v2],[v1,v2]],'Refresh cannot submit a pre-existing draft');
            assert.equal(location.hash,address);
            assert.deepEqual([field('before').value,field('after').value],[v2,v2]);
            const form=findNode(mount,n=>n.tag==='form' && n.className==='st-diff-controls');
            await form.dispatchAsync('submit',{preventDefault(){}}); await turn();
            assert.deepEqual(calls.slice(3),[[v2,v2]]);
            assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('before'),v2);
            await RichiStorage.refresh();
            assert.deepEqual(calls.slice(3),[[v2,v2],[v2,v2]],'The explicitly submitted pair can now refresh');
          }
        """)

    def test_refresh_never_submits_a_later_manual_comparison_draft(self):
        self.run_storage_panel_script(r"""
          const base = fetch, pairs = [];
          let pause;
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/storage/overview' && pause) await pause;
            if (pathname === '/api/artifacts/diff') pairs.push([q.get('before'),q.get('after_version')]);
            return base(url,init);
          };
          const route = '#storage?' + new URLSearchParams({tab:'diff',project:'search',before:'ra:111',after:'ra:222',input:'manual'});
          const field = id => document.getElementById('st-diff-' + id);
          for (const submit of [false,true]) {
            pairs.length = 0;
            location.hash = route;
            await RichiStorage.activate(route);
            const original = location.hash;
            let release;
            pause = new Promise(resolve=>{ release=resolve; });
            const refreshing = RichiStorage.refresh();
            await field('before').dispatchAsync('input',{target:{value:'ra:222'}});
            if (submit) {
              await field('after').dispatchAsync('input',{target:{value:'ra:111'}});
              const form = findNode(mount,n=>n.tag==='form' && n.className==='st-diff-controls');
              await form.dispatchAsync('submit',{preventDefault(){}});
              await new Promise(setImmediate);
            }
            release(); pause = null; await refreshing;
            assert.deepEqual(pairs,submit ? [['ra:111','ra:222'],['ra:222','ra:111']] : [['ra:111','ra:222']]);
            assert.equal(field('before').value,'ra:222');
            assert.equal(field('after').value,submit ? 'ra:111' : 'ra:222');
            if (!submit) assert.equal(location.hash,original);
          }
        """)

    def test_cold_comparison_loads_all_card_editions_without_replacing_the_draft_or_result(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, rep3 = reportV2 + '-v3', uris = [reportV1, reportV2, rep3];
          const response = body => ({ok:true, json:async()=>body});
          const row = uri => ({version_uri:uri, version:uris.indexOf(uri)+1});
          const pages = [], comparisons = [];
          let release, blocked = new Promise(resolve => { release = resolve; }), fail = false;
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/show' && q.get('section') === 'versions') {
              pages.push([q.get('project'), q.get('uri'), q.get('after')]);
              if (fail) return {ok:false,status:503,json:async()=>({error:'Versions unavailable'})};
              if (!q.has('after')) return response({versions:uris.slice(0,2).map(row),has_more:true,next_after:'third'});
              await blocked;
              return response({versions:[row(rep3)],has_more:false});
            }
            if (pathname === '/api/artifacts/diff') {
              const before=q.get('before'), after=q.get('after_version');
              comparisons.push([before,after]);
              return response({artifact_id:'report',card_title:'Editions',before_uri:before,after_uri:after,
                before_version:row(before).version,after_version:row(after).version,has_more:false,uses:[],
                files:before===after?[]:[{path:'metrics.json',change:'changed',before:{},after:{}}]});
            }
            return fallback(url,init);
          };
          const open = async (project,before,after,input='card') => {
            location.hash = '#storage?' + new URLSearchParams({tab:'diff',project,before,after,input});
            await RichiStorage.activate(location.hash);
          };
          const field = side => document.getElementById('st-diff-' + side);
          const btn = text => findNode(mount, n=>n.tag==='button' && n.textContent===text);
          const next = () => new Promise(setImmediate);
          const choices = side => field(side).childNodes.map(option => option.value);

          await open('search',reportV1,reportV2);
          assert.ok(btn('metrics.json'), 'Comparison renders while the list is still loading');
          await btn('⇄').dispatchAsync('click');
          release(); await next();
          assert.deepEqual(pages,[['search',reportV1,null],['search',reportV1,'third']]);
          assert.deepEqual(choices('before'),uris);
          assert.deepEqual(choices('after'),uris);
          assert.deepEqual([field('before').value,field('after').value],[reportV2,reportV1]);
          assert.deepEqual(comparisons,[[reportV1,reportV2]], 'Completing the list does not submit the edited pair');
          await field('after').dispatchAsync('change',{target:{value:rep3}});
          assert.equal(field('after').value,rep3);

          await open('other',reportV2,reportV2);
          await next();
          assert.deepEqual(choices('before'),uris);
          assert.equal(field('after').value,reportV2);
          assert.match(mount.textContent,/0 файловых изменений/);

          fail = true;
          await open('search',reportV1,reportV2,'manual'); await next();
          assert.equal(field('before').tag,'input');
          await btn('metrics.json').dispatchAsync('click');
          assert.match(document.getElementById('st-diff-preview').textContent,/metrics.json/);
          assert.equal(field('before').value,reportV1);
          fail = false;
          await RichiStorage.refresh(); await next();
          assert.equal(field('before').tag,'input','A recovered edition list preserves manual entry');
          assert.ok(document.getElementById('st-diff-preview'));
          await btn('Выбрать версии карточки').dispatchAsync('click');
          assert.deepEqual(choices('after'),uris);
        """)

    def test_comparison_refreshes_warm_editions_and_discards_late_project_or_store_reads(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, v3=v2+'-v3', v4=v2+'-v4', all=[v1,v2,v3,v4];
          const response = body => ({ok:true,json:async()=>body});
          const row = uri => ({version_uri:uri,version:all.indexOf(uri)+1});
          let visible=[v1,v2,v3], hold=null;
          globalThis.fetch = async (url,init) => {
            const {pathname,searchParams:q}=new URL(url,'http://localhost');
            if (pathname==='/api/artifacts/show' && q.get('section')==='versions') {
              const captured = visible.slice();
              if (hold) { const wait=hold; hold=null; await wait; }
              return response({versions:captured.map(row)});
            }
            if (pathname==='/api/artifacts/diff') {
              const canonical=uri=>({'ra:old':v1,'ra:new':v2})[uri] || uri;
              const before=canonical(q.get('before')), after=canonical(q.get('after_version'));
              return response({artifact_id:'bench',card_title:'Bench',before_uri:before,after_uri:after,
                before_version:row(before).version,after_version:row(after).version,files:[],uses:[]});
            }
            return fallback(url,init);
          };
          const open=async fields=>{
            location.hash='#storage?'+new URLSearchParams(fields);
            await RichiStorage.activate(location.hash);
          };
          const route=(project,input)=>({tab:'diff',project,input,before:'ra:new',after:'ra:old'});
          const field=side=>document.getElementById('st-diff-'+side);
          const choices=()=>field('after').childNodes.map(option=>option.value);
          const next=()=>new Promise(setImmediate);
          const switcher=()=>findNode(mount,n=>n.tag==='button' && n.textContent==='Выбрать версии карточки');
          await open(route('search','manual')); await next();
          assert.deepEqual([field('before').value,field('after').value],['ra:new','ra:old']);
          await field('after').dispatchAsync('input',{target:{value:'ra:'}});
          await switcher().dispatchAsync('click');
          assert.deepEqual([field('before').value,field('after').value],[v2,v1]);
          assert.deepEqual(choices(),[v1,v2,v3]);

          await open({project:'search',uri:v2,file:'metrics.json'});
          await open({tab:'diff',project:'search',input:'manual',before:reportV1});
          assert.equal(switcher(),null,'An unrelated new comparison must not borrow the catalog card');
          await open(route('search','card')); await next();
          assert.deepEqual(choices(),[v1,v2,v3]);
          assert.deepEqual([field('before').value,field('after').value],[v2,v1]);
          visible=[...all];
          await RichiStorage.refresh(); await next();
          assert.deepEqual(choices(),all,'Refresh discovers v4 even after the inspector loaded this card');

          let release;
          hold=new Promise(resolve=>{release=resolve;});
          await RichiStorage.refresh();
          visible=[v1,v2];
          await open(route('other','card')); await next();
          release(); await next();
          assert.deepEqual(choices(),[v1,v2],'A delayed response from search cannot replace options in other');
          hold=new Promise(resolve=>{release=resolve;});
          await RichiStorage.refresh();
          visible=[...all];
          await open({...route('other','card'),before:v1,after:v3}); await next();
          assert.deepEqual(choices(),all,'A newly confirmed v3 starts a fresh list and finds v4 as well');
          release(); await next();
          assert.deepEqual(choices(),all,'An older list of the same card cannot roll back its confirmed editions');
          assert.equal(field('after').value,v3);
          hold=new Promise(resolve=>{release=resolve;});
          await RichiStorage.refresh();
          RichiStorage.notifyStoreChanged();
          release(); await next();
          assert.ok(!choices().includes(v2),'Replacing the store discards outstanding reads of the old card');
        """)

    def test_file_history_restores_each_visits_csv_view_and_scroll(self):
        self.run_storage_panel_script(r"""
          const previous = fetch, path = 'metrics.csv', file = {path, uri:v1 + '/' + path};
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/content' && q.get('uri') === file.uri)
              return {ok:true, json:async()=>({binary:false, text:'id,p95\nfirst,8.4\nsecond,7.9\n'})};
            const response = await previous(url, init);
            if (pathname === '/api/artifacts/show' && q.get('uri') === v1 && !q.has('section')) {
              const details = await response.json();
              return {ok:true, json:async()=>({...details, entry_path:path, files:[file]})};
            }
            return response;
          };
          const hash = '#storage?' + new URLSearchParams({uri:v1, file:path});
          const entries = [];
          let index;
          history.replaceState = (state, _title, url) => {
            entries[index] = {state, url}; history.state = state; location.hash = url;
          };
          const visit = async i => {
            index = i; history.state = entries[i].state; location.hash = entries[i].url;
            await RichiStorage.activate(location.hash);
          };
          const newEntry = async url => { entries.push({url,state:null}); await visit(entries.length - 1); };
          const button = label => findNode(mount, n => n.tag === 'button' && n.textContent === label);
          const viewer = cls => findNode(mount, n => n.className === cls);
          mount.querySelector = selector => viewer(selector.slice(1));
          const table = () => viewer('st-data-table-wrap'), raw = () => viewer('st-code-scroll');
          const scroll = async (el, left, top) => {
            el.scrollLeft = left; el.scrollTop = top; await el.dispatchAsync('scroll', {currentTarget:el});
          };
          const coords = el => [el.scrollLeft || 0, el.scrollTop || 0];
          await newEntry(hash);
          await button('Исходник').dispatchAsync('click');
          await scroll(raw(), 53, 121);
          await newEntry('#storage?tab=admin');
          await newEntry(hash);
          assert.ok(table(), 'A second visit to the same file begins in the default view');
          assert.deepEqual(coords(table()), [0,0]);
          await scroll(table(), 19, 67);
          await visit(1); await visit(0);
          assert.ok(raw(), 'Back returns to the raw CSV viewer of the first visit');
          assert.deepEqual(coords(raw()), [53,121]);
          await visit(1); await visit(2);
          assert.deepEqual(coords(table()), [19,67], 'Forward restores the second visit independently');
          await button('Исходник').dispatchAsync('click');
          assert.ok(raw());
          await visit(1); await visit(2);
          assert.ok(raw(), 'The view choice is saved even without a scroll event');
          assert.deepEqual(coords(raw()), [0,0]);
          await newEntry(hash);
          assert.deepEqual(coords(table()), [0,0], 'A fresh deep link has its own reading position');
          RichiStorage.notifyStoreChanged();
          await visit(0);
          assert.deepEqual(coords(table()), [0,0], 'A store replacement invalidates the first visit');
        """)

    def test_refresh_rereads_the_selected_diff_files_and_discards_late_previews(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, reads = [], pages = [];
          let generation = 0, pauseNextContent = null;
          diffRetries = 1; // Both pages of the report's source changes are available.
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/diff') pages.push(searchParams.get('after'));
            const response = await fallback(url, init);
            if (pathname !== '/api/artifacts/content') return response;
            const uri = searchParams.get('uri'), text = 'read ' + generation + ': ' + uri;
            reads.push(uri);
            if (pauseNextContent) {
              const pause = pauseNextContent;
              pauseNextContent = null;
              await pause(); // Deliver the response even if navigation aborts its request.
            }
            return {ok:true, json:async()=>({binary:false, text})};
          };
          const route = extra => '#storage?' + new URLSearchParams({
            tab:'diff', project:'search', task:'audit', input:'manual', before:'ra:111', after:'ra:222', ...extra
          });
          const open = async hash => {
            location.hash = hash;
            await RichiStorage.activate(hash);
          };
          const preview = () => document.getElementById('st-diff-preview');
          const file = 'metrics.json', source = {preview:file, source:'bench', via:'report.md'};
          for (const [choice, versions, cursors] of [
            [{}, [], [null]],
            [{preview:file}, [reportV1, reportV2], [null]],
            [source, [v1, v2], [null, 'more-uses']],
          ]) {
            await open(route(choice));
            const hash = location.hash, uris = versions.map(uri => uri + '/' + file);
            generation++;
            reads.length = pages.length = 0;
            await RichiStorage.refresh();
            assert.equal(location.hash, hash, 'Refresh preserves the selected comparison address');
            assert.deepEqual(pages, cursors);
            assert.deepEqual(reads, uris);
            if (!uris.length) assert.equal(preview(), null);
            for (const uri of uris) {
              assert.ok(findNode(preview(), n => n.tag === 'pre' && n.textContent === 'read ' + generation + ': ' + uri));
            }
          }

          for (const destination of ['#storage?tab=admin', route({before:'ra:222', after:'ra:111'})]) {
            await open(route(source));
            let release;
            pauseNextContent = () => new Promise(resolve => { release = resolve; });
            const refreshing = RichiStorage.refresh();
            await new Promise(setImmediate);
            assert.equal(typeof release, 'function', 'A refreshed file request is in flight');
            await open(destination);
            const hash = location.hash;
            release();
            await refreshing;
            assert.equal(location.hash, hash);
            assert.equal(preview(), null);
          }
        """)

    def test_map_citation_resolves_project_before_reading_exact_file(self):
        self.run_storage_panel_script(r"""
          const original = fetch;
          const uri = v1 + '/metrics.json', sha = 'a'.repeat(64);
          const citation = project => '#storage?' + new URLSearchParams({project, uri, citation:sha});
          const open = async hash => { location.hash = hash; await RichiStorage.activate(hash); };
          const reads = [];
          let responseStatus = 200, pending, started;
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost');
            if (pathname === '/api/storage/citation-membership') {
              assert.equal(q.get('uri'), uri);
              assert.equal(q.get('sha256'), sha);
              if (pending) { started(); await pending; }
              return {ok:responseStatus === 200, status:responseStatus, json:async()=>responseStatus === 200
                ? {member:q.get('project') === 'search'} : {error:'citation lookup failed'}};
            }
            if (pathname === '/api/artifacts/content') reads.push([q.get('project'),q.get('uri')]);
            return original(url, init);
          };
          for (const project of ['search','other']) {
            reads.length = 0;
            await open(citation(project));
            const scope = project === 'search' ? 'search' : null;
            assert.deepEqual(reads, [[scope,uri]]);
            const result = new URLSearchParams(location.hash.split('?')[1]);
            assert.equal(result.get('project'),scope);
            assert.equal(result.get('uri'),v1);
            assert.equal(result.get('file'),'metrics.json');
            assert.equal(result.has('citation'),false);
          }
          for (responseStatus of [404,503]) {
            reads.length = 0;
            await open(citation('other'));
            assert.deepEqual(reads, []);
            assert.equal(location.hash,citation('other'));
            assert.match(mount.textContent,/citation lookup failed/);
          }
          responseStatus = 200;
          await RichiStorage.refresh();
          assert.deepEqual(reads, [[null,uri]], 'Refresh retries a temporary lookup failure');
          let release;
          pending = new Promise(resolve=>{ release=resolve; });
          const waiting = new Promise(resolve=>{ started=resolve; });
          const delayed = open(citation('other'));
          await waiting;
          reads.length = 0;
          await open('#storage?' + new URLSearchParams({project:'search',uri:v2,file:'metrics.json'}));
          const current = location.hash;
          release();
          await delayed;
          assert.equal(location.hash,current);
          assert.deepEqual(reads,[['search',v2+'/metrics.json']]);
        """)

    def test_file_route_passes_the_original_citation_to_the_manifest(self):
        self.run_storage_panel_script(r"""
          const base = fetch, manifests = [], content = [];
          const path = 'dir/résumé.txt', uri = v1 + '/dir/r%c3%a9sum%c3%a9.txt';
          const canonical = v1 + '/dir/r%C3%A9sum%C3%A9.txt', short = 'ra:example';
          const missing = v1 + '/dir/missing.txt';
          const file = {path, uri:canonical}, ok = data => ({ok:true, json:async()=>data});
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost'), target = q.get('uri');
            if (pathname === '/api/artifacts/show') {
              if (!q.has('section')) {
                manifests.push(target);
                if (target === missing) return {ok:false,status:404,json:async()=>({error:'Missing source file'})};
                if ([uri,short].includes(target)) return ok({version_uri:v1,version:1,file,card:{projects:['search']}});
              }
              if (q.get('section') === 'files' && target === v1) {
                return ok({files:[{path:'metrics.json',uri:v1+'/metrics.json'}, file]});
              }
            }
            if (pathname === '/api/artifacts/content') {
              content.push(target);
              if (target === canonical) return ok({text:'Historical result', binary:false, size_bytes:17});
            }
            return base(url, init);
          };
          const open = async uri => {
            location.hash = '#storage?' + new URLSearchParams({project:'search',uri});
            await RichiStorage.activate(location.hash);
          };
          for (const reference of [uri,short]) {
            await open(reference);
            assert.equal(manifests.at(-1),reference);
            assert.equal(content.at(-1),canonical);
            assert.match(mount.textContent,/Historical result/);
            const current = new URLSearchParams(location.hash.split('?')[1]);
            assert.equal(current.get('uri'),v1);
            assert.equal(current.get('file'),path);
          }
          await open(missing);
          assert.deepEqual(manifests,[uri,short,missing]);
          assert.deepEqual(content,[canonical,canonical]);
          assert.match(mount.textContent,/Missing source file/);
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'),missing);
        """)

    def test_read_only_task_history_depends_on_schema(self):
        for schema in (6, 7, memory.SCHEMA):
            with self.subTest(schema=schema):
                self.run_storage_panel_script("const schema = " + str(schema) + ";\n" + r"""
                  const base = fetch, sections = [];
                  let overviewAttempts = 0;
                  globalThis.fetch = async (url, init) => {
                    const {pathname, searchParams} = new URL(url, 'http://localhost');
                    if (pathname === '/api/storage/overview') {
                      if (++overviewAttempts === 1) {
                        return {ok:false,status:503,json:async()=>({code:'busy',error:'Overview is busy'})};
                      }
                      const ov = await (await base(url, init)).json();
                      Object.assign(ov, {schema_version:schema, store_status:schema === 6 ? 'legacy_schema_6' : 'ready',
                        editing:false, writable:false, task_corrections_available:false});
                      return {ok:true, json:async()=>ov};
                    }
                    const section = searchParams.get('section');
                    if (pathname === '/api/artifacts/show' && ['tasks','task-history'].includes(section)) {
                      sections.push(section);
                      if (section === 'tasks') return {ok:true, json:async()=>({generation:'gen-1', tasks:[
                        {project_id:'search', task_id:'task:proof', task_title:'Evidence collection', role:'used'}]})};
                      if (schema === 6) return {ok:false,status:409,json:async()=>({code:'migration_required', error:'Migrate first'})};
                    }
                    return base(url, init);
                  };
                  location.hash = '#storage?' + new URLSearchParams({project:'search',uri:v2,detail:'tasks'});
                  await RichiStorage.activate(location.hash);
                  assert.deepEqual(sections,['tasks'], 'History requires a confirmed schema');
                  sections.length = 0;
                  await RichiStorage.refresh();
                  assert.match(mount.textContent,/Evidence collection/);
                  assert.deepEqual(sections,schema === 6 ? ['tasks'] : ['tasks','task-history']);
                  if (schema === 6) {
                    assert.match(mount.textContent,/Журнал ревизий.*после миграции/);
                    assert.doesNotMatch(mount.textContent,/Migrate first/);
                  } else {
                    assert.match(mount.textContent,/Outdated warmup/);
                  }
                  assert.deepEqual(recordedPosts,[]);
                """)

    def test_diff_marks_only_delimited_previews_for_wrapping(self):
        self.run_storage_panel_script(r"""
          const paths = ['long.CSV', 'nested/rows.tsv', 'metrics.json'];
          const previous = fetch;
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/content') {
              const text = searchParams.get('uri').includes(reportV1) ? 'old' : 'new';
              return {ok:true, json:async () => ({binary:false, text})};
            }
            const response = await previous(url, init);
            if (pathname !== '/api/artifacts/diff') return response;
            const data = await response.json();
            return {...response, json:async () => ({...data, files:paths.map(path => ({path, change:'changed'}))})};
          };
          await RichiStorage.activate('#storage?tab=diff&before=ra%3A111&after=ra%3A222');
          const table = findNode(mount, n => n.tag === 'table' && n.className.split(' ').includes('st-changed-files'));
          assert.ok(table);
          for (const path of paths) {
            await findNode(table, n => n.tag === 'button' && n.textContent === path).dispatchAsync('click');
            const preview = document.getElementById('st-diff-preview');
            const split = findNode(preview, n => n.tag === 'div' && n.className?.split(' ').includes('st-diff-split'));
            assert.equal(split.className.split(' ').includes('is-delimited'), path !== 'metrics.json', path);
            const wrap = findNode(preview, n => n.tag === 'input' && n.attrs.type === 'checkbox');
            if (path === 'metrics.json') assert.equal(wrap, null);
            else {
              await wrap.dispatchAsync('change', {target:{checked:false}});
              assert.ok(findNode(preview, n => n.className?.includes('is-unwrapped')));
              await wrap.dispatchAsync('change', {target:{checked:true}});
              assert.equal(findNode(preview, n => n.className?.includes('is-unwrapped')), null);
            }
          }
        """)

    def test_diff_file_text_stays_under_its_heading_in_either_response_order(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, file = '/metrics.json';
          const revealed = [];
          FakeEl.prototype.scrollIntoView = function(options) {
            assert.deepEqual(options, {block:'nearest', inline:'nearest'});
            const split = findNode(this, el => el.className?.split(' ').includes('st-diff-split'));
            const placeholders = split.childNodes.filter(el => el.className === 'st-diff-side')
              .map(side => findNode(side, el => el.tag === 'pre'));
            assert.equal(placeholders.filter(el => el.attrs.role === 'status').length, 1);
            assert.ok(placeholders.every(el => !('tabindex' in el.attrs)));
            revealed.push(placeholders.map(el => el.textContent));
          };
          // Each report cites an independently versioned source (v1 and v2).
          const reportVersions = new Map([[reportV1, 11], [reportV2, 12]]);
          const releases = new Map(), delivered = [];
          globalThis.fetch = async (url, init) => {
            const response = await fallback(url, init);
            const {pathname, searchParams} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/diff' && response.ok) {
              const diff = await response.json();
              return {...response, json:async () => ({...diff,
                before_version:reportVersions.get(diff.before_uri),
                after_version:reportVersions.get(diff.after_uri),
              })};
            }
            if (pathname === '/api/artifacts/content') {
              const uri = searchParams.get('uri');
              await new Promise(resolve => releases.set(uri, resolve));
              delivered.push(uri);
            }
            return response;
          };
          const button = predicate => findNode(mount, n => n.tag === 'button' && predicate(n));

          async function checkPreview(action, sides) {
            for (const [first, second] of [sides, [...sides].reverse()]) {
              releases.clear();
              delivered.length = 0;
              revealed.length = 0;
              const reading = action.dispatchAsync('click');
              await new Promise(setImmediate);
              assert.deepEqual(revealed, [['Читаем обе версии файла…', '…']], 'Both sides are in place upon selection');
              assert.deepEqual(new Set(releases.keys()), new Set(sides.map(side => side.uri)));
              releases.get(first.uri)();
              await new Promise(setImmediate);
              assert.deepEqual(delivered, [first.uri]);
              releases.get(second.uri)();
              await reading;
              assert.deepEqual(delivered, [first.uri, second.uri]);
              assert.equal(revealed.length, 1, 'Arrival of file contents preserves subsequent user scrolling');

              const preview = document.getElementById('st-diff-preview');
              for (const {heading, text} of sides) {
                const title = findNode(preview, n => n.tag === 'h4' && n.textContent === heading);
                assert.ok(title, heading);
                const content = findNode(title.parentNode, n => n.tag === 'pre');
                assert.equal(content.textContent, text, 'File contents under ' + heading);
              }
            }
          }

          const older = {version:1, short:'ra:111', report:reportV1, reportText:oldReportText, source:v1, sourceText:oldText};
          const newer = {version:2, short:'ra:222', report:reportV2, reportText:newReportText, source:v2, sourceText:newText};
          for (const [before, after] of [[older, newer], [newer, older]]) {
            const route = new URLSearchParams({tab:'diff', input:'manual', before:before.short, after:after.short});
            await RichiStorage.activate('#storage?' + route);
            await checkPreview(button(n => n.textContent === 'metrics.json'), [
              {heading:'До', uri:before.report + file, text:before.reportText},
              {heading:'После', uri:after.report + file, text:after.reportText},
            ]);
            await button(n => n.textContent === 'Показать ещё').dispatchAsync('click');
            const retry = button(n => n.textContent === 'Повторить загрузку');
            if (retry) await retry.dispatchAsync('click');
            await checkPreview(button(n => n.className === 'small st-source-compare'), [
              {heading:'До · v' + before.version, uri:before.source + file, text:before.sourceText},
              {heading:'После · v' + after.version, uri:after.source + file, text:after.sourceText},
            ]);
          }
        """)

    def test_project_change_checks_exact_task_and_retries_without_losing_its_version(self):
        self.run_storage_panel_script(r"""
          const task = 'audit-daily', file = 'metrics.json';
          const fallback = fetch, checks = [], lists = [];
          const ok = data => ({ok:true, json:async()=>data});
          let busy = true, hold;
          globalThis.fetch = async (url, init) => {
            const u = new URL(url,'http://localhost'), q = u.searchParams;
            if (u.pathname === '/api/storage/task-membership') {
              checks.push([q.get('project'),q.get('task')]);
              assert.equal(q.get('task'),task);
              if (hold) await hold;
              if (busy) return {ok:false,status:503,json:async()=>({code:'busy',error:'Хранилище занято'})};
              return ok({member:q.get('project') !== 'separate'});
            }
            if (u.pathname === '/api/artifacts/list') {
              const filtered = q.get('task') === task && q.get('role') === 'used';
              if (q.get('count')) return ok({count:1});
              lists.push([q.get('project'),q.get('task'),q.get('role')]);
              return ok({rows:[{artifact_id:'bench',title:'Замеры',version:filtered ? 1 : 2,
                matched_version_uri:filtered ? v1 : v2,latest_version_uri:v2}]});
            }
            if (u.pathname === '/api/storage/tasks') throw new Error('Membership must not use a ranked task search');
            if (q.get('project') !== 'search') q.set('project','search');
            return fallback(u.pathname+'?'+q,init);
          };
          const select = () => document.getElementById('st-project-select');
          const change = project => select().dispatchAsync('change',{target:{value:project}});
          const current = () => new URLSearchParams(location.hash.split('?')[1]);
          const route = new URLSearchParams({project:'search',task,role:'used',uri:v1,file});
          await RichiStorage.activate('#storage?'+route);
          assert.deepEqual(lists,[['search',task,'used']]);
          await change('other');
          assert.deepEqual(checks,[['other',task]]);
          assert.equal(lists.length,1);
          assert.equal(select().value,'search');
          assert.equal(current().get('uri'),v1);
          assert.match(mount.textContent,/Хранилище занято/);
          assert.match(mount.textContent,/8\.4/);
          busy = false;
          await change('other');
          assert.deepEqual(lists.at(-1),['other',task,'used']);
          assert.deepEqual([current().get('project'),current().get('task'),current().get('role')],['other',task,'used']);
          assert.match(mount.textContent,/8\.4/);
          await change('');
          assert.deepEqual(lists.at(-1),[null,task,'used']);
          assert.equal(checks.length,2,'All projects already includes the current task');
          let release;
          hold = new Promise(resolve=>{ release=resolve; });
          const delayed = change('other');
          hold = null;
          await change('separate');
          release();
          await delayed;
          assert.equal(checks.length,4);
          assert.deepEqual(lists.at(-1),['separate',null,null]);
          assert.equal(current().get('project'),'separate');
          assert.equal(current().get('task'),null);
          assert.match(mount.textContent,/7\.9/);
        """)

    def test_comparison_history_restores_the_same_visit_after_reload_and_yields_to_new_input(self):
        self.run_storage_panel_script(r"""
          const diff = '#storage?' + new URLSearchParams({tab:'diff',project:'search',before:'ra:111',after:'ra:222',input:'manual'});
          const open = async (url, entry = null) => {
            location.hash = url; history.state = entry; await RichiStorage.activate(url);
          };
          const body = document.scrollingElement = {scrollTop:0};
          const pane = () => findNode(mount, n=>n.className === 'st-diff-wrap');
          mount.querySelector = selector => selector === '.st-diff-wrap' ? pane() : null;
          const choose = () => findNode(mount,n=>n.tag==='button' && n.className==='st-diff-path').dispatchAsync('click');
          await open(diff);
          assert.ok(history.state?.richiReading, 'An ordinary comparison owns its visit before opening any preview');
          await choose();
          const url = location.hash, first = history.state;
          pane().scrollTop = 73; body.scrollTop = 375;
          // Native traversal may already have activated the *destination* entry at popstate.
          location.hash = '#storage?tab=admin'; history.state = null;
          host.dispatchEvent(new Event('popstate'));
          await RichiStorage.activate(location.hash);
          body.scrollTop = 0;
          await open(url,first);
          assert.deepEqual([body.scrollTop,pane().scrollTop],[375,73],'Forward returns to the preview of a changed file');

          body.scrollTop = 410; pane().scrollTop = 82;
          host.dispatchEvent(new Event('pagehide'));
          const serialized = [...tabStore.values()].map(s=>JSON.parse(s));
          assert.ok(serialized.length);
          for (const pos of serialized) {
            assert.ok(Object.keys(pos).every(k=>['pageScrollTop','scrollTop','textPositions'].includes(k)));
            for (const side of pos.textPositions) assert.ok(Object.values(side).every(Number.isFinite));
          }
          const reload = () => { host = new EventTarget(); controls = new EventTarget(); eval(bundleCode); };
          reload(); body.scrollTop = 0;
          await open(url,first);
          assert.deepEqual([body.scrollTop,pane().scrollTop],[410,82],'The same browser entry survives a new document');

          await open(url); body.scrollTop = 17;
          const second = history.state;
          assert.notEqual(first.richiReading,second.richiReading,'Two visits to the same URL own separate coordinates');
          host.dispatchEvent(new Event('pagehide')); reload(); body.scrollTop = 0;
          await open(url,second); assert.equal(body.scrollTop,17);
          body.scrollTop = 0; await open(url); assert.equal(body.scrollTop,0,'A shared link starts fresh');

          const previous = fetch; let hold=null, replace=false;
          globalThis.fetch=async (url,init)=>{
            const res=await previous(url,init);
            if (replace && url.includes('/api/storage/overview')) {
              const data=await res.json();return {ok:true,json:async()=>({...data,store_key:'other-store'})};
            }
            if (hold && url.includes('/api/artifacts/content')) { const blocked=hold; hold=null; await blocked(); }
            return res;
          };
          let release, started;
          const inflight=new Promise(resolve=>{started=resolve;});
          hold=()=>new Promise(resolve=>{release=resolve;started();});
          const pending=open(url,first);
          await inflight;
          controls.dispatchEvent(new Event('wheel')); body.scrollTop=122;
          release(); await pending;
          assert.equal(body.scrollTop,122,'Finishing a delayed preview must respect a newer user scroll');
          reload(); replace=true; body.scrollTop=0; await open(url,first);
          assert.equal(body.scrollTop,0,'The same history entry cannot replay another store’s position');
        """, before_load=r"""
          let host=new EventTarget(), controls=new EventTarget();
          globalThis.addEventListener=(name,fn)=>host.addEventListener(name,fn);
          document.addEventListener=(name,fn)=>controls.addEventListener(name,fn);
          history.replaceState=history.pushState=(data,_title,url)=>{history.state=data;location.hash=url;};
          const tabStore=new Map();
          sessionStorage.getItem=k=>tabStore.get(k)||null;
          sessionStorage.setItem=(k,v)=>tabStore.set(k,v);
        """)

    def test_diff_source_round_trip_restores_task_scopes_preview_and_edition_controls(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, reads = [];
          const ok = body => ({ ok: true, json: async () => body });
          const file = 'metrics.json', reportFile = 'conclusion.md';
          const editions = [reportV1, reportV2].map((version_uri, i) => ({version_uri, version: i + 1}));
          globalThis.fetch = async (url, init) => {
            const u = new URL(url, 'http://localhost'), q = u.searchParams;
            reads.push(u.pathname);
            if (u.pathname === '/api/artifacts/show' && q.get('uri') === reportV2) {
              if (q.get('section') === 'versions') return ok({versions: editions});
              const f = {path: reportFile, uri: reportV2 + '/' + reportFile};
              return ok({artifact_id:'report', version_uri:reportV2, version:2, entry_path:reportFile, files:[f],
                         card:{title:'Итоги', projects:['search']}});
            }
            if (u.pathname === '/api/artifacts/content' && q.get('uri') === reportV2 + '/' + reportFile) return ok({binary:false,text:'Итоги'});
            if (u.pathname === '/api/artifacts/diff') {
              assert.equal(q.get('project'), 'search');
              assert.equal(q.get('before'), reportV1);
              assert.equal(q.get('after_version'), reportV2);
              return ok({artifact_id:'report', card_title:'Итоги', before_uri:reportV1, after_uri:reportV2,
                before_version:1, after_version:2, files:[], uses:[v1,v2].map((uri,i)=>({
                  change:i ? 'added' : 'removed', source_path:reportFile, artifact_id:'bench', path:file,
                  target_uri:uri + '/' + file, version:i+1, card_title:'Замеры'
                }))});
            }
            return fallback(url,init);
          };
          const entries = new Map();
          history.replaceState = (next, _title, hash) => {
            location.hash = hash; history.state = next; entries.set(hash, next);
          };
          history.pushState = history.replaceState;
          const open = async hash => {
            location.hash = hash; history.state = entries.get(hash) || null; await RichiStorage.activate(hash);
          };
          const traverse = async (hash, nativeScrollTop) => {
            location.hash = hash;
            history.state = entries.get(hash);
            windowCapture.dispatchEvent(new Event('popstate'));
            const popstate = RichiStorage.activate(hash);
            await Promise.resolve();
            // The browser applies native scroll restoration after popstate, before hashchange.
            document.scrollingElement.scrollTop = nativeScrollTop;
            rootScroll.dispatchEvent(new Event('scroll'));
            const hashchange = RichiStorage.activate(hash);
            await Promise.all([popstate, hashchange]);
          };
          const btn = pred => findNode(mount, n=>n.tag==='button' && pred(n));
          const q = () => new URLSearchParams(location.hash.split('?')[1]);
          const assertScope = () => assert.deepEqual(['project','task','role','type','tag'].map(k=>q().get(k)),
            ['search','task:compare-indexes','produced','report','audit']);
          const preview = () => document.getElementById('st-diff-preview');
          const source = version => btn(n=>n.className === 'st-prov-chip' && n.textContent.includes('(v'+version+')'));
          const diffPane = () => findNode(mount, n => n.className === 'st-diff-wrap');
          const fileViewer = () => findNode(mount, n => n.className === 'st-code-scroll');
          mount.querySelector = selector => selector === '.st-diff-wrap' ? diffPane()
            : selector === '.st-code-scroll' ? fileViewer() : null;
          const originalAll = mount.querySelectorAll.bind(mount);
          mount.querySelectorAll = selector => selector === '#st-diff-preview pre'
            ? ['До','После'].map(label => findNode(preview(), n => n.tag === 'pre' && n.attrs['aria-label'].startsWith(label))).filter(Boolean)
            : originalAll(selector);
          const positions = () => Array.from(mount.querySelectorAll('#st-diff-preview pre'), pre => [pre.scrollLeft, pre.scrollTop]);
          document.scrollingElement = {scrollTop:0};
          await open('#storage?project=search&task=task%3Acompare-indexes&role=produced&type=report&tag=audit&uri=' +
                     encodeURIComponent(reportV2) + '&file=' + reportFile);
          await btn(n=>n.textContent === 'Сравнить').dispatchAsync('click');
          await new Promise(setImmediate);
          await btn(n=>n.className.includes('st-source-compare')).dispatchAsync('click');
          const comparison = location.hash;
          assertScope();
          mount.querySelectorAll('#st-diff-preview pre').forEach((pre,i) => {
            pre.scrollLeft = 23 + i * 19;
            pre.scrollTop = 7 + i * 5;
          });
          assert.deepEqual(positions(), [[23,7],[42,12]]);
          diffPane().scrollTop = 237;
          document.scrollingElement.scrollTop = 318;
          await source(1).dispatchAsync('click');
          const firstSource = location.hash;
          assert.equal(q().get('uri'),v1);
          assertScope();
          fileViewer().scrollLeft = 71;
          fileViewer().scrollTop = 13;
          await fileViewer().dispatchAsync('scroll', {currentTarget: fileViewer()});
          reads.length = 0;
          document.scrollingElement.scrollTop = 12;
          await open(comparison);
          assert.deepEqual(positions(), [[23,7],[42,12]]);
          assert.equal(diffPane().scrollTop,237);
          assert.equal(document.scrollingElement.scrollTop,318);
          assertScope();
          assert.deepEqual(reads, [], 'Back to the same comparison reuses its scoped pages and verified bytes');
          assert.equal(document.getElementById('st-diff-before').tag,'select');
          assert.equal(document.getElementById('st-diff-before').value,reportV1);
          assert.equal(document.getElementById('st-diff-after').value,reportV2);
          assert.match(document.getElementById('st-diff-before').textContent,/Итоги — v1/);
          assert.ok(preview().textContent.includes(oldText) && preview().textContent.includes(newText));
          const texts = mount.querySelectorAll('#st-diff-preview pre');
          texts[0].scrollLeft = 31;
          texts[1].scrollLeft = 67;
          await texts[1].dispatchAsync('scroll');
          await open(firstSource);
          assert.equal(q().get('uri'),v1);
          assert.deepEqual([fileViewer().scrollLeft,fileViewer().scrollTop], [71,13]);
          await open(comparison);
          assert.deepEqual(positions(), [[31,7],[67,12]]);

          // Traverse before queued scroll events arrive, after reading further on both sides.
          mount.clientWidth = 390;
          document.scrollingElement.scrollTop = 482;
          diffPane().scrollTop = 263;
          const sides = mount.querySelectorAll('#st-diff-preview pre');
          sides[0].scrollLeft = 47;
          sides[1].scrollLeft = 89;
          await traverse(firstSource, 12);
          assert.equal(location.hash, firstSource);
          assert.deepEqual([fileViewer().scrollLeft,fileViewer().scrollTop], [71,13]);
          await traverse(comparison, 318);
          assert.equal(location.hash, comparison);
          assert.equal(document.scrollingElement.scrollTop, 482);
          assert.equal(diffPane().scrollTop, 263);
          assert.deepEqual(positions(), [[47,7],[89,12]]);
          await source(2).dispatchAsync('click');
          assert.equal(q().get('uri'),v2);
          assert.equal(fileViewer().scrollLeft || 0,0,'The same file in v2 starts at the beginning');
          await open(location.hash);
          await document.getElementById('st-explorer-back').dispatchAsync('click');
          assertScope();
          assert.equal(q().get('uri'),null);
          const otherChoice = new URLSearchParams(comparison.split('?')[1]);
          for (const key of ['preview','source','via']) otherChoice.delete(key);
          document.scrollingElement.scrollTop = 0;
          await open('#storage?' + otherChoice);
          assert.equal(diffPane().scrollTop || 0,0);
          assert.equal(document.scrollingElement.scrollTop,0, 'Another preview keeps its own reading position');
        """, before_load=r"""
          // The map's regular popstate listener activates the destination after window capture.
          const windowCapture = new EventTarget(), rootScroll = new EventTarget();
          document.addEventListener = (name, fn) => { if (name === 'scroll') rootScroll.addEventListener(name, fn); };
          globalThis.requestAnimationFrame = fn => setImmediate(fn);
          globalThis.addEventListener = (name, listener, options) => {
            if (options === true || options?.capture) windowCapture.addEventListener(name, listener);
          };
        """)

    def test_scoped_refresh_after_overview_or_list_failure_reselects_the_first_match_once(self):
        for fault in ('overview', 'list', 'empty'):
            with self.subTest(fault=fault):
                self.run_storage_panel_script("const fault = " + repr(fault) + ";\n" + r"""
                  const base = fetch, lists = [], shows = [], reads = [];
                  const scope = { project:'search',task:'audit',role:'used' };
                  const route = '#storage?' + new URLSearchParams(scope);
                  let unavailable = true, overviews = 0;
                  const busy = () => ({ok:false,status:503,json:async()=>({error:'First load busy'})});
                  globalThis.fetch = async (url, init) => {
                    const {pathname,searchParams:q} = new URL(url,'http://localhost');
                    if (pathname === '/api/storage/overview') {
                      overviews++;
                      if (fault === 'overview' && unavailable) return busy();
                    }
                    if (pathname === '/api/artifacts/list' && !q.has('count')) {
                      lists.push(Object.fromEntries(Object.keys(scope).map(k=>[k,q.get(k)])));
                      if (fault === 'list' && unavailable) return busy();
                      return {ok:true,json:async()=>({rows:fault === 'empty' ? [] : [{artifact_id:'bench',matched_version_uri:v1}]})};
                    }
                    if (pathname === '/api/artifacts/show' && !q.has('section')) shows.push(q.get('uri'));
                    if (pathname === '/api/artifacts/content') reads.push(q.get('uri'));
                    return base(url,init);
                  };
                  location.hash=route;
                  await RichiStorage.activate(route);
                  await RichiStorage.refresh(); // Still unavailable, one attempt per action.
                  assert.deepEqual(shows,[]);
                  assert.equal(overviews,2);
                  assert.equal(lists.length,fault === 'overview' ? 0 : 2);
                  unavailable=false;
                  await RichiStorage.refresh();
                  assert.equal(overviews,3);
                  assert.equal(lists.length,fault === 'overview' ? 1 : 3);
                  for (const filters of lists) assert.deepEqual(filters,scope);
                  assert.deepEqual(shows,fault === 'empty' ? [] : [v1]);
                  assert.deepEqual(reads,fault === 'empty' ? [] : [v1+'/metrics.json']);
                  assert.equal(location.hash,route);
                  assert.doesNotMatch(mount.textContent,/First load busy/);
                """)

    def test_scoped_retries_use_the_resolved_version_or_repeat_the_exact_id_lookup(self):
        self.run_storage_panel_script(r"""
          const base = fetch;
          const scope = { task:'task:regression', role:'used', project:'search' };
          const open = async hash => { location.hash = hash; await RichiStorage.activate(hash); };
          for (const kind of ['task', 'resolved-id', 'unresolved-id']) {
            await open('#storage?project=other');
            const hasId = kind !== 'task';
            const route = '#storage?' + new URLSearchParams(hasId ? {...scope,id:'bench',file:'metrics.json'} : scope);
            let recovered = false;
            const manifests = [], lookups = [], reads = [];
            const unavailable = () => ({ok:false,status:503,json:async()=>({error:'Temporarily busy'})});
            globalThis.fetch = async (url, init) => {
              const {pathname,searchParams:q} = new URL(url,'http://localhost');
              if (pathname === '/api/artifacts/list' && !q.has('count')) {
                for (const [k,v] of Object.entries(scope)) assert.equal(q.get(k),v);
                const id = q.get('id');
                if (id) {
                  lookups.push(id);
                  if (kind === 'unresolved-id' && !recovered) return unavailable();
                }
                // On Refresh, v1 falls out of the first page. Already resolved versions stay pinned.
                const current = recovered && (!id || kind === 'resolved-id') ? v2 : v1;
                return {ok:true,json:async()=>({rows:[{artifact_id:'bench',matched_version_uri:current}]})};
              }
              if (pathname === '/api/artifacts/show' && !q.has('section')) {
                manifests.push(q.get('uri'));
                assert.equal(q.get('project'),scope.project);
                if (!recovered) return unavailable();
              }
              if (pathname === '/api/artifacts/content') reads.push(q.get('uri'));
              return base(url,init);
            };
            await open(route);
            assert.deepEqual(manifests,kind === 'unresolved-id' ? [] : [v1]);
            assert.deepEqual(reads,[]);
            assert.match(mount.textContent,/Temporarily busy.*Обновить/);
            assert.equal(location.hash,route);
            recovered = true;
            await RichiStorage.refresh();
            assert.deepEqual(manifests,kind === 'unresolved-id' ? [v1] : [v1,v1]);
            assert.deepEqual(lookups,kind === 'unresolved-id' ? ['bench','bench'] : hasId ? ['bench'] : []);
            assert.deepEqual(reads,[v1+'/metrics.json']);
            assert.doesNotMatch(mount.textContent,/Temporarily busy/);
            const params = new URLSearchParams(location.hash.split('?')[1]);
            for (const [k,v] of Object.entries(scope)) assert.equal(params.get(k),v);
            assert.equal(params.get('uri'),hasId ? v1 : null);
            if (!hasId) assert.equal(location.hash,route);
            globalThis.fetch = base;
          }
        """)

    def test_scoped_manifest_failure_handles_empty_results_terminal_errors_and_hidden_panel(self):
        self.run_storage_panel_script(r"""
          const base = fetch, manifests = [], reads = [];
          let listed = true, status = 503, release;
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/artifacts/list' && !q.has('count')) {
              return {ok:true,json:async()=>({rows:listed ? [{artifact_id:'bench',matched_version_uri:v1}] : []})};
            }
            if (pathname === '/api/artifacts/show' && !q.has('section')) {
              manifests.push(q.get('uri'));
              if (status) return {ok:false,status,json:async()=>({error:'manifest ' + status})};
              await new Promise(resolve=>{ release=resolve; });
            }
            if (pathname === '/api/artifacts/content') reads.push(q.get('uri'));
            return base(url,init);
          };
          const open = async value => {
            location.hash='#storage?'+new URLSearchParams({project:'search',task:value});
            await RichiStorage.activate(location.hash);
          };
          await open('initially-unavailable');
          status = 404;
          await RichiStorage.refresh();
          assert.match(mount.textContent,/manifest 404/);
          await RichiStorage.refresh();
          assert.deepEqual(manifests,[v1,v1]);
          status = 503;
          await open('now-empty');
          listed = false;
          await RichiStorage.refresh();
          assert.deepEqual(manifests,[v1,v1,v1]);
          assert.doesNotMatch(mount.textContent,/manifest 503/);
          await open('always-empty');
          await RichiStorage.refresh();
          assert.deepEqual(manifests,[v1,v1,v1]);
          listed = true;
          await open('hide-while-retrying');
          status = 0;
          const retry=RichiStorage.refresh();
          await new Promise(setImmediate);
          assert.equal(typeof release,'function');
          mount.hidden = true;
          location.hash = '#rules';
          release();
          await retry;
          assert.equal(location.hash,'#rules');
          assert.deepEqual(manifests,[v1,v1,v1,v1,v1]);
          assert.deepEqual(reads,[]);
        """)

    def test_refresh_recovers_the_requested_file_of_a_historical_version(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, manifests = [], content = [], lists = [];
          const scope = { project: 'search', task: 'task:regression', role: 'used' };
          const route = new URLSearchParams({ ...scope, uri: v1, file: 'metrics.json' });
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: q } = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/list' && !q.has('count')) {
              lists.push(Object.fromEntries(['project', 'task', 'role'].map(k => [k, q.get(k)])));
            }
            if (pathname === '/api/artifacts/show' && !q.has('section')) {
              manifests.push([q.get('uri'), q.get('project')]);
              if (manifests.length === 1) {
                return { ok: false, status: 503, json: async () => ({ error: 'Manifest temporarily unavailable' }) };
              }
              const data = await (await fallback(url, init)).json();
              data.entry_path = 'summary.json';
              data.files.push({ path: data.entry_path, uri: v1 + '/summary.json' });
              return { ok: true, json: async () => data };
            }
            if (pathname === '/api/artifacts/content') content.push([q.get('uri'), q.get('project')]);
            return fallback(url, init);
          };
          location.hash = '#storage?' + route;
          await RichiStorage.activate(location.hash);
          assert.deepEqual(manifests, [[v1, 'search']]);
          assert.deepEqual(content, []);
          assert.match(mount.textContent, /Manifest temporarily unavailable/);
          await RichiStorage.refresh();
          assert.deepEqual(manifests, [[v1, 'search'], [v1, 'search']]);
          assert.deepEqual(content, [[v1 + '/metrics.json', 'search']]);
          assert.deepEqual(lists, [scope, scope]);
          const current = new URLSearchParams(location.hash.split('?')[1]);
          for (const [k, expected] of route) assert.equal(current.get(k), expected);
          const viewer = findNode(mount, n => n.className === 'st-code-lines');
          assert.match(viewer.textContent, /"p95": 8\.4/);
          assert.doesNotMatch(mount.textContent, /Manifest temporarily unavailable/);
          assert.deepEqual(recordedPosts, []);
        """)

    def test_version_switch_retries_the_version_with_its_preferred_file(self):
        self.run_storage_panel_script(r"""
          const base = fetch, reads = [], preferred = 'report.html';
          const scope = { project:'search', task:'task:regression', role:'used' };
          const route = () => Object.fromEntries(new URLSearchParams(location.hash.split('?')[1]));
          const open = async (uri, file) => {
            location.hash = '#storage?' + new URLSearchParams({...scope, uri, file});
            await RichiStorage.activate(location.hash);
          };
          let failures = 0, shared = false;
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/show' && !q.has('section') && q.get('uri') === v1) {
              if (failures > 0) {
                failures--;
                return {ok:false, status:503, json:async()=>({error:'Version busy'})};
              }
              if (shared) {
                const data = await (await base(url, init)).json();
                data.files.push({path:preferred, uri:v1 + '/' + preferred});
                return {ok:true, json:async()=>data};
              }
            }
            if (pathname === '/api/artifacts/content') reads.push(q.get('uri'));
            return base(url, init);
          };
          for (shared of [false, true]) {
            for (const transient of [false, true]) {
              await open(v2, preferred);
              reads.length = 0;
              failures = transient ? 2 : 0;
              const chooser = findNode(mount, n => n.attrs['aria-label'] === 'Выбор версии артефакта');
              await chooser.dispatchAsync('change', {target:{value:v1}});
              if (transient) {
                assert.match(mount.textContent, /Version busy/);
                assert.deepEqual(route(), {...scope, uri:v1});
                await RichiStorage.refresh();
                assert.match(mount.textContent, /Version busy/);
                await RichiStorage.refresh();
              }
              const file = shared ? preferred : 'metrics.json';
              assert.deepEqual(reads, [v1 + '/' + file]);
              assert.deepEqual(route(), {...scope, uri:v1, file});
            }
          }
          shared = false;
          failures = 1;
          reads.length = 0;
          await open(v1, preferred);
          await RichiStorage.refresh();
          assert.deepEqual(reads, []);
          assert.deepEqual(route(), {...scope, uri:v1, file:preferred});
          assert.match(mount.textContent, /нет файла «report.html»/);
        """)

    def test_refresh_after_graph_click_recovers_historical_version_and_back_restores_graph(self):
        self.run_storage_panel_script(r"""
          const base = fetch, manifests = [], content = [], historyEntries = [];
          const scope = { project: 'search', task: 'task:regression', role: 'used' };
          const route = () => new URLSearchParams(location.hash.split('?')[1]);
          const original = '#storage?' + new URLSearchParams({...scope, uri:v2, file:'report.html', detail:'forks'});
          const push = history.pushState;
          history.pushState = (...args) => { historyEntries.push(location.hash); push(...args); };
          let busy = true;
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/show' && !q.has('section')) {
              manifests.push([q.get('uri'), q.get('project')]);
              if (busy && q.get('uri') === v1) {
                return {ok:false, status:503, json:async()=>({error:'Historical manifest busy'})};
              }
            }
            if (pathname === '/api/artifacts/content') content.push([q.get('uri'), q.get('project')]);
            return base(url, init);
          };
          location.hash = original;
          await RichiStorage.activate(location.hash);
          await findNode(mount, n => n.tag === 'button' && n.textContent === 'Открыть v1').dispatchAsync('click');
          assert.match(mount.textContent, /Historical manifest busy/);
          for (const [k,v] of Object.entries({...scope, uri:v1, detail:'forks'})) assert.equal(route().get(k), v);
          assert.deepEqual(historyEntries, [original]);
          assert.deepEqual(content, [[v2 + '/report.html', 'search']]);
          busy = false;
          await RichiStorage.refresh();
          assert.deepEqual(manifests, [[v2,'search'], [v1,'search'], [v1,'search']]);
          assert.deepEqual(content.at(-1), [v1 + '/metrics.json','search']);
          assert.equal(route().get('file'), 'metrics.json');
          assert.doesNotMatch(mount.textContent, /Historical manifest busy/);
          assert.deepEqual(historyEntries, [original], 'Refresh must reuse the failed click’s history entry');
          location.hash = historyEntries.pop();
          await RichiStorage.activate(location.hash);
          assert.equal(location.hash, original);
          assert.deepEqual(content.at(-1), [v2 + '/report.html','search']);
          assert.deepEqual(recordedPosts, []);
        """)

    def test_back_during_graph_source_retry_keeps_newer_route_and_404_stops_retry(self):
        self.run_storage_panel_script(r"""
          const base = fetch, file = v1 + '/metrics.json', requests = [], reads = [];
          const original = '#storage?' + new URLSearchParams({
            project:'search', task:'task:regression', role:'used', uri:v2, file:'report.html', detail:'forks',
          });
          let release, status = 503;
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost'), uri = q.get('uri');
            if (pathname === '/api/artifacts/show' && q.get('section') === 'outgoing' && uri === v2) {
              return {ok:true, json:async()=>({outgoing:[{src_path:'report.html', target_uri:file, path:'metrics.json',
                artifact_id:'bench', card_title:'Audit run', version:1}]})};
            }
            if (pathname === '/api/artifacts/show' && !q.has('section') && (uri === file || uri === v1)) {
              requests.push(uri);
              if (!status) {
                await new Promise(resolve => { release = resolve; });
              } else {
                return {ok:false, status, json:async()=>({error:'manifest ' + status})};
              }
            }
            if (pathname === '/api/artifacts/content') reads.push(uri);
            return base(url, init);
          };
          const back = async () => { location.hash = original; await RichiStorage.activate(original); };
          const clickSource = () => findNode(mount, n => n.tag === 'button' && n.textContent.includes('← Источник: Audit run')).dispatchAsync('click');
          await back();
          await clickSource();
          assert.match(mount.textContent, /manifest 503/);
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'), file);
          status = 0;
          const retry = RichiStorage.refresh();
          await new Promise(setImmediate);
          assert.equal(typeof release, 'function', 'Refresh must request the historical manifest');
          await back();
          release();
          await retry;
          assert.equal(location.hash, original);
          assert.deepEqual(requests, [file, file]);
          assert.deepEqual(reads, [v2 + '/report.html', v2 + '/report.html']);
          status = 503;
          await clickSource();
          status = 404;
          await RichiStorage.refresh();
          assert.match(mount.textContent, /manifest 404/);
          await RichiStorage.refresh();
          assert.deepEqual(requests, [file, file, file, file]);
        """)

    def test_refresh_retries_once_per_action_and_stops_retrying_a_missing_manifest(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, attempts = [];
          const statuses = [503, 503, 404];
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: q } = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/show' && !q.has('section')) {
              const status = statuses[attempts.length];
              attempts.push(q.get('uri'));
              return { ok: false, status, json: async () => ({ error: 'manifest ' + status }) };
            }
            return fallback(url, init);
          };
          location.hash = '#storage?' + new URLSearchParams({ project: 'search', uri: v1, file: 'metrics.json' });
          await RichiStorage.activate(location.hash);
          assert.deepEqual(attempts, [v1]);
          await RichiStorage.refresh();
          assert.deepEqual(attempts, [v1, v1]);
          assert.match(mount.textContent, /manifest 503/);
          await RichiStorage.refresh();
          assert.deepEqual(attempts, [v1, v1, v1]);
          assert.match(mount.textContent, /manifest 404/);
          await RichiStorage.refresh();
          assert.deepEqual(attempts, [v1, v1, v1]);
          assert.match(mount.textContent, /manifest 404/);
        """)

    def test_navigation_during_refresh_discards_the_failed_manifest_route(self):
        self.run_storage_panel_script(r"""
          const fallback = fetch, requested = [];
          let release, started;
          const ready = new Promise(resolve => { started = resolve; });
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: q } = new URL(url, 'http://localhost');
            if (pathname === '/api/storage/overview' && requested.length === 1) {
              started();
              await new Promise(resolve => { release = resolve; });
            }
            if (pathname === '/api/artifacts/show' && !q.has('section')) {
              requested.push(q.get('uri'));
              if (q.get('uri') === v1) {
                return { ok: false, status: 503, json: async () => ({ error: 'Unavailable' }) };
              }
            }
            return fallback(url, init);
          };
          const open = async uri => {
            location.hash = '#storage?' + new URLSearchParams({ project: 'search', uri, file: 'metrics.json' });
            await RichiStorage.activate(location.hash);
          };
          await open(v1);
          const pending = RichiStorage.refresh();
          await ready;
          await open(v2);
          release();
          await pending;
          assert.deepEqual(requested, [v1, v2]);
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'), v2);
          assert.match(findNode(mount, n => n.className === 'st-code-lines').textContent, /"p95": 7\.9/);
        """)

    def test_modal_dismissal_graph_paging_after_return_quick_compare_and_frozen_draft(self):
        self.run_storage_panel_script(r"""
          const baseFetch = globalThis.fetch;
          const graphReads = [];
          let failDiff = false;
          let releaseMembership = null;
          globalThis.fetch = async (url, init) => {
            const { pathname, searchParams: q } = new URL(url, 'http://localhost');
            if (pathname === '/api/storage/tree') {
              const res = await baseFetch(url, init);
              const data = await res.json();
              data.links_truncated = { outgoing: true, incoming: false };
              return { ok: true, status: 200, json: async () => data };
            }
            if (pathname === '/api/artifacts/show' && q.get('section') === 'outgoing' && !q.get('uri').endsWith('.json') && !q.get('uri').endsWith('.html')) {
              graphReads.push(q.get('uri'));
              return { ok: true, status: 200, json: async () => ({ outgoing: [{ src_path: 'report.html', target_uri: v1 + '/metrics.json', artifact_id: 'bench', card_title: 'Замеры', version: 1, path: 'metrics.json' }] }) };
            }
            if (pathname === '/api/storage/task-membership' && releaseMembership) {
              await new Promise((r) => { releaseMembership = r; });
              return { ok: true, status: 200, json: async () => ({ member: false }) };
            }
            if (pathname === '/api/artifacts/diff') {
              if (failDiff) return { ok: false, status: 503, json: async () => ({ error: 'Diff service busy' }) };
              if (q.get('before') === 'ra:111') {
                return {
                  ok: true, status: 200,
                  json: async () => ({
                    status: 'ok', artifact_id: 'report', card_title: 'Отчёт индексов',
                    before_uri: 'richi://artifact/store1/report/versions/r1', before_version: 1,
                    after_uri: 'richi://artifact/store1/report/versions/r2', after_version: 2,
                    files: [], uses: [],
                  }),
                };
              }
            }
            return baseFetch(url, init);
          };

          // 1. Navigating away or calling deactivate() closes :modal #st-reason-dialog cleanly
          await RichiStorage.activate('#storage?project=search&uri=' + encodeURIComponent(v2) + '&detail=tasks');
          await findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Восстановить (reinstate)')).dispatchAsync('click', {});
          const dlg = document.getElementById('st-reason-dialog');
          assert.ok(dlg && dlg.open, 'Modal reason dialog opens');
          location.hash = '#storage?tab=admin';
          await RichiStorage.activate(location.hash);
          assert.equal(dlg.open, false, 'Route change to admin closes reason modal');
          assert.equal(document.getElementById('st-reason-dialog'), null);

          await RichiStorage.activate('#storage?project=search&uri=' + encodeURIComponent(v2) + '&detail=tasks');
          await findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Восстановить (reinstate)')).dispatchAsync('click', {});
          const dlg2 = document.getElementById('st-reason-dialog');
          assert.equal(dlg2.open, true);
          mount.hidden = true;
          RichiStorage.deactivate();
          assert.equal(dlg2.open, false, 'Leaving Storage tab via deactivate() closes reason modal');
          mount.hidden = false;

          // 2. Returning #storage -> #storage?tab=admin -> #storage keeps graphController functional for loadGraphPage
          location.hash = '#storage?project=search';
          await RichiStorage.activate(location.hash);
          location.hash = '#storage?tab=admin&project=search';
          await RichiStorage.activate(location.hash);
          location.hash = '#storage?project=search';
          await RichiStorage.activate(location.hash);
          graphReads.length = 0;
          await findNode(mount, (n) => n.tag === 'button' && n.textContent.includes('Развилки и связи')).dispatchAsync('click', {});
          assert.deepEqual(graphReads, [v2], 'Graph outgoing section loads cleanly after returning to #storage');

          // 3. Quick-launch Compare button updates diffArtifactId immediately (even on 503) and cancels slow project switch
          location.hash = '#storage?tab=diff&project=search&before=ra%3A111&after=ra%3A222';
          await RichiStorage.activate(location.hash);
          location.hash = '#storage?project=search&task=task%3Aregression&uri=' + encodeURIComponent(v2);
          await RichiStorage.activate(location.hash);
          releaseMembership = true;
          const pendingProjChange = document.getElementById('st-project-select').dispatchAsync('change', { target: { value: 'other' } });
          await new Promise(setImmediate);
          failDiff = true;
          await findNode(mount, (n) => n.tag === 'button' && n.textContent === 'Сравнить').dispatchAsync('click', {});
          const finishMem = releaseMembership;
          releaseMembership = null;
          if (typeof finishMem === 'function') finishMem();
          await pendingProjChange;
          assert.match(location.hash, /^#storage\?tab=diff/, 'Late task-membership response must not overwrite quick-launch diff');
          const diffBeforeSel = document.getElementById('st-diff-before');
          assert.equal(diffBeforeSel.tag, 'select');
          assert.ok(diffBeforeSel.childNodes.every((o) => !o.textContent.includes('Отчёт индексов')));
          failDiff = false;

          // 4. Selecting "Все проекты workspace" from scope=general switches scope to 'all' instead of bouncing back to projects[0]
          location.hash = '#storage?project=other&scope=general';
          await RichiStorage.activate(location.hash);
          await document.getElementById('st-project-select').dispatchAsync('change', { target: { value: '' } });
          assert.equal(document.getElementById('st-project-select').value, '');
          assert.equal(location.hash, '#storage');

          // 5. notifyStoreChanged() preserves focusable readOnly input when an unsaved tag draft is present
          location.hash = '#storage?project=search&uri=' + encodeURIComponent(v2) + '&detail=tasks';
          await RichiStorage.activate(location.hash);
          const tagInput = findNode(mount, (n) => n.tag === 'input' && n.attrs.placeholder?.includes('Новый тег'));
          await tagInput.dispatchAsync('input', { target: { value: 'important-draft' } });
          assert.equal(RichiStorage.hasUnsavedDraft(), true);
          RichiStorage.notifyStoreChanged();
          const frozenTagInput = findNode(mount, (n) => n.tag === 'input' && n.value === 'important-draft');
          assert.equal(Boolean(frozenTagInput.readOnly), true);
          assert.equal(Boolean(frozenTagInput.disabled), false);
        """)
