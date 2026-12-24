"""Human help for the Richi CLI: overview, grouped commands, pages and topics.

The live argparse tree stays the single source of syntax and one-line
summaries. This module adds ordering, longer descriptions, examples and
cross-cutting topics. It is loaded only to print help, describe a capability
or report an argument error; rendering never opens a knowledge store.
Without a compatible richi_launcher.help_format (an older installed launcher)
help falls back to plain argparse pages.
"""
import argparse

# The richi_launcher.help_format API this module is written for, and every
# name of it that the runtime uses (tests keep the list complete). A launcher
# that differs gets plain argparse help instead of a failure.
API = 1
NEEDS = ("HelpFormatter", "TEXT_WIDTH", "choice_error", "complete", "did_you_mean", "document", "find",
         "finish", "guide_url", "known_args", "local_guide", "selected", "sentence", "subcommands",
         "suggestions", "summaries", "syntax", "tidy", "unrecognized", "usage_message", "walk")
try:
    from richi_launcher import help_format as style
except ImportError:  # development sources run by an older installed launcher
    style = None
if getattr(style, "API", None) != API or not all(hasattr(style, name) for name in NEEDS):
    style = None


# How `richi help` presents commands. A command missing here is still listed,
# under "other commands", so the overview can never hide one.
GROUPS = (
    ("getting started", ("setup", "agents", "mcp", "init", "status")),
    ("find knowledge", ("recall", "brief", "discover", "fetch", "search", "context")),
    ("read and write records", ("entry", "entity", "edge", "relation", "checkpoint", "tracker")),
    ("explore and analyze", ("map", "graph", "tools", "query", "punisher", "notifications")),
    ("files and code evidence", ("artifact", "sources")),
    ("projects, workspaces and chats", ("project", "workspace", "use", "chat", "rules", "scenario", "skill-sources")),
    ("configuration and updates", ("config", "update")),
    ("maintenance", ("check", "backup", "storage", "cleanup", "sanitizer", "freshness", "search-index", "semantic-index", "migrate")),
    ("help", ("help", "capabilities")),
)

# Examples of `richi help`; scripts/check_cli_docs.py parses every line.
EXAMPLES = (
    ("Ask what is already known", 'richi recall "why did we choose a local cache" --project service-example'),
    ("Prepare for a change on this branch", 'richi brief "cache rework" --project service-example --base main'),
    ("Read whole records", "richi fetch --ref entry:task:ABC-123 --ref entity:component:cache"),
    ("Count decisions in a project", "richi query count --project service-example --where \"kind = 'decision'\""),
    ("Use another workspace for one command", "richi -w work status"),
)

# Commands that a bare `richi` suggests; each is described by its own summary.
OVERVIEW_COMMANDS = ("richi status", 'richi recall "QUESTION"', 'richi brief "TASK"', "richi project list", "richi map")
# How a bare `richi` shows that every command has a page.
HELP_EXAMPLE = "richi recall --help"

TOPICS = {
    "start": ("First steps: connect an agent, create a store, register projects", """
First steps with Richi

1. Connect an AI agent. Preview first; existing instructions are preserved.
     richi agents --status
     richi setup --dry-run
     richi setup --yes                     # Codex
     richi setup --agent claude --yes      # Claude Code
     richi setup --agent cursor --yes      # Cursor
     richi setup --agent antigravity --yes # Antigravity

2. Create the knowledge store of the current workspace (safe to repeat).
     richi init
   Keep unrelated work apart in its own workspace if you like:
     richi workspace create work
     richi -w work init

3. Register repositories so knowledge can be scoped to them.
     richi project add /path/to/service
     richi project scan /path/to/repositories            # preview
     richi project scan /path/to/repositories --apply    # register all found

4. Check the result.
     richi status --projects

5. Use it.
     richi recall "how do we deploy the service" --project service
     richi map

In an agent chat the agent asks once which workspace to use and remembers the
choice with richi chat bind. Agents usually write records through the Richi
skill. See richi help records for the contents of each record type.
"""),
    "records": ("Record types, references, knowledge states and safe updates", """
Records, references and knowledge states

entries (richi entry)
  kind: {entry_kinds}
  work_state: {work_states}
entities (richi entity)
  kind: {entity_kinds}
edges (richi edge)
  explicit, sourced links between records; the kind names the meaning
projects (richi project) and relations between projects (richi relation)

references, used by fetch, graph neighbors, sources and read_more:
  entry:<id>   entity:<id>   edge:<id>   project:<id>
  Keep everything after the first colon: entry:task:ABC-123 has the ID
  task:ABC-123. Pass an ID that starts with a dash after --:
  richi entry get -- -odd-id

knowledge_state:
  confirmed    established knowledge, normally backed by sources
  hypothesis   an unverified assumption (the default for new records)
  superseded   replaced by newer knowledge
  recall, discover, query, graph and tools show only confirmed records unless
  you add --include-hypotheses or --include-superseded; search and context
  show hypotheses too; fetch and get return any state you ask for.

safe updates:
  put replaces the whole record. Read it in full first (richi entry get ID),
  keep every field you do not mean to change, drop created_at, updated_at and
  history, and pass the read updated_at as expected_updated_at. A concurrent
  change is then rejected instead of silently overwritten; null means
  "create only".
"""),
    "filters": ("Grammar of --where expressions for recall, discover, search, query", """
Filter expressions (--where)

recall, discover, search and every query command accept --where EXPR: a
strict condition applied before ranking and limits. A record that fails it
never appears, not even through graph links.

  richi recall "pool sizing" --where "kind IN ('decision', 'experiment')"
  richi search cache --where "project = 'service-example' AND tags HAS 'performance'"
  richi query count --where "work_state = 'blocked' AND verified_at < '2026-01-01'"

operators (precedence: NOT, then AND, then OR; group with parentheses):
  =  !=  <  <=  >  >=            compare a field with a 'quoted' value
  IN ('a', 'b')   NOT IN (...)    membership in a literal list
  IS NULL   IS NOT NULL           missing values
  LIKE 'Cache%'   NOT LIKE        % matches any run, _ one character
  tags HAS 'x'   aliases HAS 'x'  exact array membership; NOT HAS too

fields (family is entry or entity):
  {filter_fields}

notes:
  Values are single-quoted strings; double an embedded quote: 'team''s'.
  Dates compare as ISO dates or timestamps; a date alone means midnight UTC.
  Entities have no work_state or jira_key, so NOT work_state = 'x' skips them;
  write work_state IS NULL OR work_state != 'x' to keep them.
  --project on recall and discover only boosts ranking; project = 'x' filters.
  Raw SQL, functions, subqueries and comments are rejected.
"""),
    "output": ("JSON output, errors, exit codes and response budgets", """
Output, errors and exit codes

  stdout   results as JSON, indented; --compact-json removes the whitespace
  stderr   errors as one JSON object: {"error": "...", "code": "..."}
           code is optional. A mistake the argument parser catches (an
           unknown command or option, a missing or malformed value,
           options that a usage line separates with |, --workspace with
           --config, an argument that a run without a terminal needs)
           uses "usage_error" and adds "help" with the page that explains
           the command. So does a global option the command does not take
           (--project-path with init, --compact-json with map, storage
           options with chat or agents); "help" then names that command's
           page. Every other error keeps its own code or has none, for
           example a reference, field name, date or --where expression
           that a command checks itself, --check-limit without
           --check-sources, a storage option the command takes but the
           selected workspace refuses (--db with a workspace that keeps
           its own storage), or a malformed chat ID (invalid_chat_id). In
           a chat that has no workspace yet, a mistake the runtime parses
           outside help is chat_workspace_required: that runtime is not
           chosen yet. The launcher checks some mistakes first and reports
           them as usage_error even then: those in its own commands
           (such as workspace, chat and config), a mistyped launcher
           command or help, and mistakes in the global options before the
           command (a mistyped one, a missing value, the form of -w, --db
           and --config, --workspace with --config, --project-path with
           map) or in map's --port, --db and --config
  help     plain text: richi help, COMMAND --help; --version: Richi X.Y.Z

exit codes:
  0  success, including help and reports that describe problems
     (status, punisher, storage stats)
  1  any error: invalid arguments, a missing record, a failed check, an
     unavailable store or runtime

bounded responses:
  Commands with --max-chars (recall, brief, discover, fetch, query, ...) fit
  their JSON into that many characters. Look at truncated, is_excerpt and
  sources_omitted, and follow read_more for whole records before relying on
  an excerpt. An empty result that is not no_match only means nothing fit.

input:
  put and upsert commands read --json FILE, or --json - for stdin: one object
  or an array of up to 1000 objects, applied atomically.
"""),
    "environment": ("Environment variables and default locations", """
Environment variables

selection (command-line options take precedence):
  RICHI_WORKSPACE   workspace to use when -w is not given
  RICHI_CONFIG      configuration file; takes precedence over RICHI_WORKSPACE
  RICHI_DB          database file (rejected for a named workspace)
  RICHI_DATA_DIR    directory of the default database file memory.sqlite3
                    (rejected for a named workspace); backups, captured Git
                    artifacts and runtime files live next to the database
  RICHI_PORT        loopback port of the map (default 8765)

agent chats:
  RICHI_CHAT_ID     stable chat identity for workspace binding; Claude Code
                    setup provides it through its SessionStart hook, and
                    CLAUDECODE=1 marks its shells
  RICHI_CHECKPOINT_HOOKS
                    set to off to silence checkpoint hooks and rules hints
  CODEX_THREAD_ID   chat identity supplied by Codex
  ANTIGRAVITY_CONVERSATION_ID
                    chat identity supplied by Antigravity (used as
                    antigravity:<id>); ANTIGRAVITY_AGENT marks its shells
  CURSOR_AGENT      marks a Cursor Agent shell. Use the sessionStart hook's
                    --chat cursor:<id> on every command.
  In a chat, RICHI_CONFIG, RICHI_DB and RICHI_DATA_DIR are rejected: the
  chat's binding selects the store.

default locations:
  macOS   ~/Library/Application Support/Richi
  Linux   configuration in $XDG_CONFIG_HOME/richi (~/.config/richi),
          data in $XDG_DATA_HOME/richi (~/.local/share/richi)
  Named workspaces live under workspaces/NAME in the data directory.

set by Richi for its own processes; do not set them yourself:
  RICHI_ACTIVE_RUNTIME, RICHI_ACTIVE_CONFIG, RICHI_ACTIVE_WORKSPACE,
  RICHI_INSTALLATION_ROOT, RICHI_INSTALLATION_GENERATION,
  RICHI_INSTALLATION_LEASE_FD, RICHI_MAPS_PASSIVE, RICHI_MAP_PROBE,
  RICHI_MAP_LISTEN_FD, RICHI_CHECKPOINT_ATTEMPT
"""),
}

# Indented like the DETAILS texts it starts: help_format.paragraphs()
# dedents a text as a whole and keeps an indented block as it is.
CHANGE_RECORD = """
        Reads one object or an array of up to 1000 from --json FILE or --json -
        (stdin) and applies them atomically: one invalid object rolls back the
        whole batch. put replaces the whole record, so start from a full get, keep
        every field, and pass its updated_at as expected_updated_at; a concurrent
        change is then rejected instead of lost (null means create only)."""

