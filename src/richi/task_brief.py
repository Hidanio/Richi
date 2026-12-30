"""Read-only, bounded composition of question and code-associated knowledge."""
import copy
from datetime import datetime, timezone
import functools
import re
from types import SimpleNamespace
import unicodedata

from . import compact
from . import brief_checks
from . import decision_cards
from . import freshness
from . import git_impact
from . import measurements
from . import recall
from . import search_index
from . import source_anchors


NOTICE = ("Excerpts may omit limits. Check full cards and primary sources "
          "for claims, causality, code freshness and releases.")
EXACT = {"exact_id", "exact_jira_key", "exact_alias", "exact_concept_alias"}
PLANNING_NOTE = "Unverified leads only. Read each record and test applicability. Git sources unchecked."
# Temporal and comparative words can qualify evidence without identifying a topic.
PLANNING_MODIFIERS = frozenset("""
after before during until since between without through than into over under while only each every same
после перед между через пока ранее позднее раньше позже только каждый каждой того теперь
""".split())
# Keep qualified names such as Parser::decode together, just as coverage does.
PLANNING_TOKEN = re.compile(r"\w+(?:(?:::|[-.:/])\w+)*")


def _planning_tokens(text):
    text = recall.normalize(text)
    # Case folding can introduce a combining mark inside one word. Keep the
    # mark when comparing text, but treat it as a letter when finding spans.
    spans = text if text.isascii() else "".join(
        "_" if unicodedata.category(c).startswith("M") else c for c in text
    )
    for match in PLANNING_TOKEN.finditer(spans):
        yield text[match.start():match.end()]


def _entry_overlap(item, query_terms, symbols):
    """Count whole query terms in the title and summary of a fallback entry."""
    matched = {recall.normalize(term) for term in item["matched_terms"]}
    terms = matched & query_terms
    # Quoting can make recall route the parts of a symbol independently.
    # Restore the name for this check only, keeping the original coverage.
    restored_parts = set()
    for name in symbols - terms:
        parts = {part for part in recall.WORDS.findall(name) if len(part) > 1 and part not in recall.STOPWORDS}
        if not parts or not parts.issubset(matched):
            return False
        restored_parts.update(parts)
    terms.update(symbols)
    if len(terms) < 2:
        return False
    hits = {word for field in ("title", "summary")
            for word in _planning_tokens(item["record"][field]) if word in terms}
    if len(hits) < 2 or not symbols.issubset(hits):
        return False
    # A restored name and a separate word can rely on the same match.
    return len((hits & matched) | restored_parts) >= 2


def _planning_overlap(item):
    """Require two mentions in the text. A lone prefix, tag, ID or number cannot suggest a case."""
    terms = {word for term in item["matched_terms"] for word in recall.WORDS.findall(recall.normalize(term))
             if len(word) >= 3 and word not in PLANNING_MODIFIERS and any(c.isalpha() for c in word)}
    if not terms:
        return False
    alternatives = "|".join(map(re.escape, sorted(terms, key=len, reverse=True)))
    pattern = re.compile(r"(?<![^\W_])(?:" + alternatives + r")(?![^\W_])", re.IGNORECASE)
    record = item["record"]
    title = recall.normalize(record["title"])
    body = recall.normalize(record["summary"])
    # Inflections alone qualify only when the subject recurs in both fields.
    # Keep code symbols intact and avoid combining unrelated stems in prose.
    symbols = [name for name in item["matched_terms"] if source_anchors.SYMBOL_RE.fullmatch(name)]
    if not symbols and title != body and all(word.isalpha() for word in terms):
        stems = {recall.term_stem(word) for word in terms if len(word) >= 4}
        subjects = stems.intersection(recall.word_stems([title]))
        if subjects and subjects.intersection(recall.word_stems([body])):
            return True
    hits = set()
    mentions = 0
    named = False
    for field in ("title", "summary"):
        text = record[field].replace("ё", "е").replace("Ё", "Е")
        if field == "summary" and title == body:
            continue
        for match in pattern.finditer(text):
            mentions += 1
            hits.add(recall.normalize(match.group()))
            if (field == "title" or not match.group().islower()
                    or (match.start() and text[match.start() - 1] in "`/._:")):
                named = True
    # A qualified symbol may be split into several routing tokens. Require
    # every part before showing its name, even if recall matched one part.
    if any(not set(recall.WORDS.findall(recall.normalize(name))).issubset(hits) for name in symbols):
        return False
    return len(hits) > 1 or (mentions >= 2 and named and any(len(word) >= 4 for word in hits))


