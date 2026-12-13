"""Declarative platform registry for Richi Scenarios: capabilities, step blocks, checks, and domain views.

This module is the single source of truth for both agents (`richi scenario catalog`) and the
Map UI (`map_snapshot["platform"]`). New subsystems (such as Artifact Storage) and new domain
views plug into this registry without hardcoding schema version numbers or duplicating lists.
"""

SCENARIO_TABLES = frozenset({"scenario_runs", "scenario_steps", "scenario_events"})
ARTIFACT_TABLES = frozenset({
    "artifact_catalog",
    "artifact_versions",
    "artifact_files",
    "artifact_blobs",
    "artifact_projects",
    "artifact_tasks",
    "artifact_file_links",
})


def existing_tables(conn):
    """Return the set of table names currently present in SQLite."""
    if conn is None:
        return set()
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }


def has_scenario_tables(conn):
    """True when all scenario execution tables exist (schema 8+)."""
    return SCENARIO_TABLES.issubset(existing_tables(conn))


def has_artifact_tables(conn):
    """True when the Richi Artifact Storage tables exist in this database."""
    return ARTIFACT_TABLES.issubset(existing_tables(conn))


def detect_capabilities(conn):
    """Detect active Richi platform capabilities from live database tables."""
    tables = existing_tables(conn)
    has_scn = SCENARIO_TABLES.issubset(tables)
    has_art = ARTIFACT_TABLES.issubset(tables)
    return {
        "scenarios": has_scn,
        "review_hub": has_scn,
        "process_memory": has_scn,
        "artifacts": has_art,
    }


# Declarative catalog of built-in checks (single source of truth for validation, preflight, UI, agents).
CHECK_REGISTRY = {
    "data_required": {
        "required_fields": ("path",),
        "optional_fields": (),
        "project_bound": False,
        "description": "Require a non-null field at report.data.<path>.",
    },
    "min_items": {
        "required_fields": ("path", "count"),
        "optional_fields": (),
        "project_bound": False,
        "description": "Require report.data.<path> to be a list with at least <count> items.",
    },
    "exit_code": {
        "required_fields": ("expect",),
        "optional_fields": (),
        "project_bound": False,
        "description": "Require command report.exit_code to match <expect>.",
    },
    "file_exists": {
        "required_fields": ("path",),
        "optional_fields": (),
        "project_bound": True,
        "description": "Verify relative <path> exists as a regular file inside --project-path.",
    },
    "evidence_git": {
        "required_fields": (),
        "optional_fields": (),
        "project_bound": True,
        "description": "Verify report.evidence includes valid Git commit revision(s) present in --project-path.",
    },
    "no_dirty_git": {
        "required_fields": (),
        "optional_fields": ("mode",),
        "project_bound": True,
        "description": "Verify read-only analysis did not modify the Git worktree (mode: unchanged|clean).",
    },
    "findings_grounded": {
        "required_fields": (),
        "optional_fields": ("path",),
        "project_bound": True,
        "description": (
            "Verify every finding in data.<path> (default: findings; max 100 items, empty [] allowed) "
            "cites a relative repo file, line >= 1, severity (P0/P1/P2|nit), title (3-300 chars) "
            "and evidence (10-4000 chars), with optional end_line >= line and status."
        ).replace("P2|nit", "P2/nit"),
    },
    "measurement_evidence": {
        "required_fields": (),
        "optional_fields": (),
        "project_bound": False,
        "description": (
            "Require distinct measurements with metric, value, unit and sample, or an empty list and a reason. "
            "Link each measurement to an attached calculation in project runs with storage outside eval."
        ),
    },
    "artifacts_required": {
        "required_fields": (),
        "optional_fields": ("count",),
        "project_bound": False,
        "description": "Require report.artifacts to contain at least <count> (default 1) sealed richi://artifact/... or ra:<token> URI(s).",
    },
}

PROJECT_BOUND_CHECKS = frozenset(
    kind for kind, spec in CHECK_REGISTRY.items() if spec["project_bound"]
)


def requires_project(definition):
    return any(check["kind"] in PROJECT_BOUND_CHECKS
               for step in definition["steps"] for check in step.get("checks", ()))