# Longer pages for runtime commands, keyed by command path. The one-line
# summary is the `help=` of the declaration and heads every page.
DETAILS = {
    "mcp": dict(
        about="""
        Serve Richi's session, guide and workspace commands as Model Context
        Protocol (MCP) tools over standard input and output.

        The server opens no database of its own and accepts no global storage,
        --chat, --project-path or --compact-json options. Every tool call passes
        chat (and project_path for repository work) and runs through the
        launcher with that chat's workspace binding. An idle server started from
        a managed installation re-executes automatically on the new release
        after richi update apply (or rollback to a release with richi mcp), and
        keeps serving its open connection if rolled back to an earlier release.

        Profile choices (--tools):
          core   compact everyday toolset (20 tools) plus describe_command,
                 run_read_command and run_write_command for all other commands
          all    one direct MCP tool per cataloged command

        To register richi mcp in Codex, Claude Code, Cursor or Antigravity, use
        richi setup --agent NAME --mcp core (or --mcp all).""",
        examples=(
            ("Start the stdio MCP server with the compact core profile", "richi mcp"),
            ("Expose every cataloged command as its own MCP tool", "richi mcp --tools all"),
            ("Preview registering the core MCP server for Cursor",
             "richi setup --agent cursor --mcp core --dry-run"),
        ),
        see=("setup", "agents", "capabilities", "chat"),
        guide="docs/SETUP.md",
    ),
    "sanitizer": dict(about="""
        Monitor free disk space and experiment leftovers for this workspace.
        The local scheduler can run checks even when the map is closed.
        Review the report and collect a separate approval before cleaning up files.""",
        guide="SANITIZER.md", see=("sanitizer status", "sanitizer check", "sanitizer configure")),
    "sanitizer status": dict(about="""
        Show the current schedule, disk thresholds, last check and the most recent
        disk discovery report saved in this workspace.""", examples=(("", "richi sanitizer status"),),
        see=("sanitizer configure", "sanitizer check")),
    "sanitizer check": dict(about="""
        Measure free space and experiment leftovers now. Use --notify to request
        a local alert when the workspace's thresholds are reached. To look for
        other uses of disk space on this computer, run --discover manually.
        Read the dated recommendations and agent prompt in disk_scan.""",
        examples=(("", "richi sanitizer check"), ("Request a local alert", "richi sanitizer check --notify"),
                  ("Find cleanup candidates on this computer", "richi sanitizer check --discover")),
        see=("sanitizer status", "cleanup report")),
    "sanitizer configure": dict(about="""
        Supply at least one setting. Omitted settings keep their current values.
        Use --interval-hours alone to reschedule active checks or save the interval
        for the next time you enable checks.

        The default thresholds are 20 decimal GB of free space, 5 GB of leftovers
        and 1 GB of directory growth. Zero disables the corresponding threshold.
        The growth window is the check interval plus one hour, or two hours by default.""",
        examples=(("", "richi sanitizer configure --enable --min-free-gb 20 --leftover-gb 5"),
                  ("Check every five hours", "richi sanitizer configure --enable --interval-hours 5"),
                  ("Turn off background checks", "richi sanitizer configure --disable")),
        see=("sanitizer status", "sanitizer check")),
    "cleanup": dict(about="""
        Keep an inventory of temporary experiment files in the selected workspace.
        Start the experiment before creating files. Review the report with the user
        before removing anything. Each experiment has its own ID and scratch directory.""",
        guide="CLEANUP.md", see=("cleanup start", "cleanup track", "cleanup report", "cleanup apply")),
    "cleanup start": dict(about="""
        Save the returned experiment ID and use its scratch_dir for this experiment's
        temporary files and linked Git worktrees. Keep deliverables outside scratch.""",
        examples=(("", "richi cleanup start"),), see=("cleanup track", "cleanup report")),
    "cleanup track": dict(about="""
        Register a path created for this experiment, including one created outside
        scratch. Review holds and eligibility in the cleanup report.""",
        examples=(("", "richi cleanup track EXPERIMENT /tmp/demo-benchmark --kind temp"),),
        see=("cleanup report",)),
    "cleanup report": dict(about="""
        Read the current inventory, including paths, byte counts and any reasons to
        keep them. Filesystem sharing can change how much space removal would free.
        Show the rows to the user and retain the proposal token for their selection.""",
        examples=(("", "richi cleanup report EXPERIMENT"),), see=("cleanup apply",)),
    "cleanup apply": dict(about="""
        Run only after the user approves specific rows. Pass the token from the report
        and each approved path exactly as shown. If the proposal is stale, review a
        fresh report with the user before retrying.""",
        examples=(("", "richi cleanup apply EXPERIMENT --proposal TOKEN --path /tmp/demo-worktree"),),
        see=("cleanup report",)),
    "artifact": dict(guide="ARTIFACTS.md", see=("artifact put","artifact show","artifact backup")),
    "artifact put": dict(examples=(("", "richi artifact put ./report.md --id demo --base 0 --type report --title Report --project service-example --request-id trial1"),), guide="ARTIFACTS.md"),
    "artifact receipt": dict(examples=(("", "richi artifact receipt trial1"),), guide="ARTIFACTS.md"),
    "artifact link": dict(examples=(("", "richi artifact link demo --project service-example"),), guide="ARTIFACTS.md"),
    "artifact unlink": dict(examples=(("", 'richi artifact unlink richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used --expected-revision 0 --expected-generation 8207afe6-b895-4fa8-b7c1-253c9d826482 --reason "Wrong benchmark run"'),), guide="ARTIFACTS.md"),
    "artifact reinstate": dict(examples=(("", 'richi artifact reinstate richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --project service-example --task task:compare --role used --expected-revision 1 --expected-generation 8207afe6-b895-4fa8-b7c1-253c9d826482 --reason "Source verified"'),), guide="ARTIFACTS.md"),
    "artifact list": dict(examples=(("", "richi artifact list --project service-example"),), guide="ARTIFACTS.md"),
    "artifact suggest": dict(examples=(("", "richi artifact suggest metr --project service-example --task task:compare"),), guide="ARTIFACTS.md"),
    "artifact tag": dict(examples=(("", "richi artifact tag demo --project service-example --add latency --expected-updated-at 2026-01-02T03:04:05Z"),), guide="ARTIFACTS.md"),
    "artifact show": dict(examples=(("", "richi artifact show richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 --section files"),), guide="ARTIFACTS.md"),
    "artifact shorten": dict(
        about="Registers or reuses a workspace short link (ra:...) for an exact version or file URI "
              "and returns it in short_uri. With --project or --project-path, the artifact must belong "
              "to that project.",
        examples=(("", "richi artifact shorten richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md --project service-example"),),
        guide="ARTIFACTS.md", see=("artifact expand", "artifact show")),
    "artifact expand": dict(
        about="Returns the canonical artifact version or file URI in uri. "
              "With --project or --project-path, the artifact must belong to that project.",
        examples=(("", "richi artifact expand ra:16PpOhEDADu0S3zb --project service-example"),),
        guide="ARTIFACTS.md", see=("artifact shorten", "artifact show")),
    "artifact diff": dict(
        about="Compares two published versions of the same artifact from catalog metadata, "
              "listing changed files first and outgoing --uses dependencies second. "
              "Pass next_after to --after with the same ordered pair and project scope for more.",
        examples=(("", "richi artifact diff richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2 richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/586022ee-aa64-4370-8544-d5bb292fb661 --project service-example"),),
        guide="ARTIFACTS.md", see=("artifact show", "artifact cat")),
    "artifact cat": dict(examples=(("", "richi artifact cat richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md"),), guide="ARTIFACTS.md"),
    "artifact verify": dict(examples=(("", "richi artifact verify richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2"),), guide="ARTIFACTS.md"),
    "artifact export": dict(examples=(("", "richi artifact export richi://artifact/a22c0000-0000-4000-8000-000000000001/demo/versions/47b83ce9-b808-4b31-adce-a88e299da2e2/report.md ./report-copy.md"),), guide="ARTIFACTS.md"),
    "artifact repack": dict(
        about="Verifies reachable workspace objects and compresses raw ones >= 1 KiB with bzip2 when "
              "it saves at least 64 bytes and 2%. --raw expands compressed objects, including "
              "digest-named orphans, for older runtimes. Workspace-wide; omit --project-path.",
        examples=(("", "richi artifact repack"), ("Expand all stored objects to raw bytes", "richi artifact repack --raw")),
        guide="ARTIFACTS.md", see=("artifact verify", "artifact backup")),
    "artifact backup": dict(examples=(("", "richi artifact backup --output ./richi-bundle"),), guide="ARTIFACTS.md"),
    "artifact restore": dict(examples=(("", "richi artifact restore ./richi-bundle"),), guide="ARTIFACTS.md"),
    "init": dict(about="""
        Creates the SQLite database with the current schema and full-text search
        when SQLite provides it. Running it again only reports the existing store.
        A store with an older schema must be upgraded with migrate, which backs it
        up first.""",
        examples=(("", "richi init"), ("In another workspace", "richi -w work init"),
                  ("An explicit database file", "richi --db /path/to/memory.sqlite3 init")),
        see=("workspace create", "check", "migrate"), guide="CLI.md"),
    "recall": dict(about="""
        Searches IDs, titles, summaries, issue keys, tags and aliases of entries and
        entities, then adds one hop of explicit graph links. With a local semantic
        index, meaning also contributes to the order of results. Repeat --also
        up to three times for key terms, a translation or a paraphrase. Extra
        matches appear under candidates. Read a candidate before citing it. --project
        boosts that project without hiding others; use --where for a strict scope.
        --read-order takes the base URL of a local reranker. With a semantic index,
        it scores up to eight sources and returns a reading order with passages
        from the first card. Check each passage for support before answering.

        The JSON response fits --max-chars and contains excerpts. Check
        is_excerpt, truncated and sources_omitted, and follow read_more for whole
        records before relying on details. No match does not prove that work
        never happened.""",
        examples=(("Ask within a project", 'richi recall "why did we choose a local cache" --project service-example'),
                  ("Try two wordings in one call", 'richi recall "how long are backups kept?" --also "backup retention"'),
                  ("Read the closest sources first", 'richi recall "backup retention" --read-order http://127.0.0.1:1234/v1'),
                  ("Only decisions and experiments",
                   "richi recall \"connection pool\" --where \"kind IN ('decision', 'experiment')\""),
                  ("Why is a known record not found?", 'richi recall "cache" --expect entry:decision:local-cache')),
        see=("discover", "fetch", "brief", "checkpoint list", "filters", "search-index lexize")),
    "brief": dict(about="""
        Starts from recall and, when asked, adds knowledge attached to files changed
        between --base and --target (or the working tree), plus one hop of stored
        links. Everything shares one budget and keeps states, sources and selection
        reasons. --check-sources compares the Git evidence of selected cards with
        the target. Without --base and --check-sources, Git is not run.

        --for-planning adds separate planning_leads when similar work matches
        only part of the question. Read the full records and test whether the
        same conditions apply. Leads never displace results or change no_match.""",
        examples=(("Before changing something", 'richi brief "what to know before changing the cache" --project service-example'),
                  ("Find ideas for tests", 'richi brief "cache eviction under overload" --project service-example --for-planning'),
                  ("Add knowledge about files changed on this branch",
                   'richi brief "cache review" --project service-example --base main'),
                  ("Uncommitted changes, with source checks",
                   'richi brief "cache" --project service-example --base HEAD --worktree --check-sources')),
        see=("recall", "checkpoint list", "sources impact")),
    "discover": dict(about="""
        Ranks like recall but returns compact cards (at most 300 characters of
        excerpt, no sources), so many candidates fit a small budget. Cards are
        routing hints, not evidence: read the chosen records with fetch.""",
        examples=(("", 'richi discover "pool sizing" --project service-example'),
                  ("Try a translation", 'richi discover "срок хранения копий" --also "backup retention"'),
                  ("Then read the chosen ones",
                   "richi fetch --ref entry:experiment:pool-sizing --ref entity:concept:connection-pool")),
        see=("fetch", "recall", "filters")),
    "fetch": dict(about="""
        Reads one consistent snapshot and returns whole current records without
        history: entries, entities, edges and projects, in any knowledge state.
        Missing, oversize and budget-limited references are reported explicitly;
        continue with --offset when the response says so.""",
        examples=(("", "richi fetch --ref entry:task:ABC-123 --ref entity:component:cache"),
                  ("More room for long records", "richi fetch --ref entry:task:ABC-123 --max-chars 40000")),
        see=("discover", "entry get", "records")),
    "search": dict(about="""
        Matches any query word as a prefix in IDs, titles, summaries, issue keys,
        tags and aliases and returns whole entries, best match first. --project
        and --where are strict. Hypotheses are included; superseded entries need
        --include-superseded. Prefer recall for questions; search suits short
        keywords and exact scopes.""",
        examples=(("", "richi search 'query optimization'"),
                  ("", "richi search ABC-123 --project service-example"),
                  ("", "richi search cache --where \"title LIKE 'Cache%'\"")),
        see=("recall", "filters")),
    "context": dict(about="""
        Returns the project, its relations in both directions, the related projects
        and a bounded list of entries: the project's own first, then its
        neighbors', most recently updated first. It does not go beyond one hop.""",
        examples=(("", "richi context --project service-example --limit 30"),),
        see=("relation", "graph neighbors"), guide="CLI.md"),
    "entry": dict(about="""
        Entries are the main records: tasks, decisions, facts, notes,
        investigations, experiments and procedures. Each keeps its sources,
        projects, states and a full revision history.""",
        examples=(("Read a whole entry", "richi entry get task:ABC-123"),
                  ("With its revision history", "richi entry get task:ABC-123 --history"),
                  ("Create or replace from a file", "richi entry put --json entry.json")),
        see=("records", "fetch", "sources attach"), guide="ENTRY_WRITE.md"),
    "entry put": dict(about=CHANGE_RECORD + """

        Required: id, kind, title, summary. Optional: project_ids, work_state,
        knowledge_state (default hypothesis), sources, jira_key, tags, aliases,
        verified_at, expected_updated_at. Tasks can carry a decision_card with a
        question, observations, recommendation, recorded outcome and review
        condition. Confirmed facts and decisions need at least one source.""",
        examples=(("", "richi entry put --json entry.json"), ("From stdin", "richi entry put --json - < entry.json")),
        see=("records", "entry get")),
    "entry get": dict(about="""
        Returns the full current record; --history adds every revision. For several
        records at once use fetch.""",
        examples=(("", "richi entry get task:ABC-123"), ("", "richi entry get task:ABC-123 --history"),
                  ("An ID that starts with a dash", "richi entry get -- -odd-id"))),
    "entry read": dict(about="""
        A size-limited card for quick reading: long summaries and sources may be
        cut. Use entry get before updating a record or relying on details.""",
        examples=(("", "richi entry read task:ABC-123 --max-chars 4000"),), guide="RECALL.md"),
    "entity": dict(about="""
        Entities are graph nodes besides entries: components, concepts, documents,
        Jira issues, metrics, pull requests and tools. Concepts form the
        encyclopedia of scoped project terms; tools form the tools catalog.""",
        examples=(("", "richi entity get concept:connection-pool"),
                  ("", "richi entity get concept:connection-pool --history"),
                  ("", "richi entity put --json entity.json")),
        see=("edge", "graph", "tools", "records"), guide="GRAPH.md"),
    "entity put": dict(about=CHANGE_RECORD + """

        Fields: id, kind, title, summary, sources, knowledge_state, verified_at,
        tags, aliases. Confirmed entities need at least one source; tool entities
        need schema 3 or later. Artifact entities are created by artifact put in schema 7 or later.
        Their title and tags can be edited with expected_updated_at.""",
        examples=(("", "richi entity put --json entity.json"),)),
    "entity get": dict(examples=(("", "richi entity get concept:connection-pool --history"),)),
    "edge": dict(about="""
        An edge connects two records (entry:, entity: or project: references) with
        a kind such as depends_on, used_in or uses_tool, plus its sources and
        knowledge state. Direction and kind carry the meaning; a shared project or
        a path in the graph alone proves nothing.""",
        examples=(("", "richi edge get cache-uses-redis"), ("", "richi edge put --json edge.json")),
        see=("graph neighbors", "entity", "records"), guide="GRAPH.md"),
    "edge put": dict(about=CHANGE_RECORD + """

        Fields: id, from_ref, to_ref, kind, description, sources, knowledge_state,
        verified_at. Confirmed edges need at least one source. Entry membership in
        projects comes from the entry's project_ids, not from edges.""",
        examples=(("", "richi edge put --json edge.json"),)),
    "edge get": dict(about="""
        Pass the edge's native ID, without the edge: prefix that graph output adds.""",
        examples=(("", "richi edge get cache-uses-redis --history"),)),
    "relation": dict(about="""
        A relation links two different registered projects with a free-form kind
        such as calls_api, publishes_to or shares_storage. Read relations with
        context; finer-grained links between records are edges.""",
        examples=(("", "richi relation put --json relation.json"),), see=("context", "edge"), guide="CLI.md"),
    "relation put": dict(about="""
        Reads one object or an array from --json FILE or --json - and applies them
        atomically. Required: id, from_project, to_project, kind. Optional:
        description, source, knowledge_state (default hypothesis), verified_at. A
        confirmed relation requires a source. Writing an existing ID replaces all
        of its fields; relations keep no history.""",
        examples=(("", "richi relation put --json relation.json"),)),
    "map": dict(about="""
        Starts a local server on 127.0.0.1 in the background, or reuses a
        compatible one, and opens the browser. map serve runs the server in this
        terminal instead; Ctrl+C stops it. map stop stops this workspace's map,
        and map restart starts its current version on the same URL, or starts one
        if none is running. The map keeps knowledge and stored Git sources
        read-only; a page opened by richi map can edit standing rules,
        scenarios, finding triage feedback and agent skill sources.""",
        examples=(("", "richi map"), ("Foreground server", "richi map serve --open"),
                  ("Another port, no browser", "richi map --port 8766 --no-open"),
                  ("Stop the map, or restart it without a browser",
                   ("richi map stop", "richi map restart --no-open"))),
        see=("graph", "rules", "scenario", "config show", "update"), guide="CLI.md"),
    "graph": dict(about="""
        neighbors answers local questions around one record; export returns the
        whole explicit graph that the map also uses.""",
        examples=(("", "richi graph neighbors entry:task:ABC-123 --view compact --max-chars 12000"),
                  ("", "richi graph export --project service-example")),
        see=("edge", "map"), guide="NEIGHBORS.md"),
    "graph neighbors": dict(about="""
        Follows incoming and outgoing links from REF (project:, entry: or entity:).
        --view compact fits the answer into --max-chars; the default full view
        returns whole records. Only confirmed nodes and edges appear unless you
        include other states. Absence beyond --depth is not evidence of no link.""",
        examples=(("", "richi graph neighbors entry:task:ABC-123 --depth 1 --view compact --max-chars 12000"),
                  ("", "richi graph neighbors project:service-example --depth 2 --limit 50 --view compact"))),
    "graph export": dict(about="""
        Returns nodes and edges as JSON, or only those connected to one project.
        Large graphs are capped at 2000 nodes and 10000 edges and report
        truncation; prefer graph neighbors for a local question.""",
        examples=(("", "richi graph export"), ("", "richi graph export --project service-example"))),
    "checkpoint": dict(about="""
        Before planning, list the current decisions and attempts on a project task.
        Each topic keeps its own history. Check the proposed conditions before
        repeating work, recover interrupted trials with resume, compare two
        revisions with diff, inspect downstream consequences with impact, or
        assemble a final report. Append a checkpoint when the stage or conclusion
        changes. The task can be on or off the tracker board.""",
        examples=(("Resume a task", "richi checkpoint list task:EXAMPLE-17 --project demo"),
                  ("Check an earlier trial", "richi checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50"),
                  ("Inspect interrupted work", "richi checkpoint resume task:EXAMPLE-17 --project demo")),
        see=("brief", "entry get", "tracker history", "cleanup report"), guide="CHECKPOINTS.md"),
    "checkpoint hook": dict(about="""
        Use a bound chat and the checked project path. Richi detects the
        current agent. If ambiguous, pass --agent with the client's ID
        (claude, cursor, antigravity, codex or a registered custom ID).
        Keep the chat ID supplied by the client. In Cursor, put the exact
        --chat cursor:<id> from sessionStart after richi on every call.

        Use --covered for a current checkpoint on the
        chat's single confirmed assignment or --skip for an unchanged outcome.
        Neither writes a checkpoint or satisfies a task or scenario requirement.

        Adapters send one normalized event on stdin or a signal with --event.
        Sending resume changes temporary reminder state. To read the journal,
        use checkpoint list or checkpoint resume TASK. Only once mode can
        request a final review at a normal stop with an outstanding result.
        Set RICHI_CHECKPOINT_HOOKS=off to silence hooks and rules hints.""",
        examples=(("Cite the current checkpoint", "richi --project-path . checkpoint hook --covered c1"),
                  ("An outcome changed nothing", 'richi --project-path . checkpoint hook --skip "No new evidence"')),
        see=("checkpoint list", "checkpoint resume", "checkpoint put", "setup")),
    "checkpoint list": dict(about="""
        Read items for the exact task in one project. Use --history to trace
        changes. If has_more is true, pass next_offset to --offset. Check the
        sources and any recheck_reasons before relying on a conclusion.""",
        examples=(("", "richi checkpoint list task:EXAMPLE-17 --project demo"),
                  ("Trace one topic", "richi checkpoint list task:EXAMPLE-17 --project demo --history --topic batch-size --limit 10")),
        see=("checkpoint check", "checkpoint resume", "checkpoint diff", "checkpoint put")),
    "checkpoint check": dict(about="""
        Supply the full set of proposed conditions. Richi compares exact keys
        and string values, including missing keys. Read the checkpoint and
        changes before acting. The suggested action never starts a run.""",
        examples=(("", "richi checkpoint check task:EXAMPLE-17 --project demo --topic batch-size --condition rows=50 --condition workers=2"),),
        see=("checkpoint list", "checkpoint diff", "checkpoint put")),
    "checkpoint put": dict(about="""
        Supply id, base, topic, stage, status, summary, why, by and sources.
        Set status to one of {checkpoint_statuses}.
        Optional fields are conditions, experiment, cleanup_experiment,
        branch_from, depends_on, next_step, revisit_when and reopen_reason.
        Each checkpoint can contain up to 6000 compact JSON characters.

        Set base to null for a new topic or to its current checkpoint ID.
        A new topic can branch from an earlier checkpoint in this task and
        project. Set branch_from to its exact ID. Later revisions inherit
        the same branch point. List logical dependencies in depends_on.
        Use a new ID for each change. After a lost reply, retry the same ID
        and payload. On a conflict, read the topic again before reconciling.""",
        examples=(("", "richi checkpoint put task:EXAMPLE-17 --project demo --json checkpoint.json"),),
        see=("checkpoint list", "checkpoint check", "checkpoint confirm", "checkpoint resume")),
    "checkpoint confirm": dict(about="""
        Append a confirmed checkpoint revision for a current topic head after
        verifying that updated entries or replaced upstream topic checkpoints do
        not change its conclusion. Preserves existing conditions, sources and
        measurements while re-pinning current evidence revisions and upstream
        dependency heads. Review confirmation_review from checkpoint list and
        pass its token with --review-token when inputs changed. A concurrent
        change requires a new review. Retry with identical arguments after a lost reply.""",
        examples=(("", "richi checkpoint confirm task:EXAMPLE-17 batch-1 --id batch-2 --project demo --review-token TOKEN --reason 'Formatting update only'"),),
        see=("checkpoint list", "checkpoint resume", "checkpoint impact", "checkpoint put")),
    "checkpoint resume": dict(about="""
        Find unfinished, invalid or invalidated topics on the task, verify
        their cited artifacts, entries and any cleanup_experiment scratch files
        on disk, and return plain-text continuation commands alongside settled
        constraints from other topics. With --topic, inspect that single topic
        for continuation or reconsideration. Stored commands are evidence only
        and are never executed.""",
        examples=(("", "richi checkpoint resume task:EXAMPLE-17 --project demo"),
                  ("One topic", "richi checkpoint resume task:EXAMPLE-17 --project demo --topic batch-size")),
        see=("checkpoint list", "checkpoint check", "cleanup report")),
    "checkpoint diff": dict(about="""
        Compare two checkpoints of the same project task: lineage, conclusion
        fields, added or changed conditions, numerical measurement deltas,
        sources, dependencies and recheck flags.""",
        examples=(("", "richi checkpoint diff task:EXAMPLE-17 batch-1 batch-2 --project demo"),),
        see=("checkpoint list", "checkpoint check", "artifact diff")),
    "checkpoint impact": dict(about="""
        Trace direct and transitive dependents across all topics of the task,
        check whether the task's decision card or other project records share
        the affected experiment or artifacts, and list affected current topics
        in upstream-first repair order.""",
        examples=(("", "richi checkpoint impact task:EXAMPLE-17 batch-1 --project demo"),),
        see=("checkpoint list", "checkpoint diff", "checkpoint report")),
    "checkpoint report": dict(about="""
        Compile current topic decisions, conclusions requiring recheck,
        rejected options and failed attempts, consolidated measurements and
        deduplicated sources into structured JSON and Markdown. Pass --output
        to write the Markdown report to a new file ready for artifact put.
        To publish a reviewed preview, pass its --expected-sha256 digest.
        A change in the Markdown stops the command before file creation.""",
        examples=(("", "richi checkpoint report task:EXAMPLE-17 --project demo"),
                  ("Save Markdown to a new file", "richi checkpoint report task:EXAMPLE-17 --project demo --language en --output ./task-report.md")),
        see=("checkpoint list", "checkpoint impact", "artifact put")),
    "tracker": dict(about="""
        Capture a project thought with an optional source. Review it later, set
        it aside, or turn it into a task with an expected outcome. A task that
        is already clear can go directly to the backlog. Plan it, take it on
        the board and record the result when it is finished. Every change
        takes a request key so it can be retried after losing a reply.""",
        examples=(("Capture a thought", 'richi tracker capture "Store benchmark reports" --project demo --request-id example-1'),
                  ("Read the backlog", "richi tracker list --view backlog --project demo")),
        see=("tracker list", "tracker history", "tracker claim", "entry get"), guide="TRACKER.md"),
    "tracker history": dict(about="""
        Show the actions recorded by the tracker for this exact to-do or task
        ID, newest first. A promotion records both endpoints. Replaying a
        request key preserves its original receipt. Read earlier actions using
        the returned next_offset.""",
        examples=(("", "richi tracker history todo:example --project demo --limit 25"),
                  ("Read actions involving a task", "richi tracker history task:EXAMPLE-17 --project demo")),
        see=("tracker list", "entry get")),
    "tracker list": dict(about="""
        Choose todos for open thoughts, deferred for those set aside, promoted
        for thoughts already linked to tasks, or backlog for the tracked backlog.
        The planned, in_progress and done views list individual board columns.
        Planned tasks also appear in the backlog. The tasks view includes existing project tasks. The all view searches
        both to-dos and tasks. Use a returned next_offset for the next page.""",
        examples=(("", "richi tracker list --project demo --view todos"),
                  ("Trace a task to its to-dos", "richi tracker list --project demo --view promoted --task-id task:EXAMPLE-17"),
                  ("Find work across the workspace", "richi tracker list --view all --query benchmark"))),
    "tracker capture": dict(examples=(("", 'richi tracker capture "Store benchmark reports" --project demo --request-id example-1'),
                                     ("Keep the origin", 'richi tracker capture "Compare search runs" --project demo '
                                      '--source entry:task:EXAMPLE-17 --request-id example-2'))),
    "tracker promote": dict(examples=(("Create a task", 'richi tracker promote todo:example --project demo '
                                      '--outcome "Open the saved report by ID" --request-id example-3'),
                                     ("Attach an existing task", 'richi tracker promote todo:other --project demo '
                                      '--task-id task:EXAMPLE-17 --request-id example-4'))),
    "tracker add": dict(examples=(("", 'richi tracker add "Measure index memory" --project demo '
                                  '--outcome "Record peak memory on the benchmark corpus" --request-id example-5'),)),
    "tracker defer": dict(examples=(("", "richi tracker defer todo:example --project demo --request-id example-6"),)),
    "tracker restore": dict(examples=(("", "richi tracker restore todo:example --project demo --request-id example-7"),)),
    "tracker plan": dict(about="""
        Select this task for work. It appears on the board in Planned and in
        the backlog as a selected task. Planning keeps its original ID.""",
        examples=(("", "richi tracker plan task:EXAMPLE-17 --project demo --request-id plan-17"),)),
    "tracker claim": dict(about="""
        Claim the planned task for the current bound chat or local operator.
        Use the returned revision and private claim_id with rules show --task
        before work and on resume. Apply task_rules.rules only to this
        assignment. Keep the claim_id for finishing or releasing it.
        Read the current board state after a lost reply or ownership conflict.
        In a chat, use checkpoint_hint to read earlier attempts before starting.""",
        examples=(("", "richi tracker claim task:EXAMPLE-17 --project demo --revision 1 --request-id claim-17"),),
        see=("rules show", "rules task-add", "tracker finish", "tracker release")),
    "tracker finish": dict(about="""
        Complete this assignment using its private claim ID and revision.
        Describe the actual result. In a chat, check rules show --task
        before finishing. Pass task_rules.finish_token as --task-rules-token
        when the selected project has task rules. If the set changes,
        the claim stays active. Reread the rules, recheck the result and retry
        with the new token. Finishing disables all task rules.
        task_rules_disabled reports retained rules in this project only.
        other_task_rules_disabled appears only on finish when another project
        tracking the task retains rules. It omits project names and rule text.
        Offer a separate rules task-review for each selected project. Delete
        only after the user explicitly approves the full set and version shown.
        For an experiment, pass --experiment to inspect
        its files before marking the task done and return cleanup_report with the
        result. File removal requires a separate approval and cleanup apply.
        For a chat assignment with --experiment, save the outcome first with
        checkpoint put. Set cleanup_experiment to the same experiment ID.
        If there is no useful outcome, explain why with --checkpoint-skip.
        Retrying a successful request requires the same reason.""",
        examples=(("", 'richi tracker finish task:EXAMPLE-17 --project demo --revision 2 '
                  '--claim-id CLAIM_ID --result "Attached the benchmark report" --request-id finish-17 '
                  '--experiment EXPERIMENT --task-rules-token TOKEN'),
                  ("No trial took place", 'richi tracker finish task:EXAMPLE-18 --project demo --revision 2 '
                   '--claim-id CLAIM_ID --result "Prepared the fixture" --request-id finish-18 '
                   '--experiment EXPERIMENT --checkpoint-skip "Only generated disposable test files"')),
        see=("rules task-review", "rules task-delete", "checkpoint put", "cleanup report")),
    "tracker release": dict(about="""
        Give up this assignment. The task returns to Planned. Stop applying
        its rules immediately. Richi keeps them for the next claim.
        task_rules_disabled refers only to the selected project.""",
        examples=(("", "richi tracker release task:EXAMPLE-17 --project demo --revision 2 "
                  "--claim-id CLAIM_ID --request-id release-17"),)),
    "tracker requeue": dict(about="""
        A person can recover an occupied task from the local terminal or an
        editable map when its owner is unavailable. Supply the revision you
        observed. The task returns to Planned and the previous claim expires.
        Its rules stop applying but remain available for the next claim.
        task_rules_disabled refers only to the selected project.""",
        examples=(("", "richi tracker requeue task:EXAMPLE-17 --project demo --revision 2 --request-id recover-17"),)),
    "tools": dict(about="""
        A tool is an entity with recorded applications: the projects it is used in,
        procedures, configurations and the tasks that used it.""",
        examples=(("", "richi tools list"), ("", "richi tools get tool:example:tracekit")),
        see=("entity",), guide="TOOLS.md"),
    "tools list": dict(examples=(("", "richi tools list"), ("", "richi tools list --limit 20"))),
    "tools get": dict(examples=(("", "richi tools get tool:example:tracekit"),)),
    "query": dict(about="""
        Exact metadata operations inside SQLite, without a lexical shortlist. They
        cover every matching current record but never read summaries or sources;
        use fetch for evidence. --project is strict here, unlike on recall.""",
        examples=(("How many decisions?", "richi query count --project service-example --where \"kind = 'decision'\""),
                  ("Is there a record for a Jira issue?", "richi query exists --where \"jira_key = 'ABC-123'\""),
                  ("Records by kind and work state", "richi query facets --project service-example --by kind --by work_state"),
                  ("A page of titles; continue with --after", "richi query select --project service-example --fields ref,title,work_state --limit 50")),
        see=("filters", "fetch"), guide="QUERY_TOOLS.md"),
    "query count": dict(examples=(("", "richi query count --project service-example --where \"kind = 'decision'\""),)),
    "query exists": dict(about="Stops at the first match.",
                         examples=(("", "richi query exists --where \"jira_key = 'ABC-123'\""),)),
    "query facets": dict(about="""
        Groups by one to three --by fields; repeat --by for combined groups. NULL
        is its own group. has_more means groups were omitted, not that their
        counts are zero.""",
        examples=(("", "richi query facets --project service-example --by kind --by work_state"),)),
    "query select": dict(about="""
        Returns ref plus the chosen scalar fields: {select_fields}. Pass the last
        ref of a page as --after to continue; each page reads a new snapshot.""",
        examples=(("", "richi query select --project service-example --fields ref,title,verified_at --limit 50"),
                  ("Next page", "richi query select --project service-example --after entry:task:ABC-123"))),
    "notifications": dict(guide="DIAGNOSTICS.md", see=("notifications list", "notifications read")),
    "notifications list": dict(about="Read this workspace's active conditions, read receipts and resolved history, shared with the map.",
        examples=(("", "richi notifications list"), ("Check Punisher now", "richi notifications list --check-punisher")), guide="DIAGNOSTICS.md"),
    "notifications read": dict(about="Use an ID from the list or --all for the current active set. Reading a notice leaves the underlying condition active.",
        examples=(("Mark the active set", "richi notifications read --all"),), guide="DIAGNOSTICS.md"),
    "freshness": dict(about="""
        Conditional TTL and local Git-drift freshness management with zero LLM calls.
        Policies, group rules and per-record overrides live in the SQLite metadata
        table without changing tags[] or requiring a schema migration.""",
        examples=(("Inspect actionable cards", "richi freshness status --project service-example"),
                  ("Check local Git drift against HEAD", "richi freshness status --project service-example --check-git"),
                  ("Confirm a card in one command",
                   "richi freshness confirm entry:fact:api-limits --expected-updated-at 2026-01-02T03:04:05.000000Z")),
        see=("punisher", "sources git-check", "brief"), guide="FRESHNESS.md"),
    "freshness status": dict(about="""
        Returns freshness bucket counts and a budgeted queue of actionable records
        (git_drift, ttl_expired, hypothesis_quarantine, unverified). Add --check-git
        to compare attached Git anchors with local HEAD without checkout.""",
        examples=(("", "richi freshness status --project service-example"),
                  ("Refresh local Git drift", "richi freshness status --project service-example --check-git")),
        guide="FRESHNESS.md"),
    "freshness show": dict(about="""
        Shows the full freshness evaluation, matched rule or override and optional
        local Git checks for one entry:, entity: or edge: reference.""",
        examples=(("", "richi freshness show entry:decision:cache-policy --check-git"),),
        guide="FRESHNESS.md"),
    "freshness confirm": dict(about="""
        Updates verified_at (default today in UTC) with optimistic concurrency while
        preserving full history, measurements and decision_card. Add --reanchor-git
        with --reason to update structured Git anchors to clean committed bytes;
        deleted files in HEAD are refused.""",
        examples=(("", "richi freshness confirm entry:fact:api-limits --expected-updated-at 2026-01-02T03:04:05.000000Z"),
                  ("Re-anchor after cosmetic refactor",
                   'richi freshness confirm entry:decision:cache-policy --expected-updated-at 2026-01-02T03:04:05.000000Z '
                   '--reanchor-git --reason "Comment-only refactor verified"')),
        guide="FRESHNESS.md"),
    "freshness set": dict(about="""
        Sets or clears a per-record freshness override in metadata: --pin disables
        calendar aging permanently while keeping Git drift active; --snooze-days or
        --snooze-until temporarily defers calendar checks without modifying verified_at.""",
        examples=(("Pin an invariant", 'richi freshness set entry:decision:core-invariant --pin --reason "Architectural invariant"'),
                  ("Snooze for 30 days", 'richi freshness set entry:note:draft-idea --snooze-days 30 --reason "Revisit after release"'),
                  ("Remove override", "richi freshness set entry:decision:core-invariant --clear")),
        guide="FRESHNESS.md"),
    "freshness archive": dict(about="""
        Transitions a non-tracker draft hypothesis to knowledge_state='superseded'
        with full history preservation. Confirmed records and tracker items are refused.""",
        examples=(("", 'richi freshness archive entry:note:stale-hypothesis --expected-updated-at 2026-01-02T03:04:05.000000Z --reason "Superseded hypothesis"'),),
        guide="FRESHNESS.md"),
    "freshness policy": dict(about="""
        Inspect or edit workspace/project freshness defaults and scoped group rules
        stored in metadata.""",
        examples=(("", "richi freshness policy show --project service-example"),
                  ("", "richi freshness policy set --workspace --external-days 60 --hypothesis-days 14")),
        guide="FRESHNESS.md"),
    "freshness policy show": dict(about="""
        Prints effective auto-class defaults, stored group rules, overrides and any
        unreadable or newer-format policy rows.""",
        examples=(("", "richi freshness policy show --project service-example"),),
        guide="FRESHNESS.md"),
    "freshness policy set": dict(about="""
        Updates workspace or project defaults for auto-classes and workspace notification thresholds.""",
        examples=(("", "richi freshness policy set --workspace --external-days 60 --hypothesis-days 14 --notify-threshold 5"),),
        guide="FRESHNESS.md"),
    "freshness policy reset": dict(about="""
        Deletes a stored workspace or project freshness policy row so settings inherit
        cleanly from workspace or built-in defaults.""",
        examples=(("", "richi freshness policy reset --project service-example"),),
        guide="FRESHNESS.md"),
    "freshness policy rule-add": dict(about="""
        Adds or replaces a group freshness rule matched by path globs, record kinds,
        source types or reserved richi arch selectors.""",
        examples=(("", 'richi freshness policy rule-add core-schemas --project service-example --mode pinned --path "src/schema*.sql" --kind decision --reason "Core storage invariants"'),),
        guide="FRESHNESS.md"),
    "freshness policy rule-remove": dict(about="""
        Deletes a stored group freshness rule after checking its expected updated_at.""",
        examples=(("", "richi freshness policy rule-remove core-schemas --expected-updated-at 2026-01-02T03:04:05.000000Z"),),
        guide="FRESHNESS.md"),
    "freshness handoff": dict(about="""
        Generates a deterministic review prompt and JSON packet with expected_updated_at
        and git-diff commands for a Knowledge Auditor service chat.""",
        examples=(("", "richi freshness handoff --project service-example"),
                  ("Single card JSON", "richi freshness handoff --ref entry:decision:cache-policy --format json")),
        guide="FRESHNESS.md"),
    "punisher": dict(about="""
        A read-only report: database health plus candidates for manual review, such
        as old verification dates (--stale-days), missing sources, duplicate-looking
        content, shared aliases, orphan entities and summaries longer than
        --summary-warn-chars. Candidates are prompts to look, not verdicts; nothing
        is changed. Follow next_offset with --offset until it is null. Keep --as-of
        and the scope fixed and collect pages before editing. A finding too large
        for one page is reported under oversized and consumes one position.""",
        examples=(("", "richi punisher --limit 20"),
                  ("Continue at the returned position", "richi punisher --as-of 2026-11-01 --offset 20"),
                  ("", "richi punisher --project service-example --stale-days 90"),
                  ("Reproducible ages", "richi punisher --as-of 2026-11-01")),
        see=("check", "storage")),
    "sources": dict(about="""
        Links knowledge to the code that supports it. capture records a file's exact
        bytes and revision, attach appends that evidence to a record, and show,
        history and diff read it later without a checkout; commit lists the changed
        files of a legacy whole-commit reference (git:FULL_SHA). git-check,
        related and impact go the other way, from code to knowledge. snapshot and
        check track drift of selected records and local files. Nothing here uses
        the network.""",
        examples=(("Capture a file and attach it to an entry",
                   ("richi sources capture --project service-example --path internal/cache.go --output /tmp/cache.json",
                    "richi sources attach --ref entry:task:ABC-123 --json /tmp/cache.json --expected-updated-at UPDATED_AT")),
                  ("Has the code changed since?", "richi sources git-check --ref entry:task:ABC-123"),
                  ("Knowledge about files changed on this branch", "richi sources impact --project service-example --base main")),
        see=("brief", "records"), guide="GIT.md"),
    "sources capture": dict(about="""
        Captures working-copy bytes by default (including uncommitted changes) or
        committed bytes with --rev. The checkout is --repo, else the Git root of
        --project-path, else the project's registered repo_path; the current
        directory alone never selects it. Capturing creates evidence only; attach
        it to a record with sources attach.""",
        examples=(("", "richi sources capture --project service-example --path internal/cache.go --output /tmp/cache.json"),
                  ("Committed bytes", "richi sources capture --project service-example --path internal/cache.go --rev HEAD")),
        see=("sources attach",)),
    "sources attach": dict(about="""
        Appends the captured source to the record and keeps its fields, projects,
        other sources and history. Pass the updated_at from a fresh read; a
        concurrent change is rejected.""",
        examples=(("", "richi sources attach --ref entry:task:ABC-123 --json /tmp/cache.json --expected-updated-at UPDATED_AT"),)),
    "sources git-check": dict(about="""
        Compares attached Git evidence with a local revision (default HEAD) or the
        working copy of the registered checkout; --repo names a linked worktree
        instead. --project selects every record with Git evidence from that
        repository. It never fetches and never updates knowledge; matching bytes
        do not prove a conclusion is still right.""",
        examples=(("", "richi sources git-check --ref entry:task:ABC-123"),
                  ("All evidence from one repository against its working copy",
                   "richi sources git-check --project service-example --worktree"),
                  ("Against a linked worktree", "richi sources git-check --project service-example --worktree --repo /path/to/worktree"))),
    "sources show": dict(examples=(("", "richi sources show --ref entry:task:ABC-123 --source 1"),)),
    "sources history": dict(examples=(("", "richi sources history --ref entry:task:ABC-123 --limit 10"),)),
    "sources diff": dict(examples=(("Captured version against HEAD", "richi sources diff --ref entry:task:ABC-123"),
                                   ("Against the working copy", "richi sources diff --ref entry:task:ABC-123 --worktree"))),
    "sources commit": dict(about="""
        Only for a legacy whole-commit reference (git:FULL_SHA) in a record's
        sources: it lists the files changed by that commit. Captured file sources
        are refused; read them with sources show, history or diff. To read a listed
        file, pass it with --path to sources show, history, diff or git-check.""",
        examples=(("A legacy whole-commit reference: list its files, then read one",
                   ("richi sources commit --ref entry:task:ABC-123 --source 1",
                    "richi sources show --ref entry:task:ABC-123 --source 1 --path internal/cache.go")),)),
    "sources related": dict(about="""
        Reverse lookup: which records cite this repository path (and commit).""",
        examples=(("", "richi sources related --project service-example --path internal/cache.go"),)),
    "sources impact": dict(about="""
        Matches files changed between --base and --target (or the working tree)
        against record sources. These are direct source associations, not an
        inferred semantic impact.""",
        examples=(("", "richi sources impact --project service-example --base main"),
                  ("Uncommitted work", "richi sources impact --project service-example --base HEAD --worktree"))),
    "sources snapshot": dict(about="""
        Writes a new manifest of the selected records, edges and local source files
        without changing knowledge; compare later with sources check.""",
        examples=(("", "richi sources snapshot --project service-example --output /tmp/service-sources.json"),),
        guide="DIAGNOSTICS.md"),
    "sources check": dict(examples=(("", "richi sources check --manifest /tmp/service-sources.json"),), guide="DIAGNOSTICS.md"),
    "project": dict(about="""
        A project is usually one repository. Registering it lets knowledge be scoped
        to it and lets --project-path verify that a checkout belongs to the
        workspace.""",
        examples=(("", "richi project add /path/to/service"),
                  ("Preview, then register all repositories found",
                   ("richi project scan ~/src", "richi project scan ~/src --apply")),
                  ("Which project is this checkout?", "richi project check . --id service")),
        see=("workspace", "context"), guide="WORKSPACES.md"),
    "project add": dict(about="""
        The ID and name default to the folder name. Registering is explicit;
        Richi never scans repositories in the background.""",
        examples=(("", "richi project add /path/to/service --id service --name 'Example service'"),)),
    "project scan": dict(about="""
        Without --apply only previews. --apply registers the complete discovery
        plan atomically, and only when it has no conflicts.""",
        examples=(("", "richi project scan ~/src"), ("", "richi project scan ~/src --apply --max-depth 2"))),
    "project check": dict(about="""
        Looks only in the selected workspace; linked Git worktrees resolve to their
        registered repository. With --id, it also confirms the path is that
        project. Run it before repository work.""",
        examples=(("", "richi project check /path/to/service --id service"),)),
    "project list": dict(examples=(("", "richi project list"),), guide="CLI.md"),
    "project upsert": dict(about="""
        Fields: id and name (required), repo_path, description, source,
        verified_at. Writing an existing ID replaces its fields.""",
        examples=(("", "richi project upsert --json projects.json"),), guide="CLI.md"),
    "rules": dict(about="""
        Standing rules are the user's own instructions for every relevant chat of a
        workspace: global ones for all its chats, project ones for work in one
        registered project. They are not knowledge, so search never returns them;
        agents load them with rules show and change them only when the user asks.
        A rule may name a skill (shared or per agent) and an optional scenario to
        recommend. For instructions limited to one board task, use task-add.
        Load them with rules show --task and the active claim.""",
        examples=(("Rules that apply here", "richi rules show"),
                  ("Plus one project's rules", "richi --project-path /path/to/service rules show"),
                  ("Keep a rule the user asked for",
                   'richi rules add branch-naming --project service --text "Name branches SE-<number>_<topic>."')),
        see=("rules task-add", "scenario", "skill-sources", "project", "map"), guide="RULES.md"),
    "rules show": dict(about="""
        Prints every rule that applies in full: global rules, then the project's
        with --project-path or --project. To load one task's text instructions
        in task_rules, pass --task, --revision and --claim-id together. Select
        a registered project tracking the task. Richi checks the calling chat's
        current assignment in that project. For a chat with task rules,
        pass task_rules.finish_token to tracker finish as --task-rules-token.
        Repeat this check on resume and stop applying the set when switching
        tasks or losing the assignment. When the agent running the command is
        known (detected from its shell, or given with --agent), each standing rule's
        use_skill is the skill that agent uses whenever the rule applies, and
        scenario names any recommended scenario (propose and ask before running).
        When this chat has active or terminal-started scenario runs,
        active_scenarios summarizes claimed steps, pending gates, ready steps and
        unclaimed_runs. A shell that
        carries the signs of two agents names neither: pass --agent. An ID that no
        agent and no rule has is answered with agent_problem. For an unknown
        repository, plain rules show returns global rules and project_path_problem.
        With --task, an unknown repository is an error. invalid_rules
        names stored rules that cannot be read, and unsupported_rules those that
        need a newer Richi; agents get neither. agent_settings_problem says that
        Richi cannot use the agent settings, all or some own agents' (code:
        damaged, unreadable, newer, large or agents): the user's own agents
        described there are not recognized from their shells (pass --agent) and
        cannot be named in new rules, and next says what to tell the user.""",
        examples=(("", "richi rules show"), ("", "richi --project-path /path/to/service rules show"),
                  ("As a particular agent", "richi rules show --agent codex"),
                  ("Selected task", "richi rules show --project demo --task task:EX-1 --revision 2 --claim-id CLAIM_ID")),
        see=("tracker claim", "rules task-add")),
    "rules task-add": dict(about="""
        Append one text instruction at the observed board revision and set version.
        The local operator can add it to a planned or active task. A chat must
        supply its active claim ID. Use only wording the user asked to save.""",
        examples=(("", 'richi rules task-add task:EX-1 --project demo --revision 2 --claim-id CLAIM_ID '
                       '--expected-version 0 --text "Use synthetic data."'),),
        see=("rules show", "tracker claim")),
    "rules task-review": dict(about="""
        The local operator can inspect one task's full set. The finishing chat
        can review it after completion. Instructions in this view are inactive.
        For a finished task, show the user the project, task, revision, version
        and all saved instructions before asking whether to delete them.""",
        examples=(("", "richi rules task-review task:EX-1 --project demo"),),
        see=("rules task-delete", "tracker finish")),
    "rules task-delete": dict(about="""
        After the task is done, ask for explicit user approval to delete the
        full set shown for this task, project and version. After approval, use
        the board revision, set version and review token from the same task-review.
        On conflict, review again and ask again. Existing backups and chat
        transcripts remain intact.""",
        examples=(("", "richi rules task-delete task:EX-1 --project demo --revision 3 "
                       "--expected-version 1 --review-token TOKEN --confirm"),),
        see=("rules task-review",)),
    "rules review-preferences": dict(about="""
        Shows pending preference entries for this workspace. With --project-path, includes
        global entries and entries for that project. Use --entry ENTRY_ID to review one
        preference, including a dismissed scope. For a list, continue with --after next_after.
        Compare the complete entry wording with the applicable comparison_rules, including
        their skills and branch checks. Use read_more for truncated wording. Each scope
        supplies its own review_token when its instructions can be compared.""",
        examples=(("", "richi rules review-preferences"),
                  ("Revisit one preference", "richi rules review-preferences --entry preference:branch-naming"))),
    "rules promote": dict(about="""
        Records the user's confirmed decision for one preference scope. Pass the entry's
        updated_at and that scope's review_token. Repeat --covered-by ID to name rules
        that together cover the request. With --covered-by and --text, create a rule for
        the new condition. With --update-rule ID and --text, supply that same-scope rule's
        full new wording. Include --covered-by for other contributing rules. Use --clear-check
        with --update-rule to remove the old branch check as part of the change.
        On conflict, refresh the comparison and obtain a new confirmation. --dismiss keeps
        the preference as knowledge and checks a supplied token on first dismissal. To revisit
        a dismissal, review the entry with --entry and pass --reconsider-dismissed.""",
        examples=(("", "richi rules promote preference:branch-naming --project example "
                       "--expected-updated-at 2026-01-02T03:04:05.000000Z --review-token TOKEN"),
                  ("Add a condition alongside an existing rule",
                   "richi rules promote preference:branch-topic --project example "
                   "--expected-updated-at 2026-01-02T03:04:05.000000Z --review-token TOKEN "
                   '--covered-by ticket-prefix --text "Use lowercase for the branch topic."'))),
    "rules check": dict(about="""
        Checks a proposed branch name against the global and selected project's explicit
        checks. A violated check exits with code 1 and gives the rule text and expected
        format or forbidden prefix. manual_rules identifies rules to review yourself.
        An unregistered repository uses the workspace's global checks and reports
        project_path_problem. Ambiguous paths and explicit project mismatches are errors.
        An action is never performed by this command.""",
        examples=(("", "richi --project-path /work/example rules check branch-name EX-42_fix"),)),
    "rules list": dict(about="""
        Lists the workspace's standing rules as stored, with where each
        came from, who changed it last and the total size of all rules (also with
        --global or --project); agents load rules in full, so the total is
        limited. agents lists the
        agents a rule may name a skill for, projects the registered projects, and
        invalid_rules the stored rules that cannot be read, with next, the command
        that removes one, where a command can name the row (otherwise an SQLite
        tool removes it).""",
        examples=(("", "richi rules list"), ("", "richi rules list --global"),
                  ("", "richi rules list --project service"))),
    "rules add": dict(about="""
        Creates a rule only when the user explicitly asks for a standing rule, in
        the user's words, one instruction per rule. --title sets its human-readable name.
        --skill NAME names a skill for every agent, agents added later included. AGENT=NAME replaces it for one
        agent. The same skill given to every agent Richi knows is the skill of the
        action and is stored as the skill for every agent, unless the agent
        settings cannot be used now; an agent named beyond the known ones keeps its
        own skill or none (AGENT=). Write a text that begins with a dash as
        --text="- ...".""",
        examples=(("", 'richi rules add no-agent-prefix --global --text "Never prefix branch names with the agent name."'),
                  ("A skill for every agent",
                   'richi rules add pr-skill --global --text "Use the pr-description skill for pull requests." '
                   "--skill pr-description"),
                  ("A different skill per agent",
                   'richi rules add review-skill --global --text "Use the code review skill for reviews." '
                   "--skill claude=engineering:code-review --skill codex=code-review"))),
    "rules update": dict(about="""
        Changes a rule's human-readable --title, text, branch check, skills,
        recommended scenario or source. --skill options replace all its skills and an
        empty --skill or --scenario clears that field. Pass the updated_at last read:
        a newer version is a conflict and nothing is written.""",
        examples=(("", 'richi rules update branch-naming --expected-updated-at 2026-01-02T03:04:05.000000Z '
                       '--text "Name branches SE-<number>_<topic>."'),
                  ("Remove the rule's skills",
                   "richi rules update pr-skill --expected-updated-at 2026-01-02T03:04:05.000000Z --skill ''"))),
    "rules remove": dict(about="""
        Deletes a rule; agents stop receiving it when they next load the rules.
        Pass the updated_at last read.""",
        examples=(("", "richi rules remove branch-naming --expected-updated-at 2026-01-02T03:04:05.000000Z"),)),
    "rules log": dict(about="""
        Shows the latest changes of rules, newest first: when, which rule, the
        action, who made it (the chat identity of the shell that ran the command,
        or richi map), and the rule before and after. The workspace keeps the
        latest 200 changes; more says whether older ones exist than those shown.
        It is a record for review, not proof of who acted.""",
        examples=(("", "richi rules log"),
                  ("The last changes of one rule", "richi rules log --id branch-naming --entries 5"))),
    "rules clear-log": dict(about="""
        Deletes the recorded rule changes, all of them or those of one rule. The
        log keeps rule texts, removed rules included, so clear it when a rule
        held something that should not stay in the store. The rules themselves
        are not touched. Omit --project-path even with --id because a deleted
        rule ID can be reused in a different project.""",
        examples=(("Everything", "richi rules clear-log"),
                  ("The changes of one rule", "richi rules clear-log --id branch-naming"))),
    "rules apply": dict(about="""
        Takes the same change as rules add, update and remove, as one JSON object:
        action, id and that action's fields (scope, project, text, skill, skills,
        scenario, source, check, expected_updated_at). skills maps an agent ID to
        its skill. Useful for text with quotes or line breaks and for programs;
        the map saves rules through it.""",
        examples=(("", "richi rules apply --json rule-change.json"),
                  ("From a program", "richi --compact-json rules apply --json -"))),
    "scenario": dict(about="""
        Reusable multi-step procedures an agent follows in a chat. Richi stores
        definitions (inputs, steps, explicit dependencies, checks), tracks run
        state and leases in schema 8 tables, records each prod run as a hypothesis
        task entry tagged scenario-run (eval and fork runs create none), and logs
        every edit and run event in a unified journal. Agents propose a matching
        scenario and ask before starting it unless the user requested it.""",
        examples=(("List scenarios and built-in templates", "richi scenario list"),
                  ("Preview the built-in code review", "richi scenario plan review"),
                  ("Start a review run in a project",
                   "richi --project-path /path/to/service scenario run review --input target=feature_x")),
        see=("rules", "brief", "map", "migrate"), guide="SCENARIOS.md"),
    "scenario list": dict(about="""
        Stored definitions live in metadata and never appear in recall or search;
        corrupt or newer-format definitions are reported separately without hiding
        healthy ones. Pass --category ID (or uncategorized) to filter by category.""",
        examples=(("", "richi scenario list"), ("", "richi scenario list --global"),
                  ("", "richi scenario list --project service"),
                  ("Filter by category", "richi scenario list --category system"))),
    "scenario templates": dict(about="""
        Lists the read-only templates bundled with Richi (optionally filtered by
        --category ID). Use scenario copy to save an editable copy in workspace or
        project scope.""",
        examples=(("", "richi scenario templates"),
                  ("System maintenance templates", "richi scenario templates --category system"))),
    "scenario category": dict(about="""
        Lists built-in categories (onboarding, development, review, research,
        system) and manages custom workspace scenario categories stored in metadata.
        Renaming or removing a custom category never rewrites scenario definitions
        or invalidates their SHA-256 digests.""",
        examples=(
            ("List categories", "richi scenario category list"),
            ("Create a custom category", "richi scenario category add ml-ops --title 'ML Ops' --description 'Model training and evaluation flows'"),
        )),
    "scenario category list": dict(
        examples=(("List built-in and custom categories", "richi scenario category list"),)),
    "scenario category add": dict(about="""
        Registers a custom workspace category with a lowercase slug ID starting with
        an ASCII letter (1-48 lowercase letters, digits, _ or -) and a human-readable
        title; built-in category IDs, all and uncategorized are reserved.""",
        examples=(("Add a custom category", "richi scenario category add ml-ops --title 'ML Ops'"),)),
    "scenario category update": dict(about="""
        Updates the title and/or description of an existing custom category while
        keeping its slug ID unchanged across saved scenarios.""",
        examples=(("Rename a custom category", "richi scenario category update ml-ops --title 'ML Platform'"),)),
    "scenario category remove": dict(about="""
        Removes a custom category from workspace metadata without rewriting scenario
        digests by default (reporting referenced_scenarios). Pass --clear-scenarios
        to also clear category from matching stored scenarios.""",
        examples=(("Remove a custom category", "richi scenario category remove ml-ops"),
                  ("Remove and detach matching scenarios", "richi scenario category remove ml-ops --clear-scenarios"))),
    "scenario show": dict(about="""
        Resolves project scope first, then workspace-wide scope, then built-in
        templates, reporting referenced_scenarios and missing_scenarios for nested
        scenario blocks. When an agent is known or passed with --agent,
        resolved_skills and missing_skills report skill availability for each skill
        step.""",
        examples=(("", "richi scenario show review"),
                  ("With explicit agent", "richi scenario show review --agent codex"))),
    "scenario copy": dict(about="""
        Saves an editable copy of a built-in template or scenario so it can be
        updated with scenario apply. Keeping the same ID shadows the broader
        scope.""",
        examples=(("Into workspace scope", "richi scenario copy review --global"),
                  ("Into one project with a custom ID",
                   "richi scenario copy review --project service --id service-review"))),
    "scenario apply": dict(about="""
        Applies action add, update or remove from one JSON object. Updates and
        removals require expected_updated_at; remove takes id and scope without
        definition.""",
        examples=(("", "richi scenario apply --json change.json"),
                  ("From stdin", "richi --compact-json scenario apply --json -"))),
    "scenario plan": dict(about="""
        Validates supplied inputs, expands nested scenario blocks (up to depth 5
        and 100 compiled steps) and known matrices, resolves skills for the active
        agent and previews the run title without writing to the store.
        --definition-scope selects the exact project, global or builtin definition.""",
        examples=(("", "richi scenario plan review --input target=feature_x"),
                  ("", "richi scenario plan review --input target=feature_x --agent codex"))),
    "scenario run": dict(about="""
        Starts a prod run on schema 8: freezes a definition snapshot, redacts
        secret inputs so raw values are never written to SQLite, creates a
        hypothesis task entry tagged scenario-run (optionally linked to --task),
        and executes immediately ready Richi steps. --definition-scope selects the
        exact definition. Use --project or --project-path for the execution project.""",
        examples=(("", "richi --project-path /path/to/service scenario run review --input target=feature_x"),
                  ("With JSON inputs", "richi scenario run review --inputs-json inputs.json"))),
    "scenario link-task": dict(about="""
        Links an existing prod or fork run to a canonical backlog task (--task),
        creates a new backlog task and attaches the run in one transaction
        (--new-task, optional --outcome and --project), or detaches the run
        (--clear) without bumping the run's step-lease revision.""",
        examples=(("Attach to an existing backlog task", "richi scenario link-task run-review-20261127-0001 --task task:auth-fix"),
                  ("Create a backlog task and attach", "richi scenario link-task run-review-20261127-0001 --new-task 'Fix auth review findings' --project service"),
                  ("Detach from task", "richi scenario link-task run-review-20261127-0001 --clear"))),
    "scenario next": dict(about="""
        Returns the next ready or already-claimed step for this agent/chat,
        rendering templates and resolving skills. With --claim, acquires or renews
        a 30-minute lease; steps with no_dirty_git also require --project-path at
        claim time to snapshot the worktree.""",
        examples=(("", "richi scenario next run-review-20261127-0001 --claim"),
                  ("With explicit agent", "richi scenario next run-review-20261127-0001 --agent codex"))),
    "scenario claim": dict(about="""
        Acquires a 30-minute lease on one ready agent step and returns its
        rendered payload; steps with no_dirty_git require --project-path to
        snapshot the worktree.""",
        examples=(("", "richi --project-path /path/to/service scenario claim run-review-20261127-0001 angle.0"),)),
    "scenario release": dict(
        examples=(("", "richi --project-path /path/to/service scenario release run-review-20261127-0001 angle.0"),)),
    "scenario report": dict(about="""
        Validates declared outputs and checks (see richi scenario catalog).
        On linked production tasks, follow checkpoint_capture for failures,
        measurements, findings and decisions. Supply checkpoint.task and one
        of point, id or a reason in skip. Fix and resubmit a rejected report
        without rerunning the experiment. Project-bound checks
        (file_exists, evidence_git, no_dirty_git,
        findings_grounded) require --project-path. By default a rejected report
        returns reasons on stdout (exit 0) and leaves the step claimed; pass
        --fail-on-reject in shell pipelines to exit 1 after committing rejection
        telemetry.""",
        examples=(("", "richi --project-path /path/to/service scenario report run-review-20261127-0001 angle.0 --json report.json"),
                  ("From stdin", "richi --compact-json --project-path /path/to/service scenario report run-review-20261127-0001 angle.0 --json -"))),
    "scenario answer": dict(about="""
        Records a user reply for a waiting_human gate or checklist step (for
        checklists, pass all/done/ok, 0-based indices such as 0,2, or exact item
        text).""",
        examples=(("", "richi scenario answer run-review-20261127-0001 decision approve_as_is --comment 'Looks good'"),)),
    "scenario skip": dict(about="""
        Skips a step with a recorded reason and advances downstream steps; a
        skipped dependency still satisfies ordering unless a downstream if
        condition tests its status.""",
        examples=(("", "richi scenario skip run-review-20261127-0001 angle.1 --reason 'No test changes'"),)),
    "scenario retry": dict(
        examples=(("", "richi scenario retry run-review-20261127-0001"),
                  ("One specific step", "richi scenario retry run-review-20261127-0001 validate"))),
    "scenario pause": dict(
        examples=(("", "richi scenario pause run-review-20261127-0001"),)),
    "scenario resume": dict(
        examples=(("", "richi scenario resume run-review-20261127-0001"),)),
    "scenario cancel": dict(
        examples=(("", "richi scenario cancel run-review-20261127-0001"),)),
    "scenario status": dict(about="""
        Prints run status, redacted inputs, linked task entry ID (null for eval
        and fork runs), run metadata (fork/eval fields when present) and every
        step with its status, lease and summary. Add --findings to include
        deduplicated review findings with canonical finding_id and recorded
        feedback for CLI triage. Use --step with an exact step key to read
        that step's recorded data, artifacts, status and attempt count.
        The snapshot includes any brief cards used, the matrix values and
        the report's summary, files, evidence and exit code when present.""",
        examples=(("", "richi scenario status run-review-20261127-0001"),
                  ("One recorded step", "richi scenario status run-review-20261127-0001 --step angle.1"),
                  ("With canonical finding IDs", "richi scenario status run-review-20261127-0001 --findings"))),
    "scenario runs": dict(about="""
        Lists scenario runs with optional --active, --mine/--chat, --project,
        --scenario, --task (runs attached to one backlog task) or --unlinked
        (non-eval runs not yet attached to a backlog task) filters.""",
        examples=(("", "richi scenario runs --active"),
                  ("Runs of this chat", "richi scenario runs --mine --active"),
                  ("Unlinked prod/fork runs", "richi scenario runs --unlinked"))),
    "scenario log": dict(about="""
        Shows the unified scenario journal (newest first): definition edits
        (scenario_created, scenario_updated, scenario_removed) and run
        lifecycle, lease, report, gate, hook, fork, baseline and feedback events
        (such as run_started, claimed, report_accepted, report_rejected,
        answered, stop_enforced, finding_feedback). Use --clear with optional
        --id, --run or --older-than-hours filters. Active runs keep their events.
        --ttl-hours sets workspace retention (0 disables time expiry).""",
        examples=(("", "richi scenario log"),
                  ("For one run", "richi scenario log --run run-review-20261127-0001 --entries 50"))),
    "scenario hook": dict(about="""
        Client lifecycle hook handler for active runs. session-start summarizes
        claimed steps, pending gates, ready steps and unclaimed terminal runs;
        stop blocks turn exit while this chat holds a claimed step, capped by a
        SQLite continuation counter so hooks cannot loop forever; pre-compact
        outputs a handoff summary. Pass --format PROTO (richi,
        hook-specific-output, cursor-v1 or a configured agent ID).""",
        examples=(("Session start context", "richi scenario hook session-start --agent claude"),
                  ("Stop enforcement for Cursor", "richi scenario hook stop --agent cursor --format cursor-v1"),
                  ("Pre-compact handoff", "richi scenario hook pre-compact")),
        guide="docs/SCENARIOS.md"),
    "scenario baseline": dict(about="""
        Pins a completed prod run as the reference baseline for future compare
        steps of the same scenario and project, or clears it with --clear so
        compare falls back to the latest done prod run.""",
        examples=(("Pin a run as baseline", "richi scenario baseline run-review-20261127-0001"),
                  ("Clear pinned baseline", "richi scenario baseline run-review-20261127-0001 --clear"))),
    "scenario stats": dict(about="""
        Aggregates completion rate (including cancelled runs), first-pass rate,
        p50 active agent vs human wait durations, and top failure reasons per
        step. Defaults to --kind prod (excluding eval and fork runs).""",
        examples=(("Workspace-wide metrics", "richi scenario stats"),
                  ("Latest 20 runs of one scenario", "richi scenario stats --scenario review --last 20"))),
    "scenario catalog": dict(about="""
        Prints the scenario capabilities detected from this database (scenarios,
        review_hub, process_memory, artifacts) together with available step
        blocks, report checks, domain views and the artifact URI format.""",
        examples=(("Inspect active capabilities", "richi scenario catalog"),)),
    "scenario review-hub": dict(about="""
        Read-only CLI snapshot matching the Map Review Hub: aggregates signal mix,
        open P0/P1 blockers, per-step signal rates, disprove critic yield,
        deduplicated findings inbox and scoped false-positive pattern health across
        recent review prod runs.""",
        examples=(("Workspace Review Hub", "richi scenario review-hub"),
                  ("One project, latest 50 review runs", "richi scenario review-hub --project service --limit 50"))),
    "scenario feedback": dict(about="""
        Records finding verdicts and resolutions for a prod or fork run
        (forbidden on eval runs); for plain verdict triage, check
        unmatched_finding_ids in the response to catch mistyped finding IDs.
        With --verdict false_positive and --remember-pattern (CLI only, prod
        runs only; exits 1 with not_found if the finding ID is unknown),
        promotes a scoped confirmed fact entry requiring 1-10 --scope-path
        prefixes and --safety-condition (plus optional --rev, --title of at most
        180 characters, and a single-line --note of at most 500 characters).""",
        examples=(
            ("Mark one finding as fixed bug", "richi scenario feedback run-review-20261127-0001 --finding f:a1b2c3d4e5f6 --verdict actionable_bug --resolution fixed"),
            ("Record a scoped false-positive pattern", "richi scenario feedback run-review-20261127-0001 --finding f:a1b2c3d4e5f6 --verdict false_positive --remember-pattern --scope-path src/auth.py --safety-condition 'Gateway checks HMAC first'"),
            ("Apply batch triage from stdin", "richi scenario feedback run-review-20261127-0001 --batch -"),
        )),
    "scenario fork": dict(about="""
        Forks a prior run from --from STEP, keeping completed compatible steps
        that do not depend on --from STEP and recomputing --from STEP, its
        descendants and any non-terminal or shape-changed siblings. Non-eval forks
        are tagged run_kind='fork' (no task entry, excluded from prod stats,
        forbidden as baselines, memory.record downgraded to hypothesis without
        mutating existing entries); forking an eval run preserves run_kind='eval'
        and keeps memory.record as a dry-run no-op.""",
        examples=(
            ("Preview a fork", "richi scenario fork run-bug-hunt-20261127-0001 --from disprove --dry-run"),
            ("Fork with the latest definition", "richi scenario fork run-bug-hunt-20261127-0001 --from disprove --use-latest"),
        )),
    "scenario export": dict(about="""
        Prints a scenario or built-in template with its canonical 64-character
        SHA-256 digest and security_summary to stdout; when --out FILE is passed,
        writes only the portable definition JSON to FILE.""",
        examples=(
            ("Export to stdout with SHA-256", "richi scenario export bug-hunt --builtin"),
            ("Write to repo file", "richi scenario export review --out .richi/scenarios/review.json"),
        )),
    "scenario import": dict(about="""
        Imports a portable scenario JSON file into project or global scope. Pass
        --inspect first for a strictly read-only preview of the canonical
        64-character SHA-256, trust state and security_summary (sub-scenarios,
        commands, skills, instructions, memory steps, human prompts, conditions,
        matrices, checks, compare params, inputs, tags and layout). Without --inspect, an unapproved
        file fails with code trust_required (exit 1); pass --trust-sha256 HEX (and
        --replace to update an existing ID) to bind trust to the target project or
        global scope.""",
        examples=(
            ("Inspect security summary without writing", "richi scenario import .richi/scenarios/review.json --project service --inspect"),
            ("Import with pinned 64-hex digest trust", "richi scenario import .richi/scenarios/review.json --project service --trust-sha256 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"),
        )),
    "scenario golden": dict(about="""
        Manages fixed-commit golden bug cases (7-64 hex base_rev and head_rev,
        expected_bugs and optional known_traps) used by richi scenario eval to
        benchmark review scenarios without branch drift.""",
        examples=(
            ("List golden cases", "richi scenario golden list"),
            ("Add a golden case from JSON", "richi scenario golden add --json golden-auth.json"),
        ),
        guide="SCENARIOS_EVAL.md"),
    "scenario golden add": dict(about="""
        Adds or updates a fixed-commit golden bug case from a JSON file or stdin
        ('-'). Each expected bug requires a relative file path plus line_range
        and/or symbols for severity-agnostic matching; include ISO-8601 UTC
        commit_time to use --memory-mode as_of_commit.""",
        examples=(("Add from file", "richi scenario golden add --json golden-auth.json"),)),
    "scenario golden list": dict(
        examples=(("List all golden cases", "richi scenario golden list"),)),
    "scenario golden remove": dict(
        examples=(("Remove a project golden case", "richi scenario golden remove auth-bug-1 --project service"),)),
    "scenario eval": dict(about="""
        Starts an isolated run_kind='eval' run (no task entry, memory.record is a
        dry-run no-op, feedback forbidden) on a fixed-commit golden case with
        memory isolation (--memory-mode clean, as_of_commit or with_fp_only, plus
        optional --current-fp to test current false-positive patterns on historical
        commits); execute its ready steps via next --claim and report (with
        --project-path), then score it with --score RUN (and optional --compare-run
        PREV for a paired bug diff).""",
        examples=(
            ("Start a clean golden eval run", "richi scenario eval bug-hunt --case auth-bug-1 --memory-mode clean"),
            ("Score and diff two eval runs", "richi scenario eval bug-hunt --case auth-bug-1 --score run-bug-hunt-20261127-0002 --compare-run run-bug-hunt-20261127-0001"),
        )),
    "skill-sources": dict(about="""
        Richi knows which AI agents work on this computer and where each finds
        skills, so that a rule can name a skill for every agent or one per agent.
        You can switch skill sources and add folders for the built-in agents
        (Claude Code, Codex, Cursor and Antigravity) or describe another agent. These settings
        are yours and shared by every workspace. To connect Richi to an agent, see
        richi agents and richi setup.""",
        examples=(("Agents, their skill sources and skill counts", "richi skill-sources list"),
                  ("Describe another agent", 'richi skill-sources add gemini-cli --name "Gemini CLI" --skills ~/.gemini/skills'),
                  ("Stop using one skill source of a built-in agent", "richi skill-sources update claude --disable claude-app")),
        see=("rules", "agents", "map"), guide="AGENT_SKILLS.md"),
    "skill-sources list": dict(about="""
        For each agent: whether it is built in, whether it looks installed, its
        skill sources with their folders and skill counts, and updated_at, the
        version of your settings for it (null when you changed nothing). presets
        lists well-known agents you could add; unknown_agents, settings this
        version keeps as they are and ignores: of an agent that only a newer Richi
        has, or of one agent it cannot use (error says why); it names the first
        20, and unknown_agents_more counts the rest. problem says why the settings
        file as a whole cannot be used, problem_code in one word: damaged,
        unreadable, newer (update Richi) or large (update Richi, or else make
        the file smaller).""",
        examples=(("", "richi skill-sources list"),)),
    "skill-sources add": dict(about="""
        Describes an agent Richi does not have built in. The ID is permanent: rules
        use it in --skill ID=NAME. A skills folder holds one skill per subfolder,
        each with a SKILL.md. The variable lets rules show recognize the agent's
        shells; without one the agent passes --agent ID.""",
        examples=(("", 'richi skill-sources add gemini-cli --name "Gemini CLI" --skills ~/.gemini/skills'),
                  ("Recognize its shells and hide skills only the user invokes",
                   'richi skill-sources add gemini-cli --name "Gemini CLI" --skills ~/.gemini/skills '
                   "--variable GEMINI_CLI=1 --manual-skills front-matter"))),
    "skill-sources update": dict(about="""
        Switches skill sources by their key from skill-sources list, and adds or removes
        skill folders. An own agent may also get a new name, variable or
        manual-skills rule; a built-in agent keeps the definition Richi gives it.
        Pass updated_at as last read; omit it while it is null.""",
        examples=(("Adjust a built-in agent for the first time",
                   "richi skill-sources update claude --disable claude-app --add-skills ~/work/team-skills"),
                  ("Change an own agent",
                   'richi skill-sources update gemini-cli --expected-updated-at 2026-01-02T03:04:05.000000Z --name "Gemini"'),
                  ("Use a source again",
                   "richi skill-sources update claude --expected-updated-at 2026-01-02T03:04:05.000000Z --enable claude-app"))),
    "skill-sources remove": dict(about="""
        Deletes an own agent; rules that name a skill for it keep that name. For a
        built-in agent it drops your adjustments and restores the agent as Richi
        defines it. Skill folders on disk are not touched.""",
        examples=(("", "richi skill-sources remove gemini-cli --expected-updated-at 2026-01-02T03:04:05.000000Z"),)),
    "check": dict(about="""
        Runs SQLite integrity and foreign key checks and reports the schema version
        and search backend. Exits with an error when anything is wrong.""",
        examples=(("", "richi check"), ("Verify a backup", "richi -w default --db '/path/to/backup.sqlite3' check")),
        see=("backup", "punisher")),
    "backup": dict(about="""
        Uses SQLite's backup API, so committed WAL data is included, then checks the
        copy's integrity. Without --output the copy goes to backups/ next to the
        database with a UTC timestamp; existing files are never overwritten, and a
        destination with leftover -wal, -shm or -journal files beside it is refused.
        This copy contains SQLite only. To recover published files and referenced
        Git snapshots, use richi artifact backup. Save the workspace config and
        its independent registration in artifact-stores.json separately.
        Preserve unreferenced Git snapshots in artifacts/git/ separately.""",
        examples=(("", "richi backup"), ("", "richi backup --output /path/to/memory-backup.sqlite3"),
                  ("Check the copy", "richi -w default --db '/path/to/memory-backup.sqlite3' check"),
                  ("Put a copy back at a cleared database path",
                   "richi --config '/path/to/config.json' --db '/path/to/memory-backup.sqlite3' backup --output '/path/to/memory.sqlite3'")),
        see=("artifact backup", "artifact restore", "check", "migrate")),
    "storage": dict(about="""
        stats is read-only. optimize shows a plan; with --apply it makes a verified
        backup first and then maintains indexes for the whole workspace.""",
        examples=(("", "richi storage stats"), ("", "richi storage stats --deep --files"),
                  ("", ("richi storage optimize", "richi storage optimize --apply"))),
        see=("search-index", "backup"), guide="STORAGE.md"),
    "storage stats": dict(about="""
        Measures data, history, indexes, WAL and files of the workspace and reports
        index coverage. It only reads.""",
        examples=(("", "richi storage stats"),
                  ("Text bytes, page attribution and workspace directories", "richi storage stats --deep --files"))),
    "storage optimize": dict(about="""
        Without --apply it only shows the maintenance plan. --apply writes to the
        whole workspace after a verified backup.""",
        examples=(("Preview", "richi storage optimize"), ("Apply after reading the preview", "richi storage optimize --apply"))),
    "semantic-index": dict(about="""
        Manage the optional workspace index of card fragments and questions.
        The first build sends titles and text to a local embedding endpoint.""",
        examples=(("", "richi semantic-index status"),), guide="SEMANTIC.md"),
    "semantic-index status": dict(examples=(("", "richi semantic-index status"),)),
    "semantic-index build": dict(about="""
        Supply the endpoint and model on the first build. Later builds reuse
        those settings and embed changed fragments and pending questions.""",
        examples=(("First build", "richi semantic-index build --endpoint http://127.0.0.1:1234/v1 --model bge-m3"),
                  ("Refresh", "richi semantic-index build"))),
    "semantic-index questions": dict(about="""
        Read the questions for a card with --ref, or replace them with --json.
        Each JSON object has a ref (entry:<id> or entity:<id>) and a questions
        array of up to eight strings of at most 300 characters each. An empty
        array clears that card's hints. Use semantic-index build to embed new
        questions. The hints guide retrieval and are stored separately from
        the card and its history.""",
        examples=(("Read a card's questions", "richi semantic-index questions --ref entry:decision:payment-retries"),
                  ("Load and index questions", ("richi semantic-index questions --json questions.json",
                                                "richi semantic-index build"))),
        see=("semantic-index build", "recall")),
    "semantic-index drop": dict(about="""
        Remove the vectors and model settings. Stored question texts are kept.""",
        examples=(("", "richi semantic-index drop"),)),
    "search-index": dict(about="""
        An optional index of lookup keys, source anchors and filter fields that speeds up
        recall and filters. It is derived data: building it never changes knowledge or
        history, and every command also works without it.""",
        examples=(("", "richi search-index status"), ("", "richi search-index build"),
                  ("Inspect query tokens and card scoring",
                   "richi search-index lexize 'why pooling was rejected' --ref entry:experiment:pooling")),
        see=("filters", "recall", "storage"), guide="FILTERS.md"),
    "search-index status": dict(examples=(("", "richi search-index status"),)),
    "search-index build": dict(about="""
        Rebuilds lookup keys, source anchors and filter indexes in one transaction;
        knowledge and history stay unchanged.""",
        examples=(("", "richi search-index build"), ("Then confirm coverage", "richi search-index status"))),
    "search-index lexize": dict(about="""
        Read-only breakdown of how Richi tokenizes a query, extracts Russian/English stems,
        recognizes recorded issue keys and technical source anchors, and (with --ref)
        scores each field and evaluates lexical guards on one card.""",
        examples=(("Inspect query tokens, stems and anchors", "richi search-index lexize 'artifact_objects.py DEMO-17'"),
                  ("Inspect per-field scoring and guards on a card",
                   "richi search-index lexize 'why pooling was rejected' --ref entry:experiment:pooling")),
        see=("recall", "search-index status"), guide="RECALL_DEBUG.md"),
    "migrate": dict(about="""
        Writes a verified copy of the store to backups/ beside it, then upgrades
        an older supported schema to the current schema in one transaction, keeping records,
        links, history and indexes. Before upgrading, migrate checks integrity and foreign keys.
        The result names the copy. On an earlier schema 5 store the same command
        adds the index for thoughts linked to a task. Once the current layout is
        complete it returns existing. Run richi check for a full integrity and foreign key check.

        Upgrades go forward only: older releases may not support the upgraded schema.
        The way back is that copy, which this release still reads.""",
        examples=(("", ("richi migrate", "richi check")),), see=("backup", "check"), guide="GRAPH.md"),
    "help": dict(about="""
        Without arguments lists all commands. With a command and optional
        subcommands it shows the same page as COMMAND --help. Topics explain rules
        shared by many commands; richi help topics lists them.""",
        examples=(("", "richi help"), ("", "richi help recall"), ("", "richi help sources capture"),
                  ("", "richi help filters")), guide="docs/CLI.md"),
    "capabilities": dict(about="""
        Agents use it to find an operation without loading every manual: list shows
        small groups, list --group GROUP their operations with read/write effects,
        and describe ID the current syntax and guide. People usually prefer
        richi help.""",
        examples=(("", "richi capabilities list"), ("", "richi capabilities list --group search"),
                  ("", 'richi capabilities describe "query count"')), guide="CLI.md"),
    "capabilities list": dict(examples=(("Small groups first", "richi capabilities list"),
                                        ("Operations of one group", "richi capabilities list --group search"))),
    "capabilities describe": dict(examples=(("", 'richi capabilities describe "query count"'),)),
}

