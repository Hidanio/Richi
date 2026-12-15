"""Use real checkpoint reports and the two renderers to check literal content."""

from contextlib import closing
import json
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
class MarkdownReaderTests(unittest.TestCase):
    def test_cli_report_matches_the_original_export_and_old_responses_use_the_source(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = dict(reference="trial.csv", locator="row 7", measurements=[
            dict(metric="volume", value="1920*1080*3", unit="B", sample="10*20*30")])
        fixture.put(points.point("a1", status="accepted", summary="**Important**",
                                 why="Keeps exact punctuation.", sources=[source]))
        report = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", "en")
        # A published file and its SHA depend on every byte, including the final LF.
        original = """# Task decision report: Compare

Task `task:compare` in project `search` records 1 topic across 1 checkpoint. The journal has no open topics or changed entry pins. Check file availability with `checkpoint resume`.

## Current decisions by topic

### batch-size (`accepted`, `a1`)

**Important**

- **Why:** Keeps exact punctuation.
- **Author & stage:** owner · trial
- **Conditions:** `rows=50`, `workers=2`
- **Reconsider when:** The worker count changes.
- **Sources:** `trial.csv` · `row 7`

## Consolidated measurements

| Metric | Value | Sample | Topic & checkpoint | Source |
|---|---|---|---|---|
| volume | 1920*1080*3 B | 10*20*30 | batch-size (`a1`) | trial.csv (row 7) |

## Open steps and reconsideration triggers

- **batch-size** (`a1`, `accepted`) — reconsider when: The worker count changes.

## Sources

1. `trial.csv` — row 7
"""
        self.assertEqual(report["markdown"].encode(), original.encode())
        self.assertEqual(set(report), {
            "task", "project", "language", "ready_to_close", "counts", "active_decisions", "flagged_decisions",
            "rejected_and_failed", "rejected_and_failed_omitted", "open_items", "measurements",
            "measurements_omitted", "sources", "sources_omitted", "markdown",
        })
        self.assertEqual(report["measurements"], [dict(source["measurements"][0], topic="batch-size",
                         checkpoint_id="a1", status="accepted", current=True, reference="trial.csv", locator="row 7")])
        tracker.TrackerMarkdownTests().run_reader("const report=" + json.dumps(report) + ";" + r"""
let copied;
const navigator={clipboard:{writeText:async value=>{copied=value}}},setTimeout=fn=>fn();
for(const loaded of [true,false]){
  if(!loaded)delete globalThis.RichiMarkdown;
  const panel=renderCheckpointReportPanel(report,'task:compare','search',node('a'));
  assert.equal(panel.children.find(n=>n.tagName==='PRE').textContent,report.markdown);
  assert.equal(formats(panel).length,0);
  await find(panel,'BUTTON').find(b=>text(b)===t('checkpointCopyMarkdown')).click();
  assert.equal(copied,report.markdown);
}
""")

    def test_underlined_headings_thematic_breaks_and_tabs_in_nested_code(self):
        storage.StorageMarkdownTests().run_markdown_viewer(r"""
text=['Отчёт', '====', '', 'A **result**', '----', '', '2**10**3', '',
      '* bullet', '* * *', '', '___', '', '- ~~~', '  \tindented', '  ~~~'].join('\n');
await RichiStorage.activate(route);
assert.equal(all(doc(),'h1')[0].textContent,'Отчёт');
assert.equal(all(doc(),'h2')[0].textContent,'A result');
assert.deepEqual(all(doc(),'strong').map(n=>n.textContent),['result']);
assert.equal(all(doc(),'hr').length,2);
assert.equal(all(doc(),'code')[0].textContent,'\tindented');
assert.ok(doc().textContent.includes('2**10**3'));
""")

    def test_measurements_are_literal_even_beside_an_identical_authored_table(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.put(points.point("a1", status="accepted", summary=(
            "## Consolidated measurements\n\n"
            "| Metric | Value | Sample | Topic & checkpoint | Source |\n"
            "|---|---|---|---|---|\n| Author | *20* | User | Doc | Example |"
        ), sources=[dict(reference="trial.csv", locator="__row__ 7", measurements=[
            dict(metric="volume", value="1920*1080*3", unit="B", sample="10*20*30"),
            dict(metric="__rows__", value="2", unit="ms", sample="[x](https://example.test/) | `y`"),
        ])]))
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                cli = fixture.cli("checkpoint", "report", fixture.task, "--project", "search", "--language", language)
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                self.assertEqual(cli["markdown"], report["markdown"])
                self.assertNotIn("before_measurements", cli)
                self.assertNotIn("preview_markdown", cli)
                self.assertNotIn("display_source", cli["measurements"][0])
                tracker.TrackerMarkdownTests().run_reader("const report=" + json.dumps(report) + ";" + r"""
let copied;
const navigator={clipboard:{writeText:async value=>{copied=value}}},setTimeout=fn=>fn();
const panel=renderCheckpointReportPanel(report,'task:compare','search',node('a'));
assert.notEqual(report.preview_markdown,report.markdown);
await find(panel,'BUTTON').find(b=>text(b)===t('checkpointCopyMarkdown')).click();
assert.equal(copied,report.markdown);
const [preview]=formats(panel);
const [authored,generated]=find(preview,'TABLE');
assert.deepEqual(find(authored,'EM').map(text),['20']);
assert.equal(find(generated,'A').length,0);
assert.equal(find(generated,'STRONG').length,0);
const cells=find(generated,'TD').map(text);
assert.deepEqual(cells.slice(0,3),['volume','1920*1080*3 B','10*20*30']);
assert.ok(cells[4].includes('trial.csv (__row__ 7)'));
assert.deepEqual(cells.slice(5,8),['__rows__','2 ms','[x](https://example.test/) | `y`']);
assert.equal(find(find(panel,'DETAILS')[0],'PRE')[0].textContent,report.markdown);
assert.ok(find(preview,'H2').some(n=>text(n)===(report.language==='en'?'Sources':'Источники')));
assert.ok(text(find(preview,'OL').at(-1)).includes('__row__ 7'));
""")

    def test_authored_fences_start_on_their_own_line_and_source_paths_remain_literal(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        code = "~~~sql\nSELECT * FROM t; -- [sample](ra:sample)\n~~~"
        fixture.put(points.point("a1", status="accepted", why=code, revisit_when=code,
                                 sources=[dict(reference="trial.csv", locator="src/__init__.py",
                                               revision="fix/__some__/branch")]))
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                plain = checkpoints.report(conn, fixture.task, "search", language=language)
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                self.assertEqual(plain["markdown"], report["markdown"])
                self.assertIn("** ~~~sql", plain["markdown"])
                tracker.TrackerMarkdownTests().run_reader("const report=" + json.dumps(report) + ";" + r"""
const view=reportPreview(report,'search');
assert.equal(find(view,'A').length,0);
const code=find(view,'PRE').map(text);
assert.ok(code.length>=2);
assert.ok(code.every(block=>block==='SELECT * FROM t; -- [sample](ra:sample)'));
const sources=text(find(view,'OL').at(-1));
assert.ok(sources.includes('src/__init__.py')&&sources.includes('fix/__some__/branch'));
""")

    def test_preview_keeps_inline_markdown_within_its_own_field(self):
        fixture = points.CheckpointTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        source = dict(reference="run.csv", measurements=[
            dict(metric="duration", value="1", unit="s", sample="smoke")])
        rows = []
        for status in ("rejected", "in_progress"):
            rows.extend([
                points.point(status + "1", status=status, topic=status + " \U0001f4c2",
                             summary="Match *.sql", why="Skip temp*", sources=[source]),
                points.point(status + "2", status=status, topic=status + " link",
                             summary="A [fallback", why="plan](ra:something)"),
                points.point(status + "3", status=status, topic=status + " formatted",
                             summary="**Complete**", why="[Docs](https://example.test/)"),
            ])
        fixture.put(rows)
        for language in ("ru", "en"):
            with self.subTest(language=language), closing(memory.connect(fixture.store.db, readonly=True)) as conn:
                report = checkpoints.report(conn, fixture.task, "search", language=language, web=True)
                plain = checkpoints.report(conn, fixture.task, "search", language=language)
                self.assertEqual(plain["markdown"], report["markdown"])
                self.assertNotIn("\x00", report["before_measurements"] + report["preview_markdown"])
                tracker.TrackerMarkdownTests().run_reader("const report=" + json.dumps(report) + ";" + r"""
const view=reportPreview(report,'search');
const contents=text(view);
for(const value of ['Match *.sql','Skip temp*','A [fallback','plan](ra:something)']){
  assert.equal(contents.split(value).length-1,2,value);
}
assert.deepEqual(find(view,'A').map(text),['Docs','Docs']);
assert.equal(find(view,'STRONG').filter(n=>text(n)==='Complete').length,2);
assert.ok(!contents.includes('\0'));
""")

    def test_list_code_and_numeric_expressions_in_storage(self):
        storage.StorageMarkdownTests().run_markdown_viewer(r"""
const query='SELECT 10*20*30; [data](data.csv)';
for (const prefix of ['-     ', '1.     ', '-\t  ', '- item\n\n      ', '    ']) {
  text=prefix+query;await RichiStorage.activate(route);
  assert.equal(all(doc(),'button').length,0);
  assert.deepEqual(all(doc(),'code').map(n=>n.textContent),[query]);
}
text='-    10*20*30 and *20*\n\n| factors |\n|---|\n| 1920*1080*3 |';
await RichiStorage.activate(route);
assert.deepEqual(all(doc(),'em').map(n=>n.textContent),['20']);
assert.equal(all(doc(),'li')[0].textContent,'10*20*30 and 20');
assert.equal(all(doc(),'td')[0].textContent,'1920*1080*3');
""")
