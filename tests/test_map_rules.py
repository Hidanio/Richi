"""The map changes standing rules only from a page opened by richi map; synthetic stores and homes only."""
import ast
from contextlib import closing
import errno
import html
import http.client
from itertools import groupby
import json
import os
from pathlib import Path
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from richi import agent_commands, agents, map_access, memory, private_files, rules, serve, skill_catalog
from richi_launcher import config, workspaces


def write_skill(directory, header):
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(header, encoding="utf-8")


def guide_lines(markdown):
    """Classify lines in these guides as prose, fence delimiters or fenced code."""
    fence = language = None
    for line in markdown.splitlines():
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if marker and fence is None:
            fence, info = marker.groups()
            language = info.strip().lower()
            yield "delimiter", line
        elif marker and marker[1].startswith(fence) and not marker[2].strip():
            fence = language = None
            yield "delimiter", line
        else:
            yield language, line


def routing_links(markdown, label):
    """Read the action link in prose, excluding links displayed as code or images."""
    if markdown.startswith("---\n"):
        _, _, markdown = markdown[4:].partition("\n---\n")
    prose = "\n".join(line if kind is None and not line.startswith(("    ", "\t")) else ""
                      for kind, line in guide_lines(markdown))
    prose = re.sub(r"<!--.*?-->", "", prose, flags=re.DOTALL)
    destinations = []
    for paragraph in re.split(r"\n\s*\n", prose):
        visible = re.sub(r"(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)", " ", paragraph, flags=re.DOTALL)
        destinations.extend(re.findall(r"(?<![!\\])\[" + re.escape(label) + r"\]\(([^\s)]+)\)", visible))
    return destinations


def linked_guide_section(markdown, fragment):
    """Resolve the guides' ATX headings in document order, ignoring headings printed as code."""
    lines = markdown.splitlines()
    anchors = set()
    start = None
    depth = 0
    for index, (kind, line) in enumerate(guide_lines(markdown)):
        heading = re.match(r"^ {0,3}(#{1,6})[ \t]+(.+)$", line) if kind is None else None
        if not heading:
            continue
        level = len(heading[1])
        if start is not None and level <= depth:
            return "\n".join(lines[start:index])
        title = re.sub(r"[ \t]+#+$", "", heading[2].strip())
        slug = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        anchor = slug
        suffix = 0
        while anchor in anchors:
            suffix += 1
            anchor = f"{slug}-{suffix}"
        anchors.add(anchor)
        if anchor == fragment:
            start, depth = index + 1, level
    return "\n".join(lines[start:]) if start is not None else None


def comment_guide_section(markdown, fragment):
    """Identify the topic independently of the link, heading language and heading depth."""
    section = linked_guide_section(markdown, fragment)
    if section is not None and section.lstrip().partition("\n")[0] == "<!-- topic: code-comments -->":
        return section
    return None


class WritingGuideAnchorTests(unittest.TestCase):
    def test_duplicates_use_document_order_and_fenced_headings_never_claim_an_anchor(self):
        guide = ("# Guide\n### Comments\nEarlier section\n"
                 "````python\n```\n## Comments\n````\n"
                 "## Comments\nPublic docstring\n### Example\n"
                 "~~~text\n## Comments\n~~~\nNested advice\n## Next\nOther topic")
        earlier = linked_guide_section(guide, "comments")
        target = linked_guide_section(guide, "comments-1")
        self.assertIn("Earlier section", earlier)
        self.assertNotIn("Public docstring", earlier)
        self.assertIn("Public docstring", target)
        self.assertIn("Nested advice", target)
        self.assertNotIn("Other topic", target)
        self.assertIsNone(linked_guide_section(guide, "comments-2"))

    def test_only_the_dedicated_section_owns_the_comment_examples(self):
        guide = ('# Guide\n## Examples\n### Notes for callers\n\n<!-- topic: code-comments -->\n'
                 '\n#### Worked example\nThe public docstring\n## Next\n')
        self.assertIn("The public docstring", comment_guide_section(guide, "notes-for-callers"))
        for fragment in ("guide", "examples", "worked-example", "missing"):
            with self.subTest(fragment=fragment):
                self.assertIsNone(comment_guide_section(guide, fragment))

    def test_action_link_ignores_code_and_other_links_in_the_same_paragraph(self):
        for label in ("Code comments and docstrings", "Комментарии в коде и docstring"):
            with self.subTest(label=label):
                action = f"[{label}](guide#topic)"
                wrong = f"[{label}](guide#overview)"
                other = "[Background](guide#topic)"
                self.assertEqual(routing_links(f"{other} and {wrong}", label), ["guide#overview"])
                self.assertEqual(routing_links(f"{action} and {other}", label), ["guide#topic"])
                self.assertEqual(routing_links(f"`{action}` and !{action}\n\n~~~md\n{action}\n~~~", label), [])
                self.assertEqual(routing_links(f"See `docstring` and {action}", label), ["guide#topic"])


def clean_environment(test, home):
    patch = mock.patch.dict(os.environ, {"HOME": str(home)})
    patch.start()
    test.addCleanup(patch.stop)
    # Agent settings are the user's: a test must read them only from its disposable home.
    for key in [key for key in os.environ if key.startswith("RICHI_")
                or key in {"CODEX_THREAD_ID", "CLAUDECODE", "CURSOR_AGENT",
                           "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID",
                           "ANTIGRAVITY_APP_DATA_DIR",
                           "CLAUDE_CONFIG_DIR", "CODEX_HOME", "BROWSER", "XDG_CONFIG_HOME"}]:
        del os.environ[key]
    agents.forget_settings()
    test.addCleanup(agents.forget_settings)