# Options that mean the same everywhere; an explicit help= always wins.
# {range} becomes the bounds of the option's argument type.
COMMON_HELP = {
    "--include-hypotheses": "Also return hypothesis records (only confirmed by default)",
    "--include-superseded": "Also return superseded records (hidden by default)",
    "--limit": "Maximum number of results, {range} (default: %(default)s)",
    "--max-chars": "Response size budget in characters, {range} (default: %(default)s)",
    "--history": "Include the full revision history",
    "--json": "UTF-8 JSON file, or - for stdin: one object or an array of up to 1000",
}

# Short placeholders instead of argparse's upper-cased option names.
METAVARS = {
    "--project": "ID", "--where": "EXPR", "--limit": "N", "--max-chars": "N", "--offset": "N",
    "--stale-days": "N", "--summary-warn-chars": "N", "--check-limit": "N", "--depth": "N",
    "--max-depth": "N", "--base": "REF", "--target": "REF", "--rev": "REV", "--ref": "REF",
    "--commit": "SHA", "--fields": "LIST", "--after": "REF", "--id": "ID", "--name": "NAME",
    "--description": "TEXT", "--path": "PATH", "--port": "PORT",
}

# Pages of the commands that the installed launcher runs: the runtime only
# lists them, so a direct runtime call points to the launcher's page.
LAUNCHER_PAGE = """
    The installed richi launcher parses and runs this command. Its page lists
    the options and examples:

      richi help %s"""

