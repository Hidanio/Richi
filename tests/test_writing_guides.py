"""Check the installed writing guides, examples and table comparison."""
import ast
from contextlib import closing
from io import StringIO
from itertools import takewhile
from pathlib import Path
import re
import shlex
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import tokenize
import unittest
from urllib.parse import unquote, urlsplit

from markdown_it import MarkdownIt
from mdit_py_plugins.anchors import anchors_plugin

from richi import rules


GUIDES = (
    ("SKILL.md", "technical-docs.md", "Code comments and docstrings"),
    ("SKILL.ru.md", "technical-docs.ru.md", "Комментарии в коде и docstring"),
)
TOPIC = "<!-- topic: code-comments -->"
MARKDOWN = MarkdownIt("commonmark").use(anchors_plugin, max_level=6)


def inline_text(children):
    return "".join(" " if child.type in ("softbreak", "hardbreak") else child.content
                   for child in children if child.type in ("text", "code_inline", "softbreak", "hardbreak"))


def entry_blocks(markdown):
    if markdown.startswith("---\n"):
        _, _, markdown = markdown[4:].partition("\n---\n")
    return MARKDOWN.parse(markdown)


def markdown_links(blocks):
    for block in blocks:
        if block.type != "inline":
            continue
        children = iter(block.children)
        for child in children:
            if child.type == "link_open":
                caption = inline_text(takewhile(lambda token: token.type != "link_close", children))
                yield caption, child.attrGet("href")


def action_links(markdown, label):
    return [href for caption, href in markdown_links(entry_blocks(markdown)) if caption == label]


def linked_pages(blocks):
    targets = (urlsplit(href) for _, href in markdown_links(blocks))
    return {unquote(url.path) for url in targets if not url.scheme and not url.netloc and url.path.endswith(".md")}


def comment_section(markdown, fragment):
    """Resolve the link first, then verify that its destination owns the worked example."""
    blocks = MARKDOWN.parse(markdown)
    anchor = unquote(fragment)
    start = None
    depth = None
    end = len(blocks)
    for index, block in enumerate(blocks):
        if block.type != "heading_open":
            continue
        level = int(block.tag[1:])
        if start is not None and level <= depth:
            end = index
            break
        if block.attrGet("id") == anchor:
            # A heading consists of an opening token, its inline content, and a closing token.
            start, depth = index + 3, level
    if start is None:
        return []
    section = blocks[start:end]
    if section and section[0].type == "html_block" and section[0].content.strip() == TOPIC:
        return section
    return []


def examples(section, language):
    return [block.content for block in section
            if block.type == "fence" and block.info.split()[:1] == [language]]


def public_docstrings(code):
    tree = ast.parse(code)
    # Parsing alone accepts context errors such as a break outside a loop.
    compile(tree, "<guide example>", "exec")
    return [ast.get_docstring(node) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef))]


