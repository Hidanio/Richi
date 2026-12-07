"""Read-only token, stem, source-anchor, and guard diagnostics (`search-index lexize`).

Analogous to PostgreSQL/SereneDB `ts_lexize`, exposing the exact query tokens,
Russian/English stems, recognized issue keys, technical subjects, source anchors,
and (when `--ref` is supplied) per-field lexical scores and guard verdicts.
"""

import re

from . import compact, output, source_anchors, stemming


def _bound(payload, maximum, api):
    if type(maximum) is not int or not 2000 <= maximum <= 100000:
        raise api.MemoryError("max-chars must be between 2000 and 100000")
    payload["truncated"] = False
    payload["budget"] = {"max_chars": maximum, "output_chars": 0}

    def measure():
        for _ in range(8):
            size = len(output.rendered(payload))
            if payload["budget"]["output_chars"] == size:
                return size
            payload["budget"]["output_chars"] = size
        return len(output.rendered(payload))

    if measure() <= maximum:
        return payload
    rec = payload.get("record")
    if rec:
        for limit in (64, 16, 4, 0):
            for section in ("source_anchors", "matched_anchors"):
                items = rec.get(section)
                if isinstance(items, list) and len(items) > limit:
                    rec[section + "_omitted"] = rec.get(section + "_omitted", 0) + (len(items) - limit)
                    rec[section] = items[:limit]
                    payload["truncated"] = True
            for fval in rec.get("fields", {}).values():
                for sub in ("stems", "matched_terms"):
                    items = fval.get(sub)
                    if isinstance(items, list) and len(items) > limit:
                        fval[sub + "_omitted"] = fval.get(sub + "_omitted", 0) + (len(items) - limit)
                        fval[sub] = items[:limit]
                        payload["truncated"] = True
            if measure() <= maximum:
                return payload
        if "fields" in rec:
            rec.pop("fields")
            rec["fields_omitted"] = True
            payload["truncated"] = True
            if measure() <= maximum:
                return payload
        scoring = rec.get("scoring", {})
        for limit in (8, 2, 0):
            reasons = scoring.get("reasons")
            if isinstance(reasons, list) and len(reasons) > limit:
                scoring["reasons_omitted"] = scoring.get("reasons_omitted", 0) + (len(reasons) - limit)
                scoring["reasons"] = reasons[:limit]
                payload["truncated"] = True
            tpoints = scoring.get("term_points")
            if isinstance(tpoints, dict) and len(tpoints) > limit:
                keys_keep = list(tpoints.keys())[:limit]
                scoring["term_points_omitted"] = scoring.get("term_points_omitted", 0) + (len(tpoints) - limit)
                scoring["term_points"] = {k: tpoints[k] for k in keys_keep}
                payload["truncated"] = True
            if measure() <= maximum:
                return payload
    qinfo = payload["query"]
    for limit in (32, 8, 2, 0):
        qtokens = qinfo.get("tokens")
        if isinstance(qtokens, list) and len(qtokens) > limit:
            qinfo["tokens_omitted"] = qinfo.get("tokens_omitted", 0) + (len(qtokens) - limit)
            qinfo["tokens"] = qtokens[:limit]
            payload["truncated"] = True
            if measure() <= maximum:
                return payload
    for limit in (16, 4, 0):
        for section in ("source_anchors", "terms", "technical_subjects", "short_subjects", "issue_keys"):
            items = qinfo.get(section)
            if isinstance(items, list) and len(items) > limit:
                qinfo[section + "_omitted"] = qinfo.get(section + "_omitted", 0) + (len(items) - limit)
                qinfo[section] = items[:limit]
                payload["truncated"] = True
        if measure() <= maximum:
            return payload
    for text_limit in (500, 200, 80, 32):
        changed = False
        for tfield in ("phrase", "normalized", "raw"):
            val = qinfo.get(tfield)
            if isinstance(val, str) and len(val) > text_limit:
                qinfo[tfield], _ = compact.excerpt(val, text_limit)
                qinfo["query_is_excerpt"] = True
                payload["truncated"] = True
                changed = True
        if changed and measure() <= maximum:
            return payload
    raise api.MemoryError("Lexize output exceeds max_chars; increase --max-chars")


