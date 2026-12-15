"""Human review of historical preference entries, scoped to the selected store."""
import hashlib
import itertools
import json
import sqlite3

from . import rules


def add_commands(actions):
    review = actions.add_parser("review-preferences", help="Read a page of pending preferences with their wording and scopes")
    review.add_argument("--limit", type=int, default=5, metavar="N", help="Maximum entries on one page, 1–10 (default: 5)")
    selection = review.add_mutually_exclusive_group()
    selection.add_argument("--after", metavar="ENTRY_ID", help="Continue after the next_after entry ID from the preceding page")
    selection.add_argument("--entry", metavar="ENTRY_ID", help="Review one preference by ID, including its dismissed scopes")
    promote = actions.add_parser("promote", help="Confirm one reviewed preference as a standing rule or dismiss it")
    promote.add_argument("entry_id", help="Exact preference: entry ID from rules review-preferences")
    scope = promote.add_mutually_exclusive_group(required=True)
    scope.add_argument("--global", dest="global_scope", action="store_true", help="Review the workspace-wide preference")
    scope.add_argument("--project", metavar="ID", help="Review the preference for this linked project")
    promote.add_argument("--expected-updated-at", required=True, metavar="TIMESTAMP",
                         help="Version of the original entry whose wording the user reviewed")
    promote.add_argument("--rule-id", type=rules._argument_id, help="ID for the new rule (default: the suggested rule_id)")
    promote.add_argument("--text", help="Exact alternative wording approved by the user (default: the entry summary)")
    promote.add_argument("--review-token", help="Scope token from review-preferences for the compared rules")
    promote.add_argument("--covered-by", action="append", type=rules._argument_id, metavar="ID",
                         help="Rule already covering part or all of the preference; repeat for joint coverage")
    promote.add_argument("--update-rule", type=rules._argument_id, metavar="ID",
                         help="Refine a rule in the same scope using the confirmed full --text")
    promote.add_argument("--dismiss", action="store_true", help="Keep the entry as knowledge and stop suggesting this scope")
    promote.add_argument("--reconsider-dismissed", action="store_true",
                         help="After a new explicit confirmation, promote a previously dismissed scope")
    rules.add_check_options(promote, update=True)


def _marker(identifier, project):
    # Entry and project IDs can contain punctuation. The length makes the pair unambiguous.
    return "preference-review:%d:%s%s" % (len(identifier), identifier, project or "")


def _rule_id(identifier, project, several):
    name = identifier[len("preference:"):]
    if several:
        name += ":" + project
    if rules._NAME.fullmatch(name):
        return name
    return "preference-" + hashlib.sha256(_marker(identifier, project).encode()).hexdigest()[:20]


def _applicable(stored, project):
    return {rule["id"]: rule for rule in stored if rule["project_id"] in (None, project)}