def _add_planning_leads(response, matches, cards, project, freshness_fields, query):
    """Fit the best whole pointer after source checks and the final budget pass."""
    def matching(kinds, overlap):
        return [(item, rule) for item, rule in matches
                if item["ref"] not in cards and item["record"]["knowledge_state"] == "confirmed"
                and item["record"]["kind"] in kinds
                and (not project or project in item["record"]["project_ids"]) and overlap(item)]

    eligible = matching(freshness.HISTORICAL_KINDS, _planning_overlap)
    if not eligible and response["no_match"]:
        # Inspect the full question, since the output budget may clip it.
        # Strip surrounding markup before checking paths and qualified names.
        if "://" in query:
            return
        plain = re.sub(r"[^\w./:-]+", " ", query)
        # A line range or pytest node id can follow an extension.
        if any(ext in source_anchors.FILE_EXTENSIONS for ext in re.findall(r"\.(\w+):", plain.casefold())):
            return
        symbols = set()
        for anchor in source_anchors.query_anchors(None, plain):
            label = recall.normalize(anchor["label"])
            if not source_anchors.SYMBOL_RE.fullmatch(label) or label.rpartition(".")[2] in source_anchors.FILE_EXTENSIONS:
                return
            symbols.add(label)
        terms = {word for word in _planning_tokens(query) if len(word) >= 3 and word not in PLANNING_MODIFIERS
                 and any(c.isalpha() for c in word)}
        if not symbols.issubset(terms):
            return
        eligible = matching(freshness.ENTRY_KINDS - freshness.HISTORICAL_KINDS,
                            functools.partial(_entry_overlap, query_terms=terms, symbols=symbols))
    if not eligible:
        return
    maximum = response["budget"]["max_chars"]
    leads = []
    response.update(planning_leads=leads, planning_note=PLANNING_NOTE, planning_leads_omitted=len(eligible))
    # A short pointer must never be the only visible card when the budget
    # excluded a direct answer. Report the omission instead.
    if not response["budget"]["omitted_results"]:
        item, rule = eligible[0]
        record = item["record"]
        lead = recall.weak_view(item, rule)
        lead.update(verified_at=record.get("verified_at"), updated_at=record["updated_at"],
                    project_ids=record["project_ids"][:8], work_state=record.get("work_state"),
                    **freshness_fields(item["ref"], record))
        if len(record["project_ids"]) > 8:
            lead["project_ids_omitted"] = len(record["project_ids"]) - 8
        leads.append(lead)
        response["planning_leads_omitted"] -= 1
        if compact._rendered_size(response) > maximum:
            # Keep the actual recheck decision, reasons, dates and read path.
            for key in ("freshness", "coverage", *rule):
                lead.pop(key, None)
            for key in ("work_state", "verified_at", "project_ids"):
                if not lead[key]:
                    del lead[key]
        if compact._rendered_size(response) > maximum:
            leads.pop()
            response["planning_leads_omitted"] += 1
    if not leads:
        del response["planning_note"], response["planning_leads"]
    if compact._rendered_size(response) > maximum:
        del response["planning_leads_omitted"]
        compact._rendered_size(response)


def _is_exact_or_anchor(reasons):
    return bool(EXACT.intersection(reasons)) or any(r.startswith("source_anchor:") for r in reasons)


def _annotation_payloads(conn, states, terms):
    # Modern annotations use metadata key ranges. Earlier development writers
    # embedded observations in the source JSON. The partial index for that
    # format can also be built explicitly on an existing read-only store.
    marks = ",".join("?" for _ in states)
    gate, patterns = search_index.annotation_gate(conn, terms)
    owners = [("entry", "entries")]
    if recall.table_exists(conn, "entities"):
        owners.extend([("entity", "entities"), ("edge", "graph_edges")])
    for family, table in owners:
        prefixes = [measurements.KEY_PREFIX + family + ":"]
        if family == "entry":
            prefixes.append(decision_cards.KEY_PREFIX)
        for prefix in prefixes:
            sql = ("SELECT r.id, m.value FROM metadata m JOIN " + table + " r ON r.id = substr(m.key, ?) "
                   "WHERE m.key GLOB ? AND r.knowledge_state IN (" + marks + ")" + gate)
            for identity, raw in conn.execute(sql, [len(prefix) + 1, prefix + "*", *states, *patterns]):
                yield family + ":" + identity, raw
        sql = ("SELECT id, sources FROM " + table + " WHERE " + measurements.INLINE_PREDICATE
               + " AND knowledge_state IN (" + marks + ")")
        for identity, raw in conn.execute(sql, states):
            yield family + ":" + identity, raw


