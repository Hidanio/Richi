"""Read-only token, stem, source-anchor, and guard diagnostics (`search-index lexize`).

Analogous to PostgreSQL/SereneDB `ts_lexize`, exposing the exact query tokens,
Russian/English stems, recognized issue keys, technical subjects, source anchors,
and (when `--ref` is supplied) per-field lexical scores and guard verdicts.
"""

import re

from . import output, recall, search_index, source_anchors, stemming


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
            for section in ("source_anchors",):
                items = rec.get(section)
                if isinstance(items, list) and len(items) > limit:
                    rec[section + "_omitted"] = rec.get(section + "_omitted", 0) + (len(items) - limit)
                    rec[section] = items[:limit]
                    payload["truncated"] = True
            for fname, fval in rec.get("fields", {}).items():
                stems = fval.get("stems")
                if isinstance(stems, list) and len(stems) > limit:
                    fval["stems_omitted"] = fval.get("stems_omitted", 0) + (len(stems) - limit)
                    fval["stems"] = stems[:limit]
                    payload["truncated"] = True
            if measure() <= maximum:
                return payload
        if "fields" in rec:
            rec.pop("fields")
            rec["fields_omitted"] = True
            payload["truncated"] = True
            if measure() <= maximum:
                return payload
    qtokens = payload["query"].get("tokens")
    if isinstance(qtokens, list):
        for limit in (32, 8, 2, 0):
            if len(qtokens) > limit:
                payload["query"]["tokens_omitted"] = payload["query"].get("tokens_omitted", 0) + (len(qtokens) - limit)
                payload["query"]["tokens"] = qtokens[:limit]
                payload["truncated"] = True
                if measure() <= maximum:
                    return payload
    raise api.MemoryError("Lexize output exceeds max_chars; increase --max-chars")


def _load_target(conn, target_ref, api):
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


def _record_report(conn, family, identity, record, query, terms, keys, subjects, symbols, anchors, *, checked_project=None):
    fields = recall.record_fields(record)
    score, reasons = recall.lexical(
        record, query, terms, keys, family, fields, conn=conn, anchors=anchors, anchor_project=checked_project
    )
    matched_anchors = fields.get("matched_anchors", [])
    rejection = recall.lexical_rejection(
        record, score, reasons, keys, subjects, symbols, matched_anchors=matched_anchors
    )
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
        "guards": {
            "matches_key": recall.matches_key(record, keys),
            "matches_subject": recall.matches_subject(record, subjects, matched_anchors=matched_anchors),
            "matches_short_subjects": recall.matches_short_subjects(record, symbols, matched_anchors=matched_anchors),
            "direct_rejection": rejection,
        },
    }


def inspect(conn, args, api, *, checked_project=None):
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
    for tok in recall.WORDS.findall(normalized):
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
        family, identity, record = _load_target(conn, target_ref, api)
        result["record"] = _record_report(
            conn, family, identity, record, query, terms, keys, subjects, set(symbols), anchors,
            checked_project=checked_project,
        )
    return _bound(result, maximum, api)