def _stamp(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def _rule_stamp(rule):
    # A title or attribution change does not change coverage. Reusing an ID does.
    return _stamp([rule[k] for k in ("created_at", "project_id", "text", "skill", "skills", "check")])


def _token(applicable):
    # Authorize a write against a revision, even if a later edit restores the old wording.
    return _stamp({key: [_rule_stamp(rule), rules.instruction_version(rule)]
                   for key, rule in applicable.items()}) if applicable else "empty"


def _decision_token(scope_token, marker, revision):
    # A rollback can restore both the applicable rules and an earlier decision's
    # wording. Its revision identifies the specific decision the user reviewed.
    return _stamp([scope_token, marker, revision]) if marker is not None else scope_token


def _read_coverage(marker):
    try:
        decision = json.loads(marker[len("covered:"):])
        if (isinstance(decision["entry_version"], str) and isinstance(decision["refined"], bool)
                and isinstance(decision["rules"], dict) and decision["rules"]
                and all(isinstance(value, str) for value in decision["rules"].values())):
            target = decision.get("target")
            if target is not None and target not in decision["rules"]:
                raise ValueError
            if decision["refined"] and target is None:
                # Earlier refinements could only have one witness, the rule being updated.
                decision["target"], = decision["rules"]
            return decision
    except (TypeError, KeyError, ValueError, RecursionError):
        pass
    raise ValueError("Unreadable preference coverage; inspect the saved review")


def _coverage_current(decision, version, applicable):
    return (decision["entry_version"] == version and
            all(key in applicable and _rule_stamp(applicable[key]) == stamp
                for key, stamp in decision["rules"].items()))


def _comparison_rules(conn):
    stored, invalid, unsupported = rules.scan(conn)
    # Neither a damaged record nor a newer format has a scope this reader can verify.
    return stored, rules._left_out({}, invalid, unsupported)


def _pending_rows(rows, stored):
    for identifier, project, marker, version, revision in rows:
        if marker and marker != "dismissed" and _coverage_current(_read_coverage(marker), version, stored):
            continue
        yield identifier, project, marker, revision


def _effective_skills(rule):
    shared = rule.get("skill")
    return shared, {agent: skill for agent, skill in (rule.get("skills") or {}).items() if skill != shared}


def _exact_matches(applicable, wording, check, like=None):
    wording = rules.normalize_line_ends(wording)
    skills = _effective_skills(like or {})
    return [key for key, rule in applicable.items() if rules.normalize_line_ends(rule["text"]) == wording
            and rule["check"] == check and _effective_skills(rule) == skills]


def pending(conn, project=None, *, all_projects=False, preview=False, limit=3, after="", entry=None):
    # Stream scope IDs in order. Fetch wording once per candidate, even for 100 linked projects.
    sql = """SELECT e.id, ep.project_id, m.value, e.updated_at, rev.value
                FROM entries e LEFT JOIN entry_projects ep ON ep.entry_id = e.id
                LEFT JOIN metadata m ON m.key = 'preference-review:' || length(e.id) || ':' ||
                                               e.id || coalesce(ep.project_id, '')
                LEFT JOIN metadata rev ON rev.key = 'revision:' || m.key
               WHERE e.id >= 'preference:' AND e.id < 'preference;' AND e.knowledge_state <> 'superseded'"""
    if entry is None:
        sql += " AND e.id > ? AND (m.key IS NULL OR substr(m.value,1,8) = 'covered:')"
        params = [after]
    else:
        sql += " AND e.id = ? AND (m.key IS NULL OR m.value = 'dismissed' OR substr(m.value,1,8) = 'covered:')"
        params = [entry]
    if not all_projects:
        sql += " AND (ep.project_id IS NULL OR ep.project_id = ?)"
        params.append(project)
    sql += " ORDER BY e.id, ep.project_id"
    title_limit, text_limit = (160, 240) if preview else (500, 16384)
    candidates = []
    more = False
    cursor = iter(conn.execute(sql, params))
    first = next(cursor, None)
    if first is None:
        page = {"candidates": [], "more": False, "next_after": None}
        if not preview:
            page["comparison_rules"] = []
        return page
    stored, problems = _comparison_rules(conn)
    by_id = {rule["id"]: rule for rule in stored}
    compared = {}
    contexts = {}
    rows = _pending_rows(itertools.chain([first], cursor), by_id)
    for entry_id, group in itertools.groupby(rows, key=lambda row: row[0]):
        if len(candidates) == limit:
            more = True
            break
        title, wording, version, state, title_length, text_length, several = conn.execute(
            """SELECT substr(title, 1, ?), substr(summary, 1, ?), updated_at, knowledge_state,
                      length(title), length(summary), (SELECT count(*) FROM entry_projects WHERE entry_id = e.id) > 1
                 FROM entries e WHERE id = ?""", (title_limit, text_limit, entry_id)).fetchone()
        # SQLite permits BLOBs in TEXT columns. Reject them while the rules
        # preview can still report the error and return the standing rules.
        if not all(isinstance(value, str) for value in (entry_id, title, wording, version, state)):
            raise ValueError("Historical preference has a non-text field: " + str(entry_id)[:200])
        item = {"entry_id": entry_id, "title": title, "text": wording, "updated_at": version,
                "knowledge_state": state}
        scopes = []
        for _, project_id, marker, revision in group:
            if project_id is not None and not isinstance(project_id, str):
                raise ValueError("Historical preference has a non-text project ID: " + entry_id[:200])
            if project_id not in contexts:
                applicable = _applicable(stored, project_id)
                compared.update(applicable)
                contexts[project_id] = applicable, None if problems else _token(applicable)
            applicable, token = contexts[project_id]
            scope = {"scope": "project" if project_id else "global", "project_id": project_id,
                     "rule_id": _rule_id(entry_id, project_id, several)}
            if token is not None:
                scope["review_token"] = _decision_token(token, marker, revision)
            if marker == "dismissed":
                scope["dismissed"] = True
            if text_length <= text_limit:
                matches = _exact_matches(applicable, wording, None)
                if matches:
                    scope["exact_matches"] = matches
            scopes.append(scope)
        if len(scopes) == 1:
            item.update(scopes[0])
        else:
            item["scopes"] = scopes
        if title_length > title_limit:
            item["title_truncated"] = True
        if text_length > text_limit:
            item["text_truncated"] = True
        if title_length > title_limit or text_length > text_limit:
            item["read_more"] = {"command": "entry get", "id": entry_id}
        candidates.append(item)
    page = {"candidates": candidates, "more": more, "next_after": candidates[-1]["entry_id"] if more else None}
    if not preview:
        page["comparison_rules"] = [{field: rule[field] for field in rules.SHOWN} for rule in compared.values()]
    page.update(problems)
    return page


def notice(conn, project):
    next_command = "richi --project-path PATH rules review-preferences" if project else "richi rules review-preferences"
    try:
        page = pending(conn, project, preview=True)
    except (sqlite3.Error, ValueError, TypeError) as exc:
        # A damaged knowledge entry must not prevent delivery of standing instructions.
        return {"error": "Cannot preview historical preferences: " + str(exc)[:300], "next": next_command}
    if page["candidates"]:
        if "invalid_rules" in page or "unsupported_rules" in page:
            return {**page, "note": "The preference comparison is incomplete. Inspect the reported rules before deciding.",
                    "next": next_command}
        return {**page,
                "note": "Compare full wording and scope with existing rules, including joint coverage. Show only the delta. Only an explicitly confirmed "
                        "preference becomes a standing rule.",
                "next": next_command}


def _previous_promotion(conn, stored, entry, project, args, check, api):
    # Earlier development versions stored only rule:<id>. They cannot prove the identity
    # of a rule that later reused the ID. Do not claim a successful retry on that evidence.
    previous = {}
    if stored.startswith("rule:"):
        rule_id, created_at = stored[len("rule:"):], None
    else:
        try:
            previous = json.loads(stored)
            rule_id, created_at = previous["rule_id"], previous["created_at"]
            rules.rule_id(rule_id)
            if not isinstance(created_at, str) or not created_at:
                raise ValueError
        except (TypeError, ValueError, KeyError):
            raise api.MemoryError("Unreadable preference review; inspect the standing rules")
    row = rules._row(conn, rule_id, False, api)
    if row is None:
        raise rules._failure(api, "Previously promoted rule was removed: " + rule_id, "conflict")
    try:
        rule = rules._readable_row(row[1], row[2])
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise rules._failure(api, "Cannot verify previously promoted rule: " + rule_id, "conflict") from exc
    if (rule["created_at"] != created_at or rule["project_id"] != project or rule["source"] != "entry:" + entry["id"]):
        raise rules._failure(api, "Cannot verify the original promoted rule at this ID: " + rule_id, "conflict")
    if (previous.get("reviewed_version") != args.expected_updated_at or rules.instruction_version(rule) != created_at):
        raise rules._failure(api, "The preference or its promoted rule changed since confirmation; "
                             "inspect rules list and use rules update for a new decision", "conflict")
    wording = args.text if args.text is not None else entry["summary"]
    if (args.dismiss or args.covered_by or args.update_rule or (args.rule_id is not None and args.rule_id != rule_id)
            or rules.rule_text(wording, api) != rule["text"]
            or ("check" in check and check["check"] != rule["check"])):
        raise rules._failure(api, "A different promotion decision is already recorded; inspect rule " + rule_id, "conflict")
    return {"status": "already_promoted", "rule_id": rule_id, "entry_id": entry["id"]}


def _reviewed_entry(conn, args, api, checked_project):
    entry = api.entry_record(conn, args.entry_id)
    if not entry or not entry["id"].startswith("preference:") or entry["knowledge_state"] == "superseded":
        raise api.NotFoundError("No active preference entry with this ID")
    if entry["updated_at"] != args.expected_updated_at:
        raise rules._failure(api, "Preference changed; review its wording and scope again", "conflict")
    project = args.project
    if (project is None and entry["project_ids"]) or (project is not None and project not in entry["project_ids"]):
        raise api.MemoryError("Choose the scope shown for this preference by rules review-preferences")
    if project is not None and checked_project is not None and project != checked_project:
        raise api.MemoryError("Preference scope differs from the checked project")
    return entry


def _requested_action(args, check, api):
    if args.dismiss:
        if args.rule_id or args.text is not None or args.covered_by or args.update_rule or check or args.reconsider_dismissed:
            raise api.MemoryError("--dismiss takes no options for changing or linking a rule")
        return "dismiss"
    if args.update_rule:
        if not args.text or args.rule_id:
            raise api.MemoryError("--update-rule requires the approved full --text and takes no --rule-id")
        return "update"
    if args.clear_check:
        raise api.MemoryError("--clear-check requires --update-rule")
    if args.covered_by and args.text is None:
        if check or args.rule_id:
            raise api.MemoryError("To add the missing instruction alongside --covered-by, give its approved --text")
        return "cover"
    return "add"


def _coverage_retry(previous, action, target, witnesses, applicable, args, check, api):
    previous_target = previous.get("target")
    previous_action = "update" if previous["refined"] else ("add" if previous_target else "cover")
    if (action == previous_action and target == previous_target and witnesses == set(previous["rules"])
            and (target is None or (rules.rule_text(args.text, api) == applicable[target]["text"]
                                    and ("check" not in check or check["check"] == applicable[target]["check"])))):
        return {"status": "already_reviewed", "entry_id": args.entry_id, "rule_ids": sorted(witnesses)}
    raise rules._failure(api, "A different preference decision is already recorded", "conflict")


def _rule_change(action, entry, args, target, check, applicable, api):
    wording = rules.rule_text(args.text if args.text is not None else entry["summary"], api)
    if action == "update":
        rule = applicable.get(target)
        if not rule or rule["project_id"] != args.project:
            raise api.MemoryError("Refinement must target a rule in the preference scope")
        same_scope = {key: other for key, other in applicable.items() if other["project_id"] == args.project}
        matches = _exact_matches(same_scope, wording, check.get("check", rule["check"]), like=rule)
        if matches and target not in matches:
            raise rules._failure(api, "This refinement would duplicate rule " + matches[0]
                                 + ". Review both rules before deciding which instruction to keep.", "conflict")
        return {"action": "update", "id": target, "text": wording, "expected_updated_at": rule["updated_at"], **check}
    exact = _exact_matches(applicable, wording, check.get("check"))
    if exact:
        raise rules._failure(api, "This instruction already exists; review --covered-by " + exact[0], "conflict")
    return {"action": "add", "id": target, "scope": "project" if args.project else "global",
            "project": args.project, "text": wording, "source": "entry:" + args.entry_id, **check}


def decide(conn, args, api, checked_project, author, settings):
    entry = _reviewed_entry(conn, args, api, checked_project)
    check = rules.check_options(args, api)
    action = _requested_action(args, check, api)
    marker = _marker(entry["id"], args.project)
    found = conn.execute("SELECT m.value, rev.value FROM metadata m "
                         "LEFT JOIN metadata rev ON rev.key = 'revision:' || m.key WHERE m.key = ?", (marker,)).fetchone()
    previous, revision = found or (None, None)
    target = args.update_rule
    if action == "add":
        target = args.rule_id or _rule_id(entry["id"], args.project, len(entry["project_ids"]) > 1)
    covering = set(args.covered_by or ())
    witnesses = covering | {target} if target else covering
    stored, problems = _comparison_rules(conn)
    applicable = _applicable(stored, args.project)
    has_coverage = previous is not None and previous.startswith("covered:")
    if has_coverage:
        coverage = _read_coverage(previous)
        if _coverage_current(coverage, entry["updated_at"], applicable):
            return _coverage_retry(coverage, action, target, witnesses, applicable, args, check, api)
    elif previous == "dismissed":
        if action == "dismiss":
            return {"status": "dismissed", "entry_id": entry["id"], "project_id": args.project}
        if not args.reconsider_dismissed:
            raise rules._failure(api, "Review this dismissed scope with rules review-preferences --entry "
                                 + entry["id"] + " before using --reconsider-dismissed", "conflict")
    elif previous:
        return _previous_promotion(conn, previous, entry, args.project, args, check, api)
    if args.reconsider_dismissed and previous != "dismissed":
        raise rules._failure(api, "This scope has no dismissal to reconsider", "conflict")

    if action != "dismiss" or args.review_token is not None:
        if problems:
            error = rules._failure(api, "Cannot compare every rule. Inspect the reported rules, repair them "
                                   "or update Richi, then review again.", "incomplete_preference_comparison")
            error.details = problems
            raise error
        # Legacy clients may reconsider the first dismissal in an empty scope without a token.
        needs_token = (args.review_token is not None or applicable or covering or has_coverage or action == "update"
                       or (previous == "dismissed" and revision not in (None, "1")))
        if needs_token and args.review_token != _decision_token(_token(applicable), previous, revision):
            raise rules._failure(api, "Review the current applicable rules and pass their --review-token", "conflict")
    if not covering.issubset(applicable):
        raise api.MemoryError("Every covering rule must apply to the selected scope")

    if action == "dismiss":
        decision = "dismissed"
        result = {"status": "dismissed", "entry_id": entry["id"], "project_id": args.project}
    else:
        if target:
            request = _rule_change(action, entry, args, target, check, applicable, api)
            result = rules.change(conn, request, api, checked_project, author, settings)
            applicable[target] = result["rule"]
        else:
            result = {"status": "covered", "entry_id": entry["id"], "rule_ids": sorted(witnesses)}
        if action == "add" and not covering:
            # A standalone promotion retains the original rule identity, including after removal.
            decision = json.dumps({"rule_id": target, "created_at": applicable[target]["created_at"],
                                   "reviewed_version": entry["updated_at"]})
        else:
            decision = "covered:" + json.dumps({"entry_version": entry["updated_at"], "refined": action == "update",
                                                "target": target, "rules": {key: _rule_stamp(applicable[key])
                                                                            for key in sorted(witnesses)}})
    # Keep the original marker readable by older releases. Advance its version in the same transaction.
    conn.executemany("INSERT OR REPLACE INTO metadata(key, value) VALUES (?, ?)",
                     [(marker, decision), ("revision:" + marker, str(int(revision or 0) + 1))])
    return result
