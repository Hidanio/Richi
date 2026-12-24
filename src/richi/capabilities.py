"""Small on-demand command catalog; the detailed syntax comes from the live parser."""

import argparse


GROUPS = {
    'search': 'Find relevant knowledge and fetch selected full evidence.',
    'analysis': 'Compute counts, existence, distributions and metadata in SQLite.',
    'graph': 'Inspect explicit dependencies and scoped definitions.',
    'artifacts': 'Publish and recover exact engineering files in the selected workspace.',
    'git': 'Inspect recorded code, history, changes and attached evidence.',
    'write': 'Save knowledge with provenance and optimistic concurrency.',
    'checkpoints': 'Resume a task, recover interrupted trials, compare conclusions, trace impact and assemble reports.',
    'tracker': 'Capture to-dos, organize backlog tasks, and take or complete work on the board.',
    'maintenance': 'Inspect storage, maintain derived structures and review experiment files for cleanup.',
    'rules': "Load standing and task rules. Change them only on the user's request.",
    'scenarios': 'Discover, author, plan, run and control reusable multi-step agent scenarios.',
    'scenario-eval': 'Record review feedback, pin baselines, inspect metrics, fork/share scenarios and run golden benchmarks.',
    'agents': 'See which AI agents Richi knows and where each finds skills; describe another agent.',
}
# id, group, effect, task-oriented summary, canonical detailed guide: a NAME.md
# under skills/richi/references, which is also the command's help page
# guide (cli_help.decorate).
COMMANDS = (
    ('artifact put', 'artifacts', 'write', 'Publish files with a request key and expected parent version.', 'ARTIFACTS.md'),
    ('artifact receipt', 'artifacts', 'read', 'Recover the result after an interrupted client response.', 'ARTIFACTS.md'),
    ('artifact link', 'artifacts', 'write', 'Register project membership or a task using a version.', 'ARTIFACTS.md'),
    ('artifact unlink', 'artifacts', 'write', 'Revoke the use of an exact version by one task in one project.', 'ARTIFACTS.md'),
    ('artifact reinstate', 'artifacts', 'write', 'Reinstate a revoked task use and record why.', 'ARTIFACTS.md'),
    ('artifact list', 'artifacts', 'read', 'Browse all, general or task materials by type and tag.', 'ARTIFACTS.md'),
    ('artifact suggest', 'artifacts', 'read', 'Find a title, file or tag by prefix in the selected catalog view.', 'ARTIFACTS.md'),
    ('artifact tag', 'artifacts', 'write', 'Add or remove card tags using its metadata revision.', 'ARTIFACTS.md'),
    ('artifact show', 'artifacts', 'read', 'Read a manifest, find tasks for a version or follow exact file dependencies.', 'ARTIFACTS.md'),
    ('artifact shorten', 'artifacts', 'write', 'Save a short link to an exact published version or file.', 'ARTIFACTS.md'),
    ('artifact expand', 'artifacts', 'read', 'Get the full version or file URI from its short link.', 'ARTIFACTS.md'),
    ('artifact diff', 'artifacts', 'read', 'Compare file bytes by digest and outgoing uses by exact target version and path.', 'ARTIFACTS.md'),
    ('artifact cat', 'artifacts', 'read', 'Read a verified bounded UTF-8 prefix.', 'ARTIFACTS.md'),
    ('artifact export', 'artifacts', 'write', 'Export verified bytes to a new path.', 'ARTIFACTS.md'),
    ('artifact verify', 'artifacts', 'read', 'Check integrity and inspect orphaned objects.', 'ARTIFACTS.md'),
    ('artifact repack', 'artifacts', 'write', 'Compress existing objects or expand for older readers.', 'ARTIFACTS.md'),
    ('artifact backup', 'artifacts', 'write', 'Create a verified bundle of workspace data.', 'ARTIFACTS.md'),
    ('artifact restore', 'artifacts', 'write', 'Recover a workspace after loss of its database.', 'ARTIFACTS.md'),
    ('discover', 'search', 'read', 'Find small candidate cards; supports composed --where.', 'RETRIEVAL_TOOLS.md'),
    ('fetch', 'search', 'read', 'Fetch up to 32 exact refs; whole records, explicit missing/oversize/continuation.', 'RETRIEVAL_TOOLS.md'),
    ('recall', 'search', 'read', 'Rank bounded excerpts with graph evidence and optional retrieval diagnostics.', 'RECALL.md'),
    ('search', 'search', 'read', 'Lexical entry search with strict project/metadata filters; full entry payloads.', 'FILTERS.md'),
    ('brief', 'search', 'read', 'Collect task evidence with optional planning leads, Git checks and diffs.', 'BRIEF.md'),
    ('query count', 'analysis', 'read', 'Count every matching current record; no lexical shortlist.', 'QUERY_TOOLS.md'),
    ('query exists', 'analysis', 'read', 'Answer whether a matching current record exists; stop at first hit.', 'QUERY_TOOLS.md'),
    ('query facets', 'analysis', 'read', 'Compute exact grouped counts; bounded top groups, NULL preserved.', 'QUERY_TOOLS.md'),
    ('query select', 'analysis', 'read', 'Return selected scalar metadata with stable ref pagination; fetch for evidence.', 'QUERY_TOOLS.md'),
    ('notifications list', 'maintenance', 'read', 'View active workspace notifications, unread count and resolved history.', 'DIAGNOSTICS.md'),
    ('notifications read', 'maintenance', 'write', 'Mark a workspace notification or the active set as read in the map and CLI.', 'DIAGNOSTICS.md'),
    ('punisher', 'analysis', 'read', 'Inspect stale, conflicting or oversized knowledge; report review candidates.', 'DIAGNOSTICS.md'),
    ('graph neighbors', 'graph', 'read', 'Read explicit neighbors; compact/full views and bounded graph context.', 'NEIGHBORS.md'),
    ('graph export', 'graph', 'read', 'Export the explicit knowledge graph.', 'GRAPH.md'),
    ('tools list', 'graph', 'read', 'Browse tools with their evidenced project applications and related tasks.', 'TOOLS.md'),
    ('tools get', 'graph', 'read', 'Read one tool with scoped procedures, projects and tasks.', 'TOOLS.md'),
    ('entity get', 'graph', 'read', 'Read an exact entity, optionally its revision history.', 'GRAPH.md'),
    ('edge get', 'graph', 'read', 'Read an exact edge and its provenance.', 'GRAPH.md'),
    ('sources show', 'git', 'read', 'Read recorded file content at its source revision without checkout.', 'GIT.md'),
    ('sources history', 'git', 'read', 'Read bounded file commit history without checkout.', 'GIT.md'),
    ('sources diff', 'git', 'read', 'Compare source bytes with an explicit revision or working tree.', 'GIT.md'),
    ('sources commit', 'git', 'read', 'Read commit metadata and recorded changes.', 'GIT.md'),
    ('sources related', 'git', 'read', 'Find knowledge attached to an exact repository path or commit.', 'GIT.md'),
    ('sources impact', 'git', 'read', 'Find recorded source associations for changed files; not inferred impact.', 'IMPACT.md'),
    ('sources git-check', 'git', 'read', 'Check attached Git evidence against a chosen local state.', 'GIT_CAPTURE.md'),
    ('entry get', 'search', 'read', 'Read one exact whole entry, optionally its revision history.', 'ENTRY_WRITE.md'),
    ('entry put', 'write', 'write', 'Create/replace an entry with full sources and expected_updated_at.', 'ENTRY_WRITE.md'),
    ('entity put', 'write', 'write', 'Create/replace an entity with provenance and optimistic concurrency.', 'GRAPH.md'),
    ('edge put', 'write', 'write', 'Create/replace an explicit sourced edge with optimistic concurrency.', 'GRAPH.md'),
    ('sources capture', 'git', 'write', 'Capture Git-backed evidence into local content-addressed artifacts.', 'GIT_CAPTURE.md'),
    ('sources attach', 'write', 'write', 'Attach captured evidence using the current record version.', 'GIT_CAPTURE.md'),
    ('checkpoint hook', 'checkpoints', 'conditional', 'Deliver a chat reminder for a verified project. Only temporary delivery state changes.', 'CHECKPOINTS.md'),
    ('checkpoint list', 'checkpoints', 'read', 'Read current task decisions and attempts, optionally with their history.', 'CHECKPOINTS.md'),
    ('checkpoint check', 'checkpoints', 'read', 'Compare proposed conditions with the latest checkpoint before a retry.', 'CHECKPOINTS.md'),
    ('checkpoint put', 'checkpoints', 'write', 'Append a sourced task checkpoint against the last known ID for its topic.', 'CHECKPOINTS.md'),
    ('checkpoint confirm', 'checkpoints', 'write', 'Re-confirm a current checkpoint against updated evidence or upstream dependencies without resending its payload.', 'CHECKPOINTS.md'),
    ('checkpoint resume', 'checkpoints', 'read', 'Inspect interrupted or invalidated topics, surviving scratch files and continuation steps.', 'CHECKPOINTS.md'),
    ('checkpoint diff', 'checkpoints', 'read', 'Compare two checkpoint versions, conditions, measurements and sources.', 'CHECKPOINTS.md'),
    ('checkpoint impact', 'checkpoints', 'read', 'Trace dependent conclusions and project records affected by an erroneous or replaced checkpoint.', 'CHECKPOINTS.md'),
    ('checkpoint report', 'checkpoints', 'conditional', 'Assemble a sourced task decision and measurement report (--output writes a Markdown file).', 'CHECKPOINTS.md'),
    ('tracker list', 'tracker', 'read', 'Find project to-dos and backlog tasks by view, text or ID.', 'TRACKER.md'),
    ('tracker history', 'tracker', 'read', 'Read tracker actions for an exact to-do or task, newest first.', 'TRACKER.md'),
    ('tracker capture', 'tracker', 'write', 'Save one project thought with an optional origin.', 'TRACKER.md'),
    ('tracker promote', 'tracker', 'write', 'Create a task from a to-do or attach it to an existing project task.', 'TRACKER.md'),
    ('tracker add', 'tracker', 'write', 'Add a task with an expected outcome directly to the project backlog.', 'TRACKER.md'),
    ('tracker defer', 'tracker', 'write', 'Set an open to-do aside for later review.', 'TRACKER.md'),
    ('tracker restore', 'tracker', 'write', 'Reopen a deferred to-do.', 'TRACKER.md'),
    ('tracker plan', 'tracker', 'write', 'Select a backlog task for the Planned column.', 'TRACKER.md'),
    ('tracker claim', 'tracker', 'write', 'Take a planned task at its observed revision and keep the claim receipt.', 'TRACKER.md'),
    ('tracker finish', 'tracker', 'write', 'Complete your claim and optionally report its experiment files.', 'TRACKER.md'),
    ('tracker release', 'tracker', 'write', 'Return your current claim to the Planned column.', 'TRACKER.md'),
    ('tracker requeue', 'tracker', 'write', 'Local operator recovery for an occupied task. Agent chats cannot perform it.', 'TRACKER.md'),
    ('cleanup start', 'maintenance', 'write', 'Create an experiment and a scratch directory for its temporary files.', 'CLEANUP.md'),
    ('cleanup track', 'maintenance', 'write', 'Record a temporary path or linked Git worktree for an experiment.', 'CLEANUP.md'),
    ('cleanup report', 'maintenance', 'read', 'Review experiment paths, sizes and cleanup eligibility.', 'CLEANUP.md'),
    ('cleanup apply', 'maintenance', 'write', 'Remove only paths the user selected from a current proposal.', 'CLEANUP.md'),
    ('sanitizer status', 'maintenance', 'read', 'Read the workspace disk monitor configuration and last check.', 'SANITIZER.md'),
    ('sanitizer check', 'maintenance', 'write', 'Measure disk pressure and experiment leftovers, request a local alert, or manually discover cleanup candidates on this computer.', 'SANITIZER.md'),
    ('sanitizer configure', 'maintenance', 'write', 'Set disk thresholds and the background check schedule for this workspace.', 'SANITIZER.md'),
    ('freshness status', 'maintenance', 'read', 'Inspect conditional TTL counts and actionable records; --check-git runs bounded local Git checks.', 'FRESHNESS.md'),
    ('freshness show', 'maintenance', 'read', 'Inspect full freshness evaluation, inheritance source and Git checks for one record.', 'FRESHNESS.md'),
    ('freshness confirm', 'maintenance', 'write', 'Update verified_at with optimistic concurrency and optionally re-anchor clean Git bytes with --reason.', 'FRESHNESS.md'),
    ('freshness set', 'maintenance', 'write', 'Pin, snooze, override or clear per-record freshness settings in metadata.', 'FRESHNESS.md'),
    ('freshness archive', 'maintenance', 'write', 'Transition a non-tracker draft hypothesis to superseded while keeping history.', 'FRESHNESS.md'),
    ('freshness policy show', 'maintenance', 'read', 'Show effective workspace/project freshness defaults, rules and overrides.', 'FRESHNESS.md'),
    ('freshness policy set', 'maintenance', 'write', 'Change workspace or project freshness defaults and notification thresholds.', 'FRESHNESS.md'),
    ('freshness policy reset', 'maintenance', 'write', 'Reset workspace or project freshness defaults back to inherited values.', 'FRESHNESS.md'),
    ('freshness policy rule-add', 'maintenance', 'write', 'Create or replace a scoped group freshness rule by path, kind or arch selector.', 'FRESHNESS.md'),
    ('freshness policy rule-remove', 'maintenance', 'write', 'Delete a stored group freshness rule with optimistic concurrency.', 'FRESHNESS.md'),
    ('freshness handoff', 'maintenance', 'read', 'Build a deterministic review prompt and JSON packet for a service chat.', 'FRESHNESS.md'),
    ('storage stats', 'maintenance', 'read', 'Measure data/history/index/WAL/file footprint and coverage.', 'STORAGE.md'),
    ('storage optimize', 'maintenance', 'conditional', 'Preview maintenance; --apply writes workspace-wide after a verified backup.', 'STORAGE.md'),
    ('search-index status', 'maintenance', 'read', 'Inspect optional index availability, coverage and fallback records.', 'FILTERS.md'),
    ('search-index build', 'maintenance', 'write', 'Explicitly rebuild derived search indexes; canonical knowledge is preserved.', 'FILTERS.md'),
    ('search-index lexize', 'search', 'read', 'Inspect query tokens, RU/EN stems, source anchors, guards and per-field lexical scores.', 'RECALL_DEBUG.md'),
    ('semantic-index status', 'maintenance', 'read', 'Inspect the optional semantic index: endpoint, model and coverage.', 'SEMANTIC.md'),
    ('semantic-index build', 'maintenance', 'write', 'Opt in or refresh semantic candidates through a local embedding endpoint.', 'SEMANTIC.md'),
    ('semantic-index drop', 'maintenance', 'write', 'Remove the semantic index and its settings; knowledge is untouched.', 'SEMANTIC.md'),
    ('semantic-index questions', 'maintenance', 'conditional', 'Read hints with --ref or replace them with --json. Build the index to embed new questions.', 'SEMANTIC.md'),
    ('check', 'maintenance', 'read', 'Check SQLite integrity and foreign keys.', 'DIAGNOSTICS.md'),
    ('backup', 'maintenance', 'write', 'Write a consistent database backup; copy captured Git artifacts separately.', 'CLI.md'),
    ('rules show', 'rules', 'read', 'Load standing rules and, with --task, the selected assignment’s local instructions.', 'RULES.md'),
    ('rules task-add', 'rules', 'write', 'Append a user-requested instruction to one board task in one project.', 'RULES.md'),
    ('rules task-review', 'rules', 'read', 'Review the complete task rule set without applying it. A finished task can return a deletion token.', 'RULES.md'),
    ('rules task-delete', 'rules', 'write', 'Delete the reviewed set of a finished task only with explicit user approval.', 'RULES.md'),
    ('rules list', 'rules', 'read', 'List standing rules of the workspace with versions and size.', 'RULES.md'),
    ('rules check', 'rules', 'read', 'Check a proposed branch name against applicable machine-checkable rules before creating it.', 'RULES.md'),
    ('rules review-preferences', 'rules', 'read', 'Compare pending preferences with applicable rules. Use --entry to revisit a dismissed scope and obtain its current review token.', 'RULES.md'),
    ('rules promote', 'rules', 'write', 'Record a confirmed decision for one scope, including the rules that jointly cover it and any approved addition or refinement.', 'RULES.md'),
    ('rules add', 'rules', 'write', 'Create a global or project rule the user explicitly asked to keep.', 'RULES.md'),
    ('rules update', 'rules', 'write', "Change a rule's title, text, skills, scenario, check or source with optimistic concurrency.", 'RULES.md'),
    ('rules remove', 'rules', 'write', 'Delete a rule with optimistic concurrency.', 'RULES.md'),
    ('rules apply', 'rules', 'write', 'Add, update or remove a rule from one JSON change object.', 'RULES.md'),
    ('rules log', 'rules', 'read', 'Show recent rule changes: who changed which rule, with the rule before and after.', 'RULES.md'),
    ('rules clear-log', 'rules', 'write', "Delete the recorded rule changes, all or one rule's, when the user asks.", 'RULES.md'),
    ('scenario list', 'scenarios', 'read', 'List stored workspace/project scenarios and built-in templates.', 'SCENARIOS.md'),
    ('scenario templates', 'scenarios', 'read', 'List built-in scenario templates shipped with Richi.', 'SCENARIOS.md'),
    ('scenario category list', 'scenarios', 'read', 'List built-in and custom scenario categories of this workspace.', 'SCENARIOS.md'),
    ('scenario category add', 'scenarios', 'write', 'Create a custom scenario category in this workspace.', 'SCENARIOS.md'),
    ('scenario category update', 'scenarios', 'write', 'Rename or update a custom scenario category.', 'SCENARIOS.md'),
    ('scenario category remove', 'scenarios', 'write', 'Remove a custom scenario category from this workspace.', 'SCENARIOS.md'),
    ('scenario show', 'scenarios', 'read', 'Show one scenario definition with per-agent skill resolution.', 'SCENARIOS.md'),
    ('scenario copy', 'scenarios', 'write', 'Copy a built-in template or scenario into workspace or project scope.', 'SCENARIOS.md'),
    ('scenario apply', 'scenarios', 'write', 'Add, update or remove a stored scenario from one JSON change object.', 'SCENARIOS.md'),
    ('scenario plan', 'scenarios', 'read', 'Dry-run a scenario: resolve inputs, skills and steps without writing.', 'SCENARIOS.md'),
    ('scenario run', 'scenarios', 'write', 'Start a prod scenario run, freeze its snapshot and create its hypothesis task entry.', 'SCENARIOS.md'),
    ('scenario link-task', 'scenarios', 'write', 'Attach a scenario run to an existing or newly created backlog task, or unlink it.', 'SCENARIOS.md'),
    ('scenario next', 'scenarios', 'write', 'Get the next ready step for this agent and optionally claim a lease.', 'SCENARIOS.md'),
    ('scenario claim', 'scenarios', 'write', 'Claim a specific ready agent step with a 30-minute lease.', 'SCENARIOS.md'),
    ('scenario release', 'scenarios', 'write', 'Release a step lease currently held by this chat.', 'SCENARIOS.md'),
    ('scenario report', 'scenarios', 'write', 'Submit a step report JSON; Richi validates outputs and checks before closing.', 'SCENARIOS.md'),
    ('scenario answer', 'scenarios', 'write', 'Record the human answer from chat to a waiting gate or checklist step.', 'SCENARIOS.md'),
    ('scenario skip', 'scenarios', 'write', 'Skip a step with a recorded reason.', 'SCENARIOS.md'),
    ('scenario retry', 'scenarios', 'write', 'Retry a failed or blocked step.', 'SCENARIOS.md'),
    ('scenario pause', 'scenarios', 'write', 'Pause an active scenario run.', 'SCENARIOS.md'),
    ('scenario resume', 'scenarios', 'write', 'Resume a paused scenario run.', 'SCENARIOS.md'),
    ('scenario cancel', 'scenarios', 'write', 'Cancel an active scenario run.', 'SCENARIOS.md'),
    ('scenario status', 'scenarios', 'read', 'Inspect the full state and step results of one scenario run.', 'SCENARIOS.md'),
    ('scenario runs', 'scenarios', 'read', 'List scenario runs filtered by activity, chat, project or scenario.', 'SCENARIOS.md'),
    ('scenario log', 'scenarios', 'conditional', 'Read the scenario journal, clear matching events, or set retention.', 'SCENARIOS.md'),
    ('scenario catalog', 'scenarios', 'read', 'Inspect active platform capabilities, available step blocks, checks and domain views.', 'SCENARIOS.md'),
    ('scenario baseline', 'scenario-eval', 'write', 'Pin or clear a completed prod run as the reference baseline for compare steps.', 'SCENARIOS_EVAL.md'),
    ('scenario stats', 'scenario-eval', 'read', 'Show execution statistics: completion rate, first-pass rate, p50 durations and top failure reasons.', 'SCENARIOS_EVAL.md'),
    ('scenario review-hub', 'scenario-eval', 'read', 'Inspect Review Hub signal KPIs, deduplicated findings inbox and false-positive patterns.', 'SCENARIOS_EVAL.md'),
    ('scenario feedback', 'scenario-eval', 'write', 'Record finding verdicts, resolutions and optional scoped false-positive patterns for a run.', 'SCENARIOS_EVAL.md'),
    ('scenario fork', 'scenario-eval', 'conditional', 'Preview (--dry-run) or fork a run from one step, keeping compatible completed upstream steps.', 'SCENARIOS_EVAL.md'),
    ('scenario export', 'scenario-eval', 'conditional', 'Export a scenario as portable JSON with canonical SHA-256 and security summary (--out writes a file).', 'SCENARIOS_EVAL.md'),
    ('scenario import', 'scenario-eval', 'conditional', 'Inspect (--inspect) or import a scenario JSON file with SHA-256 trust pinned to target project or global scope.', 'SCENARIOS_EVAL.md'),
    ('scenario golden add', 'scenario-eval', 'write', 'Add or update a fixed-commit golden bug case for scenario evaluation.', 'SCENARIOS_EVAL.md'),
    ('scenario golden list', 'scenario-eval', 'read', 'List fixed-commit golden bug cases stored in this workspace.', 'SCENARIOS_EVAL.md'),
    ('scenario golden remove', 'scenario-eval', 'write', 'Delete a stored golden bug case by ID.', 'SCENARIOS_EVAL.md'),
    ('scenario eval', 'scenario-eval', 'conditional', 'Start an isolated golden eval run, or score (--score) with a paired bug diff.', 'SCENARIOS_EVAL.md'),
    ('skill-sources list', 'agents', 'read', 'List known agents with their skill sources, skill counts and versions.', 'AGENT_SKILLS.md'),
    ('skill-sources add', 'agents', 'write', 'Describe an agent Richi lacks: name, skill folders and how to recognize it.', 'AGENT_SKILLS.md'),
    ('skill-sources update', 'agents', 'write', "Switch an agent's skill sources, add or remove skill folders, or edit an own agent.", 'AGENT_SKILLS.md'),
    ('skill-sources remove', 'agents', 'write', 'Delete an own agent or drop the adjustments of a built-in one.', 'AGENT_SKILLS.md'),
)
# Commands deliberately left out of the catalog, with the reason. A group
# covers all of its subcommands. scripts/check_cli_docs.py requires every
# command to be either cataloged or listed here.
UNCATALOGED = {
    'agents': 'Installation-wide agent integration that people run.',
    'setup': 'Installation-wide agent integration that people run.',
    'update': 'Installation-wide releases that people install or roll back.',
    'workspace': 'People choose workspaces; agents follow the selection procedure in SKILL.md.',
    'use': 'Changes the terminal default, which a chat must never do.',
    'chat': 'Chat binding is the SKILL.md procedure that precedes any catalog lookup.',
    'config': 'Runtime and storage resolution is part of the SKILL.md selection procedure.',
    'status': 'Selection and path diagnostics, described in WORKSPACES.md.',
    'project': 'Registration and membership checks are part of the SKILL.md selection procedure.',
    'init': 'Creates a store once per workspace, after the selection procedure.',
    'migrate': 'Explicit schema upgrade that backs up the store first; never automatic.',
    'map': 'Interactive browser view for people.',
    'mcp': 'MCP stdio server that MCP clients spawn; it serves the cataloged commands as tools.',
    'help': 'Plain-text pages for people; agents read capabilities describe.',
    'capabilities': 'The catalog itself.',
    'context': 'Older full-output project view; recall is the preferred entry point.',
    'entry read': 'Bounded card view; entry get and fetch are the cataloged reads.',
    'relation': 'Project-to-project relations described in CLI.md; record links use edge put.',
    'sources snapshot': 'Drift manifests for diagnostics, described in DIAGNOSTICS.md.',
    'sources check': 'Drift manifests for diagnostics, described in DIAGNOSTICS.md.',
    'scenario hook': 'Called by agent client lifecycle hooks (session-start, stop, pre-compact); see docs/SCENARIOS.md.',
}


