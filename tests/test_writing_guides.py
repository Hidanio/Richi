"""Check the comment action and its runnable examples in the installed EN/RU guides."""
import ast
from contextlib import closing
from itertools import takewhile
from pathlib import Path
import re
import sqlite3
import unittest
from urllib.parse import unquote

from github_slugger import GithubSlugger
from markdown_it import MarkdownIt

from richi import rules


GUIDES = (
    ("SKILL.md", "technical-docs.md", "Code comments and docstrings"),
    ("SKILL.ru.md", "technical-docs.ru.md", "Комментарии в коде и docstring"),
)
TOPIC = "<!-- topic: code-comments -->"
MARKDOWN = MarkdownIt("commonmark")


def inline_text(children):
    return "".join(" " if child.type in ("softbreak", "hardbreak") else child.content
                   for child in children if child.type in ("text", "code_inline", "softbreak", "hardbreak"))


def action_links(markdown, label):
    if markdown.startswith("---\n"):
        _, _, markdown = markdown[4:].partition("\n---\n")
    links = []
    for block in MARKDOWN.parse(markdown):
        if block.type != "inline":
            continue
        children = iter(block.children)
        for child in children:
            if child.type == "link_open":
                caption = inline_text(takewhile(lambda token: token.type != "link_close", children))
                if caption == label:
                    links.append(child.attrGet("href"))
    return links


def comment_section(markdown, fragment):
    """Resolve the link first, then verify that its destination owns the worked example."""
    blocks = MARKDOWN.parse(markdown)
    slugger = GithubSlugger()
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
        title = inline_text(blocks[index + 1].children)
        if slugger.slug(title) == unquote(fragment):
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
                self.assertEqual(action_links(f"`{action}` and !{action}\n\n```md\n{action}\n```", label), [])

    def test_atx_and_setext_headings_share_the_same_anchor_sequence(self):
        for _, _, title in GUIDES:
            slug = GithubSlugger().slug(title)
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
                    docstrings = [ast.get_docstring(node) for code in examples(section, "python")
                                  for node in ast.walk(ast.parse(code))
                                  if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef))]
                    self.assertTrue(any(parameter[1] in re.findall(r"\w+", doc or "") for doc in docstrings),
                                    "Show the caller-facing docstring with the exact parameter name")
                    for after_id, expected in ((5, [6, 8, 9]), (8, [9])):
                        ids = [row[0] for row in example.execute(query, {parameter[1]: after_id})]
                        self.assertEqual(ids, expected, "The boundary is exclusive and IDs are in ascending order")