def _load_target(conn, target_ref, api, recall):
    target_ref = api.string(target_ref, "ref")
    family, _, identity = target_ref.partition(":")
    if family not in {"entry", "entity"} or not identity:
        raise api.MemoryError("ref must be entry:<id> or entity:<id>")
    api.identifier(identity, "ref id")
    table = "entries" if family == "entry" else "entities"
    if not recall.table_exists(conn, table):
        raise api.NotFoundError("Unknown {}: {}".format(family, identity))
    row = conn.execute("SELECT * FROM " + table + " WHERE id = ?", (identity,)).fetchone()
    if row is None:
        raise api.NotFoundError("Unknown {}: {}".format(family, identity))
    return family, identity, recall.decode(row)


def _entry_in_fts_shortlist(conn, identity, terms, keys, states, recall):
    expression = recall.fts_expression(terms)
    key_expressions = ['"' + variant.replace('"', '""') + '"' for key in keys for variant in recall.key_variants(key)]
    expression = " OR ".join(key_expressions) if keys else expression
    if not expression:
        return False
    states_sql = ",".join("?" for _ in states)

    def shortlist(columns, limit):
        return conn.execute(
            "SELECT " + columns + " FROM entries e JOIN entries_fts ON entries_fts.rowid = e.rowid "
            "WHERE 1=1 AND entries_fts MATCH ? AND e.knowledge_state IN (" + states_sql + ") "
            "ORDER BY bm25(entries_fts, 8.0, 6.0, 1.0, 10.0, 3.0, 5.0), e.id LIMIT ?",
            [expression, *states, limit],
        )

    if keys:
        rows = []
        cursor = shortlist("e.id, e.jira_key, e.title, e.summary, e.aliases", -1)
        for row in cursor:
            if recall.matches_key(recall.decode(row, ("aliases",)), keys):
                rows.append(row)
                if len(rows) > recall.CANDIDATE_LIMIT:
                    break
        cursor.close()
    else:
        rows = shortlist("e.id", recall.CANDIDATE_LIMIT + 1).fetchall()
    return identity in {row[0] for row in rows[:recall.CANDIDATE_LIMIT]}


def _record_report(
    conn, family, identity, record, query, terms, keys, subjects, symbols, anchors, recall, search_index, *, checked_project=None
):
    fields = recall.record_fields(record)
    score, reasons = recall.lexical(
        record, query, terms, keys, family, fields, conn=conn, anchors=anchors, anchor_project=checked_project
    )
    matched_anchors = fields.get("matched_anchors", [])
    rejection = recall.lexical_rejection(
        record, score, reasons, keys, subjects, symbols, matched_anchors=matched_anchors
    )
    coverage_value = None
    coverage_rule = None
    if rejection is None and recall.table_exists(conn, "entries"):
        has_fts = recall.table_exists(conn, "entries_fts")
        rec_state = record.get("knowledge_state") or "confirmed"
        states = list(dict.fromkeys(["confirmed", rec_state]))
        exact = any(
            reason in {"exact_id", "exact_jira_key", "exact_alias", "alias_phrase"}
            or reason.startswith("source_anchor:")
            for reason in reasons
        )
        if family == "entry" and has_fts and not exact:
            if not (terms or keys) or not _entry_in_fts_shortlist(conn, identity, terms, keys, states, recall):
                rejection = "fts_not_shortlisted"
        if rejection is None:
            candidate = {
                "record": record,
                "ref": family + ":" + identity,
                "score": score,
                "reasons": list(reasons),
                "fields": fields,
            }
            confident, weak, _, coverage_rule = recall.coverage_gate(
                conn, [candidate], terms, keys, states, has_fts, anchors=anchors
            )
            if confident:
                reasons = confident[0]["reasons"]
            elif weak:
                rejection = "coverage_guard"
                coverage_value = round(weak[0]["coverage"], 3)

    field_views = {}
    for name, weight in recall.FIELD_POINTS:
        stems = sorted(recall.word_stems(fields[name]["texts"]))
        matched_terms = []
        earned = 0.0
        for term in terms:
            if any(recall.matches_term(term, txt) for txt in fields[name]["texts"]):
                matched_terms.append(term)
                earned += weight
            elif recall.term_stem(term) is not None and recall.term_stem(term) in stems:
                matched_terms.append(term)
                earned += weight * recall.STEM_WEIGHT
        field_views[name] = {
            "weight": weight,
            "points": earned,
            "matched_terms": matched_terms,
            "stems": stems,
        }
    rec_anchors = sorted(
        source_anchors.extract_record_anchors(
            conn, family, identity, record.get("sources", ()), project=checked_project
        )
    )

    in_fts = None
    if family == "entry" and recall.table_exists(conn, "entries_fts"):
        rowid = conn.execute("SELECT rowid FROM entries WHERE id = ?", (identity,)).fetchone()[0]
        in_fts = conn.execute("SELECT 1 FROM entries_fts_docsize WHERE id = ?", (rowid,)).fetchone() is not None
    idx_status = search_index.status(conn)
    in_search = None
    if idx_status["available"]:
        in_search = (
            conn.execute(
                "SELECT 1 FROM " + search_index.RECORDS + " WHERE family = ? AND id = ?",
                (search_index.FAMILIES[family], identity),
            ).fetchone()
            is not None
        )
    anc_status = source_anchors.status(conn)
    in_anchors = None
    if anc_status["available"]:
        in_anchors = (
            conn.execute(
                "SELECT 1 FROM " + source_anchors.ANCHORS + " WHERE family = ? AND id = ? LIMIT 1",
                (source_anchors.FAMILIES[family], identity),
            ).fetchone()
            is not None
        )
    term_scores = {term: recall.term_points(term, fields) for term in terms}
    guards = {
        "matches_key": recall.satisfies_keys(record, keys, matched_anchors),
        "matches_subject": recall.matches_subject(record, subjects, matched_anchors=matched_anchors),
        "matches_short_subjects": recall.matches_short_subjects(record, symbols, matched_anchors=matched_anchors),
        "default_state_filtered": record.get("knowledge_state") != "confirmed",
        "direct_rejection": rejection,
    }
    if coverage_value is not None:
        guards["coverage"] = coverage_value
    if coverage_rule is not None:
        guards["coverage_rule"] = coverage_rule
    return {
        "ref": family + ":" + identity,
        "kind": record.get("kind"),
        "knowledge_state": record.get("knowledge_state"),
        "in_entries_fts": in_fts,
        "in_search_index": in_search,
        "in_source_anchors": in_anchors,
        "fields": field_views,
        "source_anchors": rec_anchors,
        "matched_anchors": matched_anchors,
        "scoring": {"score": score, "reasons": reasons, "term_points": term_scores},
        "guards": guards,
    }


