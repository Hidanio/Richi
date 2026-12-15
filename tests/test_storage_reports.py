"""Read published checkpoint reports as standalone Markdown files in Storage."""

import json
import shutil
import unittest

try:
    import test_checkpoints as points
    import test_storage_markdown as storage
except ModuleNotFoundError:
    from tests import test_checkpoints as points, test_storage_markdown as storage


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