class WritingGuideTests(unittest.TestCase):
    def test_only_the_action_link_in_rendered_prose_counts(self):
        for _, _, label in GUIDES:
            with self.subTest(label=label):
                action = f"[{label}](guide#topic)"
                other = "[Background](guide#topic)"
                wrong = f"[{label}](guide#overview)"
                self.assertEqual(action_links(f"{other} and {wrong}", label), ["guide#overview"])
                self.assertEqual(action_links(f"> {action} and {other}", label), ["guide#topic"])
                quoted_code = f"> ~~~markdown\n> {action}\n> ~~~"
                self.assertEqual(action_links(quoted_code, label), [])
                self.assertEqual(action_links(f"{quoted_code}\n\n> {action}", label), ["guide#topic"])
                navigation = MARKDOWN.parse("> ~~~md\n> [Example](missing.md)\n> ~~~\n\n> [Guide](real.md)")
                self.assertEqual(linked_pages(navigation), {"real.md"})
                self.assertEqual(linked_pages(MARKDOWN.parse("[Guide][g]\n\n[g]: real.md")), {"real.md"})
                self.assertFalse(linked_pages(MARKDOWN.parse("> ~~~md\n> [Guide](real.md)\n> ~~~")))
                self.assertEqual(action_links(f"`{action}` and !{action}\n\n```md\n{action}\n```", label), [])

    def test_atx_and_setext_headings_share_the_same_anchor_sequence(self):
        for title, slug in (("Code comments and docstrings", "code-comments-and-docstrings"),
                            ("Комментарии в коде и docstring", "комментарии-в-коде-и-docstring")):
            atx = f"## {title}"
            setext = f"{title}\n------"
            for earlier, target in ((atx, setext), (setext, atx)):
                with self.subTest(title=title, target=target):
                    intro = f"# Guide\n\n{earlier}\n\nEarlier section\n"
                    decoy = f"\n````md\n{setext}\n```\n{atx}\n````\n"
                    body = f"\n{target}\n\n{TOPIC}\n\n### Example\n\n~~~sql\nSELECT 1;\n~~~\n"
                    guide = intro + decoy + body + "\nNext section\n============\n\n~~~sql\nSELECT 2;\n~~~"
                    self.assertFalse(comment_section(guide, slug))
                    self.assertFalse(comment_section(guide, "guide"))
                    self.assertFalse(comment_section(guide, "example"))
                    self.assertFalse(comment_section(guide, slug + "-2"))
                    self.assertEqual(examples(comment_section(guide, slug + "-1"), "sql"), ["SELECT 1;\n"])
                    # A thematic break after a blank line gives the paragraph above it no anchor.
                    self.assertTrue(comment_section(f"{title}\n\n---\n" + body + intro, slug))

    def test_markdown_fence_indent_preserves_python_function_indent(self):
        for indent in range(4):
            for _, _, docstring in GUIDES:
                with self.subTest(indent=indent, docstring=docstring):
                    prefix = " " * indent
                    function = f'def read():\n    """{docstring}"""\n    return 1'
                    for code, valid in ((function, True), (function.replace("    return", "  return"), False)):
                        source = "\n".join(prefix + line for line in ["~~~python", *code.splitlines(), "~~~"])
                        block, = examples(MARKDOWN.parse(source), "python")
                        self.assertEqual(block, code + "\n")
                        if valid:
                            self.assertEqual(ast.get_docstring(ast.parse(block).body[0]), docstring)
                        else:
                            with self.assertRaises(IndentationError):
                                ast.parse(block)

    def test_python_examples_compile_without_executing_them(self):
        self.assertIn("Caller contract.", public_docstrings('def read():\n    """Caller contract."""\n    1 / 0'))
        with self.assertRaises(SyntaxError):
            public_docstrings('def read():\n    """Caller contract."""\n    break')

    def test_builtin_writing_guides_are_reachable_in_both_languages(self):
        bundle = Path(rules.writing_context(rules.BUILTIN_WRITING)["path"]).parent
        topics = ("from-notes", "long-documents", "plans-and-briefs",
                  "experiments", "technical-docs", "evaluating-texts")
        for entry, counterpart, suffix, other_suffix, editing, other_editing in (
            ("SKILL.md", "SKILL.ru.md", ".md", ".ru.md", "english-editing.md", "russian-editing.md"),
            ("SKILL.ru.md", "SKILL.md", ".ru.md", ".md", "russian-editing.md", "english-editing.md"),
        ):
            peers = {topic + suffix: topic + other_suffix for topic in topics}
            peers[editing] = other_editing
            with self.subTest(entry=entry):
                links = linked_pages(entry_blocks((bundle / entry).read_text(encoding="utf-8")))
                self.assertIn(counterpart, links)
                self.assertEqual({name for name in links if name.startswith("references/")},
                                 {"references/" + name for name in peers})
            for name, peer in peers.items():
                with self.subTest(guide=name):
                    guide = MARKDOWN.parse((bundle / "references" / name).read_text(encoding="utf-8"))
                    self.assertEqual((guide[0].type, guide[0].tag), ("heading_open", "h1"))
                    self.assertEqual(guide[3].type, "paragraph_open")
                    self.assertEqual(linked_pages([guide[4]]), {peer}, "The first paragraph links to the other language")
                    body = guide[6:]
                    paragraphs = [body[i + 1].content for i, block in enumerate(body) if block.type == "paragraph_open"]
                    self.assertTrue(any(text[:1].isalpha() and " " in text for text in paragraphs),
                                    "The guide must include a paragraph of writing advice")
                    self.assertLessEqual(linked_pages(body), set(peers))

    def test_comment_links_reach_the_worked_docstring_example_in_both_languages(self):
        bundle = Path(rules.writing_context(rules.BUILTIN_WRITING)["path"]).parent
        with closing(sqlite3.connect(":memory:")) as example:
            example.execute("CREATE TABLE records (id INTEGER, created_at INTEGER)")
            example.executemany("INSERT INTO records VALUES (?, ?)", [(9, 2), (5, 1), (6, 4), (4, 3), (8, 5)])
            for entry, page, label in GUIDES:
                with self.subTest(entry=entry):
                    links = action_links((bundle / entry).read_text(encoding="utf-8"), label)
                    self.assertEqual(len(links), 1, "The comment action must be a clickable link")
                    page_path, separator, fragment = links[0].partition("#")
                    self.assertEqual((page_path, separator), ("references/" + page, "#"))
                    guide = (bundle / page_path).read_text(encoding="utf-8")
                    section = comment_section(guide, fragment)
                    self.assertTrue(section, "The action must land at the dedicated comment section")
                    queries = examples(section, "sql")
                    self.assertEqual(len(queries), 1, "The worked example must identify its query")
                    query = queries[0]
                    parameter = re.search(r":(\w+)", query)
                    self.assertIsNotNone(parameter, "The example must take a cursor parameter")
                    python = examples(section, "python")
                    self.assertTrue(any(token.type == tokenize.COMMENT
                                        for code in python for token in tokenize.generate_tokens(StringIO(code).readline)),
                                    "Show a Python code comment in the dedicated section")
                    docstrings = [doc for code in python for doc in public_docstrings(code)]
                    self.assertTrue(any(parameter[1] in re.findall(r"\w+", doc or "") for doc in docstrings),
                                    "Show the caller-facing docstring with the exact parameter name")
                    for after_id, expected in ((5, [6, 8, 9]), (8, [9])):
                        ids = [row[0] for row in example.execute(query, {parameter[1]: after_id})]
                        self.assertEqual(ids, expected, "The boundary is exclusive and IDs are in ascending order")