# The order in which help lists work states; the states come from the code.
WORK_STATE_ORDER = ("planned", "in_progress", "implemented", "merged", "released", "blocked", "done")


def _members(values, order=()):
    """Values in the preferred order, then any others alphabetically."""
    values = set(values)
    return ", ".join([value for value in order if value in values] + sorted(values - set(order)))


def _lists():
    """Enumerations that help text names, read from the code that checks them."""
    from . import checkpoints, graph, memory, query_filters, query_tools
    return {"entry_kinds": _members(memory.KINDS), "work_states": _members(memory.STATES, WORK_STATE_ORDER),
            "checkpoint_statuses": _members(checkpoints.STATUSES),
            "entity_kinds": _members(graph.ENTITY_KINDS), "filter_fields": _members(query_filters.FIELDS),
            "select_fields": ", ".join(query_tools.SCALARS)}


def _fill(text, lists):
    """Replace {name} placeholders of _lists(); a line that ends with one is
    wrapped and indented under its label."""
    import re
    import textwrap
    names = "|".join(lists)

    def line(match):
        prefix = match.group(1)
        return textwrap.fill(lists[match.group(2)], style.TEXT_WIDTH if style is not None else 78,
                             initial_indent=prefix, subsequent_indent=" " * len(prefix), break_on_hyphens=False)
    text = re.sub(r"(?m)^([^{}\n]*)\{(%s)\}$" % names, line, text)
    return re.sub(r"\{(%s)\}" % names, lambda match: lists[match.group(1)], text)


