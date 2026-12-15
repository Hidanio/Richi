"""Package 5 tests: bilingual documentation parity, links/anchors, and code-to-doc contracts (B-10)."""

import argparse
from contextlib import closing, redirect_stderr, redirect_stdout
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from cli_environment import cli_environment
from richi import agents, cli_help, memory
from richi_launcher import cli as launcher_cli

ROOT = Path(__file__).resolve().parents[1]

SCENARIO_DOC_PAIRS = (
    ("docs/SCENARIOS.md", "docs/SCENARIOS.ru.md"),
    ("skills/richi/references/SCENARIOS.md", "skills/richi/references/SCENARIOS.ru.md"),
    ("skills/richi/references/SCENARIOS_EVAL.md", "skills/richi/references/SCENARIOS_EVAL.ru.md"),
)

ALL_TOUCHED_DOC_PAIRS = SCENARIO_DOC_PAIRS + (
    ("README.md", "README.ru.md"),
    ("CONTRIBUTING.md", "CONTRIBUTING.ru.md"),
    ("docs/CLI.md", "docs/CLI.ru.md"),
    ("docs/MIGRATION.md", "docs/MIGRATION.ru.md"),
    ("docs/SETUP.md", "docs/SETUP.ru.md"),
    ("docs/STORAGE.md", "docs/STORAGE.ru.md"),
    ("docs/TOOLS.md", "docs/TOOLS.ru.md"),
    ("docs/UPDATES.md", "docs/UPDATES.ru.md"),
    ("skills/richi/SKILL.md", "skills/richi/SKILL.ru.md"),
    ("skills/richi/references/ARTIFACTS.md", "skills/richi/references/ARTIFACTS.ru.md"),
    ("skills/richi/references/CLI.md", "skills/richi/references/CLI.ru.md"),
    ("skills/richi/references/DIAGNOSTICS.md", "skills/richi/references/DIAGNOSTICS.ru.md"),
    ("skills/richi/references/GRAPH.md", "skills/richi/references/GRAPH.ru.md"),
    ("skills/richi/references/RULES.md", "skills/richi/references/RULES.ru.md"),
    ("skills/richi/references/TOOLS.md", "skills/richi/references/TOOLS.ru.md"),
)

UNTRANSLATED_DOCS = frozenset({"AGENTS.md", "LICENSE.md"})

FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*([^\s]*)")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
ANCHOR_TAG_RE = re.compile(r'<a\s+id="([^"]+)"\s*>', re.IGNORECASE)
INLINE_CODE_RE = re.compile(r"`([^`]*)`")
MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]+\]\(([^)\s]+)\)")
CLI_FLAG_RE = re.compile(r"(?<![A-Za-z0-9_-])(--[a-z][a-z0-9-]*)(?![A-Za-z0-9_-])")
NUMBER_RE = re.compile(r"\b\d+\b")


def _strip_code_with_lineno(md_text):
    """Return (1-based lineno, masked_line) for non-fenced lines with inline code masked out."""
    out = []
    fence = None
    for idx, line in enumerate(md_text.splitlines(), start=1):
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if fence is None:
                fence = marker[0] * len(marker)
            elif line.lstrip().startswith(fence[0] * len(fence)):
                fence = None
            continue
        if fence is None:
            out.append((idx, INLINE_CODE_RE.sub("``", line)))
    return out


def _doc_structure(md_text):
    """Extract heading levels, code-fence count, table row counts, and per-H2 (flags, numbers)."""
    levels = []
    fences = 0
    tables = []
    cur_table = 0
    sections = [{"flags": set(), "numbers": set()}]
    fence = None
    fence_lang = ""
    for line in md_text.splitlines():
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if fence is None:
                if cur_table:
                    tables.append(cur_table)
                    cur_table = 0
                fence = marker[0] * len(marker)
                fence_lang = (m.group(2) or "").lower()
                fences += 1
            elif line.lstrip().startswith(fence[0] * len(fence)):
                fence = None
                fence_lang = ""
            continue
        if fence is not None:
            if fence_lang in ("", "sh", "bash", "shell", "zsh", "console"):
                if not line.lstrip().startswith("#"):
                    sections[-1]["flags"].update(CLI_FLAG_RE.findall(line))
                    sections[-1]["numbers"].update(NUMBER_RE.findall(line))
            continue

        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|"):
            cur_table += 1
        elif cur_table:
            tables.append(cur_table)
            cur_table = 0

        hm = HEADING_RE.match(line)
        if hm:
            lvl = len(hm.group(1))
            levels.append(lvl)
            if lvl == 2:
                sections.append({"flags": set(), "numbers": set()})

        for span in INLINE_CODE_RE.findall(line):
            sections[-1]["flags"].update(CLI_FLAG_RE.findall(span))
        sections[-1]["numbers"].update(NUMBER_RE.findall(line))
    if cur_table:
        tables.append(cur_table)
    return levels, fences, tables, sections


