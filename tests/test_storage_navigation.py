"""Navigation across projects and recovery of exact artifact routes."""

import shutil
import unittest

try:
    import test_storage_panel as panel
except ModuleNotFoundError:
    from tests import test_storage_panel as panel


@unittest.skipUnless(shutil.which("node"), "Node.js is required for JS logic tests")
class StorageNavigationTests(unittest.TestCase):
    run_storage_panel_script = panel.StoragePanelLogicTests.run_storage_panel_script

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