def topic(name, topics=None):
    """The text of a help topic of TOPICS, or of another such table."""
    return _fill((TOPICS if topics is None else topics)[name][1], _lists()).lstrip("\n")


def decorate(root):
    """Attach pages, examples and option texts to the parser tree. It runs
    once per tree, when help is printed, a capability is described or the
    documentation is validated; ordinary commands never pay for it."""
    if style is None or root.__dict__.get("_documented"):
        return root
    root._documented = True
    from . import capabilities
    from .cli_parser import LAUNCHER_COMMANDS
    catalog = {row[0]: row[4] for row in capabilities.COMMANDS}
    lists = _lists()
    style.tidy(root)
    for path, parser, summary in style.walk(root):
        for action in parser._actions:
            if not action.option_strings:
                continue
            if action.help is None:
                action.help = next((COMMON_HELP[option] for option in action.option_strings
                                    if option in COMMON_HELP), None)
            if action.help and "{range}" in action.help:
                bounds = getattr(action.type, "bounds", None)
                action.help = (action.help.replace("{range}", "%d-%d" % bounds) if bounds
                               else action.help.replace(", {range}", "").replace("{range}", ""))
            # Choices stay visible as {a,b}; root options name their own values.
            if action.metavar is None and action.nargs != 0 and action.choices is None and parser is not root:
                action.metavar = next((METAVARS[option] for option in action.option_strings
                                       if option in METAVARS), None)
        if not path:
            continue
        key = " ".join(path)
        if path[0] in LAUNCHER_COMMANDS:
            style.document(parser, style.sentence(summary), LAUNCHER_PAGE % key)
            continue
        detail = DETAILS.get(key, {})
        # A page keeps an authored description when there is no summary.
        style.document(parser, style.sentence(summary) or parser.description,
                       about=_fill(detail["about"], lists) if detail.get("about") else None,
                       examples=detail.get("examples", ()), see=detail.get("see", ()),
                       # A cataloged command links the guide the catalog names.
                       guide=detail.get("guide") or catalog.get(key))
    # Subcommands without a guide of their own link their group's.
    style.complete(root)
    return root


