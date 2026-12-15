"""Read published checkpoint reports as standalone Markdown files in Storage."""

import json
from contextlib import closing
import shutil
import unittest

from richi import checkpoints, memory
try:
    import test_checkpoints as points
    import test_storage_markdown as storage
    import test_tracker_markdown as tracker
except ModuleNotFoundError:
    from tests import test_checkpoints as points, test_storage_markdown as storage, test_tracker_markdown as tracker


@unittest.skipUnless(shutil.which("node"), "Node.js is required for Markdown previews")
class StorageReportTests(unittest.TestCase):
    def report(self, language, *, measured=True, task=None, checkpoint="a1", **fields):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        if task:
            fixture.task = task
            fixture.store.sqlwrite("entry", dict(id=task, kind="task", project_ids=["search"],
                                                 title="Compare", summary="Index trials"))
        heading, header = (
            ("Сводная таблица измерений", "Метрика | Значение | Выборка | Тема и точка | Источник")
            if language == "ru" else
            ("Consolidated measurements", "Metric | Value | Sample | Topic & checkpoint | Source")
        )
        authored = (f"## {heading}\n\n| {header} |\n|---|---|---|---|---|\n"
                    "| Author | *20* | User | trial (`a1`) | [Example](https://example.test/) |")
        source = dict(reference="results/`run`/__trial__.csv", locator="pkg/__init__.py:44",
                      revision="snap/__test__/r1")
        if measured:
            source["measurements"] = [dict(metric="__rows__", value="*2*", unit="ms",
                                           sample=r"[x](data.csv) | `y` \\server\file\|n")]
        fixture.put(points.point(checkpoint, status="accepted", summary=authored, sources=[source], **fields))
        return fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)

    def test_published_report_preserves_evidence_and_formats_the_authors_table(self):
        for language in ("ru", "en"):
            with self.subTest(language=language):
                report = self.report(language, task="task:`thread`", topic="Кэш (`v2`)",
                                     checkpoint=r"a (`nested`) b\|c")
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  const [authored,generated]=all(doc(),'table');
                  assert.equal(all(authored,'em')[0].textContent,'20');
                  assert.equal(all(authored,'a')[0].textContent,'Example');
                  const m=report.measurements[0];
                  assert.deepEqual(all(generated,'td').map(n=>n.textContent),[
                    m.metric,m.value+' '+m.unit,m.sample,m.topic+' ('+m.checkpoint_id+')',
                    m.reference+' ('+m.locator+') · '+m.revision,
                  ]);
                  assert.equal(all(generated,'button').length,0);
                  const sources=all(doc(),'ol').at(-1);
                  assert.equal(sources.textContent,m.reference+' — '+m.locator+' · '+m.revision);
                  assert.equal(all(sources,'code')[0].textContent,m.reference);
                  await button('Копировать').dispatchAsync('click');
                  assert.equal(copied,text);
                """)

    def test_a_table_in_the_summary_is_not_a_measurement_section(self):
        report = self.report("en", measured=False)
        storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
          text=report.markdown;
          await RichiStorage.activate(route);
          const [authored]=all(doc(),'table');
          assert.equal(all(authored,'em')[0].textContent,'20');
          assert.equal(all(authored,'a')[0].textContent,'Example');
          assert.ok(all(doc(),'ol').at(-1).textContent.includes('pkg/__init__.py:44'));
        """)

    def test_field_labels_do_not_become_table_headers_or_swallow_other_blocks(self):
        for language in ("ru", "en"):
            with self.subTest(language=language):
                report = self.report(language, why="| Metric | Value |\n|---|---|\n| p95 | 1 |",
                                     revisit_when="Metric | Value\n---|---\np99 | 2\n\n> Review results")
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  const tables=all(doc(),'table');
                  assert.equal(tables.length,4);
                  for(const [index,name] of [[1,'p95'],[2,'p99']]){
                    assert.deepEqual(all(tables[index],'th').map(n=>n.textContent),['Metric','Value']);
                    assert.equal(all(tables[index],'td')[0].textContent,name);
                  }
                  assert.equal(all(doc(),'pre').length,0);
                  assert.equal(all(doc(),'blockquote')[0].textContent,'Review results');
                """)

    def test_later_outcome_keeps_code_literal_in_the_card_and_the_export(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        sql = "~~~sql\n-- [sample](https://example.test/)\n~~~"
        fixture.put([points.point("a1"), points.point("a2", base="a1", status="done", reopen_reason=sql)])
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                self.assertIn(sql.replace("\n", " "), report["markdown"])
                data = "const report=" + json.dumps(report) + ";"
                tracker.TrackerMarkdownTests().run_reader(data + r"""
                  const view=reportPreview(report,'search');
                  assert.deepEqual(find(view,'PRE').map(text),['-- [sample](https://example.test/)']);
                  assert.equal(find(view,'A').length,0);
                """)
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.equal(all(doc(),'a').length,0);
                  assert.ok(doc().textContent.includes('-- [sample](https://example.test/)'));
                """)

    def test_incomplete_or_edited_report_sections_follow_normal_markdown_rules(self):
        report = self.report("en")
        storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
          const raw=report.markdown;
          for (text of [raw.replace('in project','in team'), raw+'\nAuthor notes',
                        raw.replace('1. ``results','1. `results'), raw.replace('batch-size (`a1`)','other')]) {
            await RichiStorage.activate(route);
            assert.equal(all(all(doc(),'table').at(-1),'em')[0].textContent,'2');
          }
        """)

    def test_code_after_a_generated_label_stays_in_its_fence_including_recaps(self):
        query = "SELECT * FROM t; -- [sample](ra:sample)"
        for language in ("ru", "en"):
            with self.subTest(language=language):
                report = self.report(language, why=f"~~~sql\n{query}\n~~~\nExplanation.",
                                     revisit_when=f"~~~sql\n{query}\n~~~")
                self.assertIn("** ~~~sql", report["markdown"])
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'pre').map(n=>n.textContent),
                    Array(2).fill('SELECT * FROM t; -- [sample](ra:sample)'));
                  assert.ok(doc().textContent.includes('Explanation.'));
                  assert.equal(all(doc(),'button').length,0);
                  assert.equal(all(doc(),'table').length,2);
                  await button('Копировать').dispatchAsync('click');
                  assert.equal(copied,text);
                """)
