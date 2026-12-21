"""Read published checkpoint reports as standalone Markdown files in Storage."""

import json
from contextlib import closing
from itertools import product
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

    def test_metadata_is_literal_across_current_historical_and_open_sections(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fields = dict(topic="Модуль /tmp/__bench__ | [topic](https://example.test/)",
                      stage="trial/__test__", by="owner/__foo__")
        query = "~~~sql\nSELECT '~~~' -- [sample](https://example.test/)\n~~~"
        fixture.put([points.point("a1", **fields, why=query),
                     points.point("a2", **fields, base="a1", status="done", reopen_reason=query,
                                  summary="**Result** [authored](https://example.test/)")])
        for language in ("ru", "en"):
            with self.subTest(language=language):
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  const p=report.active_decisions[0];
                  for(const [field,count] of [[p.topic,3],[p.by,2],[p.stage,2]]){
                    assert.equal(doc().textContent.split(field).length-1,count,field);
                  }
                  assert.deepEqual(all(doc(),'a').map(n=>n.textContent),['authored']);
                  assert.ok(all(doc(),'strong').some(n=>n.textContent==='Result'));
                  await button('Копировать').dispatchAsync('click');
                  assert.equal(copied,text);
                """)

    def test_an_unclosed_summary_cannot_hide_report_fields_or_cut_a_closed_example(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = dict(reference="trial.csv", locator="row 7", measurements=[
            dict(metric="volume", value="1920*1080*3", unit="B", sample="10*20*30")])
        example = ("~~~~md\n\n- **Why:** [example](https://example.test/)\n"
                   "- **Author & stage:** fake · test\n- **Sources:** `trial.csv`\n\n"
                   "### Topic (`accepted`, `abc`)\n\n~~~sql\nSELECT 2\n~~~\n~~~~")
        fixture.put(points.point("a1", status="accepted", sources=[source],
                                 why="**Reason**", summary=example + "\n\n~~~sql\nSELECT 1"))
        for language in ("en", "ru"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                data = "const report=" + json.dumps(report) + ";"
                tracker.TrackerMarkdownTests().run_reader(data + r"""
                  const view=reportPreview(report,'search');
                  assert.equal(find(view,'A').length,0);
                  assert.ok(find(view,'STRONG').some(n=>text(n)==='Reason'));
                  assert.equal(find(view,'PRE').length,2);
                  assert.equal(find(view,'PRE').map(text).at(-1),'SELECT 1');
                  assert.equal(find(view,'TABLE').length,1);
                  assert.ok(text(find(view,'OL').at(-1)).includes('trial.csv'));
                """)
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.equal(all(doc(),'a').length,0);
                  assert.ok(all(doc(),'strong').some(n=>n.textContent==='Reason'));
                  assert.equal(all(doc(),'pre').length,2);
                  assert.equal(all(doc(),'pre').at(-1).textContent,'SELECT 1');
                  assert.equal(all(doc(),'table').length,1);
                  assert.ok(all(doc(),'ol').at(-1).textContent.includes('trial.csv'));
                """)

    def test_independent_summaries_and_nested_examples_keep_their_own_boundaries(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.put([points.point("a1", topic="a", status="accepted", summary="~~~sql\r\nSELECT 1", why="**One**"),
                     points.point("b1", topic="b", status="done", summary="~~~sql\nSELECT 2\n~~~", why="**Two**"),
                     points.point("c1", topic="c", status="done", summary="- ~~~sql\n  SELECT 3\n  ~~~", why="**Three**")])
        with closing(memory.connect(fixture.store.db, readonly=True)) as conn:
            report = checkpoints.report(conn, fixture.task, "search", language="en", web=True)
        self.assertNotIn("\r", report["preview_markdown"])
        data = "const report=" + json.dumps(report) + ";"
        tracker.TrackerMarkdownTests().run_reader(data + r"""
          const view=reportPreview(report,'search');
          assert.deepEqual(find(view,'PRE').map(text).sort(),['SELECT 1','SELECT 2','SELECT 3']);
          for(const label of ['One','Two','Three']) assert.ok(find(view,'STRONG').map(text).includes(label));
        """)
        storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
          text=report.markdown;
          await RichiStorage.activate(route);
          assert.deepEqual(all(doc(),'pre').map(n=>n.textContent).sort(),['SELECT 1','SELECT 2','SELECT 3']);
          for(const label of ['One','Two','Three']) assert.ok(all(doc(),'strong').some(n=>n.textContent===label));
        """)

    def test_incomplete_first_summary_stops_before_plain_text_or_another_fence(self):
        examples = [
            ("**Next**", []), ("~~~\nSELECT 2\n~~~", ["SELECT 2"]),
            ("- ~~~\n  SELECT 2\n  ~~~", ["SELECT 2"]), ("~~~\nSELECT 2", ["SELECT 2"]),
            ("~~~", [""]), ("Notes\n\n~~~", [""]), ("~~~\n\nSELECT [sample](ra:x)", ["\nSELECT [sample](ra:x)"]),
            ("Notes\n\n~~~\n\n\nSELECT 2", ["\n\nSELECT 2"]),
            ("Notes\n~~~\n\nSELECT 2", ["\nSELECT 2"]),
        ]
        for other, expected in examples:
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            fixture.put([points.point("a1", topic="a", status="accepted", summary=other,
                                      why="**One**\n\n~~~sql\nSELECT 3\n~~~"),
                         points.point("b1", topic="b", status="done", summary="~~~sql\nSELECT 1", why="**Two**")])
            for language in ("ru", "en"):
                with self.subTest(other=other, language=language):
                    report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                    self.assertEqual(report["active_decisions"][0]["id"], "b1")
                    data = "const report=" + json.dumps(report) + ", expected=" + json.dumps(expected) + ";"
                    storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      assert.equal(all(doc(),'h3').length,2);
                      assert.equal(all(doc(),'button').length,0);
                      const code=all(doc(),'pre').map(n=>n.textContent);
                      assert.deepEqual(code,['SELECT 1',...expected,'SELECT 3']);
                      for(const label of ['One','Two']) assert.ok(all(doc(),'strong').some(n=>n.textContent===label));
                    """)

    def test_recheck_reasons_keep_the_replaced_id_in_both_lists(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        old_id = "lib/__init__.py"
        fixture.put([points.point(old_id, topic="dep", status="accepted"),
                     points.point("b1", topic="consumer", status="accepted", depends_on=[old_id],
                                  summary="Count backticks (`).", revisit_when="Count again (`)."),
                     points.point("a2", topic="dep", status="accepted", base=old_id)])
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                reason = "checkpoint_replaced:" + old_id
                self.assertEqual(report["markdown"].count(reason), 2)
                data = "const report=" + json.dumps(report) + ",reason=" + json.dumps(reason) + ";"
                tracker.TrackerMarkdownTests().run_reader(data + r"""
                  assert.equal(text(reportPreview(report,'search')).split(reason).length-1,2);
                """)
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.equal(doc().textContent.split(reason).length-1,2);
                """)

    def test_incomplete_dependency_check_preserves_the_following_ids(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        ids = ["lib/__test__/" + str(i) for i in range(9)]
        fixture.put([points.point(key, topic=key, status="invalid") for key in ids] +
                    [points.point("head", topic="consumer", status="accepted", depends_on=ids)])
        report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", "en")
        reasons = report["flagged_decisions"][0]["recheck_reasons"]
        self.assertEqual(reasons[0], "dependency_check_incomplete")
        storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
          text=report.markdown;
          await RichiStorage.activate(route);
          for(const reason of report.flagged_decisions[0].recheck_reasons){
            assert.equal(doc().textContent.split(reason).length-1,2);
          }
        """)

    def test_quoted_report_with_a_real_source_stays_inside_fences_across_topics(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        sample = ("- **Why:** [example](https://example.test/)\n"
                  "- **Author & stage:** fake · test\n- **Sources:** `trial.csv`\n\n")
        sections = ["## Sources\n\n1. `trial.csv`", "### Topic (`accepted`, `abc`)\n\nA paragraph"]
        bodies = ["Example\n\n" + sample + section for section in sections]
        fixture.put([points.point("a" + str(i), topic=str(i), status="accepted", summary="~~~~md\n" + body + "\n~~~~")
                     for i, body in enumerate(bodies)])
        report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", "en")
        storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report)
                                                         + ",expected=" + json.dumps(bodies) + ";" + r"""
          text=report.markdown;
          await RichiStorage.activate(route);
          assert.deepEqual(all(doc(),'pre').map(n=>n.textContent).sort(),expected.sort());
          assert.equal(all(doc(),'a').length,0);
          assert.equal(all(doc(),'h3').length,2);
        """)

    def test_quoted_fields_stay_in_code_with_following_prose_and_inactive_topics(self):
        for language in ("en", "ru"):
            why, author, sources = (("Why", "Author & stage", "Sources") if language == "en" else
                                    ("Основание", "Автор и этап", "Источники"))
            example = (f"Example\n\n- **{why}:** [example](https://example.test/)\n"
                       f"- **{author}:** fake · test\n- **{sources}:** `trial.csv`\n\n"
                       "### Topic (`accepted`, `abc`)\n\nA paragraph")
            for status, after in (("done", "\n\nNext step."), ("rejected", ""), ("in_progress", "\n\nNext step.")):
                with self.subTest(language=language, status=status):
                    fixture = points.CheckpointTests()
                    self.addCleanup(fixture.doCleanups)
                    fixture.setUp()
                    fixture.put([points.point("a0", topic="a", status="rejected"),
                                 points.point("a1", topic="a", base="a0", status=status),
                                 points.point("b1", topic="b", status="accepted",
                                              summary="~~~~md\n" + example + "\n~~~~" + after)])
                    report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                    data = "const report=" + json.dumps(report) + ", expected=" + json.dumps(example) + ";"
                    storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      assert.deepEqual(all(doc(),'pre').map(n=>n.textContent),[expected]);
                      assert.equal(all(doc(),'a').length,0);
                      assert.equal(all(doc(),'h3').length,report.active_decisions.length);
                      if(text.includes("Next step.")) assert.ok(all(doc(),'p').some(n=>n.textContent==="Next step."));
                      await button("Копировать").dispatchAsync("click");
                      assert.equal(copied,text);
                    """)

    def test_quoted_fields_and_unfinished_blocks_in_the_same_report(self):
        sample = ("Example\n\n- **Why:** [example](https://example.test/)\n"
                  "- **Author & stage:** fake · test\n- **Sources:** `trial.csv`\n\n"
                  "### Topic (`accepted`, `abc`)\n\nA paragraph")
        variants = product(("~~~", "~~~~", "```"), ("md", "text", ""), (True, False), (True, False))
        for fence, lang, first, recap in variants:
            with self.subTest(fence=fence, language=lang, quote_first=first, recap=recap):
                quoted = fence + lang + "\n" + sample + "\n" + fence + "\n\nExplanation"
                fixture = points.CheckpointTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                examples = ["~~~sql\nSELECT 1", "Notes\n~~~\n\nSELECT [code](ra:x)"]
                examples.insert(0 if first else 2, quoted)
                rows = [points.point("a" + str(i), topic=str(i), status="accepted", summary=body)
                        for i, body in enumerate(reversed(examples))]
                if not recap:
                    for row in rows:
                        row.pop("revisit_when")
                fixture.put(rows)
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", "en")
                self.assertEqual([p["summary"] for p in report["active_decisions"]], examples)
                data = "const report=" + json.dumps(report) + ", sample=" + json.dumps(sample) + ";"
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'pre').map(n=>n.textContent).sort(),
                                   ['SELECT 1','\nSELECT [code](ra:x)',sample].sort());
                  assert.equal(all(doc(),'h3').length,3);
                  assert.equal(all(doc(),'a').length+all(doc(),'button').length,0);
                  assert.ok(all(doc(),'p').some(n=>n.textContent==="Explanation"));
                """)

    def test_rejected_topics_in_a_quoted_report_do_not_change_outer_decisions(self):
        for language in ("ru", "en"):
            with self.subTest(language=language):
                previous = points.CheckpointTests()
                self.addCleanup(previous.doCleanups)
                previous.setUp()
                previous.put(points.point("old", status="rejected"))
                old = previous.cli("checkpoint", "report", previous.task, "--project", "search", "--language", language)
                quoted = old["markdown"].rstrip()
                fixture = points.CheckpointTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                fixture.put([points.point("a1", topic="Previous", status="accepted",
                                          summary="~~~~md\n" + quoted + "\n~~~~\n\nSee above."),
                             points.point("b1", topic="Fresh", status="done", summary="~~~sql\n\nSELECT 2",
                                          why="**Reason**")])
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                data = "const report=" + json.dumps(report) + ", expected=" + json.dumps(quoted) + ";"
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'pre').map(n=>n.textContent),['\nSELECT 2',expected]);
                  assert.equal(all(doc(),'h3').length,2);
                  assert.ok(all(doc(),'strong').some(n=>n.textContent==='Reason'));
                  assert.ok(all(doc(),'p').some(n=>n.textContent==='See above.'));
                """)

    def test_complete_quoted_report_has_its_own_topics_after_an_unfinished_example(self):
        for language, marker, recap in product(("ru", "en"), ("~~~~", "~~~~md", "```text"), (True, False)):
            with self.subTest(language=language, marker=marker, recap=recap):
                previous = points.CheckpointTests()
                self.addCleanup(previous.doCleanups)
                previous.setUp()
                previous.put([points.point("drop", topic="Dropped"),
                              points.point("keep", topic="Kept", status="accepted", summary="[Sample](ra:x)"),
                              points.point("extra", topic="Extra", status="done")])
                old = previous.cli("checkpoint", "report", previous.task, "--project", "search", "--language", language)
                quoted = old["markdown"].rstrip()
                fixture = points.CheckpointTests()
                self.addCleanup(fixture.doCleanups)
                fixture.setUp()
                fence = marker[0] * (4 if marker.startswith("~") else 3)
                rows = [points.point("a1", topic="Previous", status="accepted",
                                     summary=marker + "\n" + quoted + "\n" + fence + "\n\nSee above."),
                        points.point("b1", topic="Fresh", status="done", summary="~~~sql\nSELECT 1", why="**Reason**")]
                if not recap:
                    for row in rows:
                        row.pop("revisit_when")
                fixture.put(rows)
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                data = "const report=" + json.dumps(report) + ", expected=" + json.dumps(quoted) + ";"
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'pre').map(n=>n.textContent),['SELECT 1',expected]);
                  assert.deepEqual(all(doc(),'h3').map(n=>n.textContent.split(' ')[0]),['Fresh','Previous']);
                  assert.equal(all(doc(),'button').length,0);
                  assert.ok(all(doc(),'strong').some(n=>n.textContent==='Reason'));
                  assert.ok(all(doc(),'p').some(n=>n.textContent==='See above.'));
                """)

    def test_inline_delimiters_in_open_steps_cannot_change_source_paths(self):
        for field in ("summary", "why"):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            fields = {field: "Read `a — b` · Count backticks (`)."}
            fixture.put(points.point("step", status="proposed", sources=[dict(reference="pkg/__init__.py")],
                                     by="user/__owner__ — QA", stage="Check src/__init__.py — QA · run 2", **fields))
            for language in ("ru", "en"):
                with self.subTest(field=field, language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                    report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                    data = "const report=" + json.dumps(report) + ";"
                    tracker.TrackerMarkdownTests().run_reader(data + r"""
                      const view=reportPreview(report,'search');
                      const codes=find(view,'CODE').map(text);
                      assert.equal(codes.filter(t=>t==='pkg/__init__.py').length,2);
                      assert.ok(codes.includes('a — b'));
                      assert.ok(text(view).includes('user/__owner__'));
                      assert.ok(text(view).includes('Count backticks (`).'));
                    """)
                    storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      const codes=all(doc(),'code').map(n=>n.textContent);
                      assert.equal(codes.filter(t=>t==='pkg/__init__.py').length,2);
                      assert.ok(codes.includes('a — b'));
                      assert.ok(doc().textContent.includes('user/__owner__ — QA · Check src/__init__.py — QA · run 2'));
                      assert.ok(doc().textContent.includes('Count backticks (`).'));
                      await button("Копировать").dispatchAsync("click");
                      assert.equal(copied,text);
                    """)

    def test_rejected_conditions_are_independent_of_inline_code_in_the_explanation(self):
        for field in ("summary", "why"):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            fields = {field: "Read `a — b` · Count backticks (`)."}
            conditions = {"module": "pkg/__init__.py", "note": "a — `x` · b"}
            fixture.put(points.point("step", status="rejected", conditions=conditions, **fields))
            for language in ("ru", "en"):
                with self.subTest(field=field, language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                    report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                    data = "const report=" + json.dumps(report) + ";"
                    check = r"""
                      for(const value of ['a — b','module=pkg/__init__.py','note=a — `x` · b']){
                        assert.ok(codes.includes(value),JSON.stringify(codes));
                      }
                    """
                    tracker.TrackerMarkdownTests().run_reader(data + r"""
                      const codes=find(reportPreview(report,'search'),'CODE').map(text);
                    """ + check)
                    storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      const codes=all(doc(),'code').map(n=>n.textContent);
                    """ + check)

    def test_open_steps_keep_code_literal_after_citations_and_dashes_in_stage_names(self):
        query = "SELECT '__init__', '[ref](https://example.test/)', '[source](ra:x)';"
        for field, status in (("next_step", "in_progress"), ("revisit_when", "proposed")):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            rows = []
            for i, block in enumerate(("Run the query:\n\n    " + query, "~~~sql\n" + query + "\n~~~")):
                fields = dict(next_step="**Next**", revisit_when="[Details](https://example.test/details)")
                fields[field] = block
                rows.append(points.point("step" + str(i), topic="Topic " + str(i), status=status,
                                         stage="Check — src/__init__.py", by="user/__owner__",
                                         sources=[dict(reference="pkg/__init__.py", locator="lines 2 — 3")],
                                         conditions={"x": "a — b"} if i else {}, **fields))
            fixture.put(rows)
            for language in ("ru", "en"):
                with self.subTest(field=field, language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                    report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                    data = "const report=" + json.dumps(report) + ",query=" + json.dumps(query) + ";"
                    tracker.TrackerMarkdownTests().run_reader(data + r"""
                      const view=reportPreview(report,'search');
                      assert.deepEqual(find(view,'PRE').map(text),[query,query]);
                      assert.ok(text(view).includes('Check — src/__init__.py'));
                    """)
                    storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      assert.equal(doc().textContent.split(query).length-1,2);
                      assert.equal(all(doc(),'button').length,0);
                      for(const value of ['Check — src/__init__.py','user/__owner__']){
                        assert.equal(doc().textContent.split(value).length-1,2);
                      }
                      const hasNext=report.open_items[0].next_step==='**Next**';
                      assert.equal(all(doc(),'strong').filter(n=>n.textContent==='Next').length,hasNext?2:0);
                      assert.deepEqual(all(doc(),'a').map(n=>n.textContent),hasNext?[]:['Details','Details']);
                      await button("Копировать").dispatchAsync("click");
                      assert.equal(copied,text);
                    """)

    def test_repeated_separators_in_authors_and_stages_do_not_hide_identifiers(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        rows = [("team/__owner__ — QA", "Check — src/__init__.py"),
                ("team/__owner__", "Check src/__init__.py — QA · run 2"),
                ("[demo](ra:x) — QA · A", "Check src/__init__.py — QA · run 2")]
        fixture.put([points.point("run" + str(i), by=by, stage=stage, topic=str(i), status="in_progress",
                                  summary="**Result** `a — b`", why="[Reason](https://example.test/) `x — y`",
                                  next_step="~~~sql\nSELECT '[ref](ra:x)';\n~~~")
                     for i, (by, stage) in enumerate(rows)])
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                data = "const report=" + json.dumps(report) + ";"
                tracker.TrackerMarkdownTests().run_reader(data + r"""
                  const view=reportPreview(report,'search');
                  for(const row of report.open_items) assert.ok(text(view).includes(row.by+' · '+row.stage));
                  assert.deepEqual(find(view,'A').map(text),Array(3).fill('Reason'));
                """)
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  for(const row of report.open_items) assert.ok(doc().textContent.includes(row.by+' · '+row.stage));
                  assert.deepEqual(all(doc(),'a').map(n=>n.textContent),Array(3).fill('Reason'));
                  assert.equal(all(doc(),'button').length,0);
                  assert.equal(all(doc(),'strong').filter(n=>n.textContent==='Result').length,3);
                  for(const span of ['a — b','x — y']){
                    assert.equal(all(doc(),'code').filter(n=>n.textContent===span).length,3);
                  }
                  await button("Копировать").dispatchAsync("click");
                  assert.equal(copied,text);
                """)

    def test_stage_names_in_history_are_not_block_markers(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        stages = [">100ms cohort", "2) baseline", "+ staging", "- stage"]
        fixture.put([points.point("a" + str(i), topic=str(i), stage=stage) for i, stage in enumerate(stages)])
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                data = "const report=" + json.dumps(report) + ",stages=" + json.dumps(stages) + ";"
                tracker.TrackerMarkdownTests().run_reader(data + r"""
                  const view=reportPreview(report,'search');
                  for(const stage of stages) assert.ok(find(view,'CODE').map(text).includes(stage));
                  assert.equal(find(view,'BLOCKQUOTE').length,0);
                """)
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  for(const stage of stages) assert.ok(all(doc(),'code').some(n=>n.textContent===stage));
                  assert.equal(all(doc(),'blockquote').length,0);
                """)

    def test_followup_labels_inside_sql_leave_example_links_literal(self):
        for language, label in (("ru", "пересмотреть при"), ("en", "reconsider when")):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            query = f"SELECT ' — {label}: test' FROM [sample](https://example.test/)"
            rows = []
            examples = [f"{marker}sql\n{query}\n{marker}" for marker in ("~~~", "```")]
            examples.extend(["Plan\n\n    " + query, "Plan\n\n\t" + query.replace("'", '"')])
            for i, block in enumerate(examples):
                step = points.point(f"solo{i}", status="in_progress", topic=f"solo{i}", next_step=block)
                del step["revisit_when"]
                rows.extend([step, points.point(f"both{i}", status="in_progress", topic=f"both{i}",
                                                next_step=block, revisit_when="[Details](https://example.test/when)")])
            inline = points.point("inline", topic="inline", status="in_progress", next_step=f"`{query}`",
                                  why="`[sample](https://example.test/)     SQL`")
            del inline["revisit_when"]
            fixture.put(rows + [inline])
            with self.subTest(language=language):
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'a').map(n=>n.textContent),Array(4).fill('Details'));
                  assert.equal(all(doc(),'code').filter(n=>n.textContent.includes('[sample](https://example.test/)')).length,10);
                """)

    def test_recheck_labels_in_code_do_not_hide_prose_or_a_real_recheck(self):
        for language, label in (("ru", "перепроверить"), ("en", "recheck")):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            old_id = "lib/__old__.py"
            rows = [points.point(old_id, topic="dep", status="accepted")]
            for i, value in enumerate(("https://example.test/", "entry_changed:x")):
                query = f"SELECT ' — {label}: {value}';"
                for block, tag in ((f"~~~sql\n{query}\n~~~", "block"), (f"`{query}`", "inline")):
                    key = f"{tag}{i}"
                    rows.append(points.point(key, topic=key, status="in_progress", depends_on=[old_id] if i else [],
                                             next_step=block + "\n[Plan](https://example.test/plan)",
                                             revisit_when="[Details](https://example.test/details)"))
            fixture.put(rows + [points.point("new", base=old_id, topic="dep", status="accepted")])
            with self.subTest(language=language):
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'a').map(n=>n.textContent),Array(4).fill(['Plan','Details']).flat());
                  const reason='checkpoint_replaced:lib/__old__.py';
                  assert.equal(doc().textContent.split(reason).length,text.split(reason).length);
                """)

    def test_indents_inside_closed_sql_fences_do_not_hide_following_links(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        rows = []
        for i, (status, marker, indent) in enumerate(product(("in_progress", "rejected"), ("~~~", "```"), ("    ", "\t"))):
            block = f"{marker}sql\n{indent}SELECT ' — value: [sample](ra:x)';\n{marker}"
            why = f"{block}\n\n[Plan](https://example.test/)\n\n{indent}SELECT '[trailing](ra:y)';"
            rows.append(points.point(f"sql{i}", topic=f"sql{i}", status=status, why=why))
        fixture.put(rows)
        for language in ("ru", "en"):
            with self.subTest(language=language):
                report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'a').map(n=>n.textContent),Array(8).fill('Plan'));
                  assert.equal(all(doc(),'button').length,0);
                  for(const value of ['[sample](ra:x)','[trailing](ra:y)']){
                    assert.equal(doc().textContent.split(value).length-1,8);
                  }
                  await button("Копировать").dispatchAsync("click");
                  assert.equal(copied,text);
                """)

    def test_indented_sql_in_flattened_history_keeps_examples_literal(self):
        for indent in ("    ", "\t"):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            query = "SELECT '[source](ra:sample)';"
            why = "[Docs](https://example.test/)\n\n" + indent + query
            fixture.put([points.point("a1", why=why),
                         points.point("a2", base="a1", status="done", why=why)])
            for language in ("ru", "en"):
                with self.subTest(indent=indent, language=language):
                    report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                    storage.StorageMarkdownTests().run_markdown_viewer("const report=" + json.dumps(report) + ";" + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      assert.equal(all(doc(),'button').length,0);
                      assert.deepEqual(all(doc(),'a').map(n=>n.textContent),['Docs','Docs']);
                      assert.equal(doc().textContent.split('[source](ra:sample)').length-1,2);
                    """)

    def test_sql_in_descriptions_does_not_consume_a_separate_rationale(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        sql = "SELECT '[sample](ra:x)';"
        rows = [points.point("q" + str(i), topic=str(i), status=status, summary=opening + sql,
                             why="**Reason** [Docs](https://example.test/)", conditions=conditions)
                for i, (status, opening, conditions) in enumerate((
                    ("proposed", "Query\n\n    ", {}),
                    ("in_progress", "~~~sql\n", {"mode": "a — b"}),
                    ("rejected", "Query\n\n\t", {}),
                    ("invalid", "Query\n\n    ", {"mode": "a — b"})))]
        # An extra dash can come from the query itself. Its text must not become a link.
        rows.append(points.point("ambiguous", topic="more", status="proposed",
                                 summary="Query\n\n    SELECT a — [sql](ra:x)", why="use caution"))
        fixture.put(rows)
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                data = "const report=" + json.dumps(report) + ";"
                tracker.TrackerMarkdownTests().run_reader(data + r"""
                  const view=reportPreview(report,'search');
                  assert.deepEqual(find(view,'A').map(text),Array(4).fill('Docs'));
                  assert.equal(find(view,'STRONG').filter(n=>text(n)==='Reason').length,4);
                """)
                storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                  text=report.markdown;
                  await RichiStorage.activate(route);
                  assert.deepEqual(all(doc(),'a').map(n=>n.textContent),Array(4).fill('Docs'));
                  assert.equal(all(doc(),'strong').filter(n=>n.textContent==='Reason').length,4);
                  assert.equal(all(doc(),'button').length,0);
                  assert.equal(doc().textContent.split('[sample](ra:x)').length-1,4);
                  assert.ok(doc().textContent.includes('[sql](ra:x)'));
                  await button("Копировать").dispatchAsync("click");
                  assert.equal(copied,text);
                """)

    def test_incomplete_historical_fields_are_isolated_and_flattened_examples_stay_literal(self):
        for marker in ("~~~", "```"):
            fixture = points.CheckpointTests()
            self.addCleanup(fixture.doCleanups)
            fixture.setUp()
            example = f"SELECT '{marker}', ' {marker} ', '[example](https://example.test/)', ' {marker} ', ' {marker}sql ';"
            block = f"{marker}sql\n{example}\n{marker}"
            middle = "[article](https://example.test/article)"
            fixture.put([points.point("a1", topic="closed", why=f"{block}\n{middle}\n{block}"),
                         points.point("b1", topic="incomplete", summary=f"{marker}sql\nSELECT 1",
                                      why="**Reason**\n[author](https://example.test/why)")])
            for language in ("ru", "en"):
                with self.subTest(marker=marker, language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                    report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                    plain = checkpoints.report(conn, fixture.task, "search", language=language)
                    self.assertEqual(report["markdown"], plain["markdown"])
                    data = "const report=" + json.dumps(report) + ";"
                    tracker.TrackerMarkdownTests().run_reader(data + r"""
                      const view=reportPreview(report,'search');
                      assert.ok(find(view,'PRE').map(text).includes('SELECT 1'));
                      assert.ok(find(view,'STRONG').some(n=>text(n)==='Reason'));
                      assert.deepEqual(find(view,'A').map(text).sort(),['article','author']);
                      assert.ok(text(find(view,'OL').at(-1)).includes('trial.csv'));
                    """)
                    storage.StorageMarkdownTests().run_markdown_viewer(data + r"""
                      text=report.markdown;
                      await RichiStorage.activate(route);
                      assert.ok(all(doc(),'strong').some(n=>n.textContent==='Reason'));
                      assert.ok(doc().textContent.includes('[example](https://example.test/)'));
                      assert.deepEqual(all(doc(),'a').map(n=>n.textContent).sort(),['article','author']);
                      assert.ok(all(doc(),'ol').at(-1).textContent.includes('trial.csv'));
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