def _all_cli_options():
    opts = set()

    def walk(parser):
        for action in parser._actions:
            for opt in action.option_strings:
                if opt.startswith("--"):
                    opts.add(opt)
            if isinstance(action, argparse._SubParsersAction):
                for sub in action.choices.values():
                    walk(sub)

    walk(cli_help.decorate(memory.parser()))
    for sub in launcher_cli.launcher_parsers().values():
        walk(sub)
    return opts


def _github_slug(heading_text):
    clean = re.sub(r"`([^`]*)`", r"\1", heading_text)
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", clean)
    clean = clean.strip().lower()
    slug = re.sub(r"[^\w\s-]", "", clean, flags=re.UNICODE)
    return re.sub(r"\s+", "-", slug)


def _anchors_in_file(path):
    text = path.read_text(encoding="utf-8")
    anchors = set(ANCHOR_TAG_RE.findall(text))
    fence = None
    for line in text.splitlines():
        m = FENCE_RE.match(line)
        if m:
            marker = m.group(1)
            if fence is None:
                fence = marker[0] * len(marker)
            elif line.lstrip().startswith(fence[0] * len(fence)):
                fence = None
            continue
        if fence is None:
            hm = HEADING_RE.match(line)
            if hm:
                anchors.add(_github_slug(hm.group(2)))
    return anchors