# Declarative catalog of step blocks (agents and UI read availability directly from here).
STEP_BLOCK_CATALOG = (
    {
        "type": "instruction", "category": "agent", "role": "agent",
        "label": "Instruction", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Free-form task executed by the chat agent in its sandbox.",
        "exposes": ["summary", "status", "data", "files", "artifacts"],
    },
    {
        "type": "skill", "category": "agent", "role": "agent",
        "label": "Skill", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Invoke an installed agent skill (shared default or per_agent mapping).",
        "exposes": ["summary", "status", "data", "files", "artifacts"],
    },
    {
        "type": "command", "category": "agent", "role": "agent",
        "label": "Command", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Run a shell command inside --project-path (templates require | shell).",
        "exposes": ["summary", "status", "data", "files", "artifacts", "exit_code"],
    },
    {
        "type": "storage", "category": "storage", "role": "agent",
        "label": "Artifact storage", "requires_capability": "artifacts", "authorable_without_tables": True,
        "description": "Custom Richi Artifact Store (/#storage) operation executed by the agent with live catalog context (publish, read, diff, tag, link, verify or repack).",
        "exposes": ["summary", "status", "data", "files", "artifacts"],
    },
    {
        "type": "gate", "category": "human", "role": "human",
        "label": "Human gate", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Pause execution until the human answers in chat.",
        "exposes": ["summary", "status", "answer", "comment"],
    },
    {
        "type": "checklist", "category": "human", "role": "human",
        "label": "Checklist", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Human verification checklist with required and optional items.",
        "exposes": ["summary", "status", "checked"],
    },
    {
        "type": "memory.recall", "category": "memory", "role": "richi",
        "label": "Memory recall", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Automatic lexical/graph recall from Richi memory before agent steps.",
        "exposes": ["summary", "status", "data"],
    },
    {
        "type": "memory.brief", "category": "memory", "role": "richi",
        "label": "Memory brief", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Context brief with optional past runs, scoped false-positive patterns and separate planning leads.",
        "exposes": ["summary", "status", "data"],
    },
    {
        "type": "memory.record", "category": "memory", "role": "richi",
        "label": "Memory record", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Persist outcomes/decisions to Richi memory linked to the run task.",
        "exposes": ["summary", "status", "data"],
    },
    {
        "type": "compare", "category": "analytics", "role": "richi",
        "label": "Compare baseline", "requires_capability": "process_memory", "authorable_without_tables": True,
        "description": "Compare numeric/list metrics of an ancestor step against a pinned baseline or latest done run.",
        "exposes": ["summary", "status", "data"],
    },
    {
        "type": "condition", "category": "flow", "role": "richi",
        "label": "Condition", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Evaluate a safe boolean expression for downstream branching.",
        "exposes": ["summary", "status", "data"],
    },
    {
        "type": "scenario", "category": "flow", "role": "richi",
        "label": "Scenario block", "requires_capability": "scenarios", "authorable_without_tables": True,
        "description": "Invoke a reusable scenario or building block as a single composable step.",
        "exposes": ["summary", "status", "data", "files", "artifacts"],
    },
    # Reserved extension slots planned for future native Richi step executors.
    {
        "type": "artifact.fetch", "category": "storage", "role": "richi",
        "label": "Artifact fetch", "requires_capability": "artifacts",
        "planned": True,
        "description": "Fetch versioned specs, reports or measurements from Richi Artifact Storage by task/project/tag.",
        "exposes": ["summary", "status", "data", "artifacts"],
    },
    {
        "type": "artifact.publish", "category": "storage", "role": "richi",
        "label": "Artifact publish", "requires_capability": "artifacts",
        "planned": True,
        "description": "Publish full reports or findings.json into Richi Artifact Storage as an immutable version_uid.",
        "exposes": ["summary", "status", "data", "artifacts"],
    },
)


# Declarative registry of built-in domain views inside the Scenarios tab.
# Adding a future domain (QA, Incidents, Releases) registers one entry here without rewriting tab routing.
DOMAIN_VIEWS = (
    {
        "id": "review",
        "title": "Review",
        "match_tags": ["review", "bug-hunt", "pre-commit"],
        "endpoint": "/api/scenarios/review",
        "requires_capability": "review_hub",
        "widgets": [
            "signal_mix",
            "open_blockers",
            "step_signal_table",
            "disprove_yield",
            "fp_health",
            "findings_inbox",
            "fp_patterns",
        ],
        "empty_cta_templates": ["review", "bug-hunt"],
    },
)


BUILTIN_CATEGORIES = (
    {
        "id": "onboarding",
        "title": "Onboarding & quickstart",
        "description": "Interactive tour of Richi capabilities for new installs, plus repository onboarding and initial project memory.",
        "system": False,
    },
    {
        "id": "development",
        "title": "Feature delivery & releases",
        "description": "Plan, implement, verify and ship features and releases while keeping project memory current.",
        "system": False,
    },
    {
        "id": "review",
        "title": "Code & architecture review",
        "description": "Review diffs, hunt defects and audit system architecture with grounded code evidence.",
        "system": False,
    },
    {
        "id": "research",
        "title": "Engineering research & triage",
        "description": "Formulate hypotheses, run tracked experiments, compare baselines and isolate incident root causes.",
        "system": False,
    },
    {
        "id": "system",
        "title": "Richi maintenance & hygiene",
        "description": "Validate stored knowledge, curate cards and clean up workspace files, worktrees and journals.",
        "system": True,
    },
)
BUILTIN_CATEGORY_IDS = frozenset(item["id"] for item in BUILTIN_CATEGORIES)
RESERVED_CATEGORY_IDS = BUILTIN_CATEGORY_IDS | frozenset({"all", "uncategorized"})