def _rows(rows, width=30):
    """Names and descriptions in two columns; a long description wraps
    under its column."""
    import textwrap
    lines = []
    for name, text in rows:
        wrapped = textwrap.wrap(text, (style.TEXT_WIDTH if style is not None else 78) - width,
                                break_on_hyphens=False) or [""]
        head = "  " + (name.ljust(width - 2) if len(name) < width - 2 else name + "\n" + " " * width)
        lines.append(head + wrapped[0])
        lines.extend(" " * width + rest for rest in wrapped[1:])
    return "\n".join(lines)


def _plain(parser):
    """Plain argparse help, used without a compatible help_format."""
    return argparse.ArgumentParser.format_help(parser)


def _summary(parser, line):
    """List summary of the command that a `richi ...` line runs."""
    summary = ""
    for word in line.split()[1:]:
        names = style.summaries(parser)
        if word not in names:
            break
        summary, parser = names[word], style.subcommands(parser).choices[word]
    return summary


def overview(parser):
    """Short orientation printed by a bare `richi`."""
    if style is None:
        return _plain(parser)
    name, (summary, _) = next(iter(TOPICS.items()))
    help_rows = (("richi help", "List all commands with a short explanation"),
                 ("richi help COMMAND", "Explain a command: options, examples, related pages"),
                 ("richi help " + name, summary),
                 ("richi help topics", "Shared rules: " + ", ".join(TOPICS)))
    return "\n".join((
        parser.description,
        "",
        "usage: richi [GLOBAL OPTIONS] COMMAND [ARGS...]",
        "",
        "common commands:",
        _rows([(line, _summary(parser, line)) for line in OVERVIEW_COMMANDS]),
        "",
        "get help:",
        _rows(help_rows),
        "",
        "Every command also accepts --help, for example: " + HELP_EXAMPLE,
        "")) + "\n"