def _annotation_matches(
    conn,
    query,
    terms,
    keys,
    states,
    project,
    api,
    *,
    decision_terms=None,
    measured=None,
    checked_project=None,
    max_edge_dt=None,
):
    """Search the current structured evidence before ranking and graph expansion."""
    if decision_terms is None:
        decision_terms = [recall.normalize(term) for term in terms if len(term) > 1]
    if measured is None:
        measured = measurements.MeasurementQuery(query)
    probes = measured.lookup_terms().union(decision_terms)
    if not probes:
        return
    subjects, symbols = recall.technical_subjects(query), recall.short_subjects(query)
    anchors = source_anchors.query_anchors(conn, query, project=checked_project, max_edge_dt=max_edge_dt)
    checked = set()
    for ref, raw in _annotation_payloads(conn, states, probes):
        if ref in checked:
            continue
        # A cheap negative test on compact UTF-8 JSON. Only matches in
        # current human-facing fields count, never metadata keys or URLs.
        folded = recall.normalize(raw)
        if not any(term in folded for term in probes):
            continue
        checked.add(ref)
        record = recall.load_record(conn, ref, states, api, max_edge_dt=max_edge_dt)
        if record is None:
            continue
        family = ref.partition(":")[0]
        matched_anchors = (
            source_anchors.record_matches(
                conn, family, record, anchors, project=checked_project, max_edge_dt=max_edge_dt
            )
            if anchors
            else []
        )
        if not recall.satisfies_keys(record, keys, matched_anchors):
            continue
        decision = record.get("decision_card")
        card_text = recall.normalize(" ".join(decision_cards.search_fields(decision))) if decision else ""
        rows = [row for source in record["sources"] for row in source.get("measurements", ())]
        narrative = " ".join(row[field] for row in rows for field in measurements.NARRATIVE_FIELDS)
        lexical = (" ".join(measurements.lexical_text(row[field], measured.unit_words)
                            for row in rows for field in measurements.NARRATIVE_FIELDS)
                   if measured.words else "")
        units = {row["unit"].strip() for row in rows}
        decision_hits = {term for term in decision_terms if recall.matches_term(term, card_text)}
        word_hits = measured.word_hits(lexical, units)
        measurement_hits, exact_units = set(word_hits), set()
        for row in rows:
            numbers, spelled_units = measured.quantity_hits(row)
            measurement_hits.update(numbers)
            exact_units.update(spelled_units)
        if measured.numbers and not measured.has_quantity_hit(measurement_hits):
            # A unit word alone cannot source the quantity asked for.
            measurement_hits.clear()
            exact_units.clear()
        reasons = [reason for reason, hits in (("decision_card", decision_hits), ("measurement", measurement_hits)) if hits]
        for hit in matched_anchors:
            reasons.append("source_anchor:" + hit[:64])
        matched = decision_hits | measurement_hits
        if not matched:
            continue
        # A compact quantity like "5ms" may match a value and unit in separate fields.
        written_units = measured.matched_quantity_units(measurement_hits)
        annotated = dict(record, summary=" ".join((record["summary"], card_text, narrative, *units,
                                                   *measurement_hits, *written_units, *exact_units)))
        if not (keys and recall.matches_key(record, keys)) and (
            not recall.matches_subject(annotated, subjects, matched_anchors=matched_anchors)
            or not recall.matches_short_subjects(annotated, symbols, matched_anchors=matched_anchors)
        ):
            continue
        score = 2 * len(matched) + 30 * len(matched) / max(len(terms), len(decision_terms), len(matched))
        if matched_anchors:
            score += 35 * len(matched_anchors)
        if exact_units:
            score += 0.5 * len(exact_units) / len(terms)
        reason = recall.project_match_reason(conn, ref, record, states, project, max_edge_dt=max_edge_dt)
        if reason:
            score += 18
            reasons.append(reason)
        # A common metric can match the whole store. Only selected records
        # are needed again, and the read transaction pins their revisions.
        yield {"ref": ref, "score": score, "reasons": reasons}


def _connections(ref, edges):
    result = []
    for edge in edges:
        if ref not in (edge["from_ref"], edge["to_ref"]):
            continue
        value = copy.deepcopy(edge)
        value["ref"] = value.pop("id")
        value["read_more"] = {"command": "edge get", "id": value["ref"][5:]}
        value["anchor_ref"] = edge["to_ref"] if edge["from_ref"] == ref else edge["from_ref"]
        family, identity = value["anchor_ref"].split(":", 1)
        value["anchor_read_more"] = {"command": family + " get", "id": identity}
        result.append(value)
    return result