RETIRED_BUILTINS = {
    "pre-commit-review": {
        "id": "pre-commit-review",
        "replacement": "review",
        "suggested_inputs": {"depth": "fast"},
        "hint": "pre-commit-review was consolidated into 'review' (--input depth=fast)",
    },
    "baseline-check": {
        "id": "baseline-check",
        "replacement": "engineering-research",
        "suggested_inputs": {"effort": "baseline_only"},
        "hint": "baseline-check was consolidated into 'engineering-research' (--input effort=baseline_only)",
    },
    "knowledge-curation": {
        "id": "knowledge-curation",
        "replacement": "knowledge-validation",
        "suggested_inputs": {},
        "hint": "knowledge-curation was merged into 'knowledge-validation'",
    },
    "block-human-signoff": {
        "id": "block-human-signoff",
        "replacement": None,
        "suggested_inputs": {},
        "hint": "block-human-signoff was retired; unpack it or use inline 'gate' + 'memory.record' (with verified_by)",
        "legacy_definition": {
            "format": "richi-scenario",
            "format_version": 1,
            "id": "block-human-signoff",
            "title": "Human sign-off & verified memory record",
            "description": "Legacy building block kept for unpacking or expanding already-saved custom scenarios.",
            "when_to_use": "Unpack into inline 'gate' + 'memory.record' steps when editing legacy custom scenarios.",
            "tags": ["block", "governance", "memory"],
            "inputs": {
                "subject": {
                    "type": "string",
                    "title": "Decision title",
                    "description": "Concise title for the recorded decision",
                    "required": True,
                },
                "summary_text": {
                    "type": "text",
                    "title": "Outcome summary",
                    "description": "Decision proposed for confirmation, its scope, supporting evidence and conditions for reconsidering it",
                    "required": True,
                },
            },
            "steps": [
                {
                    "id": "approve",
                    "type": "gate",
                    "title": "Human confirmation",
                    "needs": [],
                    "params": {
                        "question": "Confirm outcome for '{{inputs.subject}}':\n{{inputs.summary_text}}",
                        "options": ["confirm", "hold"],
                        "allow_comment": True,
                    },
                },
                {
                    "id": "record",
                    "type": "memory.record",
                    "title": "Record verified decision",
                    "needs": ["approve"],
                    "if": "steps.approve.answer == 'confirm'",
                    "params": {
                        "kind": "decision",
                        "knowledge_state": "confirmed",
                        "verified_by": "approve",
                        "title": "{{inputs.subject}}",
                        "summary": "{{inputs.summary_text}}\n\nConfirmed via gate: {{steps.approve.summary}}",
                        "link_task": True,
                    },
                },
            ],
            "layout": {"mode": "graph"},
        },
    },
}


def scenario_storage_keys(scenario_id, project_id=None):
    """Metadata table keys that shadow a built-in scenario in global or project scope."""
    keys = ["scenario:global:" + scenario_id]
    if project_id:
        keys.append("scenario:project:%d:%s:%s" % (len(project_id), project_id, scenario_id))
    return tuple(keys)


def unknown_scenario_message(scenario_id):
    info = RETIRED_BUILTINS.get(scenario_id)
    if info is not None:
        return "Unknown scenario: %s (%s)" % (scenario_id, info["hint"])
    return "Unknown scenario: " + str(scenario_id) + "; see scenario list or scenario templates"


def platform_catalog(conn):
    """Build a self-describing platform snapshot for agents (`scenario catalog`) and Map UI."""
    caps = detect_capabilities(conn)
    blocks = []
    for block in STEP_BLOCK_CATALOG:
        req = block["requires_capability"]
        is_planned = bool(block.get("planned"))
        cap_ok = req is None or bool(caps.get(req))
        active = cap_ok and not is_planned
        authorable = (bool(block.get("authorable_without_tables")) or cap_ok) and not is_planned
        entry = {k: v for k, v in block.items() if k not in ("planned", "authorable_without_tables")}
        entry["implemented"] = not is_planned
        entry["available"] = active
        entry["authorable"] = authorable
        if is_planned:
            entry["status"] = "planned"
        elif not active:
            entry["status"] = "requires_migration"
        blocks.append(entry)
    checks = [
        {
            "kind": kind,
            "required_fields": list(spec["required_fields"]),
            "optional_fields": list(spec["optional_fields"]),
            "project_bound": spec["project_bound"],
            "description": spec["description"],
        }
        for kind, spec in CHECK_REGISTRY.items()
    ]
    views = [
        dict(view, available=(view["requires_capability"] is None or bool(caps.get(view["requires_capability"]))))
        for view in DOMAIN_VIEWS
    ]
    return {
        "view": "scenario-catalog",
        "definition_authoring": True,
        "execution_available": bool(caps["scenarios"]),
        "capabilities": caps,
        "step_blocks": blocks,
        "checks": checks,
        "builtin_categories": [dict(item) for item in BUILTIN_CATEGORIES],
        "retired_builtins": {k: dict(v) for k, v in RETIRED_BUILTINS.items()},
        "domain_views": views,
        "report_artifacts": {"references": ["canonical URI", "ra:<token>"],
                             "items": ["reference", {"uri": "reference", "kind": "optional", "title": "optional"}]},
        "artifact_uri_contract": "richi://artifact/<store_uuid>/<id>/versions/<version_uid>[/<path>]",
    }