def topics_help():
    return "help topics (richi help TOPIC):\n" + _rows([(name, TOPICS[name][0]) for name in TOPICS], 16) + "\n"


def root_help(parser):
    """`richi help` and `richi --help`: every command, grouped by purpose."""
    if style is None:
        return _plain(parser)
    decorate(parser)
    summaries = style.summaries(parser)
    sections = []
    listed = set()
    for title, names in GROUPS:
        rows = [(name, summaries[name]) for name in names if name in summaries]
        listed.update(name for name, _ in rows)
        if rows:
            sections.append(title + ":\n" + _rows(rows, 16))
    rest = [(name, summaries[name]) for name in summaries if name not in listed]
    if rest:
        sections.append("other commands:\n" + _rows(rest, 16))
    formatter = parser._get_formatter()
    formatter.start_section("global options (place them before COMMAND)")
    formatter.add_arguments(parser._optionals._group_actions)
    formatter.end_section()
    examples = ["examples:"]
    for comment, command in EXAMPLES:
        examples += ["  # " + comment, "  " + command, ""]
    return "\n\n".join([
        parser.description + "\n\n"
        "Richi keeps decisions, investigations, tasks and their evidence in a local\n"
        "SQLite store, links them to projects, code and Git history, and helps people\n"
        "and agents find them again.",
        "usage:\n  richi [GLOBAL OPTIONS] COMMAND [ARGS...]\n  richi help [COMMAND [SUBCOMMAND] | TOPIC]",
        *sections,
        formatter.format_help().strip("\n"),
        topics_help().rstrip("\n"),
        "\n".join(examples).rstrip(),
        "Run 'richi help COMMAND' or 'richi COMMAND --help' for details on a command.\n"
        "Documentation: " + style.guide_url("docs/CLI.md") + _local("docs/CLI.md"),
    ]) + "\n"