def _bound(response, maximum, authored_leads):
    """Keep connection provenance atomically; never turn budget omission into no-match."""
    value = copy.deepcopy(response)
    total = len(value["results"]) + response.get("budget", {}).get("omitted_results", 0)
    value["budget"] = {"max_chars": maximum, "output_chars": 0, "omitted_results": 0}

    def measure():
        brief_checks.refresh_coverage(value)
        value["budget"]["omitted_results"] = total - len(value["results"])
        value["truncated"] |= bool(value["budget"]["omitted_results"] or any(
            card.get("is_excerpt") or card.get("sources_omitted") or card.get("matches_omitted") or
            card.get("connections_omitted") or card.get("selection_origins_omitted") or card.get("title_truncated") or
            card.get("project_ids_omitted") or card.get("measurements_omitted") or
            card.get("checkpoints", {}).get("has_more") or
            any(e.get("description_is_excerpt") or compact.partial_sources(e)
                for e in card.get("connections", [])) or
            any(m.get("changed_paths_omitted") for m in card.get("matches", []))
            for card in value["results"]))
        ambiguity = value.get("ambiguity", {})
        value["truncated"] |= bool(ambiguity.get("omitted_candidates") or ambiguity.get("aliases_truncated") or
                                   any(c.get("title_truncated") or c.get("project_ids_omitted")
                                       for c in ambiguity.get("candidates", [])))
        for _ in range(8):
            size = len(compact.rendered(value))
            if size == value["budget"]["output_chars"]:
                return size
            value["budget"]["output_chars"] = size
        return len(compact.rendered(value))

    def finish():
        # After removing lower-priority cards, use remaining space to restore
        # original excerpts, prioritizing newly discovered related knowledge.
        originals = {c["ref"]: c for c in response["results"]}
        def restore_priority(card):
            if card["ref"] in authored_leads and card["selected_by"] != ["explicit_relation"]:
                return 0
            return 1 if "explicit_relation" in card["selected_by"] else 2

        for card in sorted(value["results"], key=restore_priority):
            original = originals[card["ref"]]
            # An oversized decision card or citation can have freed enough
            # space for a complete checkpoint in the meantime.
            if card.get("checkpoints") != original.get("checkpoints"):
                card["checkpoints"] = copy.deepcopy(original["checkpoints"])
                compact.trim_checkpoints(card, measure, maximum)
            # Budget reduction keeps a prefix of ranked measurements. Restore
            # every additional complete claim/citation that fits, including
            # smaller items after an unusually large source.
            rows = card.get("measurements", [])
            for row in original.get("measurements", [])[len(rows):]:
                rows.append(row)
                card["measurements_omitted"] -= 1
                if measure() > maximum:
                    rows.pop()
                    card["measurements_omitted"] += 1
            if len(original["summary_excerpt"]) <= len(card["summary_excerpt"]):
                continue
            prior = {key: card.get(key) for key in ("summary_excerpt", "is_excerpt", "excerpt_note")}
            for key in prior:
                if key in original:
                    card[key] = original[key]
                else:
                    card.pop(key, None)
            if measure() > maximum:
                for key, old in prior.items():
                    if old is not None:
                        card[key] = old
                    else:
                        card.pop(key, None)
                if not card["summary_excerpt"]:
                    lead = authored_leads.get(card["ref"])
                    alternatives = [lead] if lead else (
                        compact.excerpt(original["summary_excerpt"], length)[0] for length in (500, 200)
                    )
                    for text in alternatives:
                        card["summary_excerpt"] = text
                        if measure() <= maximum:
                            break
                        card["summary_excerpt"] = ""
        measure()
        return value

    if measure() <= maximum:
        return finish()
    value["truncated"] = True
    for card in reversed(value["results"]):
        if card.get("checkpoints") and compact.trim_checkpoints(card, measure, maximum, keep=1):
            return finish()
    # Keep complete short records until the response actually needs reducing.
    # An excerpt warning can cost more space than the details it replaces.
    for card in value["results"]:
        lead = authored_leads.get(card["ref"])
        if lead and not card["is_excerpt"]:
            shorter = dict(card, summary_excerpt=lead, is_excerpt=True, excerpt_note=compact.EXCERPT_NOTE)
            if len(compact.rendered(shorter)) < len(compact.rendered(card)):
                card.update(shorter)
    if measure() <= maximum:
        return finish()
    # Preserve retrieved knowledge before optional source-check detail. Counts
    # distinguish executed comparisons from details omitted in the final JSON.
    while measure() > maximum:
        detailed = [c for c in value["results"] if c.get("source_checks", {}).get("results")]
        if not detailed:
            break
        card = max(reversed(detailed), key=lambda c: len(c["source_checks"]["results"]))
        card["source_checks"]["results"].pop()
        card["source_checks"]["results_omitted"] += 1
    if measure() <= maximum:
        return finish()
    for length in (500, 200):
        for card in value["results"]:
            if card["ref"] not in authored_leads and len(card["summary_excerpt"]) > length:
                card["summary_excerpt"], _ = compact.excerpt(card["summary_excerpt"], length)
                card["is_excerpt"] = True
                card["excerpt_note"] = compact.EXCERPT_NOTE
        if measure() <= maximum:
            return finish()
    # Retain at least one whole path/source/relationship witness per origin.
    for card in value["results"]:
        for field in ("sources", "matches", "connections"):
            if len(card.get(field, [])) > 1:
                card[field + "_omitted"] = card.get(field + "_omitted", 0) + len(card[field]) - 1
                card[field] = card[field][:1]
    if measure() <= maximum:
        return finish()
    # Direct matches already have their own query/path provenance. Repeated
    # relationship objects on both endpoints must not evict related knowledge.
    for card in value["results"]:
        if "explicit_relation" not in card["selected_by"]:
            card["connections_omitted"] += len(card["connections"])
            card["connections"] = []
    if measure() <= maximum:
        return finish()
    for card in value["results"]:
        compact.trim_freshness(card)
    if measure() <= maximum:
        return finish()
    for card in value["results"]:
        if card.get("recheck_reasons"):
            card["recheck_reasons"] = [compact.short_recheck_reason(r) for r in card["recheck_reasons"]]
    if measure() <= maximum:
        return finish()
    for card in reversed(value["results"]):
        if card.get("checkpoints") and compact.trim_checkpoints(card, measure, maximum):
            return finish()
    # Preserve the best matching complete observation on each card before
    # sacrificing a card. Generic source headers are available via read_more.
    for card in reversed(value["results"]):
        if card.get("measurements"):
            card["sources_omitted"] += len(card["sources"])
            card["sources"] = []
            while len(card["measurements"]) > 1 and measure() > maximum:
                card["measurements"].pop()
                card["measurements_omitted"] += 1
            if measure() <= maximum:
                return finish()
    if any(card["ref"] in authored_leads for card in value["results"]):
        # Optional prose on lower-ranked matches can yield space to a complete
        # authored conclusion without losing the matches or their evidence.
        for card in reversed(value["results"][1:]):
            if card["ref"] in authored_leads or _is_exact_or_anchor(card.get("query_match_reasons", ())):
                continue
            text = card["summary_excerpt"]
            if not text or (not card["is_excerpt"] and len(text) <= len(compact.EXCERPT_NOTE)):
                continue
            card.update(summary_excerpt="", is_excerpt=True, excerpt_note=compact.EXCERPT_NOTE)
            if measure() <= maximum:
                return finish()
    # Removing a seed also removes neighbors for which no retained seed provides
    # a witnessed path. Direct query/code matches do not depend on a graph seed.
    def prune_connections():
        retained = {c["ref"] for c in value["results"]}
        for card in list(value["results"]):
            previous = card.get("connections", [])
            card["connections"] = [e for e in previous if e["anchor_ref"] in retained]
            card["connections_omitted"] += len(previous) - len(card["connections"])
            if card["selected_by"] == ["explicit_relation"] and not card["connections"]:
                value["results"].remove(card)
            elif "explicit_relation" in card["selected_by"] and not card["connections"]:
                card["selected_by"].remove("explicit_relation")
                card["selection_origins_omitted"] = 1
    while value["results"] and measure() > maximum:
        anchors = {e["anchor_ref"] for c in value["results"] if "explicit_relation" in c["selected_by"]
                   for e in c["connections"]}
        # Protect exact hits and the seed+neighbor groups before incidental
        # direct matches. Keep one representative of each requested channel.
        removable = []
        for index, card in enumerate(value["results"]):
            if card["ref"] in anchors or card["selected_by"] == ["explicit_relation"]:
                continue
            if _is_exact_or_anchor(card.get("query_match_reasons", ())):
                continue
            if any(sum(origin in c["selected_by"] for c in value["results"]) <= 1
                   for origin in card["selected_by"] if origin != "explicit_relation"):
                continue
            removable.append(index)
        drop_index = removable[-1] if removable else -1
        card = value["results"][drop_index]
        if card["ref"] in authored_leads and card["summary_excerpt"]:
            # Keep each authored conclusion and its qualifications together.
            # A citation with read_more can still fit when the whole lead cannot.
            card.update(summary_excerpt="", is_excerpt=True, excerpt_note=compact.EXCERPT_NOTE)
            if measure() <= maximum:
                return finish()
        if card.get("checkpoints") or (len(value["results"]) == 1 and
                                      ("decision_card" in card or card.get("measurements"))):
            # Structured evidence carries its own references. Give it space
            # before dropping the card or cutting into a current decision.
            # finish() can still fit smaller claims after an oversized citation.
            card["sources_omitted"] += len(card["sources"])
            card["sources"] = []
            if card["summary_excerpt"]:
                card.update(summary_excerpt="", is_excerpt=True, excerpt_note=compact.EXCERPT_NOTE)
            if measure() <= maximum:
                return finish()
            if card.get("measurements"):
                card["measurements_omitted"] += len(card["measurements"])
                card["measurements"].clear()
                if measure() <= maximum:
                    return finish()
            if "decision_card" in card:
                del card["decision_card"]
                card["decision_card_omitted"] = True
                if measure() <= maximum:
                    return finish()
        value["results"].pop(drop_index)
        prune_connections()
    if not value["results"] and response["results"]:
        value["read_more"] = response["results"][0]["read_more"]
        if response["results"][0].get("checkpoints"):
            value["checkpoint_read_more"] = response["results"][0]["checkpoints"]["read_more"]
            if measure() > maximum:
                del value["checkpoint_read_more"]
    if measure() <= maximum:
        return finish()
    # Preserve the fact of ambiguity, exact endpoints and coverage at tiny budgets.
    ambiguity = value.get("ambiguity")
    if ambiguity:
        value["ambiguity"] = {"detected": True, "concept_count": ambiguity["concept_count"],
                              "omitted_candidates": ambiguity["concept_count"], "candidates": []}
    value["query"] = ""
    value["query_is_excerpt"] = True
    value["notice"] = brief_checks.NOTICE if "source_check_coverage" in value else NOTICE
    if measure() > maximum:
        raise ValueError("Brief metadata exceeds --max-chars; choose a larger budget")
    return finish()