def _load_check_cli_docs():
    spec = importlib.util.spec_from_file_location("check_cli_docs", ROOT / "scripts" / "check_cli_docs.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class ScenarioPackage5DocsTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self._env = mock.patch.dict(os.environ, cli_environment(self.root), clear=True)
        self._env.start()
        self.addCleanup(self._env.stop)
        self.db = self.root / "data" / "memory.sqlite3"

    def _run_cli(self, *args, stdin_text=None, chat=None, db=None):
        argv = ["--db", str(db or self.db)]
        if chat:
            argv.extend(["--chat", chat])
        argv.extend(args)
        out, err = io.StringIO(), io.StringIO()
        stdin = io.StringIO(stdin_text or "")
        with mock.patch("sys.stdin", stdin), redirect_stdout(out), redirect_stderr(err):
            rc = memory.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_docs_gate_and_legacy_skill_mirror(self):
        checker = _load_check_cli_docs()
        problems = checker.check(checker.current(ROOT))
        self.assertEqual(problems, [])

        richi_skill = (ROOT / "skills" / "richi" / "SKILL.md").read_bytes()
        legacy_skill = (ROOT / "skills" / "project-memory" / "SKILL.md").read_bytes()
        self.assertEqual(richi_skill, legacy_skill, "skills/project-memory/SKILL.md must mirror skills/richi/SKILL.md")

        refs_dir = ROOT / "skills" / "richi" / "references"
        legacy_refs = ROOT / "skills" / "project-memory" / "references"
        for ref_file in sorted(refs_dir.glob("*.md")):
            mirror = legacy_refs / ref_file.name
            self.assertTrue(mirror.exists(), f"Missing symlink in project-memory/references: {ref_file.name}")
            self.assertEqual(mirror.resolve(), ref_file.resolve())

    def test_bilingual_structure_relative_links_anchors_and_schema8_consistency(self):
        self.assertEqual(memory.SCHEMA, 8)
        valid_cli_opts = _all_cli_options()

        for en_rel, ru_rel in SCENARIO_DOC_PAIRS:
            en_levels, en_fences, en_tables, en_secs = _doc_structure((ROOT / en_rel).read_text(encoding="utf-8"))
            ru_levels, ru_fences, ru_tables, ru_secs = _doc_structure((ROOT / ru_rel).read_text(encoding="utf-8"))
            self.assertEqual(en_levels, ru_levels, f"Heading structure mismatch between {en_rel} and {ru_rel}")
            self.assertEqual(en_fences, ru_fences, f"Code block count mismatch between {en_rel} and {ru_rel}")
            self.assertEqual(en_tables, ru_tables, f"Markdown table row counts mismatch between {en_rel} and {ru_rel}")
            self.assertEqual(len(en_secs), len(ru_secs))
            for idx, (sec_en, sec_ru) in enumerate(zip(en_secs, ru_secs)):
                for rel, sec in ((en_rel, sec_en), (ru_rel, sec_ru)):
                    unknown_flags = sec["flags"] - valid_cli_opts
                    self.assertEqual(unknown_flags, set(), f"Unknown CLI flag(s) {unknown_flags} in {rel} section {idx}")
                self.assertEqual(
                    sec_en["flags"], sec_ru["flags"],
                    f"CLI --flag set mismatch in section {idx} between {en_rel} and {ru_rel}",
                )
                self.assertEqual(
                    sec_en["numbers"], sec_ru["numbers"],
                    f"Numeric constant set mismatch in section {idx} between {en_rel} and {ru_rel}",
                )

        anchor_cache = {}
        for en_rel, ru_rel in ALL_TOUCHED_DOC_PAIRS:
            en_path = (ROOT / en_rel).resolve()
            ru_path = (ROOT / ru_rel).resolve()
            for rel in (en_rel, ru_rel):
                src = ROOT / rel
                is_ru = rel.endswith(".ru.md")
                counterpart = en_path if is_ru else ru_path
                self.assertTrue(src.is_file(), f"Missing doc file: {rel}")
                for lineno, line in _strip_code_with_lineno(src.read_text(encoding="utf-8")):
                    is_lang_switcher = lineno <= 12 and "English" in line and "Русский" in line
                    for raw_target in MD_LINK_RE.findall(line):
                        if raw_target.startswith(("http://", "https://", "mailto:")):
                            continue
                        path_part, sep, frag = raw_target.partition("#")
                        target = (src.parent / path_part).resolve() if path_part else src.resolve()
                        self.assertTrue(target.is_file(), f"Broken link {raw_target!r} in {rel}:{lineno}")
                        if (
                            path_part
                            and target.suffix == ".md"
                            and not (is_lang_switcher and target == counterpart)
                            and target.name not in UNTRANSLATED_DOCS
                        ):
                            if is_ru:
                                self.assertTrue(
                                    target.name.endswith(".ru.md"),
                                    f"Russian doc {rel}:{lineno} links to English {raw_target!r}",
                                )
                            else:
                                self.assertFalse(
                                    target.name.endswith(".ru.md"),
                                    f"English doc {rel}:{lineno} links to Russian {raw_target!r}",
                                )
                        if sep and frag:
                            anchors = anchor_cache.setdefault(target, _anchors_in_file(target))
                            self.assertIn(frag, anchors, f"Broken anchor #{frag} in {rel}:{lineno} -> {target.relative_to(ROOT)}")

        # Whitespace-normalized guard against stale schema-6/7-as-latest or false contract claims
        forbidden_stale_phrases = (
            "supports database schemas 1 through 6",
            "supports database schemas 1 through 7",
            "Core commands support schemas 1 through 6",
            "Core commands support schemas 1 through 7",
            "It supports schemas 1 through 6",
            "It supports schemas 1 through 7",
            "New stores use schema 6",
            "New stores use schema 7",
            "New databases use schema 6",
            "New databases use schema 7",
            "schemas 2 through 6",
            "schemas 2 through 7",
            "схемы базы от 1 до 6",
            "схемы базы от 1 до 7",
            "поддерживают схемы от 1 до 6",
            "поддерживают схемы от 1 до 7",
            "поддерживает схемы от 1 до 6",
            "поддерживает схемы от 1 до 7",
            "создаются со схемой 6",
            "создаются со схемой 7",
            "схемы 2–6",
            "схемы 2–7",
            "claude-v1",
            "kept_steps",
            "recomputed_steps",
            "from_step",
            "fork-run",
            "resolved from `HEAD` automatically",
            "автоматически снимается с `HEAD`",
        )
        for en_rel, ru_rel in ALL_TOUCHED_DOC_PAIRS:
            for rel in (en_rel, ru_rel):
                norm_text = " ".join((ROOT / rel).read_text(encoding="utf-8").split())
                for bad in forbidden_stale_phrases:
                    self.assertNotIn(bad, norm_text, f"Stale token {bad!r} found in {rel}")

        self.assertIn("Unlinked dated reports under `docs/`", (ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8"))
        self.assertIn("Несвязанные датированные отчёты в `docs/`", (ROOT / "CONTRIBUTING.ru.md").read_text(encoding="utf-8"))

    def test_documented_flags_protocols_and_live_runtime_contracts(self):
        # 1. Parser-level range checks fail with usage_error before opening SQLite (P5-ARCH-01)
        never_db = self.root / "never-created" / "missing.sqlite3"
        for bad_argv in (
            ("scenario", "hook", "stop", "--max-continuations", "999"),
            ("scenario", "hook", "session-start", "--max-continuations", "0"),
            ("scenario", "stats", "--version", "0"),
            ("scenario", "log", "--entries", "0"),
        ):
            rc_bad, _, err_bad = self._run_cli(*bad_argv, db=never_db)
            self.assertNotEqual(rc_bad, 0, f"Expected parser rejection for {bad_argv}")
            self.assertEqual(json.loads(err_bad)["code"], "usage_error")
            self.assertFalse(never_db.exists())

        # 2. Verify HOOK_PROTOCOLS matches docs/SCENARIOS*.md
        for rel in ("docs/SCENARIOS.md", "docs/SCENARIOS.ru.md"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            for proto in agents.HOOK_PROTOCOLS:
                self.assertIn(f"`{proto}`", txt, f"Hook protocol {proto!r} missing in {rel}")
            self.assertIn("`active_scenarios`", txt)
            self.assertIn("`unclaimed_runs`", txt)

        # 3. Verify SCENARIOS*.md and SCENARIOS_EVAL*.md document all key Package 1-5 contracts symmetrically
        for rel in ("skills/richi/references/SCENARIOS.md", "skills/richi/references/SCENARIOS.ru.md"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            for token in (
                "richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]",
                "`artifact_uri_contract`",
                "`artifact_task_id`",
                "`artifact_put_hint`",
                "`authorable`",
                "`params.verified_by`",
                "`verified_at`",
                "`scenario:<id>@v<version>`",
                "`<kind>:scenario-<run_id>-<step_id>`",
                "`--expected-revision N`",
                "`--fail-on-reject`",
                '"report_rejected"',
                "`active_scenarios.unclaimed_runs`",
                "`referenced_scenarios`",
                "`missing_scenarios`",
                "`block-context-preflight`",
                "`block-evidence-anchor`",
                "`run_id`",
            ):
                self.assertIn(token, txt, f"Contract token {token!r} missing in {rel}")

        for rel in ("skills/richi/references/SCENARIOS_EVAL.md", "skills/richi/references/SCENARIOS_EVAL.ru.md"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            for token in (
                "`--current-fp`",
                "`--rev REV`",
                "`--title TEXT`",
                "`created_rev`",
                "`parent_run_id`",
                "`fork_from`",
                "`frozen_steps`",
                "`recompute_steps`",
                "`kpis.fp_health`",
                "`fp_patterns`",
                "`likely_fixed`",
                "`unmatched_finding_ids`",
                "`not_found`",
                "`sub_scenarios`",
                '"trust_required"',
            ):
                self.assertIn(token, txt, f"Contract token {token!r} missing in {rel}")

        # 4. Verify documented contracts against actual live CLI execution on a synthetic repo/store!
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=repo, check=True)
        subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)
        (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "add", "app.py"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True)
        head_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()

        self.assertEqual(self._run_cli("init")[0], 0)
        self.assertEqual(self._run_cli("project", "add", str(repo), "--id", "svc")[0], 0)
        with closing(sqlite3.connect(self.db)) as conn:
            store_uuid = conn.execute("SELECT value FROM metadata WHERE key = 'artifact_store_uuid'").fetchone()[0]

        rc_cat, out_cat, _ = self._run_cli("scenario", "catalog")
        self.assertEqual(rc_cat, 0)
        cat = json.loads(out_cat)
        self.assertEqual(
            cat["artifact_uri_contract"],
            "richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]",
        )
        authorable_blocks = [b for b in cat["step_blocks"] if b["authorable"]]
        planned_blocks = [b for b in cat["step_blocks"] if b.get("status") == "planned" and not b["authorable"]]
        self.assertEqual(len(authorable_blocks), 12)
        self.assertIn("scenario", {b["type"] for b in authorable_blocks})
        self.assertIn("storage", {b["type"] for b in authorable_blocks})
        self.assertEqual({b["type"] for b in planned_blocks}, {"artifact.fetch", "artifact.publish"})

        # Terminal-started prod run -> active_scenarios.unclaimed_runs in rules show, unclaimed_runs in session-start
        rc_run, out_run, _ = self._run_cli("--project-path", str(repo), "scenario", "run", "review", "--input", "depth=fast")
        self.assertEqual(rc_run, 0)
        rid = json.loads(out_run)["run_id"]

        rc_rules, out_rules, _ = self._run_cli("--project-path", str(repo), "rules", "show", chat="claude:c1")
        self.assertEqual(rc_rules, 0)
        rules_payload = json.loads(out_rules)
        self.assertEqual([r["run_id"] for r in rules_payload["active_scenarios"]["unclaimed_runs"]], [rid])

        rc_hook, out_hook, _ = self._run_cli(
            "--project-path", str(repo), "scenario", "hook", "session-start", "--format", "richi", chat="claude:c1"
        )
        self.assertEqual(rc_hook, 0)
        self.assertEqual([r["run_id"] for r in json.loads(out_hook)["unclaimed_runs"]], [rid])

        rc_runs, out_runs, _ = self._run_cli("scenario", "runs", "--active")
        self.assertEqual(rc_runs, 0)
        run_row = json.loads(out_runs)["runs"][0]
        self.assertEqual(run_row["run_id"], rid)
        self.assertNotIn("id", run_row)

        # Ready AND claimed steps on project-scoped prod runs expose artifact_task_id + artifact_put_hint (P5-CRIT-05)
        rc_ready, out_ready, _ = self._run_cli("--project-path", str(repo), "scenario", "next", rid, chat="claude:c1")
        self.assertEqual(rc_ready, 0)
        ready_step = json.loads(out_ready)["step"]
        self.assertEqual(ready_step["status"], "ready")
        self.assertIn("artifact_task_id", ready_step)
        self.assertIn("artifact_put_hint", ready_step)

        rc_next, out_next, _ = self._run_cli(
            "--project-path", str(repo), "scenario", "next", rid, "--claim", chat="claude:c1"
        )
        self.assertEqual(rc_next, 0)
        step = json.loads(out_next)["step"]
        self.assertIn("artifact_task_id", step)
        self.assertIn("artifact_put_hint", step)

        rc_rej, _, err_rej = self._run_cli(
            "--project-path", str(repo), "scenario", "report", rid, step["id"],
            "--fail-on-reject", "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "bad", "data": {}}),
            chat="claude:c1",
        )
        self.assertEqual(rc_rej, 1)
        self.assertEqual(json.loads(err_rej)["code"], "report_rejected")

        # Valid report with 1 grounded finding -> test feedback contracts (P5-CRIT-01, P5-CRIT-06) + fork contracts
        rc_ok, _, _ = self._run_cli(
            "--project-path", str(repo), "scenario", "report", rid, step["id"], "--json", "-",
            stdin_text=json.dumps({
                "status": "done", "summary": "1 finding",
                "data": {"findings": [{
                    "file": "app.py", "line": 1, "severity": "P1",
                    "title": "Unused global x", "evidence": "Line 1 defines x = 1 without using it",
                }]},
            }),
            chat="claude:c1",
        )
        self.assertEqual(rc_ok, 0)

        st_payload = json.loads(self._run_cli("scenario", "status", rid, "--findings")[1])
        real_fid = st_payload["findings"][0]["finding_id"]

        rc_unm, out_unm, _ = self._run_cli(
            "scenario", "feedback", rid, "--finding", "f:000000000000", "--verdict", "valid_nit"
        )
        self.assertEqual(rc_unm, 0)
        self.assertEqual(json.loads(out_unm)["unmatched_finding_ids"], ["f:000000000000"])

        rc_unm_fp, _, err_unm_fp = self._run_cli(
            "scenario", "feedback", rid, "--finding", "f:000000000000", "--verdict", "false_positive",
            "--remember-pattern", "--scope-path", "app.py", "--safety-condition", "Validated upstream by caller",
        )
        self.assertEqual(rc_unm_fp, 1)
        self.assertEqual(json.loads(err_unm_fp)["code"], "not_found")

        rc_fp, out_fp, _ = self._run_cli(
            "--project-path", str(repo), "scenario", "feedback", rid, "--finding", real_fid,
            "--verdict", "false_positive", "--resolution", "wont_fix", "--remember-pattern",
            "--scope-path", "app.py", "--safety-condition", "Validated upstream by caller",
            "--rev", head_sha, "--title", "Custom FP Title",
        )
        self.assertEqual(rc_fp, 0)
        pat_id = json.loads(out_fp)["recorded_patterns"][0]["entry_id"]
        pat_entry = json.loads(self._run_cli("entry", "get", pat_id)[1])
        self.assertEqual(pat_entry["title"], "Custom FP Title")
        self.assertIn(f"Created rev: {head_sha}", pat_entry["summary"])

        rc_fork, out_fork, _ = self._run_cli("scenario", "fork", rid, "--from", "decision", "--dry-run")
        self.assertEqual(rc_fork, 0)
        fork_payload = json.loads(out_fork)
        for key in ("parent_run_id", "fork_from", "frozen_steps", "recompute_steps"):
            self.assertIn(key, fork_payload)

        rc_fork_real, out_fork_real, _ = self._run_cli(
            "--project-path", str(repo), "scenario", "fork", rid, "--from", "decision", chat="claude:c1"
        )
        self.assertEqual(rc_fork_real, 0)
        fork_real = json.loads(out_fork_real)
        for key in ("run_id", "parent_run_id", "fork_from", "frozen_steps", "recompute_steps"):
            self.assertIn(key, fork_real)

        # Review hub returns kpis.fp_health + fp_patterns
        rc_hub, out_hub, _ = self._run_cli("scenario", "review-hub", "--project", "svc")
        self.assertEqual(rc_hub, 0)
        hub = json.loads(out_hub)
        self.assertEqual(set(hub["kpis"]["fp_health"]), {"total", "fresh", "stale"})
        self.assertIn("fp_patterns", hub)

        # Export + import --inspect (exit 0) vs unapproved import (exit 1 trust_required)
        exported = self.root / "exported.json"
        self.assertEqual(self._run_cli("scenario", "export", "review", "--builtin", "--out", str(exported))[0], 0)
        rc_insp, out_insp, _ = self._run_cli("scenario", "import", str(exported), "--project", "svc", "--inspect")
        self.assertEqual(rc_insp, 0)
        for key in ("sha256", "requires_trust", "already_trusted", "security_summary"):
            self.assertIn(key, json.loads(out_insp))
        rc_imp_err, _, err_imp = self._run_cli("scenario", "import", str(exported), "--project", "svc")
        self.assertEqual(rc_imp_err, 1)
        self.assertEqual(json.loads(err_imp)["code"], "trust_required")

        # Golden + eval --current-fp + eval artifact URI store_uuid check (P5-CRIT-05)
        case_json = json.dumps({
            "id": "g1", "title": "Case", "project_id": "svc",
            "base_rev": head_sha, "head_rev": head_sha, "commit_time": "2026-11-20T12:00:00Z",
            "expected_bugs": [{"id": "b1", "file": "app.py", "line_range": [1, 1], "description": "Bug"}],
        })
        self.assertEqual(self._run_cli("scenario", "golden", "add", "--json", "-", stdin_text=case_json)[0], 0)
        rc_ev, out_ev, _ = self._run_cli(
            "--project-path", str(repo), "scenario", "eval", "review", "--input", "depth=fast",
            "--case", "g1", "--memory-mode", "with_fp_only", "--current-fp", chat="claude:c1",
        )
        self.assertEqual(rc_ev, 0)
        ev_payload = json.loads(out_ev)
        self.assertTrue(ev_payload["current_fp"])
        ev_rid = ev_payload["run_id"]
        ev_step = json.loads(
            self._run_cli("--project-path", str(repo), "scenario", "next", ev_rid, "--claim", chat="claude:c1")[1]
        )["step"]["id"]

        bad_store_uri = "richi://artifact/00000000-0000-4000-8000-000000000099/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2"
        ev_rej = json.loads(self._run_cli(
            "--project-path", str(repo), "scenario", "report", ev_rid, ev_step, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "s", "data": {"findings": []}, "artifacts": [bad_store_uri]}),
            chat="claude:c1",
        )[1])
        self.assertEqual(ev_rej["status"], "rejected")
        self.assertTrue(any("workspace_mismatch" in r for r in ev_rej["reasons"]))

        ok_store_uri = f"richi://artifact/{store_uuid}/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2"
        ev_acc = json.loads(self._run_cli(
            "--project-path", str(repo), "scenario", "report", ev_rid, ev_step, "--json", "-",
            stdin_text=json.dumps({"status": "done", "summary": "s", "data": {"findings": []}, "artifacts": [ok_store_uri]}),
            chat="claude:c1",
        )[1])
        self.assertEqual(ev_acc["status"], "accepted")


if __name__ == "__main__":
    unittest.main()
