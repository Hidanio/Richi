"""Markdown documents, verified links and bounded previews in Storage."""

import shutil
import unittest

try:
    import test_storage_panel as panel
except ModuleNotFoundError:
    from tests import test_storage_panel as panel


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS logic tests")
class StorageMarkdownTests(unittest.TestCase):
    run_storage_panel_script = panel.StoragePanelLogicTests.run_storage_panel_script

    def run_markdown_viewer(self, scenario):
        self.run_storage_panel_script(r"""
          const previous = globalThis.fetch;
          const file = {path:'report.markdown', uri:v1 + '/report.markdown'};
          const route = '#storage?project=search&uri=' + encodeURIComponent(v1) + '&file=' + file.path;
          const viewer = () => findNode(mount, n => n.className === 'st-viewer-card');
          const doc = () => findNode(viewer(), n => n.className === 'st-md-box');
          const button = label => findNode(viewer(), n => n.tag === 'button' && n.textContent === label);
          const all = (node, tag) => [...(node.tag === tag ? [node] : []), ...node.childNodes.flatMap(n => all(n, tag))];
          let text, copied, download;
          Object.defineProperty(globalThis, 'navigator', {configurable:true, value:{
            clipboard:{writeText:async value => { copied = value; }},
          }});
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams} = new URL(url, 'http://localhost');
            if (pathname === '/api/artifacts/content') {
              assert.equal(searchParams.get('uri'), file.uri);
              const limit = Number(searchParams.get('max_bytes'));
              const bytes = Buffer.from(text);
              return {ok:true, json:async () => ({binary:false, text:bytes.subarray(0, limit).toString(),
                truncated:bytes.length > limit, size_bytes:bytes.length, returned_bytes:Math.min(bytes.length,limit)})};
            }
            if (pathname === '/api/artifacts/download') download = searchParams;
            const response = await previous(url, init);
            if (pathname === '/api/artifacts/show' && searchParams.get('uri') === v1 && !searchParams.has('section')) {
              const details = await response.json();
              return {ok:true, json:async () => ({...details, files:[file], entry_path:file.path})};
            }
            return response;
          };
        """ + scenario)

    def test_markdown_report_preserves_structure_literals_and_source(self):
        self.run_markdown_viewer(r"""
          text = [
            '# Отчёт', '## Раздел', '### A', '#### B', '##### C', '###### D', '',
            '3. **Сводка** и *вывод*', '   - _Вариант_ `a_b_c`', '4. Проверка', '',
            '> **Итог**', '> Следующая строка', '',
            'Метрика | Значение', ':--- | ---:', 'a\\|b | 7.42', '`a\\|b` | **0**', '',
            '````js', '```', '# Заголовок в коде', '<script>oops()</script>', '````', '',
            '<img src="https://example.invalid/x"> ![Снимок](https://example.invalid/photo)',
          ].join('\r\n');
          await RichiStorage.activate(route);
          for (let level = 1; level <= 6; level++) assert.equal(all(doc(), 'h' + level).length, 1);
          const list = all(doc(), 'ol')[0];
          assert.equal(list.attrs.start, '3');
          assert.equal(list.childNodes.length, 2);
          assert.equal(all(list.childNodes[0], 'ul').length, 1);
          assert.deepEqual(all(list, 'em').map(el => el.textContent), ['вывод', 'Вариант']);
          assert.equal(all(list, 'strong')[0].textContent, 'Сводка');
          assert.equal(all(list, 'code')[0].textContent, 'a_b_c');
          assert.equal(all(doc(), 'blockquote')[0].textContent, 'Итог Следующая строка');
          assert.deepEqual(all(doc(), 'th').map(el => el.textContent), ['Метрика', 'Значение']);
          assert.deepEqual(all(doc(), 'td').map(el => el.textContent), ['a|b', '7.42', 'a|b', '0']);
          assert.equal(all(doc(), 'td')[1].style.textAlign, 'right');
          assert.equal(all(doc(), 'pre')[0].textContent, '```\n# Заголовок в коде\n<script>oops()</script>');
          for (const tag of ['img', 'script', 'iframe', 'a']) assert.equal(all(doc(), tag).length, 0);
          assert.match(doc().textContent, /<img src="https:\/\/example.invalid\/x"> Снимок$/);
          await button('Копировать').dispatchAsync('click');
          assert.equal(copied, text);
          await button('Исходник').dispatchAsync('click');
          assert.equal(doc(), null);
          assert.match(viewer().textContent, /a\\\|b \| 7\.42/);
          await button('Документ').dispatchAsync('click');
          assert.equal(all(doc(), 'table').length, 1);
        """)

    def test_code_and_emphasis_keep_their_contents_on_block_boundaries(self):
        self.run_markdown_viewer(r"""
          for (const indent of ['', ' ', '  ', '   ']) {
            text = [
              indent + '```SELECT 10*20*30;```', '', '# Итог', '',
              '    SELECT 10*20*30;', '    [data](results.csv)', '',
              '- Item', '', '      SELECT 3*4*5;', '',
              indent + '```sql', indent + 'SELECT 10*20*30;', indent + '```', '',
              '**Answer *nested*** and *Answer **nested***', '~~obsolete~~',
            ].join('\n');
            await RichiStorage.activate(route);
            assert.deepEqual(all(doc(), 'code').map(n => n.textContent),
              ['SELECT 10*20*30;', 'SELECT 10*20*30;\n[data](results.csv)', 'SELECT 3*4*5;', 'SELECT 10*20*30;']);
            assert.equal(all(doc(), 'h1')[0].textContent, 'Итог');
            assert.equal(all(doc(), 'pre').length, 3);
            assert.equal(all(doc(), 'button').length, 0);
            assert.deepEqual(all(doc(), 'strong').map(n => n.textContent), ['Answer nested', 'nested']);
            assert.deepEqual(all(doc(), 'em').map(n => n.textContent), ['nested', 'Answer nested']);
            assert.equal(all(doc(), 'del')[0].textContent, 'obsolete');
            await button('Копировать').dispatchAsync('click');
            assert.equal(copied, text);
          }
          text = 'Not a separate block\n    *continuation*';
          await RichiStorage.activate(route);
          assert.equal(all(doc(), 'pre').length, 0);
          assert.equal(all(doc(), 'em')[0].textContent, 'continuation');
          text = ['Break\\', 'Two spaces  ', 'Escaped\\\\', 'Next'].join('\n');
          await RichiStorage.activate(route);
          assert.equal(all(doc(), 'br').length, 2);
          assert.equal(doc().textContent, 'BreakTwo spacesEscaped\\ Next');
        """)

    def test_delayed_markdown_navigation_cannot_discard_an_intervening_tag_draft(self):
        self.run_storage_panel_script(r"""
          const previous = fetch, file = {path:'README.md',uri:v1+'/README.md'}, dest = v2+'/metrics.json';
          let release;
          const ok = data => ({ok:true,status:200,json:async()=>data});
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/artifacts/show' && q.get('uri') === v1 && !q.has('section')) {
              const current = await (await previous(url,init)).json();
              return ok({...current,files:[file],entry_path:file.path});
            }
            if (pathname === '/api/artifacts/content') {
              if (q.get('uri') === file.uri) return ok({binary:false,text:'[Metrics]('+dest+')'});
              if (q.get('uri') === dest) await new Promise(resolve => { release = resolve; });
            }
            return previous(url,init);
          };
          history.replaceState = history.pushState = (s,_title,url) => {history.state=s;location.hash=url;};
          const origin = '#storage?' + new URLSearchParams({project:'search',uri:v1,file:file.path});
          const click = label => findNode(mount,n=>n.tag==='button'&&n.textContent.startsWith(label)).dispatchAsync('click');
          await RichiStorage.activate(location.hash=origin);
          const pending = click('Metrics');
          await new Promise(setImmediate);
          assert.equal(typeof release,'function');
          await click('Задачи и теги');
          const field = () => findNode(mount,n=>n.tag==='input'&&n.attrs.placeholder?.includes('Новый тег'));
          await field().dispatchAsync('input',{target:{value:'my draft'}});
          await click('Просмотр файла');
          assert.equal(location.hash,origin);
          assert.ok(RichiStorage.hasUnsavedDraft());
          release();
          await pending;
          assert.equal(location.hash,origin);
          assert.ok(RichiStorage.hasUnsavedDraft());
          await click('Задачи и теги');
          assert.equal(field().value,'my draft');
        """)

    def test_markdown_links_preserve_tag_drafts_per_card_in_this_tab(self):
        self.run_storage_panel_script(r"""
          const previous = fetch, source = {path:'README.md',uri:v1+'/README.md',sha256:'4'.repeat(64)};
          const target = {path:'metrics.json',uri:reportV1+'/metrics.json',sha256:'2'.repeat(64)};
          const ok = data => ({ok:true,status:200,json:async()=>data});
          let release, holdReport, finishReport;
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            const uri = q.get('uri');
            if (holdReport && pathname === '/api/artifacts/show' && uri === target.uri)
              await new Promise(resolve => { finishReport = resolve; });
            if (pathname === '/api/artifacts/show') {
              const section = q.get('section');
              if (uri === v1 && !section) {
                const current = await (await previous(url,init)).json();
                return ok({...current,files:[source],entry_path:source.path});
              }
              if (uri === reportV1 || uri === target.uri) {
                if (!section) return ok({version_uri:reportV1,version:1,artifact_id:'report',
                  file:uri === target.uri ? target : null,files:[target],entry_path:target.path,
                  card:{artifact_id:'report',title:'Report',projects:['search'],updated_at:'2026-12-05T06:00:00Z'}});
                if (section === 'files') return ok({files:[target]});
                if (section === 'versions') return ok({versions:[{version:1,version_uri:reportV1}]});
              }
            }
            if (pathname === '/api/artifacts/content' && uri === source.uri)
              return ok({binary:false,sha256:source.sha256,text:'[Metrics]('+v2+'/metrics.json) [Report]('+target.uri+') [Readme](README.md)'});
            if (pathname === '/api/artifacts/tag') {
              await new Promise(resolve => { release = resolve; });
              const saved = await (await previous(url,init)).json();
              return ok({...saved,artifact_id:'bench',updated_at:'2026-12-05T07:00:00Z'});
            }
            return previous(url,init);
          };
          history.replaceState = history.pushState = (s,_title,url) => {history.state=s;location.hash=url;};
          const origin = '#storage?' + new URLSearchParams({project:'search',uri:v1,file:source.path});
          const click = label => findNode(mount,n=>n.tag==='button'&&n.textContent.startsWith(label)).dispatchAsync('click');
          const field = () => findNode(mount,n=>n.tag==='input'&&n.attrs.placeholder?.includes('Новый тег'));
          const type = value => field().dispatchAsync('input',{target:{value}});
          await RichiStorage.activate(location.hash=origin);
          await click('Задачи и теги');
          await type('bench-draft');
          await click('Просмотр файла');
          await click('Metrics');
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'),v2);
          assert.ok(RichiStorage.hasUnsavedDraft());
          await click('Задачи и теги');
          assert.equal(field().value,'bench-draft');
          await RichiStorage.activate(location.hash=origin);
          await click('Report');
          const foreign = location.hash;
          assert.equal(new URLSearchParams(foreign.split('?')[1]).get('uri'),reportV1);
          await click('Задачи и теги');
          assert.equal(field().value,'');
          await type('report-draft');
          await RichiStorage.activate(location.hash=origin);
          await click('Задачи и теги');
          assert.equal(field().value,'bench-draft');
          assert.deepEqual(recordedPosts,[]);
          await field().parentNode.dispatchAsync('submit',{preventDefault(){}});
          await RichiStorage.activate(location.hash=foreign);
          await click('Задачи и теги');
          release();
          await new Promise(setImmediate);
          assert.equal(field().value,'report-draft');
          assert.deepEqual(recordedPosts.map(p=>[p.path,p.body.id,p.body.add]),[
            ['/api/artifacts/tag','bench',['bench-draft']]]);
          await RichiStorage.activate(location.hash=origin);
          await click('Задачи и теги');
          assert.equal(field().value,'');
          assert.ok(RichiStorage.hasUnsavedDraft());
          // Relative links share the version's card, including a late tag receipt.
          await type('same-card');
          await field().parentNode.dispatchAsync('submit',{preventDefault(){}});
          await click('Просмотр файла');
          await click('Readme');
          release();
          await new Promise(setImmediate);
          await click('Задачи и теги');
          assert.equal(field().value,'');
          assert.match(mount.textContent,/same-card/);
          // A tag save may finish after a click but before the new manifest arrives.
          await type('second-tag');
          await field().parentNode.dispatchAsync('submit',{preventDefault(){}});
          await click('Просмотр файла');
          holdReport = true;
          const opening = click('Report');
          release();
          await new Promise(setImmediate);
          holdReport = false;
          finishReport();
          await opening;
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'),reportV1);
          await click('Задачи и теги');
          assert.equal(field().value,'report-draft');
          secretTok = null;
          RichiStorage.syncAuth(false);
          assert.equal(field(),null);
          assert.equal(findNode(mount,n=>n.value==='report-draft'),null);
          RichiStorage.deactivate();
          await RichiStorage.activate(location.hash);
          const locked = findNode(mount,n=>n.tag==='input'&&n.attrs.placeholder?.includes('Изменение тегов'));
          assert.ok(locked.disabled);
          assert.equal(locked.value,'');
          await locked.parentNode.dispatchAsync('submit',{preventDefault(){}});
          await RichiStorage.activate(location.hash=origin);
          RichiStorage.notifyStoreChanged();
          assert.match(mount.textContent,/report: report-draft/);
          assert.equal(recordedPosts.length,3);
          assert.equal(recordedPosts[2].body.expected_updated_at,'2026-12-05T07:00:00Z');
        """)

    def test_tag_save_during_version_navigation_rechecks_the_loaded_card_revision(self):
        self.run_storage_panel_script(r"""
          const previous=fetch, source={path:'README.md',uri:v1+'/README.md'}, dest=v2+'/metrics.json';
          const ok=data=>({ok:true,status:200,json:async()=>data});
          const saved='2026-12-05T07:00:00Z', newer='2026-12-05T08:00:00Z';
          let saveTag, loadContent, scenario, finishVersions;
          globalThis.fetch=async (url,init)=>{
            const {pathname,searchParams:q}=new URL(url,'http://localhost'), uri=q.get('uri');
            if(pathname==='/api/artifacts/show'&&q.get('section')==='versions'&&scenario==='refresh'){
              scenario='refreshing';
              await new Promise(resolve=>{finishVersions=resolve;});
            }
            if(pathname==='/api/artifacts/show'&&!q.has('section')){
              const row=await (await previous(url,init)).json();
              if(uri===v1) return ok({...row,files:[source],entry_path:source.path});
              if(uri===dest&&scenario==='newer') return ok({...row,card:{...row.card,tags:['later-edit'],updated_at:newer}});
              return ok(row);
            }
            if(pathname==='/api/artifacts/content'){
              if(uri===source.uri) return ok({binary:false,text:'[Metrics]('+dest+')'});
              if(uri===dest) await new Promise(resolve=>{loadContent=resolve;});
            }
            if(pathname==='/api/artifacts/tag'){
              const result=await (await previous(url,init)).json();
              if(JSON.parse(init.body).add.includes('confirmed-tag')) await new Promise(resolve=>{saveTag=resolve;});
              return ok({...result,artifact_id:'bench',updated_at:saved});
            }
            return previous(url,init);
          };
          history.replaceState=history.pushState=(s,_title,url)=>{history.state=s;location.hash=url;};
          const origin='#storage?'+new URLSearchParams({project:'search',uri:v1,file:source.path});
          const click=label=>findNode(mount,n=>n.tag==='button'&&n.textContent.startsWith(label)).dispatchAsync('click');
          async function submit(value){
            const field=findNode(mount,n=>n.tag==='input'&&n.attrs.placeholder?.includes('Новый тег'));
            await field.dispatchAsync('input',{target:{value}});
            await field.parentNode.dispatchAsync('submit',{preventDefault(){}});
          }
          for(scenario of ['during','after','newer']){
            await RichiStorage.activate(location.hash=origin);
            await click('Задачи и теги');
            await submit('confirmed-tag');
            await click('Просмотр файла');
            const opening=click('Metrics');
            await new Promise(setImmediate);
            if(scenario==='after'){loadContent();await opening;}
            saveTag();
            await new Promise(setImmediate);
            if(scenario!=='after'){loadContent();await opening;}
            assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'),v2);
            await click('Задачи и теги');
            assert.ok(mount.textContent.includes(scenario==='newer'?'later-edit':'confirmed-tag'),scenario);
            await submit('follow-up');
            await new Promise(setImmediate);
            assert.equal(recordedPosts.at(-1).body.expected_updated_at,scenario==='newer'?newer:saved);
          }
          // Starting the save after a refresh began must not lose the confirmed edit either.
          await RichiStorage.activate(location.hash=origin+'&detail=tasks');
          scenario='refresh';
          const refreshing=RichiStorage.refresh();
          await new Promise(setImmediate);
          await submit('confirmed-tag');
          saveTag();
          await new Promise(setImmediate);
          assert.ok(mount.textContent.includes('confirmed-tag'));
          finishVersions();
          await refreshing;
          await submit('after-refresh');
          await new Promise(setImmediate);
          assert.equal(recordedPosts.at(-1).body.expected_updated_at,saved);
        """)

    def test_markdown_ambiguous_table_shows_every_source_cell_and_warning(self):
        self.run_markdown_viewer(r"""
          for (const table of [
            '| name | score |\n| --- | --- |\n| a | 7 | 7.42 |',
            '| name | score |\n| --- | --- | --- |\n| a | 7.42 |',
            '| name | score |\n| --- | --- |\n| 7.42 |',
            'alg | p95\n---|---\nA | 7.42\nB\nC | 6.5',
            'alg | p95\n---|---\nA | 7.42\nB',
            'alg | p95\n---|---\n| A | 7.42 | x |\n| - | - | - |\n| B | 6.5 | y |',
          ]) {
            text = '# Result\n\n' + table + '\n\nNext paragraph';
            await RichiStorage.activate(route);
            assert.equal(all(doc(), 'table').length, 0);
            assert.equal(all(doc(), 'pre')[0].textContent, table);
            assert.match(doc().textContent, /разное число ячеек/);
            assert.deepEqual(all(doc(), 'p').map(p => p.textContent), ['Next paragraph']);
          }
        """)

    def test_markdown_table_stops_at_the_next_block(self):
        self.run_markdown_viewer(r"""
          const table = 'alg | p95\n---|---\nA | 7.42\n|||';
          for (const [block, tag] of [
            ['  \nNext paragraph', 'p'], ['## Next', 'h2'], ['> Next', 'blockquote'],
            ['- Next', 'ul'], ['1. Next', 'ol'], ['---', 'hr'], ['~~~\nNext\n~~~', 'pre'],
          ]) {
            text = table + '\n' + block;
            await RichiStorage.activate(route);
            assert.deepEqual(all(doc(), 'td').map(td => td.textContent), ['A', '7.42', '', '']);
            assert.equal(doc().childNodes[1].tag, tag);
          }
          const next = '| note |\n| --- |\nNext';
          text = table + '\n' + next;
          await RichiStorage.activate(route);
          assert.equal(all(doc(), 'pre')[0].textContent, text);
          assert.match(doc().textContent, /разное число ячеек/);
          text = table + '\n\n' + next;
          await RichiStorage.activate(route);
          assert.equal(all(doc(), 'table').length, 2);
          assert.deepEqual(all(doc(), 'td').map(td => td.textContent), ['A', '7.42', '', '', 'Next']);
        """)

    def test_markdown_dashes_inside_a_table_are_data(self):
        self.run_markdown_viewer(r"""
          for (const dash of ['-', '---']) {
            text = '| Версия | p95 |\n| --- | --- |\n| A | 7.42 |\n| ' + dash + ' | ' + dash + ' |\n| B | 6.5 |';
            await RichiStorage.activate(route);
            assert.equal(all(doc(), 'table').length, 1);
            assert.deepEqual(all(doc(), 'th').map(cell => cell.textContent), ['Версия', 'p95']);
            assert.deepEqual(all(doc(), 'td').map(cell => cell.textContent), ['A', '7.42', dash, dash, 'B', '6.5']);
          }
        """)

    def test_markdown_cut_inside_number_offers_raw_prefix_and_verified_download(self):
        self.run_markdown_viewer(r"""
          const row = '\n\n| cohort | p95 |\n| --- | --- |\n| boundary | 7';
          const prefix = '# Title\n' + 'x'.repeat(65536 - row.length - 8) + row;
          text = prefix + '.42 |';
          await RichiStorage.activate(route);
          assert.equal(doc(), null);
          assert.equal(button('Документ'), null);
          assert.equal(button('Исходник'), null);
          assert.match(viewer().textContent, /только начало исходника Markdown/);
          assert.match(viewer().textContent, /65\s?536 из 65\s?541 байт/);
          const sourceRows = all(viewer(), 'td').filter(el => el.className === 'st-lc');
          assert.equal(sourceRows.at(-1).textContent, '| boundary | 7');
          await button('Копировать фрагмент исходника').dispatchAsync('click');
          assert.equal(copied, prefix);
          let link;
          FakeEl.prototype.click = function () { link = new URL(this.href, 'http://localhost'); };
          FakeEl.prototype.remove = function () { this.parentNode.removeChild(this); };
          await button('Скачать полную версию').dispatchAsync('click');
          assert.equal(download.get('check'), '1');
          assert.equal(link.pathname, '/api/artifacts/download');
          for (const params of [download, link.searchParams]) {
            assert.equal(params.get('project'), 'search');
            assert.equal(params.get('uri'), file.uri);
          }
          // Changing the project during verification must not retarget the download.
          const originalFetch = fetch;
          let finishCheck;
          globalThis.fetch = async (url, init) => {
            if (new URL(url, 'http://localhost').pathname === '/api/artifacts/download')
              await new Promise(resolve => { finishCheck = resolve; });
            return originalFetch(url, init);
          };
          link = download = null;
          const pending = button('Скачать полную версию').dispatchAsync('click');
          await RichiStorage.activate(location.hash = '#storage?project=other');
          finishCheck();
          await pending;
          assert.equal(download.get('project'), 'search');
          assert.equal(link.searchParams.get('project'), 'search');
          assert.equal(link.searchParams.get('uri'), file.uri);
          text = text.slice(5);
          await RichiStorage.activate(location.hash = route);
          assert.equal(all(doc(), 'td')[1].textContent, '7.42');
          assert.equal(button('Скачать полную версию'), null);
        """)

    def test_markdown_only_links_to_explicit_external_http_destinations(self):
        self.run_markdown_viewer(r"""
          const invalid = ['javascript:alert(1)', 'data:text/plain,x', 'file:///tmp/x', '//example.invalid/',
            'https:///example.invalid', 'http://host:99999', 'https://example.invalid@other.invalid/',
            'https://example.invalid\\@other.invalid/', 'http:bare', 'http://', 'ftp://example.invalid/'];
          text = '[**Site**](https://example.invalid/report?q=1#header) [HTTP](http://example.invalid/) ' +
            invalid.map(url => '[Bad](' + url + ')').join(' ');
          await RichiStorage.activate(route);
          const links = all(doc(), 'a');
          assert.deepEqual(links.map(a => a.attrs.href), ['https://example.invalid/report?q=1#header','http://example.invalid/']);
          assert.equal(all(links[0],'strong')[0].textContent, 'Site');
          for (const link of links) {
            assert.equal(link.attrs.target,'_blank');
            assert.equal(link.attrs.rel,'noopener noreferrer');
            assert.equal(link.attrs.referrerpolicy,'no-referrer');
          }
          assert.equal(all(doc(), 'button').length,0);
          for (const url of invalid) assert.ok(doc().textContent.includes(url));
        """)

    def test_markdown_links_keep_the_project_and_open_verified_files_in_exact_versions(self):
        self.run_storage_panel_script(r"""
          const previous = fetch;
          const source = {path:'docs/readme.md', uri:v1 + '/docs/readme.md'};
          const output = {path:'data/old result.txt', uri:v1 + '/data/old%20result.txt', sha256:'a'.repeat(64)};
          const alias = 'ra:16PpOhEDADu0S3zb';
          const doc = [
            '[Recipe](../data/./old%20result.txt)', '[Previous](' + v1 + '/metrics.json)',
            '[Alias](' + alias + ')', '[Other](ra:BBBBBBBBBBBBBBBB)', '[Missing](unknown.txt)',
            '[Bad path](../../outside)', '[Forged](' + v1 + '/forged.json)', '[Broken](../broken.txt)',
            '[Changed](../changed.txt)', '[No checksum](../absent.txt)',
            '[Missing digest](../missing-digest.txt)', '[Malformed digest](../malformed-digest.txt)',
            '[Inconsistent alias](ra:CCCCCCCCCCCCCCCC)', '[Missing URI](../missing-uri.txt)',
            '[Anchor](readme.md#section)', '[Query](readme.md?mode=1)',
          ].join(' ');
          const scope = [], reads = [];
          const ok = data => ({ok:true, json:async()=>data});
          globalThis.fetch = async (url, init) => {
            const {pathname, searchParams:q} = new URL(url, 'http://localhost');
            const uri = q.get('uri');
            if (pathname.startsWith('/api/artifacts/') && uri) scope.push(q.get('project'));
            if (pathname === '/api/artifacts/show') {
              if (uri === 'ra:BBBBBBBBBBBBBBBB')
                return {ok:false, status:404, json:async()=>({error:'Not in this project'})};
              if (uri === alias) {
                q.set('uri', v2 + '/metrics.json');
                return previous(pathname + '?' + q, init);
              }
              if (uri === 'ra:CCCCCCCCCCCCCCCC') {
                q.set('uri', v2 + '/metrics.json');
                const details = await (await previous(pathname + '?' + q,init)).json();
                return ok({...details,file:{...details.file,sha256:'c'.repeat(64)}});
              }
              if (uri === v1 && !q.has('section'))
                return ok({version_uri:v1,version:1,artifact_id:'bench',files:[source],entry_path:source.path,
                  has_more:true,next_after:'more'});
              if (uri === v1 && q.get('after') === 'more')
                return ok({files:[output, {path:'broken.txt',uri:v1+'/broken.txt',sha256:'b'.repeat(64)},
                  {path:'missing-digest.txt',uri:v1+'/missing-digest.txt'},
                  {path:'malformed-digest.txt',uri:v1+'/malformed-digest.txt',sha256:'wrong'},
                  {path:'missing-uri.txt',sha256:'d'.repeat(64)},
                  {path:'changed.txt',uri:v1+'/changed.txt',sha256:'b'.repeat(64)},
                  {path:'absent.txt',uri:v1+'/absent.txt',sha256:'b'.repeat(64)}]});
            }
            if (pathname === '/api/artifacts/content') {
              reads.push(uri);
              if (uri === source.uri) return ok({binary:false,text:doc});
              if (uri === output.uri) return ok({binary:false,text:'old observation',sha256:output.sha256});
              if (uri.endsWith('/changed.txt')) return ok({binary:false,text:'other version',sha256:'c'.repeat(64)});
              if (uri.endsWith('/absent.txt')) return ok({binary:false,text:'unverified'});
              if (uri.endsWith('-digest.txt')) return ok({binary:false,text:'unverified',sha256:'wrong'});
              if (uri.endsWith('/broken.txt'))
                return {ok:false,status:409,json:async()=>({error:'SHA-256 mismatch'})};
            }
            return previous(url, init);
          };
          history.replaceState = history.pushState = (s,_title,url)=>{history.state=s;location.hash=url;};
          const viewer = () => findNode(mount, n=>n.className === 'st-md-box');
          const click = label => findNode(viewer(),n=>n.tag === 'button' && n.textContent === label).dispatchAsync('click');
          mount.querySelector = selector => selector === '.st-md-box' ? viewer() : null;
          const origin = '#storage?' + new URLSearchParams({project:'search',uri:v1,file:source.path});
          await RichiStorage.activate(location.hash = origin);
          const docNode = viewer();
          assert.ok(docNode.textContent.includes('[Anchor](readme.md#section)'));
          assert.ok(docNode.textContent.includes('[Query](readme.md?mode=1)'));
          docNode.scrollTop = 118;
          await docNode.dispatchAsync('scroll',{currentTarget:docNode});
          for (const [label,reason] of [['Other','Not in this project'],['Missing','unknown.txt'],['Bad path','Некорректный путь'],
              ['Forged','Ссылка не совпадает'],['Broken','SHA-256 mismatch'],['Changed','SHA-256 файла не совпадает'],
              ['No checksum','SHA-256 файла не совпадает'],['Missing digest','нет корректной контрольной суммы'],
              ['Malformed digest','нет корректной контрольной суммы'],['Inconsistent alias','Ссылка не совпадает'],
              ['Missing URI','Ссылка не совпадает']]) {
            await click(label);
            assert.ok(mount.textContent.includes(reason), label + ' reports why opening failed');
            assert.equal(location.hash,origin);
            assert.equal(viewer(),docNode);
            assert.equal(viewer().scrollTop,118);
          }
          assert.deepEqual(reads,[source.uri,v1+'/broken.txt',v1+'/changed.txt',v1+'/absent.txt']);
          for (const [label,version,path] of [['Recipe',v1,output.path],['Alias',v2,'metrics.json'],['Previous',v1,'metrics.json']]) {
            const back = history.state;
            await click(label);
            const route = new URLSearchParams(location.hash.split('?')[1]);
            assert.equal(route.get('uri'),version);
            assert.equal(route.get('file'),path);
            assert.equal(route.get('project'),'search');
            assert.equal(reads.at(-1),label==='Recipe'? output.uri : version+'/metrics.json');
            history.replaceState(back,'',origin);
            await RichiStorage.activate(origin);
            assert.equal(viewer().scrollTop,118);
          }
          let complete;
          const activeFetch = fetch;
          globalThis.fetch = async (url, init) => {
            const {pathname,searchParams:q} = new URL(url,'http://localhost');
            if (pathname === '/api/artifacts/content' && q.get('uri') === output.uri)
              await new Promise(resolve=>{complete=resolve;});
            return activeFetch(url,init);
          };
          const delayed = click('Recipe');
          await click('Alias');
          complete();
          await delayed;
          assert.equal(new URLSearchParams(location.hash.split('?')[1]).get('uri'),v2,
            'A late preview cannot replace a newer choice');
          assert.deepEqual([...new Set(scope)],['search']);
          assert.deepEqual(recordedPosts,[]);
        """)