def _local(guide):
    """A line with this machine's copy of a guide, or nothing."""
    local = style.local_guide(guide)
    return "\nLocal copy: " + str(local) if local is not None else ""


def correction(value, choices):
    """'. Did you mean ...?' for a mistyped VALUE from the fixed list CHOICES,
    or '', also when no compatible help_format is installed."""
    if style is None:
        return ""
    close = style.did_you_mean(style.suggestions(value, choices))
    return "." + close if close else ""


def page(root, words, error):
    """Help text for `richi help WORDS...`; error(message, target) raises and
    ends the message with the help command to read. -h and --help are
    ignored, as on the launcher's pages."""
    words = [word for word in words if word not in ("-h", "--help")]
    if not words:
        return root_help(root)
    name = words[0]
    if name.startswith("-"):
        error("'richi help' takes command and topic names, not options such as %s" % name, "richi help")
    if name == "topics" or name in TOPICS:
        if len(words) > 1:
            error("'richi help %s' takes no further words" % name, "richi help " + name)
        return topics_help() if name == "topics" else topic(name)
    if style is None:
        return _plain(_plain_find(root, words, error))
    commands = style.subcommands(root)
    if name not in commands.choices:
        close = style.did_you_mean(style.suggestions(name, list(commands.choices) + list(TOPICS) + ["topics"]))
        error("'%s' is not a richi command or help topic.%s" % (name, close), "richi help")
    return style.find(commands.choices[name], words[1:], error).format_help()


def _plain_find(parser, words, error):
    """The parser that WORDS name below PARSER, without help_format."""
    for word in words:
        commands = next((action for action in parser._actions
                         if isinstance(action, argparse._SubParsersAction)), None)
        target = " ".join(["richi", "help"] + parser.prog.split()[1:])
        if word.startswith("-"):
            error("'richi help' takes command and topic names, not options such as %s" % word, target)
        if commands is None:
            error("'%s' has no subcommands" % parser.prog, target)
        if word not in commands.choices:
            error("'%s' is not a %s command" % (word, parser.prog), target)
        parser = commands.choices[word]
    return parser