class SkillCatalogTests(unittest.TestCase):
    def test_front_matter_reads_a_safe_subset(self):
        folded = "---\nname: pr-description\ndescription: >\n  Writes the title\n  and the body.\nmetadata:\n  author: x\n---\nBody\n"
        self.assertEqual(skill_catalog.front_matter(folded),
                         {"name": "pr-description", "description": "Writes the title and the body."})
        quoted = "---\nname: 'it''s'\ndescription: \"Says \\\"hi\\\"\"\n---\n"
        self.assertEqual(skill_catalog.front_matter(quoted), {"name": "it's", "description": 'Says "hi"'})
        continued = "---\nname: a\ndescription: first line\n  continues here\n---\n"
        self.assertEqual(skill_catalog.front_matter(continued)["description"], "first line continues here")
        literal = "---\ndescription: |\n  one\n  two\n---\n"
        self.assertEqual(skill_catalog.front_matter(literal)["description"], "one\ntwo")
        for text in ("No header", "---\nname: unterminated\n", ""):
            with self.subTest(text=text):
                self.assertEqual(skill_catalog.front_matter(text), {})
        # A comment after a value is not part of it; a "#" inside a word or inside quotes is.
        commented = ("---\nname: review # the name\ndisable-model-invocation: true # user only\n"
                     "description: 'Fixes #1' # why\nlink: a#b\nempty: # nothing\nquoted: \"it \\\\\" # tail\n---\n")
        self.assertEqual(skill_catalog.front_matter(commented),
                         {"name": "review", "disable-model-invocation": "true", "description": "Fixes #1",
                          "link": "a#b", "empty": "", "quoted": "it \\\\"})
        # Only the beginning of a long file is read: what it holds still counts.
        self.assertEqual(skill_catalog.front_matter("---\nname: a\ndisable-model-invocation: true\nnotes: cut he", cut=True),
                         {"name": "a", "disable-model-invocation": "true"})
        # The last line read may be cut in two: half a name, half a character or half a "true".
        for tail in ("name: my-sk", "name: caf\ufffd", "disable-model-invocation: tr"):
            with self.subTest(tail=tail):
                self.assertEqual(skill_catalog.front_matter("---\ndescription: d\n" + tail, cut=True), {"description": "d"})
        # A file that opens with a Markdown rule and runs on has no header, however long it is.
        prose = "---\nSome text, no field.\nname: from-body\ndisable-model-invocation: true\n"
        self.assertEqual((skill_catalog.front_matter(prose, cut=True), skill_catalog.front_matter(prose)), ({}, {}))
        # A value may begin on the line after its key; a nested mapping there is not a value.
        below = ("---\nname: x\ndescription:\n  text on the next line\n  and more\ndisable-model-invocation:\n"
                 "  true\nmetadata:\n  author: y\nlist:\n  - a\n---\n")
        self.assertEqual(skill_catalog.front_matter(below), {"name": "x", "description": "text on the next line and more",
                                                             "disable-model-invocation": "true"})
        # Only a space or a tab before "#" starts a comment; text after a closing quote keeps the value whole.
        spaced = "---\na: n\u00b0\u00a0#12 du ticket\nb: \u4f7f\u7528\u3000#tag\nc: x\t# tab\nd: \"a\" b\n---\n"
        self.assertEqual(skill_catalog.front_matter(spaced), {"a": "n\u00b0\u00a0#12 du ticket", "b": "\u4f7f\u7528\u3000#tag",
                                                              "c": "x", "d": '"a" b'})

    def test_a_skill_only_the_user_invokes_stays_out_however_its_header_is_written(self):
        manual = "disable-model-invocation: true"
        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            home = Path(temporary)
            claude, codex = home / ".claude" / "skills", home / ".agents" / "skills"
            write_skill(claude / "plain-manual", "---\nname: plain-manual\n" + manual + "\n---\n")
            write_skill(claude / "bom-manual", "\ufeff---\nname: bom-manual\n" + manual + "\n---\n")
            write_skill(claude / "comment-manual", "---\nname: comment-manual\n" + manual + " # user only\n---\n")
            # A header longer than what is read of the file.
            write_skill(claude / "long-manual", "---\nname: long-manual\n" + manual + "\nnotes: >\n"
                        + "  note\n" * skill_catalog.MAX_HEADER + "---\n")
            write_skill(claude / "bom-offered", "\ufeff---\nname: bom-offered\ndescription: With a mark\n---\n")
            write_skill(claude / "folder-name", "---\nname: named # not the folder's name\n---\n")
            write_skill(codex / "codex-manual", "---\nname: codex-manual\n---\n")
            (codex / "codex-manual" / "agents").mkdir()
            (codex / "codex-manual" / "agents" / "openai.yaml").write_text(
                "\ufeffpolicy:\n  allow_implicit_invocation: false # the user asks for it\n", encoding="utf-8")
            result = skill_catalog.catalog({}, home)
            self.assertEqual({skill["name"]: skill["description"] for skill in result["skills"]},
                             {"bom-offered": "With a mark", "codex-manual": "", "named": ""})
            codex_manual = next(skill for skill in result["skills"] if skill["name"] == "codex-manual")
            self.assertEqual(codex_manual["agents"], ["cursor"])
            # Nothing beyond the bound is read: a field after it is not seen, the ones before it are.
            write_skill(claude / "late", "---\nname: early\npadding: " + "x" * 100 + "\ndescription: Late\n---\n")
            with mock.patch.object(skill_catalog, "MAX_HEADER", 64):
                bounded = {skill["name"]: skill["description"] for skill in skill_catalog.catalog({}, home)["skills"]}
            self.assertEqual(bounded.get("early"), "")
            self.assertEqual({skill["name"]: skill["description"] for skill in skill_catalog.catalog({}, home)["skills"]}
                             ["early"], "Late")

    def test_a_full_list_is_cut_while_every_agent_is_still_counted(self):
        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            home = Path(temporary)
            for name in ("a1", "a2", "a3", "a4"):
                write_skill(home / ".claude" / "skills" / name, "---\nname: " + name + "\n---\n")
            for name in ("a1", "c1", "c2"):
                write_skill(home / ".agents" / "skills" / name, "---\nname: " + name + "\n---\n")
            full = skill_catalog.catalog({}, home)
            with mock.patch.object(skill_catalog, "MAX_SKILLS", 3):
                cut = skill_catalog.catalog({}, home)
                listed = {agent["id"]: (agent["skills"], [source["skills"] for source in agent["sources"]][0])
                          for agent in agent_commands.listing({}, home)["agents"]}
        totals = {"claude": 4, "codex": 3, "cursor": 6, "antigravity": 0}
        self.assertEqual((len(full["skills"]), full["truncated"], full["totals"]), (6, False, totals))
        self.assertEqual(([skill["name"] for skill in cut["skills"]], cut["truncated"]), (["a1", "a2", "a3"], True))
        # The agent read second is not left with nothing: its skills are counted, and a skill that
        # made the list names every agent that has it.
        self.assertEqual(cut["totals"], totals)
        self.assertEqual(cut["skills"][0]["agents"], ["claude", "codex", "cursor"])
        self.assertEqual(listed, {"claude": (4, 4), "codex": (3, 3), "cursor": (6, 0), "antigravity": (0, 0)})

    def test_a_plugin_manifest_made_to_break_the_parser_is_passed_over(self):
        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            home = Path(temporary)
            rpm = home / agents.CLAUDE_APP / "account-1" / "organization-1" / "rpm"
            for name, manifest in (("deep", "[" * 100000 + "]" * 100000), ("fine", json.dumps({"name": "engineering"})),
                                   ("long", '{"name": "long", "version": ' + "7" * 200 + "}")):
                (rpm / name / ".claude-plugin").mkdir(parents=True)
                (rpm / name / ".claude-plugin" / "plugin.json").write_text(manifest, encoding="utf-8")
                write_skill(rpm / name / "skills" / "review", "---\nname: review\n---\n")
            (rpm / "manifest.json").write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
            # What a plugin's author wrote must not take the lists down.
            result = skill_catalog.catalog({}, home)
            self.assertEqual([skill["name"] for skill in result["skills"]], ["engineering:review"])
            self.assertEqual(agent_commands.listing({}, home)["agents"][0]["skills"], 1)

    def test_versions_count_as_numbers_and_codex_lists_no_plugin_commands(self):
        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            home = Path(temporary)
            cache = home / ".codex" / "plugins" / "cache" / "market" / "tools"
            write_skill(cache / "1.9.0" / "skills" / "old", "---\nname: old\n---\n")
            write_skill(cache / "1.10.0" / "skills" / "new", "---\nname: new\n---\n")
            (cache / "1.10.0" / "commands").mkdir()
            (cache / "1.10.0" / "commands" / "run.md").write_text("---\ndescription: A command\n---\n", encoding="utf-8")
            # Two sources of one agent that give the same skill count it once.
            write_skill(home / ".agents" / "skills" / "twice", "---\nname: twice\n---\n")
            write_skill(home / ".codex" / "skills" / "twice", "---\nname: twice\n---\n")
            result = skill_catalog.catalog({}, home)
        self.assertEqual(sorted(skill["name"] for skill in result["skills"]), ["tools:new", "twice"])
        self.assertEqual(result["totals"]["codex"], 2)

    def test_catalog_merges_agents_and_offers_only_storable_names(self):
        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            root = Path(temporary)
            home, profile = root / "home", root / "claude-profile"
            codex = home / ".agents" / "skills"
            write_skill(home / ".cursor" / "skills" / "native", "---\nname: native\n---\n")
            write_skill(home / ".cursor" / "skills-cursor" / "create-rule", "---\nname: create-rule\n---\n")
            write_skill(profile / "skills" / "pr-description", "---\nname: pr-description\ndescription: Claude copy\n---\n")
            write_skill(codex / "pr-description", "---\nname: pr-description\ndescription: Codex copy\n---\n")
            write_skill(codex / "no-header", "Just instructions\n")
            write_skill(codex / "spaced", "---\nname: two words\n---\n")
            write_skill(codex / "long", "---\nname: long\ndescription: " + "x" * 2000 + "\n---\n")
            (codex / ".hidden").mkdir()
            (codex / "without-skill-file").mkdir()
            result = skill_catalog.catalog({"CLAUDE_CONFIG_DIR": str(profile)}, home)
        self.assertEqual([skill["name"] for skill in result["skills"]],
                         ["long", "native", "no-header", "pr-description", "create-rule"])
        skills = {skill["name"]: skill for skill in result["skills"]}
        self.assertEqual(skills["native"]["agents"], ["cursor"])
        self.assertEqual((skills["create-rule"]["kind"], skills["create-rule"]["agents"]), ("system", ["cursor"]))
        self.assertEqual(skills["pr-description"], {"name": "pr-description", "description": "Claude copy",
                                                    "kind": "skills", "agents": ["claude", "codex", "cursor"]})
        self.assertEqual(skills["no-header"], {"name": "no-header", "description": "", "kind": "skills",
                                               "agents": ["codex", "cursor"]})
        self.assertEqual(len(skills["long"]["description"]), skill_catalog.MAX_DESCRIPTION)
        self.assertEqual([(entry["agent"], entry["kind"], entry["exists"]) for entry in result["roots"]],
                         [("claude", "skills", True), ("claude", "plugins", False), ("claude", "plugins", False),
                          ("codex", "skills", True), ("codex", "skills", False), ("codex", "system", False),
                          ("codex", "plugins", False), ("cursor", "skills", True), ("cursor", "skills", True),
                          ("cursor", "skills", False), ("cursor", "skills", False), ("cursor", "system", True),
                          ("antigravity", "skills", False), ("antigravity", "system", False),
                          ("antigravity", "plugins", False)])
        self.assertFalse(result["truncated"])

    def test_cursor_finds_nested_skills_once_in_its_enabled_user_roots(self):
        with tempfile.TemporaryDirectory(prefix="richi-nested-skills-") as temporary:
            home = Path(temporary)
            shared = home / ".agents" / "skills"
            leaf = shared / "teams" / "shipping" / "release"
            write_skill(leaf, "---\nname: release\n---\n")
            write_skill(shared / "teams" / "manual", "---\ndisable-model-invocation: true\n---\n")
            (shared / "teams" / "loop").symlink_to(shared, target_is_directory=True)
            (shared / "teams-link").symlink_to(shared / "teams", target_is_directory=True)
            write_skill(home / "extra" / "qa" / "triage", "Run triage.\n")
            write_skill(home / "repo" / ".cursor" / "skills" / "private", "Project only.\n")
            agent_commands.change("update", "cursor", {"add_folders": ["~/extra"]}, {}, home)
            with mock.patch.object(skill_catalog, "_read_header", wraps=skill_catalog._read_header) as reads:
                catalog = skill_catalog.catalog({}, home)
            self.assertEqual([(s["name"], s["agents"]) for s in catalog["skills"]],
                             [("manual", ["codex"]), ("release", ["codex", "cursor"]), ("triage", ["cursor"])])
            self.assertEqual(catalog["totals"], {"claude": 0, "codex": 2, "cursor": 2, "antigravity": 0})
            self.assertFalse(catalog["truncated"])
            skill_file = (leaf / "SKILL.md").resolve()
            self.assertEqual(sum(call.args[0].resolve() == skill_file for call in reads.call_args_list), 2)
            # A wide source can also exceed the budget at its first level, even if it contains only files.
            wide = home / ".cursor" / "skills"
            wide.mkdir(parents=True)
            for number in range(8):
                (wide / str(number)).touch()
            with mock.patch.object(skill_catalog, "MAX_NESTED_ENTRIES", 4):
                listed = agent_commands.listing({}, home, catalog=True)
            self.assertTrue(listed["catalog"]["truncated"])
            cursor = next(a for a in listed["agents"] if a["id"] == "cursor")
            self.assertTrue(next(s for s in cursor["sources"] if s["key"] == "cursor-skills")["truncated"])

    def test_catalog_includes_codex_system_skills_and_installed_plugin_skills(self):
        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            home = Path(temporary)
            codex, claude = home / ".codex", home / ".claude"
            write_skill(codex / "skills" / ".system" / "skill-installer",
                        "---\nname: skill-installer\ndescription: Installs skills\n---\n")
            (codex / "skills" / ".system" / ".codex-system-skills.marker").write_text("", encoding="utf-8")
            cache = codex / "plugins" / "cache"
            write_skill(cache / "bundled" / "sheets" / "1.0.0" / "skills" / "sheets",
                        "---\nname: Sheets\ndescription: Old version\n---\n")
            write_skill(cache / "bundled" / "sheets" / "1.1.0" / "skills" / "sheets",
                        "---\nname: Sheets\ndescription: Edits spreadsheets\n---\n")
            write_skill(cache / "bundled" / "sheets" / "1.1.0" / "skills" / "live-control", "No header\n")
            write_skill(cache / "remote" / "sheets" / "2.0.0" / "skills" / "sheets",
                        "---\nname: Sheets\ndescription: Remote copy\n---\n")
            write_skill(claude / "plugins" / "cache" / "market" / "engineering" / "abc123" / "skills" / "code-review",
                        "---\nname: code-review\ndescription: Reviews code\n---\n")
            (cache / ".staging" / "hidden" / "1" / "skills" / "secret").mkdir(parents=True)
            # Skills that only the user may invoke cannot follow a rule.
            write_skill(codex / "skills" / ".system" / "review-agent", "---\nname: review-agent\n---\n")
            (codex / "skills" / ".system" / "review-agent" / "agents").mkdir()
            (codex / "skills" / ".system" / "review-agent" / "agents" / "openai.yaml").write_text(
                "interface:\n  display_name: \"Review\"\npolicy:\n  allow_implicit_invocation: false\n", encoding="utf-8")
            write_skill(cache / "bundled" / "sheets" / "1.1.0" / "skills" / "allowed", "---\nname: allowed\n---\n")
            (cache / "bundled" / "sheets" / "1.1.0" / "skills" / "allowed" / "agents").mkdir()
            (cache / "bundled" / "sheets" / "1.1.0" / "skills" / "allowed" / "agents" / "openai.yaml").write_text(
                "policy:\n  allow_implicit_invocation: true\n", encoding="utf-8")
            write_skill(claude / "skills" / "manual-only", "---\nname: manual-only\ndisable-model-invocation: true\n---\n")
            # The higher version is the one installed, whichever folder was touched last.
            old, new = cache / "bundled" / "sheets" / "1.0.0", cache / "bundled" / "sheets" / "1.1.0"
            os.utime(old, (2000, 2000))
            os.utime(new, (1000, 1000))
            # A cache keyed by commit has no order: there the folder written last is used.
            commits = claude / "plugins" / "cache" / "market" / "notes"
            write_skill(commits / "0a1b2c" / "skills" / "old-note", "---\nname: old-note\n---\n")
            write_skill(commits / "9f8e7d" / "skills" / "note", "---\nname: note\n---\n")
            os.utime(commits / "0a1b2c", (1000, 1000))
            os.utime(commits / "9f8e7d", (2000, 2000))
            result = skill_catalog.catalog({}, home)
        skills = {skill["name"]: skill for skill in result["skills"]}
        self.assertEqual([skill["name"] for skill in result["skills"]],
                         ["skill-installer", "engineering:code-review", "notes:note", "sheets:allowed",
                          "sheets:live-control", "sheets:Sheets"])
        self.assertEqual(skills["skill-installer"],
                         {"name": "skill-installer", "description": "Installs skills", "kind": "system",
                          "agents": ["codex"]})
        self.assertEqual(skills["sheets:Sheets"]["description"], "Edits spreadsheets")
        self.assertEqual(skills["sheets:Sheets"]["kind"], "plugins")
        self.assertEqual(skills["engineering:code-review"]["agents"], ["claude"])
        self.assertTrue(all(rules.valid_skill(name) for name in skills))

    def test_catalog_reads_the_claude_apps_plugins_and_built_in_skills(self):
        def plugin(directory, name):
            (directory / ".claude-plugin").mkdir(parents=True)
            (directory / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")

        with tempfile.TemporaryDirectory(prefix="richi-skills-") as temporary:
            home = Path(temporary)
            app = home / agents.CLAUDE_APP
            rpm = app / "account-1" / "organization-1" / "rpm"
            plugin(rpm / "plugin_A", "engineering")
            write_skill(rpm / "plugin_A" / "skills" / "code-review", "---\nname: code-review\ndescription: Reviews\n---\n")
            (rpm / "plugin_A" / "commands").mkdir()
            (rpm / "plugin_A" / "commands" / "standup.md").write_text("---\ndescription: Writes a standup\n---\n",
                                                                      encoding="utf-8")
            (rpm / "plugin_A" / "commands" / "notes.txt").write_text("not a command", encoding="utf-8")
            # A plugin folder the manifest no longer lists is not installed.
            plugin(rpm / "plugin_B", "removed")
            write_skill(rpm / "plugin_B" / "skills" / "old", "---\nname: old\n---\n")
            (rpm / "manifest.json").write_text(json.dumps({"plugins": [{"id": "plugin_A", "name": "uuid"}]}),
                                               encoding="utf-8")
            built_in = app / "skills-plugin" / "account-1" / "organization-1"
            plugin(built_in, "anthropic-skills")
            write_skill(built_in / "skills" / "docx", "---\nname: docx\ndescription: Word files\n---\n")
            write_skill(built_in / "skills" / "switched-off", "---\nname: switched-off\n---\n")
            write_skill(built_in / "skills" / "setup", "---\nname: setup\ndisable-model-invocation: true\n---\n")
            (built_in / "manifest.json").write_text(json.dumps({"skills": [
                {"name": "docx", "enabled": True}, {"name": "switched-off", "enabled": False},
                {"name": "setup", "enabled": True}]}), encoding="utf-8")
            result = skill_catalog.catalog({}, home)
        skills = {skill["name"]: skill for skill in result["skills"]}
        self.assertEqual(sorted(skills), ["anthropic-skills:docx", "engineering:code-review", "engineering:standup"])
        self.assertEqual(skills["engineering:standup"],
                         {"name": "engineering:standup", "description": "Writes a standup", "kind": "plugins",
                          "agents": ["claude"]})
        self.assertIn(("claude", "plugins", True),
                      [(entry["agent"], entry["kind"], entry["exists"]) for entry in result["roots"]])

    def test_catalog_reads_antigravity_skills_builtin_and_jsonc_plugins(self):
        with tempfile.TemporaryDirectory(prefix="richi-agy-skills-") as temporary:
            home = Path(temporary)
            cfg = home / ".gemini" / "config"
            builtin = home / ".gemini" / "antigravity-ide" / "builtin" / "skills"
            write_skill(cfg / "skills" / "deploy", "---\nname: deploy\ndescription: Deploys\n---\n")
            write_skill(cfg / "skills" / "fallback-name", "---\n# comment-only header\n---\n")
            write_skill(cfg / "skills" / "no-header", "Plain Markdown without frontmatter.\n")
            write_skill(cfg / "skills" / "hr-spoof", "---\nPlain prose between rules.\n---\n")
            write_skill(builtin / "agy-guide", "---\nname: antigravity-guide\ndescription: Guide\n---\n")
            write_skill(builtin / "native_swarm", "---\nname: swarm\ndisable-model-invocation: true\n---\n")
            plugins = cfg / "plugins"
            # JSONC comments, UTF-8 BOM, URLs inside strings, and trailing commas are accepted in plugin.json.
            (plugins / "dir-one").mkdir(parents=True)
            (plugins / "dir-one" / "plugin.json").write_text(
                '\ufeff{\n  // comment\n  "name": "team-kit", /* block */ "homepage": "https://example.com//ok,}",\n}\n',
                encoding="utf-8")
            write_skill(plugins / "dir-one" / "skills" / "triage", "---\nname: triage\n---\n")
            write_skill(plugins / "dir-one" / "skills" / "manual",
                        "---\nname: manual\ndisable-model-invocation: true\n---\n")
            # A disabled plugin with the same name does not shadow an enabled one; a second enabled one is dropped.
            (plugins / "00-disabled-dup").mkdir()
            (plugins / "00-disabled-dup" / "plugin.json").write_text('{"name": "team-kit", "disabled": true}\n', encoding="utf-8")
            write_skill(plugins / "00-disabled-dup" / "skills" / "ghost", "---\nname: ghost\n---\n")
            (plugins / "zz-enabled-dup").mkdir()
            (plugins / "zz-enabled-dup" / "plugin.json").write_text('{"name": "team-kit"}\n', encoding="utf-8")
            write_skill(plugins / "zz-enabled-dup" / "skills" / "shadowed", "---\nname: shadowed\n---\n")
            # Unstaged .claude-plugin/plugin.json is ignored at runtime.
            (plugins / "raw-claude" / ".claude-plugin").mkdir(parents=True)
            (plugins / "raw-claude" / ".claude-plugin" / "plugin.json").write_text('{"name": "raw"}\n', encoding="utf-8")
            write_skill(plugins / "raw-claude" / "skills" / "raw-skill", "---\nname: raw-skill\n---\n")
            # Omitted name defaults to the directory name; disabled plugins stay out unless config.json enables them.
            (plugins / "unnamed").mkdir()
            (plugins / "unnamed" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "unnamed" / "skills" / "lint", "---\nname: lint\n---\n")
            (plugins / "shipped-off").mkdir()
            (plugins / "shipped-off" / "plugin.json").write_text('{"disabled": true}\n', encoding="utf-8")
            write_skill(plugins / "shipped-off" / "skills" / "off", "---\nname: off\n---\n")
            (plugins / "turned-on").mkdir()
            (plugins / "turned-on" / "plugin.json").write_text('{"disabled": true}\n', encoding="utf-8")
            write_skill(plugins / "turned-on" / "skills" / "on", "---\nname: on\n---\n")
            (plugins / "turned-off").mkdir()
            (plugins / "turned-off" / "plugin.json").write_text('{"name": "muted"}\n', encoding="utf-8")
            write_skill(plugins / "turned-off" / "skills" / "hidden", "---\nname: hidden\n---\n")
            (plugins / "broken").mkdir()
            (plugins / "broken" / "plugin.json").write_text("/* unclosed comment", encoding="utf-8")
            write_skill(plugins / "broken" / "skills" / "bad", "---\nname: bad\n---\n")
            (plugins / "leading-comma").mkdir()
            (plugins / "leading-comma" / "plugin.json").write_text("{,}\n", encoding="utf-8")
            write_skill(plugins / "leading-comma" / "skills" / "invalid", "---\nname: invalid\n---\n")
            (plugins / "nan-manifest").mkdir()
            (plugins / "nan-manifest" / "plugin.json").write_text('{"name": "nan-pkg", "score": NaN}\n', encoding="utf-8")
            write_skill(plugins / "nan-manifest" / "skills" / "nan-skill", "---\nname: nan-skill\n---\n")
            (plugins / "inf-no-fallthrough" / ".antigravity-plugin").mkdir(parents=True)
            (plugins / "inf-no-fallthrough" / ".antigravity-plugin" / "plugin.json").write_text(
                '{"name": "inf-pkg", "limit": Infinity}\n', encoding="utf-8")
            (plugins / "inf-no-fallthrough" / "plugin.json").write_text('{"name": "inf-fallback"}\n', encoding="utf-8")
            write_skill(plugins / "inf-no-fallthrough" / "skills" / "inf-skill", "---\nname: inf-skill\n---\n")
            # Manifest precedence: .antigravity-plugin/plugin.json > .gemini-plugin/plugin.json > plugin.json,
            # with non-directory fallthrough and NO fallthrough when a higher-priority plugin.json is malformed.
            (plugins / "prio-agy" / ".antigravity-plugin").mkdir(parents=True)
            (plugins / "prio-agy" / ".antigravity-plugin" / "plugin.json").write_text('{"name": "agy-prio"}\n', encoding="utf-8")
            (plugins / "prio-agy" / "plugin.json").write_text('{"name": "root-ignored", "disabled": true}\n', encoding="utf-8")
            write_skill(plugins / "prio-agy" / "skills" / "prio-win", "---\nname: prio-win\n---\n")
            (plugins / "prio-file").mkdir()
            (plugins / "prio-file" / ".antigravity-plugin").write_text("not a directory\n", encoding="utf-8")
            (plugins / "prio-file" / ".gemini-plugin").mkdir()
            (plugins / "prio-file" / ".gemini-plugin" / "plugin.json").write_text('{"name": "gem-fallthrough"}\n', encoding="utf-8")
            write_skill(plugins / "prio-file" / "skills" / "gem-win", "---\nname: gem-win\n---\n")
            (plugins / "prio-no-fallthrough" / ".antigravity-plugin").mkdir(parents=True)
            (plugins / "prio-no-fallthrough" / ".antigravity-plugin" / "plugin.json").write_text("{broken\n", encoding="utf-8")
            (plugins / "prio-no-fallthrough" / "plugin.json").write_text('{"name": "must-not-load"}\n', encoding="utf-8")
            write_skill(plugins / "prio-no-fallthrough" / "skills" / "blocked-fallthrough", "---\nname: blocked-fallthrough\n---\n")
            # plugindir.Resolve: installDir @version matching, stale-copy superseding, case-folding, and @marketplace.
            (plugins / "ver@1.0.0").mkdir()
            (plugins / "ver@1.0.0" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "ver@1.0.0" / "skills" / "stale-ver", "---\nname: stale-ver\n---\n")
            (plugins / "ver@2.0.0").mkdir()
            (plugins / "ver@2.0.0" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "ver@2.0.0" / "skills" / "active-ver", "---\nname: active-ver\n---\n")
            (plugins / "ver-off@3.0.0").mkdir()
            (plugins / "ver-off@3.0.0" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "ver-off@3.0.0" / "skills" / "muted-ver", "---\nname: muted-ver\n---\n")
            (plugins / "case-off").mkdir()
            (plugins / "case-off" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "case-off" / "skills" / "case-muted", "---\nname: case-muted\n---\n")
            (plugins / "sharp-ss").mkdir()
            (plugins / "sharp-ss" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "sharp-ss" / "skills" / "sharp-kept", "---\nname: sharp-kept\n---\n")
            (plugins / "dotless-\u0131").mkdir()
            (plugins / "dotless-\u0131" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "dotless-\u0131" / "skills" / "dotless-kept", "---\nname: dotless-kept\n---\n")
            (plugins / "mkt@store").mkdir()
            (plugins / "mkt@store" / "plugin.json").write_text("{}\n", encoding="utf-8")
            write_skill(plugins / "mkt@store" / "skills" / "mkt-kept", "---\nname: mkt-kept\n---\n")
            # Strict '---' frontmatter fence: '...' closers are rejected, while '...' inside a >1 KiB YAML block is kept.
            write_skill(cfg / "skills" / "dots-closer", "---\nname: dots-closer\n...\nBody\n")
            write_skill(cfg / "skills" / "dots-in-yaml",
                        "---\ndescription: |\n  intro\n  ...\n  " + ("x" * 1100) + "\nname: dots-in-yaml\n---\n")
            # config.json is strict RFC 8259 JSON with optional UTF-8 BOM (not JSONC).
            (cfg / "config.json").write_text(
                "\ufeff{\n"
                '  "plugins": {\n'
                '    "turned-on": {"enabled": true},\n'
                '    "turned-off": {"enabled": false},\n'
                '    "ver": {"enabled": true, "installDir": "ver@2.0.0"},\n'
                '    "ver-off": {"enabled": false, "installDir": "ver-off@3.0.0"},\n'
                '    "Case-Off": {"enabled": false},\n'
                '    "sharp-ß": {"enabled": false},\n'
                '    "dotless-i": {"enabled": false},\n'
                '    "mkt": {"enabled": false}\n'
                "  }\n"
                "}\n",
                encoding="utf-8")
            env = {"ANTIGRAVITY_APP_DATA_DIR": str(home / ".gemini" / "antigravity-ide")}
            result = skill_catalog.catalog(env, home)
            fallback_result = skill_catalog.catalog({}, home)
            # JSONC comments/trailing commas, NaN, or duplicate installDir/install_dir in config.json fail closed.
            for bad_config in ('// comment\n{"plugins": {"turned-on": {"enabled": true}}}\n',
                               '{"plugins": {"turned-on": {"enabled": true,}}}\n',
                               '{"plugins": {"turned-on": {"enabled": true}}, "extra": NaN}\n',
                               '{"plugins": {"ver": {"installDir": "ver@2.0.0", "install_dir": "ver@2.0.0"}}}\n'):
                (cfg / "config.json").write_text(bad_config, encoding="utf-8")
                bad_names = {s["name"] for s in skill_catalog.catalog(env, home)["skills"]}
                self.assertNotIn("on", bad_names)
            # Seatbelt/corrupt config.json keeps rule_aliases working for unrelated plugins,
            # and fails closed if any plugin (even disabled or duplicate-named) carries richi/project-memory.
            branded = (Path(__file__).resolve().parents[1] / "skills/richi/SKILL.md").read_text(encoding="utf-8")
            write_skill(cfg / "skills" / "richi", branded)
            (cfg / "config.json").write_text("{broken jsonc", encoding="utf-8")
            unrelated = skill_catalog.catalog(env, home, rule_aliases_only=True)
            write_skill(plugins / "zz-enabled-dup" / "skills" / "richi", "---\nname: richi\n---\n")
            ambiguous = skill_catalog.catalog(env, home, rule_aliases_only=True)
            shutil.rmtree(plugins / "zz-enabled-dup" / "skills" / "richi")
            # Seatbelt PermissionError on a plugin's manifest also runs the conservative richi scan.
            (cfg / "config.json").write_text("{}\n", encoding="utf-8")
            locked_plugin = plugins / "seatbelt-locked"
            write_skill(locked_plugin / "skills" / "richi", "---\nname: richi\n---\n")
            locked_manifest = locked_plugin / ".antigravity-plugin"
            locked_manifest.mkdir(parents=True)
            (locked_manifest / "plugin.json").write_text('{"name": "locked"}\n', encoding="utf-8")
            read_regular = skill_catalog._read_regular
            with unittest.mock.patch.object(
                skill_catalog, "_read_regular",
                side_effect=lambda p, *a, **kw: (_ for _ in ()).throw(PermissionError("denied"))
                if Path(p) == locked_manifest / "plugin.json" else read_regular(p, *a, **kw),
            ):
                seatbelt_ambiguous = skill_catalog.catalog(env, home, rule_aliases_only=True)
        skills = {skill["name"]: skill for skill in result["skills"]}
        self.assertEqual(sorted(skills),
                         ["active-ver", "antigravity-guide", "deploy", "dotless-kept", "dots-in-yaml", "fallback-name",
                          "gem-win", "lint", "mkt-kept", "on", "prio-win", "sharp-kept", "triage"])
        self.assertEqual(skills["antigravity-guide"]["kind"], "system")
        self.assertEqual(skills["triage"]["kind"], "plugins")
        self.assertTrue(all(skill["agents"] == ["antigravity"] for skill in skills.values()))
        self.assertEqual(result["totals"]["antigravity"], 13)
        self.assertEqual(fallback_result["totals"]["antigravity"], 13)
        self.assertEqual(unrelated["rule_aliases"].get("antigravity"), {"project-memory": "richi"})
        self.assertNotIn("antigravity", ambiguous["rule_aliases"])
        self.assertIn(str(plugins / "zz-enabled-dup" / "skills" / "richi"), ambiguous["richi_paths"]["antigravity"])
        self.assertNotIn("antigravity", seatbelt_ambiguous["rule_aliases"])
        self.assertIn(str(locked_plugin / "skills" / "richi"), seatbelt_ambiguous["richi_paths"]["antigravity"])


class MapAccessTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-map-access-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.database = self.root / "memory.sqlite3"
        self.runtime = self.root / "runtime"
        self.ticket, self.key = map_access.ticket_path(self.database), map_access.secret_path(self.database)

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)

    def test_a_ticket_is_redeemed_once_for_a_private_rotating_secret(self):
        ticket = map_access.issue_ticket(self.database)
        self.assertEqual((self.mode(self.runtime), self.mode(self.ticket), self.ticket.parent), (0o700, 0o600, self.runtime))
        self.assertIsNone(map_access.redeem(self.database, "0" * 64))
        self.assertIsNone(map_access.redeem(self.database, "not a ticket"))
        first = map_access.redeem(self.database, ticket)
        self.assertRegex(first, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(self.mode(self.key), 0o600)
        self.assertIsNone(map_access.redeem(self.database, ticket))
        self.assertTrue(map_access.authorized(self.database, first))
        for value in (None, "", "f" * 64, first.upper(), first + "0"):
            with self.subTest(value=value):
                self.assertFalse(map_access.authorized(self.database, value))
        # Opening the map again replaces the secret: an earlier page can no longer write.
        second = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        self.assertNotEqual(second, first)
        self.assertFalse(map_access.authorized(self.database, first))
        self.assertTrue(map_access.authorized(self.database, second))

    def test_expired_or_exposed_files_grant_nothing(self):
        expired = map_access.issue_ticket(self.database, now=time.time() - map_access.TICKET_SECONDS - 1)
        self.assertIsNone(map_access.redeem(self.database, expired))
        self.assertFalse(self.ticket.exists())
        exposed = map_access.issue_ticket(self.database)
        os.chmod(str(self.ticket), 0o644)
        self.assertIsNone(map_access.redeem(self.database, exposed))
        value = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        os.chmod(str(self.key), 0o644)
        self.assertFalse(map_access.authorized(self.database, value))
        self.assertIsNone(map_access.secret(self.database))

    def test_stores_in_one_directory_do_not_share_the_ticket_or_the_secret(self):
        other = self.root / "other.sqlite3"
        first = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        ticket = map_access.issue_ticket(other)
        # Another store's ticket opens nothing here, and stays good for its own map.
        self.assertIsNone(map_access.redeem(self.database, ticket))
        second = map_access.redeem(other, ticket)
        self.assertRegex(second, r"\A[0-9a-f]{64}\Z")
        # Opening the other store's map leaves this one's page editing.
        self.assertEqual((map_access.authorized(self.database, first), map_access.authorized(self.database, second),
                          map_access.authorized(other, second), map_access.authorized(other, first)),
                         (True, False, True, False))
        self.assertNotEqual(map_access.redirect_path(self.database), map_access.redirect_path(other))
        # The same store under another spelling of its path is the same store.
        link = self.root / "link"
        link.symlink_to(self.root)
        self.assertTrue(map_access.authorized(link / "memory.sqlite3", first))

    def test_a_ticket_is_spent_only_for_a_secret_that_was_given(self):
        before = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        ticket = map_access.issue_ticket(self.database)
        # The secret cannot be written: the failure is the caller's to report, and the ticket is still good.
        with mock.patch.object(private_files, "replace", side_effect=PermissionError(13, "Permission denied")):
            with self.assertRaises(OSError):
                map_access.redeem(self.database, ticket)
        self.assertTrue(self.ticket.exists())
        self.assertTrue(map_access.authorized(self.database, before))
        after = map_access.redeem(self.database, ticket)
        self.assertEqual((map_access.authorized(self.database, after), map_access.authorized(self.database, before),
                          self.ticket.exists()), (True, False, False))
        # Without a place for the files there is no ticket to redeem.
        self.assertIsNone(map_access.redeem(self.root / "nowhere" / "memory.sqlite3", "0" * 64))

    def test_a_new_ticket_waits_while_the_previous_one_is_redeemed(self):
        first = map_access.issue_ticket(self.database)
        issued, reading = [], threading.Event()
        read = map_access._read_private

        def slow_read(path):
            # The page's request has read the ticket; a second `richi map` now issues another one.
            value = read(path)
            if not reading.is_set():
                reading.set()
                issuer.start()
                issuer.join(0.5)
                self.assertTrue(issuer.is_alive(), "a ticket was issued in the middle of redeeming another")
            return value
        issuer = threading.Thread(target=lambda: issued.append(map_access.issue_ticket(self.database)), daemon=True)
        with mock.patch.object(map_access, "_read_private", slow_read):
            self.assertIsNotNone(map_access.redeem(self.database, first))
        issuer.join(10)
        # The ticket issued meanwhile was not deleted for the first one: its page gets its secret.
        self.assertEqual(len(issued), 1)
        self.assertIsNotNone(map_access.redeem(self.database, issued[0]))

    def test_private_runtime_files_are_opened_without_waiting_before_validation(self):
        path = self.root / "status"
        private_files.replace(path, "synthetic")
        with mock.patch.object(os, "open", wraps=os.open) as opened:
            self.assertEqual(map_access._read_private(path), "synthetic")
        self.assertTrue(opened.call_args.args[1] & os.O_NONBLOCK)

    def test_a_key_file_that_cannot_be_read_now_is_not_taken_for_no_key(self):
        value = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        real_open = os.open

        def exhausted(path, *arguments, **options):
            if str(path) == str(self.key):
                raise OSError(errno.EMFILE, "Too many open files")
            return real_open(path, *arguments, **options)
        # "No key" would make the page drop a key that still works.
        with mock.patch.object(map_access.os, "open", exhausted):
            with self.assertRaises(OSError):
                map_access.authorized(self.database, value)
        self.assertTrue(map_access.authorized(self.database, value))
        # A link is no key file: nothing is followed.
        self.key.unlink()
        self.key.symlink_to(self.root / "elsewhere")
        self.assertIsNone(map_access.secret(self.database))

    def test_forgetting_the_key_ends_editing_for_every_page(self):
        value = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        map_access.forget_secret(self.database)
        self.assertFalse(map_access.authorized(self.database, value))
        map_access.forget_secret(self.database)
        self.assertFalse(map_access.secret_path(self.database).exists())

    def test_a_stopping_map_forgets_only_the_key_it_issued(self):
        map_access.redeem(self.database, map_access.issue_ticket(self.database))
        other_pid = os.getpid() + 1
        with mock.patch.object(os, "getpid", return_value=other_pid):
            later = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        map_access.forget_secret(self.database, own_only=True)
        with mock.patch.object(os, "getpid", return_value=other_pid):
            self.assertTrue(map_access.authorized(self.database, later))
            map_access.forget_secret(self.database, own_only=True)
            self.assertFalse(map_access.authorized(self.database, later))
        map_access.forget_secret(self.database, own_only=True)
        map_access.forget_secret(self.root / "elsewhere" / "memory.sqlite3", own_only=True)

    def test_a_ticket_lock_held_too_long_is_an_error_not_a_hang(self):
        ticket = map_access.issue_ticket(self.database)
        with private_files.locked(self.ticket), mock.patch.object(map_access, "LOCK_SECONDS", 0.2):
            with self.assertRaises(TimeoutError):
                map_access.redeem(self.database, ticket)
            with self.assertRaises(TimeoutError):
                map_access.issue_ticket(self.database)
        self.assertIsNotNone(map_access.redeem(self.database, ticket))

    def test_the_browser_gets_the_ticket_outside_its_arguments(self):
        address, redirect, opened = "http://127.0.0.1:1/", map_access.redirect_path(self.database), []
        with_ticket = r"\Ahttp://127\.0\.0\.1:1/#ticket=[0-9a-f]{64}\Z"

        def opens(url):
            opened.append(url)
            return True

        def refuses_first(url):
            opened.append(url)
            return len(opened) > 1
        environment = {key: value for key, value in os.environ.items() if key != "BROWSER"}
        with mock.patch.dict(os.environ, environment, clear=True), mock.patch.object(map_access.sys, "platform", "darwin"):
            # macOS hands the URL to its own controller on standard input, so the ticket may go in it.
            self.assertTrue(map_access.open_browser(address, self.database, opens))
            self.assertRegex(opened[0], with_ticket)
            self.assertEqual(len(opened), 1)
            self.assertIsNotNone(map_access.redeem(self.database, opened[0].rsplit("=", 1)[1]))
            # When that controller fails, the ticket does not go on to a browser that takes it as an argument.
            del opened[:]
            self.assertTrue(map_access.open_browser(address, self.database, refuses_first, wait=0))
            self.assertRegex(opened[0], with_ticket)
            self.assertEqual(opened[1:], [redirect.as_uri()])
            with mock.patch.object(map_access.webbrowser, "get",
                                   side_effect=map_access.webbrowser.Error("no controller")) as controller:
                self.assertFalse(map_access._tell_system_browser(address))
            controller.assert_called_once_with("MacOSX")
            # The user's own BROWSER is a command line again.
            del opened[:]
            with mock.patch.dict(os.environ, {"BROWSER": "firefox"}):
                map_access.open_browser(address, self.database, opens, wait=0)
            self.assertEqual(opened, [redirect.as_uri()])
        del opened[:]
        with mock.patch.object(map_access.sys, "platform", "linux"):
            map_access.open_browser(address, self.database, opens, wait=0)
        self.assertEqual(opened, [redirect.as_uri()])
        self.assertEqual(self.mode(redirect), 0o600)
        link = re.search(r'href="([^"]+)"', redirect.read_text(encoding="utf-8")).group(1)
        self.assertTrue(html.unescape(link).startswith("http://127.0.0.1:1/#ticket="))
        self.assertIsNotNone(map_access.redeem(self.database, html.unescape(link).rsplit("=", 1)[1]))
        del opened[:]
        problems = []
        with mock.patch.object(map_access, "issue_ticket", side_effect=PermissionError(13, "Permission denied")):
            map_access.open_browser(address, self.database, opens, problems=problems)
        self.assertEqual(opened, [address])
        # richi map says why the page it opened cannot save.
        self.assertIn("Permission denied", problems[0])

    def test_a_browser_that_cannot_read_the_redirect_still_gets_the_map(self):
        address, redirect = "http://127.0.0.1:1/", map_access.redirect_path(self.database).as_uri()
        with mock.patch.object(map_access.sys, "platform", "linux"):
            # A sandboxed browser shows an error for the private file and never redeems the ticket.
            opened, naps = [], []
            self.assertTrue(map_access.open_browser(address, self.database, lambda url: opened.append(url) or True,
                                                    wait=0.05, sleep=naps.append))
            self.assertEqual(opened, [redirect, address])
            # A browser that loads the redirect redeems the ticket: nothing else is opened.
            opened = []

            def redeeming(_seconds):
                ticket = json.loads(self.ticket.read_text())["ticket"]
                self.assertIsNotNone(map_access.redeem(self.database, ticket))
            map_access.open_browser(address, self.database, lambda url: opened.append(url) or True, wait=60,
                                    sleep=redeeming)
            self.assertEqual(opened, [redirect])
            # No browser at all: there is nobody to wait for.
            opened = []
            self.assertFalse(map_access.open_browser(address, self.database, lambda url: opened.append(url) and False,
                                                     wait=60, sleep=self.fail))
            self.assertEqual(opened, [redirect])


class MapKeyLifetimeTests(unittest.TestCase):
    """The edit key ends with the map process; the process that replaces a map keeps it."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-map-key-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        clean_environment(self, self.root / "home")
        self.database = self.root / "store" / "memory.sqlite3"
        self.database.parent.mkdir()
        conn = memory.connect(self.database, create=True)
        try:
            memory.initialize(conn, self.database)
        finally:
            conn.close()

    def serve(self, command=None, **environment):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        command = ([*command, str(port)] if command is not None
                   else [sys.executable, "-m", "richi.serve", "--db", str(self.database), "--port", str(port)])
        process = subprocess.Popen(command, env=dict(os.environ, **environment), stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, text=True)
        self.addCleanup(self.stop, process)
        deadline = time.monotonic() + 30
        while serve.read_health(port) is None:
            if process.poll() is not None or time.monotonic() > deadline:
                self.fail("the map did not start: " + (process.stdout.read() if process.poll() is not None else ""))
            time.sleep(0.1)
        return process

    def stop(self, process):
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            process.wait(30)
        process.stdout.close()

    def test_a_map_records_its_port_beside_the_store_while_it_runs(self):
        # richi map finds the store's map by this record where the installation has no map registry.
        process = self.serve()
        port = map_access.recorded_port(self.database)
        self.assertEqual(serve.read_health(port)["pid"], process.pid)
        self.assertEqual(json.loads(map_access.port_path(self.database).read_text())["pid"], process.pid)
        self.stop(process)
        self.assertIsNone(map_access.recorded_port(self.database))
        # A map ends only its own record: one that a map started after it wrote stays.
        private_files.replace(map_access.port_path(self.database), json.dumps({"port": port, "pid": os.getpid() + 1}))
        map_access.clear_port(self.database, port)
        self.assertEqual(map_access.recorded_port(self.database), port)

    def map_request(self, method, path, port, body=None, headers=None):
        request_headers = {"Content-Type": "application/json", "Origin": serve.url(port).rstrip("/")}
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            conn.request(method, path, body=json.dumps(body) if body is not None else None,
                         headers={**request_headers, **(headers or {})})
            response = conn.getresponse()
            data = json.loads(response.read())
            self.assertEqual(response.status, 200, data)
            return data
        finally:
            conn.close()

    def open_page(self, port):
        return self.map_request("POST", "/api/session", port, {"ticket": map_access.issue_ticket(self.database)})["secret"]

    def can_edit(self, port, key):
        return self.map_request("GET", "/api/rules", port, headers={map_access.HEADER: key})["editing"]

    def test_a_stopping_map_leaves_the_key_of_a_map_started_after_it(self):
        first = self.serve()
        self.serve()
        port = map_access.recorded_port(self.database)
        active = self.open_page(port)
        self.stop(first)
        self.assertTrue(self.can_edit(port, active))

    def test_a_key_issued_by_the_last_draining_request_ends_with_the_map(self):
        # Complete an accepted redemption while server_close is draining requests.
        script = (
            "import sys\n"
            "from richi import map_access, serve\n"
            "database = sys.argv[1]\n"
            "close = serve.LoopbackHTTPServer.server_close\n"
            "def server_close(self):\n"
            "    close(self)\n"
            "    map_access.redeem(database, map_access.issue_ticket(database))\n"
            "serve.LoopbackHTTPServer.server_close = server_close\n"
            "sys.exit(serve.main(['--db', database, '--port', sys.argv[2]]))\n")
        process = self.serve(command=[sys.executable, "-c", script, str(self.database)])
        self.stop(process)
        self.assertEqual(process.returncode, 0)
        self.assertFalse(map_access.secret_path(self.database).exists())

    def test_an_exec_handoff_keeps_its_own_editing_page(self):
        script = (
            "import os, sys\n"
            "from richi import map_access, serve\n"
            "database, port = sys.argv[1:]\n"
            "map_access.redeem(database, map_access.issue_ticket(database))\n"
            "os.environ[serve.RESTARTED_ENV] = '1'\n"
            "os.execv(sys.executable, [sys.executable, '-m', 'richi.serve', '--db', database, '--port', port])\n")
        process = self.serve(command=[sys.executable, "-c", script, str(self.database)])
        record = json.loads(map_access.secret_path(self.database).read_text())
        self.assertEqual(record["pid"], process.pid)
        self.assertTrue(self.can_edit(map_access.recorded_port(self.database), record["secret"]))
        self.stop(process)
        self.assertFalse(map_access.secret_path(self.database).exists())

    def test_a_new_map_process_ends_the_previous_key_and_so_does_a_stop(self):
        earlier = map_access.redeem(self.database, map_access.issue_ticket(self.database))
        process = self.serve()
        port = map_access.recorded_port(self.database)
        self.assertFalse(map_access.authorized(self.database, earlier))
        current = self.open_page(port)
        self.assertTrue(self.can_edit(port, current))
        self.stop(process)
        self.assertFalse(map_access.secret_path(self.database).exists())
        # Only the legacy map that is handing off may claim its raw key. Another map stopping
        # against the same store leaves it untouched.
        private_files.replace(map_access.secret_path(self.database), current + "\n")
        map_access.record_port(self.database, port)
        with mock.patch.object(os, "getpid", return_value=os.getpid() + 1):
            map_access.forget_secret(self.database, own_only=True)
            map_access.resume_secret(self.database, port)
            self.assertIsNone(map_access.secret(self.database))
        map_access.resume_secret(self.database, port)
        self.assertTrue(map_access.authorized(self.database, current))


class MapRulesAPITests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="richi-map-rules-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        clean_environment(self, self.root / "home")
        write_skill(self.root / "home" / ".agents" / "skills" / "pr-description",
                    "---\nname: pr-description\ndescription: Writes pull request descriptions.\n---\n")
        repository = self.root / "service"
        repository.mkdir()
        self.database = self.root / "store" / "memory.sqlite3"
        self.database.parent.mkdir()
        conn = memory.connect(self.database, create=True)
        try:
            memory.initialize(conn, self.database)
            memory.project_put(conn, {"id": "service", "name": "Service", "repo_path": str(repository)})
        finally:
            conn.close()
        self.start_map()

    def start_map(self):
        self.server = serve.LoopbackHTTPServer(("127.0.0.1", 0), serve.handler_for(self.database))
        self.server.daemon_threads = True
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.origin = "http://127.0.0.1:%d" % self.port

    def request(self, method, path, body=None, headers=None, origin=True, raw=None):
        sent = {"Origin": self.origin} if origin else {}
        if body is not None or raw is not None:
            sent["Content-Type"] = "application/json"
        sent.update(headers or {})
        data = raw if raw is not None else json.dumps(body).encode("utf-8") if body is not None else None
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=60)
        try:
            conn.request(method, path, body=data, headers=sent)
            response = conn.getresponse()
            payload = response.read()
            return response.status, json.loads(payload) if payload else None
        finally:
            conn.close()

    def secret(self):
        status, payload = self.request("POST", "/api/session", {"ticket": map_access.issue_ticket(self.database)})
        self.assertEqual(status, 200, payload)
        return payload["secret"]

    def change(self, secret, expected=200, **body):
        status, payload = self.request("POST", "/api/rules", body, {map_access.HEADER: secret} if secret else {})
        self.assertEqual(status, expected, payload)
        return payload

    def listed(self, secret=None):
        status, payload = self.request("GET", "/api/rules", headers={map_access.HEADER: secret} if secret else {})
        self.assertEqual(status, 200, payload)
        return payload

    def test_workspace_writing_choice_reaches_agent_context(self):
        url = "/api/writing-skill"
        def context():
            conn = memory.connect(self.database, readonly=True)
            try:
                return rules.show(conn, memory, "default", "service", "codex")["writing_skill"]
            finally:
                conn.close()

        builtin = context()
        self.assertEqual((builtin["source"], builtin["name"]), ("builtin", "engineering-writing"))
        entry = Path(builtin["path"])
        self.assertTrue(entry.is_file())
        self.assertTrue((entry.parent / "references" / "long-documents.md").is_file())
        self.assertEqual(self.request("GET", url), (200, {"selected": "@builtin", "editing": False}))
        choose = {"selected": "pr-description", "expected": "@builtin"}
        self.assertEqual(self.request("POST", url, choose)[0], 403)
        headers = {map_access.HEADER: self.secret()}
        self.assertEqual(self.request("POST", url, choose, headers)[0], 200)
        self.assertEqual(context(), {"source": "agent", "name": "pr-description"})
        self.assertEqual(self.request("POST", url, {"selected": "@none", "expected": "@builtin"}, headers)[0], 409)
        self.assertEqual(self.request("POST", url, {"selected": "../invalid", "expected": "pr-description"}, headers)[0], 400)
        self.assertEqual(self.request("GET", url, headers=headers)[1]["selected"], "pr-description")
        self.assertEqual(self.request("POST", url, {"selected": "@none", "expected": "pr-description"}, headers)[0], 200)
        self.assertIsNone(context())
        self.assertEqual(self.request("POST", url, {"selected": "@builtin", "expected": "@none"}, headers)[0], 200)
        self.assertEqual(context(), builtin)

    def test_writing_choice_round_trips_in_each_sqlite_encoding(self):
        url = "/api/writing-skill"
        for encoding in ("UTF-8", "UTF-16le", "UTF-16be"):
            with self.subTest(encoding=encoding):
                self.database = self.root / (encoding + ".sqlite3")
                with closing(memory.connect(self.database, create=True)) as conn:
                    conn.execute("PRAGMA encoding = '%s'" % encoding)
                    memory.initialize(conn, self.database)
                    self.assertEqual(conn.execute("PRAGMA encoding").fetchone()[0], encoding)
                self.start_map()
                headers = {map_access.HEADER: self.secret()}
                previous = "@builtin"
                for selected, source in (("@none", None), ("team-docs", "agent"), ("@builtin", "builtin")):
                    request = {"selected": selected, "expected": previous}
                    self.assertEqual(self.request("POST", url, request, headers)[0], 200)
                    self.assertEqual(self.request("GET", url)[1]["selected"], selected)
                    context = json.loads(subprocess.check_output(
                        [sys.executable, "-I", "-m", "richi", "--db", str(self.database),
                         "rules", "show", "--agent", "codex"], timeout=20))
                    self.assertNotIn("writing_skill_problem", context)
                    if source is None:
                        self.assertIsNone(context["writing_skill"])
                    else:
                        self.assertEqual(context["writing_skill"]["source"], source)
                        self.assertEqual(context["writing_skill"]["name"],
                                         "engineering-writing" if source == "builtin" else selected)
                    previous = selected

    def test_damaged_writing_selection_keeps_chat_rules_and_can_be_repaired(self):
        url = "/api/writing-skill"
        headers = {map_access.HEADER: self.secret()}
        self.change(headers[map_access.HEADER], action="add", id="units", scope="global", text="Keep the units.")
        config_path = config.resolve_settings(workspace="default").config_file
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"database": str(self.database)}), encoding="utf-8")
        cli = [sys.executable, "-I", "-m", "richi", "--chat", "codex:writing-recovery", "chat"]
        subprocess.run([*cli, "bind", "default"], check=True, capture_output=True, timeout=20)

        def chat_rules():
            return json.loads(subprocess.check_output([*cli, "current", "--with-rules"], timeout=20))["rules_context"]

        previous = "@builtin"
        for expression, raw in (("CAST(? AS TEXT)", b"\x80"), ("?", b"team-reports"), ("?", "@unknown")):
            with self.subTest(raw=raw):
                with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
                    conn.execute("INSERT OR REPLACE INTO metadata(key, value) VALUES ('writing_skill', "
                                 + expression + ")", (raw,))
                context = chat_rules()
                self.assertEqual([rule["id"] for rule in context["rules"]], ["units"])
                self.assertIsNone(context["writing_skill"])
                self.assertEqual(context["writing_skill_problem"]["code"], "invalid_selection")
                status, setting = self.request("GET", url)
                self.assertEqual(status, 200)
                self.assertFalse(setting["editing"])
                token = setting["selected"]
                self.assertTrue(token.startswith("@invalid-"))
                self.assertNotEqual(token, previous)
                self.assertEqual(self.request("POST", url, {"expected": previous, "selected": "@none"}, headers)[0], 409)
                self.assertEqual(self.request("POST", url, {"expected": token, "selected": token}, headers)[0], 400)
                previous = token

        repair = {"expected": previous, "selected": "@builtin"}
        self.assertEqual(self.request("POST", url, repair)[0], 403)
        self.assertEqual(self.request("POST", url, repair, headers)[0], 200)
        context = chat_rules()
        self.assertNotIn("writing_skill_problem", context)
        self.assertEqual(context["writing_skill"]["source"], "builtin")
        self.assertEqual([rule["id"] for rule in context["rules"]], ["units"])

    def test_builtin_writing_guides_are_reachable_in_both_languages(self):
        with closing(memory.connect(self.database, readonly=True)) as conn:
            entry = Path(rules.show(conn, memory, "default", None, "codex")["writing_skill"]["path"])

        def linked_pages(text):
            return set(re.findall(r"\]\(([^()#:\s]+\.md)(?:#[^()\s]*)?\)", text))

        topics = ("from-notes", "long-documents", "plans-and-briefs",
                  "experiments", "technical-docs", "evaluating-texts")
        russian = entry.with_name("SKILL.ru.md")
        for start, counterpart, suffix, other_suffix, editing, other_editing in (
            (entry, russian, ".md", ".ru.md", "english-editing.md", "russian-editing.md"),
            (russian, entry, ".ru.md", ".md", "russian-editing.md", "english-editing.md"),
        ):
            peers = {topic + suffix: topic + other_suffix for topic in topics}
            peers[editing] = other_editing
            with self.subTest(entry=start.name):
                links = linked_pages(start.read_text(encoding="utf-8"))
                self.assertIn(counterpart.name, links)
                self.assertEqual({name for name in links if name.startswith("references/")},
                                 {"references/" + name for name in peers})
            for name, peer in peers.items():
                with self.subTest(guide=name):
                    guide = start.parent / "references" / name
                    title, languages, body = guide.read_text(encoding="utf-8").split("\n\n", 2)
                    self.assertTrue(title.startswith("# "))
                    self.assertEqual(linked_pages(languages), {peer})
                    self.assertTrue(any(line[:1].isalpha() and " " in line for line in body.splitlines()),
                                    "The guide must include a paragraph of writing advice")
                    self.assertLessEqual(linked_pages(body), set(peers))

    def test_comment_links_reach_the_worked_docstring_example_in_both_languages(self):
        with closing(memory.connect(self.database, readonly=True)) as conn:
            entry = Path(rules.show(conn, memory, "default", None, "codex")["writing_skill"]["path"])

        with closing(sqlite3.connect(":memory:")) as example:
            example.execute("CREATE TABLE records (id INTEGER, created_at INTEGER)")
            example.executemany("INSERT INTO records VALUES (?, ?)", [(9, 2), (5, 1), (6, 4), (4, 3), (8, 5)])
            guides = ((entry, "technical-docs.md", "Code comments and docstrings"),
                      (entry.with_name("SKILL.ru.md"), "technical-docs.ru.md", "Комментарии в коде и docstring"))
            for start, page, label in guides:
                with self.subTest(entry=start.name):
                    links = routing_links(start.read_text(encoding="utf-8"), label)
                    self.assertEqual(len(links), 1, "The comment action must be a clickable link")
                    page_path, separator, fragment = links[0].partition("#")
                    self.assertEqual((page_path, separator), ("references/" + page, "#"))
                    guide = (start.parent / "references" / page).read_text(encoding="utf-8")
                    section = comment_guide_section(guide, fragment)
                    self.assertIsNotNone(section, "The action must land at the dedicated comment section")
                    blocks = [(kind, "\n".join(line for _, line in lines))
                              for kind, lines in groupby(guide_lines(section), key=lambda item: item[0])]
                    queries = [body for kind, body in blocks if kind == "sql"]
                    self.assertEqual(len(queries), 1, "The worked example must identify its query")
                    query = queries[0]
                    parameter = re.search(r":(\w+)", query)
                    self.assertIsNotNone(parameter, "The example must take a cursor parameter")
                    docstrings = []
                    for kind, body in blocks:
                        if kind == "python":
                            docstrings.extend(ast.get_docstring(node) for node in ast.walk(ast.parse(body))
                                              if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef)))
                    self.assertTrue(any(parameter[1] in re.findall(r"\w+", doc or "") for doc in docstrings),
                                    "Show the caller-facing docstring with the exact parameter name")
                    for after_id, expected in ((5, [6, 8, 9]), (8, [9])):
                        ids = [row[0] for row in example.execute(query, {parameter[1]: after_id})]
                        self.assertEqual(ids, expected, "The boundary is exclusive and IDs are in ascending order")

    def test_writing_skill_from_an_alternate_agent_profile_reaches_chat(self):
        name = "team-reports"
        profile = self.root / "team-claude"
        write_skill(profile / "skills" / name, "---\nname: team-reports\ndescription: Team reports.\n---\n")
        catalog = self.request("GET", "/api/skills")[1]
        self.assertFalse(catalog["truncated"])
        self.assertNotIn(name, [item["name"] for item in catalog["skills"]])
        headers = {map_access.HEADER: self.secret()}
        self.assertEqual(self.request("POST", "/api/writing-skill",
                                      {"selected": name, "expected": "@builtin"}, headers)[0], 200)

        config_path = config.resolve_settings(workspace="default").config_file
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"database": str(self.database)}), encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(profile)}):
            visible = {item["name"]: item["agents"] for item in skill_catalog.catalog()["skills"]}
            self.assertIn("claude", visible[name])
            cli = [sys.executable, "-I", "-m", "richi", "--chat", "claude:writing-profile", "chat"]
            subprocess.run([*cli, "bind", "default"], check=True, capture_output=True, timeout=20)
            current = json.loads(subprocess.check_output([*cli, "current", "--with-rules"], timeout=20))
        self.assertEqual(current["rules_context"]["writing_skill"], {"source": "agent", "name": name})

    def test_chat_distinguishes_the_installed_writing_skill_from_its_namesake(self):
        name = "engineering-writing"
        write_skill(self.root / "home" / ".agents" / "skills" / name,
                    "---\nname: engineering-writing\ndescription: Local writing guide.\n---\n")
        catalog = self.request("GET", "/api/skills")[1]
        self.assertIn(name, [item["name"] for item in catalog["skills"] if "codex" in item["agents"]])
        config_path = config.resolve_settings(workspace="default").config_file
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(json.dumps({"database": str(self.database)}), encoding="utf-8")
        cli = [sys.executable, "-I", "-m", "richi", "--chat", "codex:writing-choice", "chat"]
        subprocess.run([*cli, "bind", "default"], check=True, capture_output=True, timeout=20)
        headers = {map_access.HEADER: self.secret()}

        def select(value, previous):
            status, payload = self.request("POST", "/api/writing-skill",
                                           {"selected": value, "expected": previous}, headers)
            self.assertEqual(status, 200, payload)
            context = json.loads(subprocess.check_output([*cli, "current", "--with-rules"], timeout=20))
            return context["rules_context"]["writing_skill"]

        self.assertEqual(select(name, "@builtin"), {"source": "agent", "name": name})
        builtin = select("@builtin", name)
        self.assertEqual((builtin["source"], builtin["name"]), ("builtin", name))
        self.assertTrue(Path(builtin["path"]).is_file())

    def test_branch_check_is_visible_and_editable_with_the_map(self):
        secret = self.secret()
        check = {"action": "branch-name", "format": "EX-{number}"}
        rule = self.change(secret, action="add", id="branch", scope="global", text="Use EX.", check=check)["rule"]
        self.assertEqual(self.listed()["rules"][0]["check"], check)
        prefix = {"action": "branch-name", "forbid_prefix": "temp/"}
        edited = self.change(secret, action="update", id="branch", expected_updated_at=rule["updated_at"],
                             text="Skip temp branches.", check=prefix)["rule"]
        self.assertEqual(self.listed()["rules"][0]["check"], prefix)
        self.assertEqual(self.change(secret, 409, action="update", id="branch", expected_updated_at=rule["updated_at"],
                                     check=None)["code"], "conflict")
        self.change(secret, action="update", id="branch", expected_updated_at=edited["updated_at"], check=None)
        self.assertIsNone(self.listed()["rules"][0]["check"])

    def wait_for_build(self, path, headers):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            status, job = self.request("GET", path, headers=headers)
            self.assertEqual(status, 200)
            if job["state"] != "running":
                return job
            time.sleep(.025)
        self.fail("Index build did not finish")

    def test_index_build_uses_the_maps_store_and_existing_edit_access(self):
        path = "/api/search-indexes/build"
        headers = {map_access.HEADER: self.secret()}
        self.assertEqual(self.request("POST", path, {"index": "search"})[0], 403)
        self.assertEqual(self.request("GET", path)[0], 403)
        for body in ({"index": "search", "database": "/tmp/other"},
                     {"index": "semantic", "endpoint": "https://example.com/v1"},
                     {"index": "semantic", "template": ["plain"]}, {"index": "semantic", "rebuild": "yes"}):
            self.assertEqual(self.request("POST", path, body, headers)[0], 400)
        self.assertEqual(self.request("POST", path, {"index": "search"}, headers)[0], 202)
        self.assertEqual(self.wait_for_build(path, headers)["state"], "done")
        status, data = self.request("GET", "/api/search-indexes", headers=headers)
        self.assertEqual((status, data["editing"], data["search"]["status"]), (200, True, "ready"))
        self.assertIsNone(self.request("GET", "/api/search-indexes")[1]["build"])

    def test_index_build_survives_the_request_and_allows_retry_after_failure(self):
        path = "/api/search-indexes/build"
        headers = {map_access.HEADER: self.secret()}
        body = {"index": "semantic", "endpoint": "http://localhost:1234/v1", "model": "fake"}
        release = threading.Event()

        def fail(*args):
            release.wait(5)
            raise ValueError("Model offline")

        with mock.patch.object(serve, "_build_index", side_effect=fail) as worker:
            try:
                self.assertEqual(self.request("POST", path, body, headers)[0], 202)
                self.assertEqual(self.request("POST", path, body, headers)[0], 409)
                self.assertEqual(self.request("GET", path, headers=headers)[1]["state"], "running")
            finally:
                release.set()
            self.assertEqual(self.wait_for_build(path, headers)["error"], "Model offline")
            self.assertEqual(worker.call_args.args[:2], (self.database, ["semantic-index", "build",
                             "--endpoint=http://localhost:1234/v1", "--model=fake"]))
        self.assertEqual(self.request("POST", path, {"index": "search"}, headers)[0], 202)
        self.assertEqual(self.wait_for_build(path, headers), {"index": "search", "state": "done"})

    def test_closing_map_reaps_its_index_worker_and_rolls_back_an_unfinished_write(self):
        headers = {map_access.HEADER: self.secret()}
        self.server.daemon_threads = False  # As in the running map: closing waits for request threads.
        ready = self.root / "worker-ready"
        command = [sys.executable, "-I", "-c", """
import os, sqlite3, sys, time
from pathlib import Path
conn = sqlite3.connect(sys.argv[1])
conn.execute("UPDATE projects SET name = 'unfinished' WHERE id = 'service'")
os.close(1)
os.close(2)
Path(sys.argv[2]).touch()
time.sleep(10)
conn.commit()
""", str(self.database), str(ready)]
        with mock.patch.object(serve, "runtime_command", return_value=command):
            self.assertEqual(self.request("POST", "/api/search-indexes/build", {"index": "search"}, headers)[0], 202)
            deadline = time.monotonic() + 5
            while not ready.exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.is_file(), "The owned worker did not acquire its write transaction")
            self.server.shutdown()
            started = time.monotonic()
            self.server.server_close()
            self.assertLess(time.monotonic() - started, 5)
        with closing(memory.connect(self.database, timeout=1)) as conn, memory.transaction(conn):
            self.assertEqual(conn.execute("SELECT name FROM projects WHERE id = 'service'").fetchone()[0], "Service")

    def test_rules_change_only_with_the_edit_secret(self):
        empty = self.listed()
        self.assertEqual((empty["rules"], empty["editing"]), ([], False))
        self.assertEqual((empty["limit_characters"], empty["limit_text"]), (rules.MAX_TOTAL, rules.MAX_TEXT))
        rule = {"action": "add", "id": "pr-skill", "scope": "global", "text": "Use it.", "skill": "pr-description"}
        self.assertEqual(self.change(None, 403, **rule)["code"], "not_editing")
        self.assertEqual(self.change("f" * 64, 403, **rule)["code"], "not_editing")
        self.assertEqual(self.listed()["rules"], [])
        secret = self.secret()
        self.assertTrue(self.listed(secret)["editing"])
        self.assertFalse(self.listed()["editing"])
        added = self.change(secret, **rule)["rule"]
        self.assertEqual((added["skill"], added["source"], added["scope"]), ("pr-description", "richi map", "global"))
        # Text is passed on stdin and other values attached to their options: none is read as an option.
        tricky = "--global\n'single' \"double\" $HOME `date` -"
        project = self.change(secret, action="add", id="naming", scope="project", project="service", text=tricky)["rule"]
        self.assertEqual((project["text"], project["project_id"], project["skill"]), (tricky, "service", None))
        self.assertEqual(self.change(secret, 409, **rule)["code"], "exists")
        self.assertEqual(self.change(secret, 404, action="add", id="other", scope="project", project="missing",
                                     text="x")["code"], "not_found")
        stale = self.change(secret, 409, action="update", id="pr-skill", expected_updated_at="2000-01-01T00:00:00Z",
                            text="Lost.")
        self.assertEqual(stale["code"], "conflict")
        updated = self.change(secret, action="update", id="pr-skill", expected_updated_at=added["updated_at"],
                              text="Use it for pull requests.", skill="")["rule"]
        self.assertEqual((updated["text"], updated["skill"], updated["source"]),
                         ("Use it for pull requests.", None, "richi map"))
        self.change(secret, 400, action="update", id="pr-skill", expected_updated_at=updated["updated_at"])
        # Agents may each get their own skill; one left empty uses none.
        own = self.change(secret, action="update", id="pr-skill", expected_updated_at=updated["updated_at"],
                          skill=None, skills={"claude": "engineering:code-review", "codex": ""})["rule"]
        self.assertEqual((own["skill"], own["skills"]), (None, {"claude": "engineering:code-review"}))
        shared = self.change(secret, action="update", id="pr-skill", expected_updated_at=own["updated_at"],
                             skills=dict.fromkeys(agents.builtin_ids(), "pr-description"))["rule"]
        self.assertEqual((shared["skill"], shared["skills"]), ("pr-description", None))
        none = self.change(secret, action="update", id="pr-skill", expected_updated_at=shared["updated_at"],
                           skill="", skills={"claude": None})["rule"]
        self.assertEqual((none["skill"], none["skills"]), (None, None))
        self.change(secret, action="remove", id="pr-skill", expected_updated_at=none["updated_at"])
        self.assertEqual([item["id"] for item in self.listed(secret)["rules"]], ["naming"])
        # The page never chooses the source, and every change is recorded as the map's.
        self.assertEqual(self.change(secret, action="add", id="sourced", scope="global", text="x",
                                     source="a chat")["rule"]["source"], "richi map")
        renamed = self.change(secret, action="update", id="naming", expected_updated_at=project["updated_at"],
                              text="Names.", source="someone else")["rule"]
        self.assertEqual((renamed["source"], renamed["changed_by"]), ("richi map", "richi map"))
        self.change(secret, 400, action="update", id="naming", expected_updated_at=renamed["updated_at"], source="x")

    def test_map_reads_large_rule_sets_and_edits_without_losing_extensions(self):
        stamp = memory.now()
        extension = "e" * 48000
        base = {"scope": "global", "project_id": None, "text": "x", "source": "s" * rules.MAX_SOURCE,
                "created_at": stamp, "updated_at": stamp}
        count = 2000
        with closing(memory.connect(self.database)) as conn, memory.transaction(conn):
            for index in range(count):
                rule = dict(base, id="rule-%04d" % index)
                if index < 24:
                    rule["future"] = extension
                conn.execute("INSERT INTO metadata(key, value) VALUES (?, ?)",
                             ("rule:" + rule["id"], json.dumps(rule)))

        listed = self.listed()
        self.assertEqual((len(listed["rules"]), listed["characters"]), (count, count))
        self.assertGreater(len(json.dumps(listed["rules"], separators=(",", ":"))), serve.RULES_WORKER_OUTPUT_LIMIT)
        self.assertGreater(24 * len(extension), serve.RULES_WORKER_OUTPUT_LIMIT)
        self.assertFalse(any("future" in rule for rule in listed["rules"]))
        first = listed["rules"][0]
        updated = self.change(self.secret(), action="update", id=first["id"], expected_updated_at=first["updated_at"],
                              text="edited")["rule"]
        self.assertEqual(updated["text"], "edited")
        self.assertNotIn("future", updated)
        # The ordinary CLI list still reads the entire committed record, including the newer writer's field.
        with closing(memory.connect(self.database, readonly=True)) as conn, memory.transaction(conn, write=False):
            stored = rules.listing(conn, memory)["rules"][0]
            self.assertEqual((stored["future"], stored["text"], stored["updated_at"]),
                             (extension, "edited", updated["updated_at"]))

        with mock.patch.object(serve, "RULES_LIST_OUTPUT_LIMIT", 512):
            status, error = self.request("GET", "/api/rules")
        self.assertEqual((status, error["code"]), (503, "output_limit"))
        self.assertIn("richi rules list", error["error"])

    def test_a_worker_is_fed_and_read_within_one_budget(self):
        request = b"x" * 1_000_000

        def worker(code):
            return subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        # A worker that reads everything gets all of it, although it is far more than a pipe holds.
        status, output, _error = serve._read_worker_output(
            worker("import sys; sys.stdout.write(str(len(sys.stdin.buffer.read())))"),
            label="test", timeout=30, maximum=100, request=request)
        self.assertEqual((status, output), (0, b"1000000"))
        # One that answers without reading is heard, not replaced by a broken pipe.
        status, output, error = serve._read_worker_output(
            worker("import sys; sys.stderr.write('refused'); sys.exit(3)"),
            label="test", timeout=30, maximum=100, request=request)
        self.assertEqual((status, output, error), (3, b"", b"refused"))
        # One that neither reads nor answers costs the budget, not the thread.
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            serve._read_worker_output(worker("import time; time.sleep(60)"), label="test", timeout=1, maximum=100,
                                      request=request)
        self.assertLess(time.monotonic() - started, 10)
        # No request at all still closes the worker's input.
        status, output, _error = serve._read_worker_output(
            worker("import sys; sys.stdout.write(repr(sys.stdin.read()))"), label="test", timeout=30, maximum=100,
            request=b"")
        self.assertEqual((status, output), (0, b"''"))

    def test_the_rules_answer_carries_what_the_form_needs(self):
        secret = self.secret()
        listing = self.listed()
        self.assertEqual((listing["projects"], listing["agents"]),
                         ([{"id": "service", "name": "Service"}], agents.describe(entries={})))
        self.assertNotIn("invalid_rules", listing)
        self.change(secret, action="add", id="kept", scope="global", text="Stays.")
        with closing(sqlite3.connect(str(self.database))) as conn, conn:
            conn.execute("INSERT INTO metadata(key, value) VALUES ('rule:broken', '{not json')")
        # A damaged row does not take the list down: it is named, and the page can remove it.
        listing = self.listed(secret)
        self.assertEqual([rule["id"] for rule in listing["rules"]], ["kept"])
        self.assertEqual([item["id"] for item in listing["invalid_rules"]], ["broken"])
        version = listing["invalid_rules"][0]["updated_at"]
        self.assertRegex(version, r"^invalid-[0-9a-f]{32}$")
        self.assertEqual(self.change(secret, 409, action="remove", id="broken", expected_updated_at="x")["code"], "conflict")
        self.change(secret, action="remove", id="broken", expected_updated_at=version)
        self.assertNotIn("invalid_rules", self.listed())

    def test_bodies_made_to_break_the_parser_are_refused(self):
        header = {map_access.HEADER: self.secret()}
        nested = b"[" * 20000 + b"]" * 20000
        lone = "\\ud800"
        for path, raw, expected in (
                ("/api/rules", nested, 400), ("/api/agents", nested, 400),
                ("/api/rules", ('{"action":"add","id":"s","scope":"global","text":"%s"}' % lone).encode(), 400),
                ("/api/rules", ('{"action":"add","id":"s","scope":"global","text":"x","skill":"%s"}' % lone).encode(), 400),
                ("/api/agents", ('{"action":"add","id":"s","name":"%s","folders":["~/x"]}' % lone).encode(), 400),
                ("/api/agents", ('{"action":"add","id":"s","name":"S","folders":["~/%s"]}' % lone).encode(), 400)):
            with self.subTest(path=path, raw=raw[:40]):
                status, payload = self.request("POST", path, headers=header, raw=raw)
                self.assertEqual((status, "error" in payload), (expected, True), payload)
        # A change the rules command refuses is answered with its refusal whatever its size: escaped
        # for the worker, this body is larger than a pipe holds and still within what the command reads.
        def sent_as_typed(letters):
            # A page sends text as UTF-8; the server escapes it for the worker, three times as long here.
            body = {"action": "add", "id": "s", "scope": "global", "text": "x", "unexpected": "я" * letters}
            return self.request("POST", "/api/rules", headers=header, raw=json.dumps(body, ensure_ascii=False).encode("utf-8"))
        status, payload = sent_as_typed(15000)
        self.assertEqual((status, "fields only" in payload["error"]), (400, True), payload)
        # Beyond what the command reads, the server says so itself.
        status, payload = sent_as_typed(30000)
        self.assertEqual((status, payload.get("code")), (413, "limit"), payload)
        # Without the secret a body is not parsed at all, and a ticket is never this long.
        self.assertEqual(self.request("POST", "/api/rules", raw=nested)[0], 403)
        self.assertEqual(self.request("POST", "/api/session", raw=nested)[1]["code"], "ticket_invalid")
        self.assertEqual((self.listed()["rules"], [agent["id"] for agent in self.agents()["agents"]]),
                         ([], list(agents.builtin_ids())))

    def test_change_requests_must_be_same_origin_json(self):
        secret = self.secret()
        header = {map_access.HEADER: secret}
        body = {"action": "add", "id": "a", "scope": "global", "text": "x"}
        for name, options, expected in (
                ("no origin", {"origin": False}, 403),
                ("other origin", {"headers": dict(header, Origin="http://evil.test")}, 403),
                ("cross-site", {"headers": dict(header, **{"Sec-Fetch-Site": "cross-site"})}, 403),
                ("other host", {"headers": dict(header, Host="evil.test:%d" % self.port)}, 403),
                ("form post", {"headers": dict(header, **{"Content-Type": "text/plain"})}, 415),
                ("invalid json", {"headers": header, "raw": b"{"}, 400),
                ("too large", {"headers": header, "raw": b" " * (serve.RULES_BODY_LIMIT + 1)}, 413)):
            with self.subTest(name):
                options = dict(options)
                status, _payload = self.request("POST", "/api/rules", None if "raw" in options else body, **options)
                self.assertEqual(status, expected)
        self.assertEqual(self.request("POST", "/api/rules", {**body, "scope": "project", "project": "a\nb"},
                                      header)[0], 404)
        for invalid in ({**body, "unexpected": 1}, {**body, "id": "-x"}, {**body, "scope": "everywhere"},
                        {**body, "skill": "two words"},
                        {**body, "skills": {"gemini": "x"}}, {**body, "skills": {"Not An Agent": "x"}}, {**body, "skills": {"codex": "two words"}},
                        {**body, "skills": ["codex"]}, {**body, "skills": {"codex": 5}},
                        {**body, "text": "x" * (rules.MAX_TEXT + 1)}, {**body, "text": 5},
                        {"action": "drop", "id": "a"}, ["not", "an", "object"]):
            with self.subTest(invalid=invalid):
                status, payload = self.request("POST", "/api/rules", invalid, header)
                self.assertEqual(status, 400, payload)
        for method, path in (("PUT", "/api/rules"), ("DELETE", "/api/rules"), ("POST", "/api/graph"),
                             ("POST", "/api/rules?x=1")):
            with self.subTest(method=method, path=path):
                self.assertEqual(self.request(method, path, body, header)[0], 405)
        self.assertEqual(self.listed(secret)["rules"], [])

    def test_an_edit_ticket_works_once_and_only_same_origin(self):
        ticket = map_access.issue_ticket(self.database)
        self.assertEqual(self.request("POST", "/api/session", {"ticket": ticket}, origin=False)[0], 403)
        status, payload = self.request("POST", "/api/session", {"ticket": ticket})
        self.assertEqual(status, 200, payload)
        status, payload = self.request("POST", "/api/session", {"ticket": ticket})
        self.assertEqual((status, payload["code"]), (403, "ticket_invalid"))
        self.assertEqual(self.request("POST", "/api/session", ["list"])[0], 403)

    def agent_change(self, secret, expected=200, **body):
        status, payload = self.request("POST", "/api/agents", body, {map_access.HEADER: secret} if secret else {})
        self.assertEqual(status, expected, payload)
        return payload

    def agents(self, secret=None):
        status, payload = self.request("GET", "/api/agents", headers={map_access.HEADER: secret} if secret else {})
        self.assertEqual(status, 200, payload)
        return payload

    def test_agents_change_only_with_the_edit_secret(self):
        home = self.root / "home"
        write_skill(home / ".gemini" / "skills" / "review", "---\nname: review\n---\n")
        listed = self.agents()
        self.assertEqual(([agent["id"] for agent in listed["agents"]], listed["editing"], listed["problem"]),
                         (list(agents.builtin_ids()), False, None))
        self.assertIn("gemini-cli", [preset["id"] for preset in listed["presets"] if preset["exists"]])
        agent = {"action": "add", "id": "gemini-cli", "name": "Gemini CLI", "folders": ["~/.gemini/skills"]}
        self.assertEqual(self.agent_change(None, 403, **agent)["code"], "not_editing")
        self.assertEqual(self.agent_change("f" * 64, 403, **agent)["code"], "not_editing")
        self.assertFalse(agents.settings_path().exists())
        secret = self.secret()
        self.assertTrue(self.agents(secret)["editing"])
        added = self.agent_change(secret, **agent)
        self.assertEqual((added["results"], added["agent"]["skills"], added["agent"]["builtin"]),
                         ([{"id": "gemini-cli", "status": "created"}], 1, False))
        # One answer carries everything the page shows: the agents and the skill lists.
        self.assertEqual([item["id"] for item in added["listing"]["agents"]], [*agents.builtin_ids(), "gemini-cli"])
        self.assertEqual(sorted(skill["name"] for skill in added["listing"]["catalog"]["skills"]),
                         ["pr-description", "review"])
        self.assertEqual(sorted(skill["name"] for skill in self.agents()["catalog"]["skills"]),
                         ["pr-description", "review"])
        # Skill folders behind the lists stay on the server, and only an editing page learns where
        # the settings file is.
        self.assertTrue(all("roots" not in answer["catalog"] for answer in (added["listing"], self.agents(secret))))
        self.assertEqual(("settings_file" in self.agents(), self.agents(secret)["settings_file"],
                          added["listing"]["settings_file"]), (False, str(agents.settings_path()), str(agents.settings_path())))
        self.assertEqual(self.agent_change(secret, 409, **agent)["code"], "exists")
        # The skill list and the rules follow the registry at once.
        catalog = self.request("GET", "/api/skills")[1]
        self.assertEqual(catalog["agents"][-1], {"id": "gemini-cli", "name": "Gemini CLI"})
        self.assertEqual({skill["name"]: skill["agents"] for skill in catalog["skills"]},
                         {"pr-description": ["codex", "cursor"], "review": ["gemini-cli"]})
        rule = self.change(secret, action="add", id="review", scope="global", text="Review.",
                           skills={"gemini-cli": "review", "codex": "pr-description"})["rule"]
        self.assertEqual(rule["skills"], {"codex": "pr-description", "gemini-cli": "review"})
        self.assertEqual(self.listed()["agents"][-1], {"id": "gemini-cli", "name": "Gemini CLI"})
        version = added["agent"]["updated_at"]
        self.assertEqual(self.agent_change(secret, 409, action="update", id="gemini-cli", name="Late")["code"], "conflict")
        renamed = self.agent_change(secret, action="update", id="gemini-cli", expected_updated_at=version,
                                    name="Gemini", variable="GEMINI_CLI=1")["agent"]
        self.assertEqual((renamed["name"], renamed["variables"]), ("Gemini", ["GEMINI_CLI=1"]))
        # A built-in agent takes adjustments of its skill sources only.
        adjusted = self.agent_change(secret, action="update", id="codex", disable=["agents-skills"])["agent"]
        self.assertEqual([(source["key"], source["enabled"]) for source in adjusted["sources"]][0], ("agents-skills", False))
        self.assertEqual(self.agent_change(secret, 400, action="update", id="codex", name="Mine",
                                           expected_updated_at=adjusted["updated_at"])["code"], "builtin")
        self.assertEqual(self.agent_change(secret, 404, action="update", id="codex", enable=["nothing"],
                                           expected_updated_at=adjusted["updated_at"])["code"], "not_found")
        reset = self.agent_change(secret, action="remove", id="codex", expected_updated_at=adjusted["updated_at"])
        self.assertEqual((reset["results"][0]["status"], reset["agent"]["updated_at"]), ("reset", None))
        self.assertEqual(self.agent_change(secret, action="remove", id="gemini-cli",
                                           expected_updated_at=renamed["updated_at"])["agent"], None)
        self.assertEqual([agent["id"] for agent in self.agents()["agents"]], list(agents.builtin_ids()))
        for invalid in ({"action": "add", "id": "x", "name": "X", "folders": ["relative"]},
                        {"action": "add", "id": "x", "name": "X", "folders": ["~/x"], "unexpected": 1},
                        {"action": "add", "id": "Bad ID", "name": "X", "folders": ["~/x"]},
                        {"action": "update", "id": "claude", "folders": ["~/x"]},
                        {"action": "remove", "id": "claude", "name": "x"}, {"action": "drop", "id": "x"}, ["list"]):
            with self.subTest(invalid=invalid):
                status, payload = self.request("POST", "/api/agents", invalid, {map_access.HEADER: secret})
                self.assertEqual(status, 400, payload)
        # The same origin checks as for rules guard agent changes.
        header = {map_access.HEADER: secret}
        for options, expected in (({"origin": False}, 403), ({"headers": dict(header, Origin="http://evil.test")}, 403),
                                  ({"headers": dict(header, **{"Content-Type": "text/plain"})}, 415)):
            with self.subTest(options=options):
                self.assertEqual(self.request("POST", "/api/agents", agent, **options)[0], expected)
        self.assertEqual(self.request("PUT", "/api/agents", agent, header)[0], 405)
        self.assertEqual(self.request("POST", "/api/agents?x=1", agent, header)[0], 405)

    def test_a_change_that_is_not_one_is_answered_not_dropped(self):
        header = {map_access.HEADER: self.secret()}
        settings = agents.settings_path()
        lone = "half \ud800"
        # Each of these once closed the connection without an answer, or blamed the runtime.
        for path, body in (
                ("/api/agents", {"action": ["add"], "id": "s"}), ("/api/agents", {"action": {}, "id": "s"}),
                ("/api/agents", {"action": "add", "id": "s", "name": "S", "folders": ["~/x"], "variable": "A=" + lone}),
                ("/api/agents", {"action": "update", "id": "claude", "disable": [lone]}),
                ("/api/agents", {"action": "update", "id": "claude", "expected_updated_at": lone, "disable": ["skills"]}),
                ("/api/rules", {"action": ["add"], "id": "s"}),
                ("/api/rules", {"action": "remove", "id": lone, "expected_updated_at": "t"}),
                ("/api/rules", {"action": "remove", "id": "s", "expected_updated_at": lone})):
            with self.subTest(path=path, body=body):
                status, payload = self.request("POST", path, body, header)
                self.assertIn(status, (400, 404, 409), payload)
                for word in ("codec", "unhashable", "runtime"):
                    self.assertNotIn(word, payload["error"])
                if path == "/api/agents":
                    self.assertFalse(settings.parent.exists())
        # A rules worker guards the database in the shared profile directory.
        # Refusing these requests must leave agent settings and their lock absent.
        self.assertFalse(settings.exists())
        self.assertFalse(settings.with_name(settings.name + ".lock").exists())
        self.assertEqual((self.listed()["rules"], [agent["id"] for agent in self.agents()["agents"]]),
                         ([], list(agents.builtin_ids())))

    def test_a_failure_nobody_foresaw_is_answered_too(self):
        header = {map_access.HEADER: self.secret()}
        # The server's log keeps the traceback; here it would only be noise.
        with mock.patch.object(self.server, "handle_error"):
            with mock.patch.object(serve.agent_commands, "listing", side_effect=RuntimeError("inner detail")):
                status, payload = self.request("GET", "/api/agents")
            self.assertEqual((status, payload), (500, {"error": "The map could not answer: RuntimeError",
                                                       "code": "internal"}))
            with mock.patch.object(serve, "agent_change", side_effect=KeyError("inner detail")):
                status, payload = self.request("POST", "/api/agents", {"action": "remove", "id": "x"}, header)
            self.assertEqual((status, payload["code"]), (500, "internal"))
        self.assertEqual(self.request("GET", "/api/agents")[0], 200)

    def test_a_map_that_cannot_write_its_key_says_so(self):
        ticket = map_access.issue_ticket(self.database)
        with mock.patch.object(private_files, "replace", side_effect=PermissionError(13, "Permission denied")):
            status, payload = self.request("POST", "/api/session", {"ticket": ticket})
        self.assertEqual((status, payload["code"]), (503, "unavailable"), payload)
        self.assertIn("Permission denied", payload["error"])
        # The ticket was not spent on a secret nobody got.
        self.assertEqual(self.request("POST", "/api/session", {"ticket": ticket})[0], 200)

    def test_a_change_does_not_wait_behind_readings(self):
        secret = self.secret()
        started, release, answers = threading.Event(), threading.Event(), []
        run = serve._run_rules_request

        def slow_reading(database, operation, *arguments, **options):
            if operation == ["rules", "list"]:
                started.set()
                release.wait(30)
            return run(database, operation, *arguments, **options)
        with mock.patch.object(serve, "_run_rules_request", slow_reading), mock.patch.object(serve, "TURN_TIMEOUT", 1):
            reader = threading.Thread(target=lambda: answers.append(self.request("GET", "/api/rules")), daemon=True)
            reader.start()
            self.assertTrue(started.wait(10))
            # Any client of the port may read; the user's change has a turn of its own.
            self.change(secret, action="add", id="saved", scope="global", text="Saved while a reading waited.")
            # Another reading waits for the first one, and is told to try again when its time is up.
            self.assertEqual(self.request("GET", "/api/rules"), (503, {"error": "The rules are being read; try again",
                                                                       "code": "busy"}))
            release.set()
            reader.join(30)
        self.assertEqual([rule["id"] for rule in answers[0][1]["rules"]], ["saved"])

    def test_a_save_checks_the_current_edit_session_when_its_turn_starts(self):
        for path in ("/api/rules", "/api/agents"):
            with self.subTest(path=path), mock.patch.object(map_access, "authorized", side_effect=[True, False]), \
                    mock.patch.object(serve, "agent_change") as write_agents, \
                    mock.patch.object(serve, "_run_rules_request") as write_rules:
                status, answer = self.request("POST", path, {"action": "add", "id": "sample"})
                self.assertEqual((status, answer["code"]), (403, "not_editing"))
                write_agents.assert_not_called()
                write_rules.assert_not_called()

    def test_a_store_that_another_command_holds_is_busy_not_a_bad_request(self):
        secret = self.secret()
        # What the rules command prints when SQLite gives up waiting for the store.
        code = ("import json, sys; sys.stdin.read(); "
                "sys.stderr.write(json.dumps({'error': 'database is locked', 'code': 'busy'})); sys.exit(1)")
        with mock.patch.object(serve, "runtime_command", return_value=[sys.executable, "-I", "-c", code]):
            payload = self.change(secret, 503, action="add", id="late", scope="global", text="x")
            status, failed = self.request("GET", "/api/rules")
        self.assertEqual(payload, {"error": "database is locked", "code": "busy"})
        self.assertEqual((status, failed["code"]), (503, "busy"))
        # Failure to open the private reader or load its runtime must not expose installation paths.
        with mock.patch.object(serve, "runtime_command", side_effect=OSError("private-path")):
            status, failed = self.request("GET", "/api/rules")
        self.assertEqual((status, failed["code"]), (503, "unavailable"))
        self.assertNotIn("private-path", str(failed))

    def test_a_key_that_cannot_be_read_now_is_not_taken_for_none(self):
        secret = self.secret()
        header = {map_access.HEADER: secret}
        with mock.patch.object(map_access, "secret", side_effect=OSError(errno.EMFILE, "Too many open files")):
            for method, path, body in (("GET", "/api/rules", None), ("GET", "/api/agents", None),
                                       ("POST", "/api/rules", {"action": "add", "id": "x", "scope": "global",
                                                               "text": "x"})):
                with self.subTest(method=method, path=path):
                    status, payload = self.request(method, path, body, header)
                    self.assertEqual((status, payload["code"]), (503, "unavailable"), payload)
        self.assertEqual((self.listed(secret)["editing"], self.listed()["rules"]), (True, []))

    def test_a_failure_is_logged_even_when_the_client_has_gone(self):
        class Gone(serve.handler_for(self.database)):
            def __init__(self):
                pass

            def send_data(self, *_arguments, **_options):
                raise BrokenPipeError("the client closed the connection")

        # What the server's log receives is the failure, not the broken pipe of its answer.
        with self.assertRaises(RuntimeError):
            Gone().answer(lambda: (_ for _ in ()).throw(RuntimeError("inner")))

    def test_nothing_follows_an_answer_already_sent(self):
        class Late(serve.handler_for(self.database)):
            def get(self):
                self.send_data(200, {"ok": True})
                raise RuntimeError("after the answer")
        server = serve.LoopbackHTTPServer(("127.0.0.1", 0), Late)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        port, received = server.server_address[1], b""
        with mock.patch.object(server, "handle_error"):
            with socket.create_connection(("127.0.0.1", port), timeout=10) as client:
                client.sendall(b"GET /api/health HTTP/1.0\r\n\r\n")
                while True:
                    chunk = client.recv(65536)
                    if not chunk:
                        break
                    received += chunk
        self.assertEqual(received.count(b"HTTP/1.0 "), 1, received)
        self.assertIn(b'{"ok": true}', received)

    def test_an_agents_change_does_not_wait_behind_readings(self):
        secret = self.secret()
        started, release, answers = threading.Event(), threading.Event(), []
        listing = agent_commands.listing

        def slow(*arguments, **options):
            if not started.is_set():
                started.set()
                release.wait(30)
            return listing(*arguments, **options)
        with mock.patch.object(serve.agent_commands, "listing", slow), mock.patch.object(serve, "TURN_TIMEOUT", 2):
            reader = threading.Thread(target=lambda: answers.append(self.request("GET", "/api/agents")), daemon=True)
            reader.start()
            self.assertTrue(started.wait(10))
            added = self.agent_change(secret, action="add", id="quick", name="Quick", folders=["~/team"])
            release.set()
            reader.join(30)
        self.assertEqual((added["results"], answers[0][0]), ([{"id": "quick", "status": "created"}], 200))
        # What a refusal is about travels to the page beside its code.
        refused = self.agent_change(secret, 409, action="update", id="claude", add_folders=["~/.claude/skills"])
        self.assertEqual((refused["code"], refused["subject"]), ("exists", "source"))

    def test_an_agents_change_waits_for_another_only_so_long(self):
        secret = self.secret()
        inside, release = threading.Event(), threading.Event()
        change = serve.agent_change

        def slow(body):
            inside.set()
            release.wait(30)
            return change(body)
        with mock.patch.object(serve, "agent_change", slow), mock.patch.object(serve, "TURN_TIMEOUT", 1):
            first = threading.Thread(target=lambda: self.request("POST", "/api/agents", {
                "action": "add", "id": "first", "name": "First", "folders": ["~/team"]}, {map_access.HEADER: secret}),
                daemon=True)
            first.start()
            self.assertTrue(inside.wait(10))
            refused = self.agent_change(secret, 503, action="add", id="second", name="Second", folders=["~/team"])
            release.set()
            first.join(30)
        self.assertEqual(refused["code"], "busy")

    def test_a_body_that_is_null_or_too_deep_is_answered(self):
        header = {map_access.HEADER: self.secret()}
        # null once left the connection without an answer.
        self.assertEqual(self.request("POST", "/api/session", raw=b"null")[1]["code"], "ticket_invalid")
        status, payload = self.request("POST", "/api/rules", headers=header, raw=b"null")
        self.assertEqual(status, 400)
        self.assertIn("A rule change is an object", payload["error"])
        status, payload = self.request("POST", "/api/agents", headers=header, raw=b"null")
        self.assertEqual((status, payload["code"]), (400, "invalid_request"))
        # Some Pythons parse far deeper than they can write back: no change nests that deep.
        deep = b'{"action":"add","id":"d","scope":"global","text":"x","source":' + b"[" * 40 + b"]" * 40 + b"}"
        for path in ("/api/rules", "/api/agents"):
            with self.subTest(path=path):
                self.assertEqual(self.request("POST", path, headers=header, raw=deep),
                                 (400, {"error": "Invalid JSON", "code": "invalid_request"}))
        self.assertEqual(self.listed()["rules"], [])

    def test_a_reading_page_is_not_told_where_the_settings_are(self):
        secret = self.secret()
        path = agents.settings_path()
        path.parent.mkdir(parents=True)
        for text, reason in (("{not json", "Expecting"),
                             ('{"version":1,"agents":{"x":{"updated_at":"t","name":"X","folders":[{"path":"~/x",'
                              '"enabled":true}],"deep":' + "[" * 100000 + "]" * 100000 + "}}}", "nested too deeply")):
            with self.subTest(reason=reason):
                path.write_text(text, encoding="utf-8")
                agents.forget_settings()
                reading, editing = self.agents(), self.agents(secret)
                # The path names the user; a page that only reads learns that there is a problem, not where.
                self.assertTrue(reading["problem"])
                self.assertNotIn(str(self.root), json.dumps(reading))
                self.assertIn(str(path), editing["problem"])
                self.assertIn(reason, editing["problem"])
                self.assertEqual([agent["id"] for agent in reading["agents"]], list(agents.builtin_ids()))
                refused = self.agent_change(secret, 409, action="update", id="claude", disable=["skills"])
                self.assertEqual((refused["code"], reason in refused["error"]), ("settings", True))
                self.assertEqual(self.listed()["agents"], agents.describe(entries={}))
                # The rules answer says so too, and the place only to an editing page.
                self.assertEqual(self.listed()["agent_settings_problem"]["error"], serve.SETTINGS_PROBLEM)
                self.assertIn(str(path), self.listed(secret)["agent_settings_problem"]["error"])

    def test_health_and_installed_skills(self):
        status, health = self.request("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertIn("rules_editor", health["capabilities"])
        self.assertIn("agents_editor", health["capabilities"])
        status, catalog = self.request("GET", "/api/skills")
        self.assertEqual(status, 200)
        self.assertEqual(catalog["skills"], [{"name": "pr-description", "description": "Writes pull request descriptions.",
                                              "kind": "skills", "agents": ["codex", "cursor"]}])
        self.assertNotIn("roots", catalog)
        self.assertEqual(health["store_arguments"], ["--workspace", "default", "--db", str(self.database)])

    def test_a_command_names_the_workspace_only_when_the_name_leads_to_this_store(self):
        own = config.resolve_settings(workspace="default").database
        # The default workspace is named with the file: --db alone is refused in a terminal whose
        # current workspace is a named one.
        by_file = ["--workspace", "default", "--db", str(self.database)]
        self.assertEqual(serve.store_arguments(own, None, "default"), ["--workspace", "default", "--db", str(own)])
        # A map started with --db keeps the workspace's name and shows another file.
        self.assertEqual(serve.store_arguments(self.database, None, "default"), by_file)
        # What selected storage for the map's own process says nothing about the user's terminal.
        with mock.patch.dict(os.environ, {"RICHI_DB": str(self.database), "RICHI_DATA_DIR": str(self.root)}):
            self.assertEqual(serve.store_arguments(self.database, None, "default"), by_file)
            self.assertEqual(serve.store_arguments(own, None, "default"), ["--workspace", "default", "--db", str(own)])
            # The launcher resolves a name with the variables it is given, the process's own by default.
            self.assertEqual((config.resolve_settings(workspace="default").database,
                              config.resolve_settings(workspace="default", environ={}).database), (self.database, own))
        settings = self.root / "config.json"
        self.assertEqual(serve.store_arguments(self.database, settings, None, True),
                         ["--config", str(settings), "--db", str(self.database)])
        workspaces.create_workspace("named")
        named = config.resolve_settings(workspace="named").database
        self.assertEqual(serve.store_arguments(named, None, "named"), ["--workspace", "named"])
        # An installed launcher older than this runtime cannot resolve the name by itself: the file is named.
        with mock.patch.object(serve, "resolve_settings", lambda workspace=None: config.resolve_settings(workspace=workspace)):
            self.assertEqual(serve.store_arguments(named, None, "named"), ["--workspace", "default", "--db", str(named)])
        for workspace in ("no-such-workspace", "Not A Name", None):
            self.assertEqual(serve.store_arguments(self.database, None, workspace), by_file)


if __name__ == "__main__":
    unittest.main()