def inspect(conn, args, api, *, checked_project=None, recall=None, search_index=None):
    query = api.string(args.query, "query").strip()
    if len(query) > 2000:
        raise api.MemoryError("Lexize query must be at most 2000 characters")
    maximum = getattr(args, "max_chars", 16000)
    normalized = recall.normalize(query).strip()
    terms, _, keys = recall._routed_terms(conn, query)
    subjects = recall.technical_subjects(query)
    symbols = sorted(recall.short_subjects(query))
    anchors = source_anchors.query_anchors(conn, query, project=checked_project)

    tokens = []
    scrubbed_normalized = recall.normalize(source_anchors.scrub_opaque_uris(query)).strip()
    for tok in recall.WORDS.findall(scrubbed_normalized):
        stop = len(tok) <= 1 or tok in recall.STOPWORDS
        raw_stem = stemming.stem(tok) if tok.isalpha() else None
        effective_stem = recall.term_stem(tok)
        suffixes = [tok[m.end():] for m in re.finditer(r"[-_.:/]", tok) if tok[m.end():]]
        tokens.append({
            "token": tok,
            "stopword": stop,
            "stem": effective_stem,
            "raw_stem": raw_stem,
            "suffixes": suffixes,
            "search_prefixes": sorted(recall.search_prefixes(tok)) if not stop else [],
        })

    key_details = [
        {"key": key, "variants": list(recall.key_variants(key)), "series": recall.issue_series(key)}
        for key in keys
    ]
    result = {
        "view": "lexize",
        "query": {
            "raw": query,
            "normalized": normalized,
            "phrase": recall.phrase(query),
            "tokens": tokens,
            "terms": terms,
            "issue_keys": key_details,
            "technical_subjects": subjects,
            "short_subjects": symbols,
            "source_anchors": anchors,
        },
    }
    target_ref = getattr(args, "ref", None)
    if target_ref is not None:
        family, identity, record = _load_target(conn, target_ref, api, recall)
        result["record"] = _record_report(
            conn, family, identity, record, query, terms, keys, subjects, set(symbols), anchors,
            recall, search_index, checked_project=checked_project,
        )
    return _bound(result, maximum, api)