def add_commands(commands, api):
    actions = commands.add_parser('capabilities', help='Command catalog for AI agents, grouped by task').add_subparsers(dest='action', required=True)
    listing = actions.add_parser('list', help='List small capability groups; select a group for its commands')
    listing.add_argument('--group', choices=tuple(GROUPS) + ('all',), metavar='GROUP',
                         help='Show the operations of one group (' + ', '.join(GROUPS) + '), or all')
    detail = actions.add_parser('describe', help='Read the current syntax for one exact command ID')
    detail.add_argument('id', help='Exact ID from list, quoted when it contains spaces')


def _parser(root, identity, api):
    parser = root
    for token in identity.split():
        actions = [action for action in parser._actions if isinstance(action, argparse._SubParsersAction)]
        if len(actions) != 1 or token not in actions[0].choices:
            raise api.MemoryError('Capability references an unavailable command: ' + identity)
        parser = actions[0].choices[token]
    return parser


def run(args, api, root=None):
    """root: the already built parser tree of this invocation, if any."""
    if args.action == 'list':
        group = args.group
        if group is None:
            return {'view': 'capabilities', 'groups': [
                {'id': name, 'operations': sum(row[1] == name for row in COMMANDS), 'summary': summary}
                for name, summary in GROUPS.items()],
                'next': ['capabilities list --group GROUP', 'capabilities describe "COMMAND ID"']}
        if group not in (*GROUPS, 'all'):
            raise api.MemoryError('Unknown capability group')
        rows = [row for row in COMMANDS if group == 'all' or row[1] == group]
        return {'view': 'capabilities', 'group': group,
                'operations': [{'id': row[0], 'effect': row[2], 'summary': row[3]} for row in rows],
                'next': 'capabilities describe "COMMAND ID"'}
    if args.action == 'describe':
        row = next((row for row in COMMANDS if row[0] == args.id), None)
        if row is None:
            from . import cli_help
            raise api.MemoryError('Unknown capability ID; use capabilities list --group GROUP'
                                  + cli_help.correction(args.id, [row[0] for row in COMMANDS]))
        from . import cli_help
        root = cli_help.decorate(root or api.parser())
        parser = _parser(root, row[0], api)
        # Only the contract: usage, summary and options. The page's prose and
        # examples are for people (richi help); the guide holds the details.
        syntax = cli_help.style.syntax(parser) if cli_help.style is not None else parser.format_help()
        return {'view': 'capability', 'id': row[0], 'group': row[1], 'effect': row[2],
                'summary': row[3], 'syntax': syntax,
                'guide': 'references/' + row[4],
                'context': 'Use the bound workspace and --project-path guard for repository operations. Writes require task authorization.'}
    raise api.MemoryError('Unknown capabilities action')