TABLE_SOURCE = """| Group | Window | p99 (ms) | Failures |
|---|---|---:|---:|
| All | AM | 91 | 3 / 640 |
| All | PM | 74 | 0 / 640 |
| No attachments | AM | 39 | 0 / 510 |
"""


class WritingTableComparisonTests(unittest.TestCase):
    def compare(self, edited, *columns, source=TABLE_SOURCE):
        skill = Path(rules.writing_context(rules.BUILTIN_WRITING)["path"]).parent
        with TemporaryDirectory() as directory:
            original = Path(directory) / "before.md"
            revised = Path(directory) / "after.md"
            original.write_text(source, encoding="utf-8")
            revised.write_text(edited, encoding="utf-8")
            return subprocess.run(
                [sys.executable, str(skill / "scripts" / "compare_tables.py"), str(original), str(revised),
                 *(columns or ("--key", "Group", "--key", "Window", "--value", "p99 (ms)", "--value", "Failures"))],
                capture_output=True, text=True, check=False,
            )

    def test_swapped_values_and_changed_denominator_name_the_affected_rows(self):
        revised = TABLE_SOURCE.replace("91 | 3 / 640", "39 | 3 / 510").replace("39 | 0 / 510", "91 | 0 / 510")
        result = self.compare(revised)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "Group='All', Window='AM', p99 (ms): '91' -> '39'",
            "Group='All', Window='AM', Failures: '3 / 640' -> '3 / 510'",
            "Group='No attachments', Window='AM', p99 (ms): '39' -> '91'",
        ])

    def test_reordered_rows_and_columns_match(self):
        revised = ("Failures | Window | p99 (ms) | Group\n:---: | --- | ---: | :---\n"
                   "0 / 510 | AM | 39 | No attachments\n0 / 640 | PM | 74 | All\n3 / 640 | AM | 91 | All\n")
        result = self.compare(revised)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Matched 3 rows", result.stdout)

    def test_both_guides_link_to_the_packaged_script_and_give_a_working_command(self):
        skill = Path(rules.writing_context(rules.BUILTIN_WRITING)["path"]).parent
        for guide, group, window, unit in [
            ("long-documents.md", "Group", "Window", " (ms)"),
            ("long-documents.ru.md", "Группа", "Окно", ", мс"),
        ]:
            with self.subTest(guide=guide):
                page = skill / "references" / guide
                blocks = MARKDOWN.parse(page.read_text(encoding="utf-8"))
                script, = [href for _, href in markdown_links(blocks) if href.endswith("compare_tables.py")]
                command, = [shlex.split(code) for code in examples(blocks, "sh") if "compare_tables.py" in code]
                self.assertEqual((page.parent / script).resolve(), (skill / command[1]).resolve())
                self.assertEqual(command[:4], ["python3", "scripts/compare_tables.py", "before.md", "after.md"])
                header = f"| {group} | {window} | p95{unit} | p99{unit} |"
                table = header + "\n|---|---|---|---|\n| X | AM | 21 | 45 |\n"
                result = self.compare(table, *command[4:], source=table)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_removed_and_added_populations_are_visible(self):
        result = self.compare(TABLE_SOURCE.replace("No attachments", "With attachments"))
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("Group='No attachments', Window='AM': row removed", result.stdout)
        self.assertIn("Group='With attachments', Window='AM': row added", result.stdout)

    def test_ambiguous_keys_changed_units_and_unsupported_input_cannot_pass(self):
        for revised, reason in [
            (TABLE_SOURCE.replace("All | PM", "All | AM"), "repeated row key"),
            (TABLE_SOURCE.replace("p99 (ms)", "p99 (s)"), "missing column"),
            (TABLE_SOURCE.replace(" | Window ", " | Group "), "unique"),
            (TABLE_SOURCE.replace(" | PM ", " |  "), "empty"),
            (TABLE_SOURCE.replace("91 | 3 / 640", "91"), "expected 4 cells"),
            (TABLE_SOURCE.replace("No attachments", r"No\|attachments"), "escaped pipes"),
            (TABLE_SOURCE + TABLE_SOURCE, "one table per file"),
        ]:
            with self.subTest(reason=reason):
                result = self.compare(revised)
                self.assertEqual(result.returncode, 2, result.stdout)
                self.assertIn(reason, result.stderr)
                self.assertEqual(result.stdout, "")