def brief(conn, args, api, database):
    """Compose in the caller's single read-only SQLite transaction."""
    if not 1 <= args.limit <= 50:
        raise api.MemoryError("Brief limit must be between 1 and 50")
    if not 4000 <= args.max_chars <= 100000:
        raise api.MemoryError("Brief max-chars must be between 4000 and 100000")
    base = getattr(args, "base", None)
    check_sources = brief_checks.validate(args, api)
    git_options = any(getattr(args, key, None) for key in ("target", "worktree", "repo"))
    if not base and git_options and not check_sources:
        raise api.MemoryError("Brief --target, --worktree and --repo require --base or --check-sources")
    if not base and check_sources and git_options and not getattr(args, "project", None):
        raise api.MemoryError("Brief --target, --worktree and --repo with --check-sources require --project")
    if getattr(args, "target", None) and getattr(args, "worktree", False):
        raise api.MemoryError("Choose --target or --worktree")
    if base and not getattr(args, "project", None):
        raise api.MemoryError("Brief --base requires --project as repository identity")
    states = ["confirmed"]
    if getattr(args, "include_hypotheses", False):
        states.append("hypothesis")
    if getattr(args, "include_superseded", False):
        states.append("superseded")
    max_edge_updated_at = getattr(args, "max_edge_updated_at", None)
    if max_edge_updated_at is not None:
        max_edge_dt = recall._parse_utc_ts(max_edge_updated_at) or datetime(1, 1, 1, tzinfo=timezone.utc)
    else:
        max_edge_dt = None
    from . import query_filters
    brief_filter = query_filters.parse(getattr(args, "where", None), api)
    if brief_filter:
        brief_filter.prepare(conn)
    # Structured matches share recall's ranking, exact-key guards and graph pass.
    stage_limit = min(100, max(12, args.limit * 2)) if base else args.limit
    stage_args = SimpleNamespace(**vars(args))
    stage_args.limit, stage_args.max_chars = stage_limit, 100000
    annotation_matcher = functools.partial(
        _annotation_matches,
        checked_project=getattr(args, "checked_project", None),
        max_edge_dt=max_edge_dt,
    )
    planning_matches = [] if getattr(args, "for_planning", False) else None
    query, observation_query = recall.recall_with_terms(
        conn, stage_args, api, bounded=False, additional_matches=annotation_matcher, planning_matches=planning_matches
    )
    precomputed_diff = getattr(args, "precomputed_diff", None)
    allow_git_io = getattr(args, "allow_git_io", True)
    if base:
        if precomputed_diff is not None:
            diff = precomputed_diff
        elif allow_git_io:
            diff = git_impact.impact(conn, stage_args, api, database, bounded=False, states=states)
        else:
            diff = None
    else:
        diff = None
    freshness_store = freshness.load_store(conn, max_updated_at=max_edge_dt)
    cards, query_order, code_order, related_order = {}, [], [], []
    authored_leads = {}

    def freshness_fields(ref, record):
        project_ids = freshness.freshness_project_ids(conn, ref, record, max_edge_dt=max_edge_dt)
        ev = freshness.evaluate_record(
            record, ref, freshness_store,
            as_of=max_edge_dt.date() if max_edge_dt is not None else None,
            project_ids=project_ids,
        )
        rechecks = []
        if recall.CURRENT.search(args.query):
            rechecks.append("Question asks about current status; recorded evidence must be checked against its authoritative source.")
        is_artifact = ref.startswith("entity:") and record.get("kind") == "artifact"
        if not record.get("verified_at") and not is_artifact:
            rechecks.append("No verified_at is recorded.")
        if ev["needs_recheck"] and ev["recheck_reason"] and ev["recheck_reason"] not in rechecks:
            rechecks.append(ev["recheck_reason"])
        return dict(needs_recheck=bool(rechecks), recheck_reasons=rechecks, freshness=freshness.compact_card_view(ev))

    def ensure(ref, *, enforce_as_of=False, checkpoints=None):
        if ref not in cards:
            record = recall.load_record(conn, ref, states, api, max_edge_dt=max_edge_dt)
            if record is None:
                return None
            if enforce_as_of and max_edge_dt is not None and not recall._edge_within_as_of(record, max_edge_dt):
                return None
            cards[ref] = compact.card(record, ref, summary_chars=900, checkpoints=checkpoints)
            lead = compact.authored_lead(record.get("summary", ""))
            if lead and len(lead) <= 900:
                authored_leads[ref] = lead
            if ref.startswith("edge:"):
                cards[ref].update(from_ref=record["from_ref"], to_ref=record["to_ref"])
            cards[ref]["sources_scope"] = "record"
            measurements.attach(cards[ref], record.get("sources", []), observation_query)
            cards[ref].update(selected_by=[], connections=[], connections_omitted=0)
            if "decision_card" in record:
                cards[ref]["decision_card"] = record["decision_card"]
                if max_edge_dt is not None:
                    cards[ref]["decision_as_of"] = True
                # A later run can supersede the decision even when the excerpt is empty.
                if compact.has_run_history(record.get("summary") or ""):
                    cards[ref]["has_run_history"] = True
            cards[ref].update(freshness_fields(ref, record))
        return cards[ref]

    for item in query["results"]:
        card = ensure(item["ref"], enforce_as_of=(max_edge_dt is not None), checkpoints=item.get("checkpoints"))
        if card is None:
            continue
        reasons = item["match_reasons"]
        direct = any(not r.startswith("graph:") for r in reasons)
        card.update(query_match_reasons=reasons, needs_recheck=item["needs_recheck"],
                    recheck_reasons=item["recheck_reasons"])
        if "freshness" in item:
            card["freshness"] = item["freshness"]
        card["selected_by"].append("query" if direct else "explicit_relation")
        card["connections"] = _connections(item["ref"], query["edges"])
        (query_order if direct else related_order).append(item["ref"])
    diff_matching_records = 0
    diff_limit_omitted = 0
    if diff:
        filtered_out = 0
        for item in diff["results"]:
            ref = item["ref"]
            if brief_filter is not None or max_edge_dt is not None:
                if ref.startswith("edge:"):
                    if not recall._edge_matches_filter(conn, ref[5:], brief_filter, max_edge_dt):
                        filtered_out += 1
                        continue
                elif ref.startswith(("entry:", "entity:")):
                    if brief_filter is not None and not brief_filter.matches_ref(conn, ref):
                        filtered_out += 1
                        continue
                elif brief_filter is not None:
                    filtered_out += 1
                    continue
            card = ensure(ref, enforce_as_of=(max_edge_dt is not None))
            if card is None:
                filtered_out += 1
                continue
            if "code_change" not in card["selected_by"]:
                card["selected_by"].append("code_change")
            card.update(matches=item["matches"], matches_omitted=item["matches_omitted"],
                        code_match_reasons=item["match_reasons"])
            code_order.append(ref)
        if filtered_out and not diff["limit_omitted"]:
            diff_matching_records = len(code_order)
            diff_limit_omitted = 0
        else:
            diff_matching_records = max(len(code_order), diff["matching_records"] - filtered_out)
            diff_limit_omitted = max(0, diff_matching_records - len(code_order))
    seeds = []
    for ref in code_order:
        if ref.startswith(("entry:", "entity:")):
            seeds.append({"ref": ref, "score": 100})
        if len(seeds) == 3:
            break
    neighbors, edges, graph_truncated = recall.graph_candidates(
        conn, seeds, states, api,
        selection_filter=brief_filter or None,
        max_edge_updated_at=max_edge_updated_at,
    )
    for item in recall.rank(neighbors.values()):
        card = ensure(item["ref"], enforce_as_of=(max_edge_dt is not None))
        if card is None:
            continue
        known = {e["ref"] for e in card["connections"]}
        card["connections"].extend(e for e in _connections(item["ref"], edges.values()) if e["ref"] not in known)
        if not card["selected_by"]:
            card["selected_by"].append("explicit_relation")
        if item["ref"] not in related_order:
            related_order.append(item["ref"])

    # Keep exact question anchors; then alternate incomparable search channels.
    direct = [ref for ref in query_order if _is_exact_or_anchor(cards[ref]["query_match_reasons"])]
    for index in range(max(len(query_order), len(code_order))):
        for channel in (query_order, code_order):
            if index < len(channel) and channel[index] not in direct:
                direct.append(channel[index])
    related = [ref for ref in related_order if ref not in direct and cards[ref]["connections"]]
    protected = sum(_is_exact_or_anchor(cards[ref].get("query_match_reasons", ())) for ref in direct)
    room = max(0, args.limit - max(1, protected, min(2, len(direct))))
    related = related[:min(2, room)]
    chosen = direct[:args.limit - len(related)]
    related = [ref for ref in related if any(e["anchor_ref"] in chosen for e in cards[ref]["connections"])]
    # Refill slots when a relationship's seed did not survive selection.
    chosen = direct[:args.limit - len(related)] + related
    selected = set(chosen)
    for ref in chosen:
        card = cards[ref]
        previous = card["connections"]
        card["connections"] = [e for e in previous if e["anchor_ref"] in selected]
        card["connections_omitted"] = len(previous) - len(card["connections"])
        if "explicit_relation" in card["selected_by"] and not card["connections"]:
            card["selected_by"].remove("explicit_relation")
            card["selection_origins_omitted"] = 1
        if card["knowledge_state"] == "hypothesis":
            card["state_note"] = "Unconfirmed hypothesis; do not treat as a verified fact."
        elif card["knowledge_state"] == "superseded":
            card["state_note"] = "Historical superseded knowledge; not a current recommendation."
    query_complete = not (query["selection"].get("fts_candidates_truncated") or
                          query["selection"].get("graph_candidates_truncated"))
    coverage = {"query": {"candidate_count": query["candidate_count"],
                           "shortlist_count": len(query["results"]), "complete": query_complete},
                "changes": {"requested": bool(base)},
                "relations": {"code_seed_count": len(seeds), "depth": 1,
                              "code_candidates_truncated": graph_truncated}}
    if diff:
        coverage["changes"].update(matching_records=diff_matching_records,
                                    shortlist_omitted=diff_limit_omitted, **diff["coverage"])
    complete = query_complete and not graph_truncated and (diff is None or diff["coverage"]["complete"])
    matched = query["candidate_count"] > 0 or bool(diff and diff_matching_records)
    response = {"action": "brief", "schema_version": 1, "query": query["query"],
                "query_is_excerpt": query["query_is_excerpt"], "project": getattr(args, "project", None),
                "knowledge_states": states, "results": [cards[ref] for ref in chosen],
                "candidate_count": len(cards), "selection_omitted": len(cards) - len(chosen),
                "coverage": coverage, "coverage_complete": complete, "no_match": complete and not matched,
                "truncated": not complete or len(cards) > len(chosen) or
                             query["candidate_count"] > len(query["results"]) or bool(diff and diff_limit_omitted),
                "notice": NOTICE}
    if diff:
        response["comparison"] = {key: diff["comparison"][key] for key in ("base_commit", "target_commit", "mode", "semantics")}
        response["changed_path_count"] = diff["changed_path_count"]
    if query.get("ambiguity"):
        response["ambiguity"] = query["ambiguity"]
    response = _bound(response, args.max_chars, authored_leads)
    if check_sources:
        response = brief_checks.annotate(conn, response, args, api, database)
        response = _bound(response, args.max_chars, authored_leads)
    if planning_matches:
        project = getattr(args, "project", None) or getattr(args, "checked_project", None)
        _add_planning_leads(response, planning_matches, cards, project, freshness_fields, args.query)
    return response
