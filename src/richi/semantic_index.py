"""Optional semantic evidence from a local embedding endpoint. Standard library only.

The channel is opt-in: an explicit `semantic-index build` names a local
OpenAI-compatible /v1/embeddings endpoint (LM Studio, Ollama, llama.cpp) and a
model, and stores normalized vectors for overlapping fragments of every current
card in a derived table. Canonical knowledge, history and FTS are never changed.

A card is split into fragments because one vector for a long card blurs its
details and attracts unrelated questions. A card is as similar to a question as
its best fragment, and the candidate shows where that fragment starts.

A card may also carry retrieval questions: the questions it answers, written by
whoever recorded it. A later question matches such a question more precisely
than a piece of text. They are search hints, not knowledge: they live beside the
vectors, feed only the unverified candidates and the order of results, and are
never shown as evidence.

Vectors are keyed by the card ref and a hash of the exact title and summary that
were embedded. Recall uses a card's vectors only while its text still has that
hash and the card passes the same state and --where filters as lexical recall,
so an edited, superseded or deleted card never surfaces through old vectors.
Embeddings are computed outside write transactions; results are published only
if the card text is unchanged when the write transaction starts.

What is similar by meaning is not a verified answer. Recall shows such cards in
a separate labelled tier and never adds them to lexical results.
"""

import array
import hashlib
import ipaddress
import json
import math
import operator
from pathlib import Path
import re
import sys
from urllib.parse import urlparse


VERSION = "2"
TABLE = "richi_semantic_fragments"
QUESTIONS = "richi_semantic_questions"
LEGACY_TABLE = "richi_semantic_vectors"
META_KEYS = ("version", "endpoint", "model", "template", "dims")
TEMPLATES = {
    "plain": ("{query}", "{text}"),
    "gemma": ("task: search result | query: {query}", "title: {title} | text: {text}"),
    "nomic": ("search_query: {query}", "search_document: {text}"),
    "qwen3": ("Instruct: Given an engineering question, retrieve the note that answers it\nQuery: {query}", "{text}"),
}
# How far down the nearest cards are ranked for one question.
RANK_DEPTH = 20
# Measured on real cards: 1500-character fragments doubled the share of
# paraphrased questions whose card is among five candidates, against one vector
# per card. The overlap keeps a sentence that crosses a boundary in one piece.
FRAGMENT_CHARS = 1500
FRAGMENT_STEP = 1200
EXCERPT_CHARS = 300
# Measured on real cards: the first two or three questions of a card, in both
# languages, gave the whole gain; more questions only add vectors.
MAX_QUESTIONS = 8
MAX_QUESTION_CHARS = 300
QUERY_TIMEOUT = 10
BUILD_TIMEOUT = 300
BATCH = 16
REBUILD = "Rebuild explicitly: richi semantic-index build --rebuild"
# math.sumprod exists from Python 3.12 and is several times faster.
_dot = getattr(math, "sumprod", None) or (lambda a, b: sum(map(operator.mul, a, b)))


class Unavailable(Exception):
    """The embedding endpoint could not produce a usable vector."""


def _meta_key(name):
    return "richi_semantic_" + name


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _recorded(conn):
    """Raw recorded settings of an index of any version; values may be missing."""
    if not _table_exists(conn, "metadata"):
        return {}
    rows = dict(conn.execute("SELECT key, value FROM metadata WHERE key IN (" + ",".join("?" for _ in META_KEYS) + ")",
                             [_meta_key(name) for name in META_KEYS]).fetchall())
    return {name: rows.get(_meta_key(name)) for name in META_KEYS}


def settings(conn):
    """Index settings, or None when no index of this version exists."""
    if not _table_exists(conn, TABLE):
        return None
    values = _recorded(conn)
    if values.get("version") != VERSION or not all(values.values()):
        return None
    values["dims"] = int(values["dims"])
    return values


def outdated(conn):
    """An index with another layout exists. It is ignored until an explicit rebuild."""
    if _table_exists(conn, LEGACY_TABLE):
        return True
    version = _recorded(conn).get("version")
    return version is not None and version != VERSION


def check_endpoint(endpoint, api):
    """Only loopback HTTP(S) endpoints: card text must not leave the machine."""
    parsed = urlparse(endpoint or "")
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise api.MemoryError("Semantic endpoint must be an http(s) URL such as http://127.0.0.1:1234/v1")
    host = parsed.hostname
    if host != "localhost":
        try:
            loopback = ipaddress.ip_address(host).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise api.MemoryError("Semantic endpoint must be local (127.0.0.1, ::1 or localhost); card text never leaves the machine")
    return endpoint.rstrip("/")


def fragment_spans(summary):
    """(start_char, end_char, text) windows that overlap and cover the whole summary."""
    from . import source_anchors

    return source_anchors.chunk_text(summary, FRAGMENT_CHARS, FRAGMENT_STEP)


def fragments(summary):
    """(start, text) windows that overlap and cover the whole summary; a short summary is one fragment."""
    return [(start, body) for start, _, body in fragment_spans(summary)]


def rendered_fragment(template, record, body):
    """Every fragment carries the title, so a detail deep in a card keeps its subject."""
    return TEMPLATES[template][1].format(title=record["title"], text=record["title"] + "\n" + body)


def content_hash(template, model, record):
    """Everything a card's vectors depend on: layout, model, template, title and summary."""
    parts = (VERSION, str(FRAGMENT_CHARS), str(FRAGMENT_STEP), model, template, record["title"], record["summary"])
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def question_hash(template, model, title, text):
    """A question is embedded with the card title, like a fragment, so a new title needs a new vector."""
    return hashlib.sha256("\0".join((VERSION, "question", model, template, title, text)).encode("utf-8")).hexdigest()


def local_request(endpoint, route, payload, timeout, *, maximum=None):
    """POST JSON directly to a validated loopback endpoint without redirects."""
    # Lexical recall also uses this module for candidate cards.
    from http.client import HTTPException
    import socket
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    request = urllib.request.Request(endpoint + route, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(request, timeout=timeout) as response:
            data = response.read(maximum + 1) if maximum is not None else response.read()
        if maximum is not None and len(data) > maximum:
            raise Unavailable("endpoint response is too large")
        return json.loads(data.decode("utf-8"))
    except (urllib.error.URLError, socket.timeout, HTTPException, OSError, ValueError) as exc:
        detail = str(exc)[:200] or type(exc).__name__
        if getattr(exc, "fp", None) is not None:
            exc.close()
        raise Unavailable(detail) from exc


def embed(endpoint, model, texts, timeout):
    """Return one L2-normalized vector per text, or raise Unavailable."""
    payload = local_request(endpoint, "/embeddings", {"model": model, "input": list(texts)}, timeout)
    try:
        items = sorted(payload["data"], key=lambda item: item["index"])
        if len(items) != len(texts) or any(type(item["index"]) is not int or item["index"] != index
                                           for index, item in enumerate(items)):
            raise Unavailable("endpoint must return each input index exactly once")
        vectors = [item["embedding"] for item in items]
    except (KeyError, TypeError, ValueError) as exc:
        raise Unavailable("endpoint returned an unexpected embedding payload") from exc
    if len(vectors) != len(texts) or not vectors or any(not isinstance(vector, list) or not vector for vector in vectors):
        raise Unavailable("endpoint returned an unexpected embedding payload")
    result = []
    try:
        for vector in vectors:
            values = [float(value) for value in vector]
            norm = math.hypot(*values)
            if not norm or not math.isfinite(norm):
                raise Unavailable("endpoint returned a zero or non-finite vector")
            result.append(array.array("f", (value / norm for value in values)))
    except (ValueError, TypeError, OverflowError) as exc:
        raise Unavailable("endpoint returned an invalid vector") from exc
    if len({len(vector) for vector in result}) != 1:
        raise Unavailable("endpoint returned vectors of different sizes")
    return result


def _records(conn):
    """Every current card with the fields that are embedded, keyed by ref."""
    result = {}
    for row in conn.execute("SELECT id, title, summary FROM entries"):
        result["entry:" + row["id"]] = {"title": row["title"], "summary": row["summary"]}
    if _table_exists(conn, "entities"):
        for row in conn.execute("SELECT id, title, summary FROM entities"):
            result["entity:" + row["id"]] = {"title": row["title"], "summary": row["summary"]}
    return result


def _stored(conn):
    """Content hash per indexed card; every card has a fragment at position 0."""
    if not _table_exists(conn, TABLE):
        return {}
    return {row[0]: row[1] for row in conn.execute("SELECT ref, content_hash FROM " + TABLE + " WHERE position = 0")}


def _questions(conn, *, vectors=False, ref=None):
    """Read question metadata in position order. Only scoring and preserving vectors need the bytes."""
    result = {}
    if _table_exists(conn, QUESTIONS):
        column = "vector" if vectors else "length(vector)"
        sql = "SELECT ref, position, text, content_hash, " + column + " FROM " + QUESTIONS
        if ref is not None:
            sql += " WHERE ref = ?"
        for card, position, text, digest, vector in conn.execute(
                sql + " ORDER BY ref, position", (ref,) if ref is not None else ()):
            result.setdefault(card, []).append((position, text, digest, vector))
    return result


def _question_counts(conn, current, records):
    """(cards with questions, questions, questions without a current vector)."""
    if current is None:
        if not _table_exists(conn, QUESTIONS):
            return 0, 0, 0
        cards, total = conn.execute("SELECT count(DISTINCT ref), count(*) FROM " + QUESTIONS).fetchone()
        return cards, total, total
    stored = _questions(conn)
    pending = 0
    for ref, rows in stored.items():
        title = records.get(ref, {}).get("title")
        for _, text, digest, blob in rows:
            fresh = (title is not None and blob is not None and
                     digest == question_hash(current["template"], current["model"], title, text))
            pending += not fresh
    return len(stored), sum(len(rows) for rows in stored.values()), pending


def status(conn):
    """Coverage report; never creates or repairs anything."""
    current = settings(conn)
    records = _records(conn) if current is not None else {}
    cards, questions, pending = _question_counts(conn, current, records)
    hints = {"cards_with_questions": cards, "questions": questions, "questions_without_vector": pending}
    if current is None:
        if outdated(conn) or _table_exists(conn, TABLE):
            return dict({"available": False, "status": "unsupported", "supported_version": VERSION,
                         "note": "The index was built by another version and is ignored. " + REBUILD}, **hints)
        return dict({"available": False, "status": "absent", "supported_version": VERSION,
                     "note": "Build explicitly: richi semantic-index build --endpoint URL --model NAME"}, **hints)
    stored = _stored(conn)
    fresh = sum(stored.get(ref) == content_hash(current["template"], current["model"], record)
                for ref, record in records.items())
    return dict({"available": True, "status": "ready", "version": VERSION, "endpoint": current["endpoint"],
                 "model": current["model"], "template": current["template"], "dims": current["dims"],
                 "fragment_chars": FRAGMENT_CHARS, "fragment_step": FRAGMENT_STEP,
                 "records": len(records), "indexed": fresh, "stale_or_missing": len(records) - fresh,
                 "orphaned_vectors": len(set(stored) - set(records)),
                 "fragments": conn.execute("SELECT count(*) FROM " + TABLE).fetchone()[0]}, **hints)


def build(conn, args, api):
    """Embed new and changed cards and publish them without holding a write lock during HTTP calls."""
    with api.transaction(conn, write=False):
        current = settings(conn)
        recorded = _recorded(conn)
        records = _records(conn)
        stored = _stored(conn)
        questions = _questions(conn)
    endpoint = args.endpoint or recorded.get("endpoint")
    model = args.model or recorded.get("model")
    template = args.template or recorded.get("template") or "plain"
    if not endpoint or not model:
        raise api.MemoryError("The first semantic-index build needs --endpoint and --model")
    endpoint = check_endpoint(endpoint, api)
    if template not in TEMPLATES:
        raise api.MemoryError("Unknown template: " + template)
    if current and not args.rebuild and (current["model"], current["template"]) != (model, template):
        raise api.MemoryError("The index was built with model " + current["model"] + " and template " +
                              current["template"] + "; pass --rebuild to replace every vector")
    # An index of another layout is replaced as a whole.
    rebuild = bool(args.rebuild or current is None)
    hashes = {ref: content_hash(template, model, record) for ref, record in records.items()}
    pending = sorted(ref for ref in records if rebuild or stored.get(ref) != hashes[ref])
    jobs = [(ref, position, start, end, rendered_fragment(template, records[ref], body))
            for ref in pending for position, (start, end, body) in enumerate(fragment_spans(records[ref]["summary"]))]
    # A question needs a vector when it is new, its card title changed, or everything is rebuilt.
    asked = []
    for ref, rows in sorted(questions.items()):
        if ref not in records:
            continue
        for position, text, digest, blob in rows:
            wanted = question_hash(template, model, records[ref]["title"], text)
            if rebuild or blob is None or digest != wanted:
                asked.append((ref, position, text, wanted))
    texts = [job[4] for job in jobs] + [TEMPLATES[template][1].format(title=records[ref]["title"], text=records[ref]["title"] + "\n" + text)
                                        for ref, _, text, _ in asked]
    vectors = []
    for begin in range(0, len(texts), BATCH):
        try:
            vectors += embed(endpoint, model, texts[begin:begin + BATCH], BUILD_TIMEOUT)
        except Unavailable as exc:
            raise api.MemoryError("Embedding endpoint failed after " + str(len(vectors)) + " of " + str(len(texts)) +
                                  " texts; nothing was published: " + str(exc)) from exc
    dims = len(vectors[0]) if vectors else (None if rebuild else (current or {}).get("dims"))
    if any(len(vector) != dims for vector in vectors):
        raise api.MemoryError("The endpoint changed vector dimensions during the build; retry with a single model")
    if vectors and current and not rebuild and dims != current["dims"]:
        raise api.MemoryError("The endpoint now returns " + str(dims) + " dimensions instead of " +
                              str(current["dims"]) + "; pass --rebuild")
    rows = {}
    for (ref, position, start, end, _), vector in zip(jobs, vectors):
        rows.setdefault(ref, []).append((ref, position, start, end, hashes[ref], vector.tobytes()))
    changed_during_build, published, questions_embedded = 0, 0, 0
    with api.transaction(conn, write=True):
        if _recorded(conn) != recorded:
            raise api.MemoryError("Semantic index settings changed during the build; retry with the current settings")
        latest = _records(conn)
        conn.execute("CREATE TABLE IF NOT EXISTS " + TABLE + " (ref TEXT NOT NULL, position INTEGER NOT NULL, "
                     "start INTEGER NOT NULL, end_char INTEGER, content_hash TEXT NOT NULL, vector BLOB NOT NULL, "
                     "PRIMARY KEY (ref, position)) WITHOUT ROWID")
        cols = {row[1] for row in conn.execute("PRAGMA table_info(" + TABLE + ")")}
        if "end_char" not in cols:
            conn.execute("ALTER TABLE " + TABLE + " ADD COLUMN end_char INTEGER")
        conn.execute("DROP TABLE IF EXISTS " + LEGACY_TABLE)
        if rebuild:
            conn.execute("DELETE FROM " + TABLE)
            if _table_exists(conn, QUESTIONS):
                conn.execute("UPDATE " + QUESTIONS + " SET content_hash = NULL, vector = NULL")
        for ref in pending:
            record = latest.get(ref)
            if record is None or content_hash(template, model, record) != hashes[ref]:
                changed_during_build += 1
                continue
            conn.execute("DELETE FROM " + TABLE + " WHERE ref = ?", (ref,))
            conn.executemany("INSERT INTO " + TABLE + " (ref, position, start, end_char, content_hash, vector) "
                             "VALUES (?, ?, ?, ?, ?, ?)", rows[ref])
            published += len(rows[ref])
        orphaned = [ref for ref in _stored(conn) if ref not in latest]
        conn.executemany("DELETE FROM " + TABLE + " WHERE ref = ?", [(ref,) for ref in orphaned])
        if asked:
            # Publish a question vector only if the same question still stands under the same title.
            for (ref, position, text, wanted), vector in zip(asked, vectors[len(jobs):]):
                record = latest.get(ref)
                if record is None or question_hash(template, model, record["title"], text) != wanted:
                    continue
                done = conn.execute("UPDATE " + QUESTIONS + " SET content_hash = ?, vector = ? WHERE ref = ? AND position = ? AND text = ?",
                                    (wanted, vector.tobytes(), ref, position, text))
                questions_embedded += done.rowcount
        if _table_exists(conn, QUESTIONS):
            conn.executemany("DELETE FROM " + QUESTIONS + " WHERE ref = ?", [(ref,) for ref in questions if ref not in latest])
        values = {"version": VERSION, "endpoint": endpoint, "model": model, "template": template,
                  "dims": str(dims) if dims else None}
        if values["dims"] is None:
            raise api.MemoryError("There are no cards to embed yet")
        conn.executemany("INSERT OR REPLACE INTO metadata (key, value) VALUES (?, ?)",
                         [(_meta_key(name), value) for name, value in values.items()])
        report = status(conn)
    report.update(embedded=len(pending) - changed_during_build, embedded_fragments=published,
                  embedded_questions=questions_embedded,
                  changed_during_build=changed_during_build, removed=len(orphaned), rebuilt=rebuild)
    return report


def drop(conn, api):
    """Remove vectors and settings. Question texts stay: they were written by hand and vectors can be rebuilt."""
    with api.transaction(conn, write=True):
        existed = _table_exists(conn, TABLE) or _table_exists(conn, LEGACY_TABLE)
        conn.execute("DROP TABLE IF EXISTS " + TABLE)
        conn.execute("DROP TABLE IF EXISTS " + LEGACY_TABLE)
        kept = 0
        if _table_exists(conn, QUESTIONS):
            conn.execute("UPDATE " + QUESTIONS + " SET content_hash = NULL, vector = NULL")
            kept = conn.execute("SELECT count(*) FROM " + QUESTIONS).fetchone()[0]
        conn.executemany("DELETE FROM metadata WHERE key = ?", [(_meta_key(name),) for name in META_KEYS])
    return {"dropped": existed, "status": "absent", "questions_kept": kept}


def _question_payload(path, api):
    try:
        data = sys.stdin.read(10_000_001) if path == "-" else Path(path).expanduser().read_text(encoding="utf-8")
        value = json.loads(data)
    except (OSError, ValueError, UnicodeError) as exc:
        raise api.MemoryError("Invalid questions JSON: " + str(exc))
    items = value if isinstance(value, list) else [value]
    if not items or len(items) > 1000 or not all(isinstance(item, dict) for item in items):
        raise api.MemoryError("Questions JSON must be an object or an array of 1-1000 objects with ref and questions")
    return items


def clean_questions(values, api):
    if not isinstance(values, list) or len(values) > MAX_QUESTIONS:
        raise api.MemoryError("questions must be an array of at most " + str(MAX_QUESTIONS) + " strings")
    result = []
    for value in values:
        text = " ".join(api.string(value, "question").split())
        if len(text) > MAX_QUESTION_CHARS:
            raise api.MemoryError("A question must be at most " + str(MAX_QUESTION_CHARS) + " characters")
        if text not in result:
            result.append(text)
    return result


def questions_put(conn, items, api):
    """Replace the retrieval questions of the listed cards; an empty list removes a card's questions."""
    cleaned = []
    for item in items:
        if set(item) - {"ref", "questions"} or "ref" not in item or "questions" not in item:
            raise api.MemoryError("Each item needs exactly ref and questions")
        cleaned.append((api.string(item["ref"], "ref"), clean_questions(item["questions"], api)))
    if len({ref for ref, _ in cleaned}) != len(cleaned):
        raise api.MemoryError("Duplicate refs in one batch are not allowed")
    with api.transaction(conn, write=True):
        known = _records(conn)
        missing = [ref for ref, _ in cleaned if ref not in known]
        if missing:
            raise api.MemoryError("Unknown card: " + missing[0] + "; use entry:<id> or entity:<id>")
        conn.execute("CREATE TABLE IF NOT EXISTS " + QUESTIONS + " (ref TEXT NOT NULL, position INTEGER NOT NULL, "
                     "text TEXT NOT NULL, content_hash TEXT, vector BLOB, PRIMARY KEY (ref, position)) WITHOUT ROWID")
        for ref, questions in cleaned:
            # A question whose text is unchanged keeps its vector.
            before = _questions(conn, vectors=True, ref=ref)
            kept = {text: (digest, blob) for _, text, digest, blob in before.get(ref, [])}
            conn.execute("DELETE FROM " + QUESTIONS + " WHERE ref = ?", (ref,))
            conn.executemany("INSERT INTO " + QUESTIONS + " (ref, position, text, content_hash, vector) VALUES (?, ?, ?, ?, ?)",
                             [(ref, position, text) + kept.get(text, (None, None)) for position, text in enumerate(questions)])
        cards, total, pending = _question_counts(conn, settings(conn), known)
    report = {"updated_cards": len(cleaned), "cards_with_questions": cards, "questions": total, "questions_without_vector": pending}
    if pending:
        report["note"] = "Questions are used after they are embedded: richi semantic-index build"
    return report


def questions_list(conn, refs, api):
    with api.transaction(conn, write=False):
        current = settings(conn)
        records = _records(conn)
        stored = _questions(conn)
    result = []
    for ref in refs:
        ref = api.string(ref, "ref")
        if ref not in records:
            raise api.MemoryError("Unknown card: " + ref + "; use entry:<id> or entity:<id>")
        rows = stored.get(ref, [])
        embedded = sum(current is not None and blob is not None and
                       digest == question_hash(current["template"], current["model"], records[ref]["title"], text)
                       for _, text, digest, blob in rows)
        result.append({"ref": ref, "questions": [text for _, text, _, _ in rows], "embedded": embedded})
    return {"cards": result}


def run(conn, args, api):
    if args.action == "build":
        return build(conn, args, api)
    if args.action == "drop":
        return drop(conn, api)
    if args.action == "questions":
        if args.json is not None:
            return questions_put(conn, _question_payload(args.json, api), api)
        return questions_list(conn, args.refs, api)
    with api.transaction(conn, write=False):
        return status(conn)


def rank(conn, queries, states, selection_filter, api, depth=RANK_DEPTH, *, passages=None,
         query_vectors_cache=None, allow_network_io=True, max_edge_dt=None):
    """The admissible cards nearest to any of the queries, best first, or (None, None) without an index.

    A card is as near as its best fragment or stored question under the best
    formulation. Runs inside the caller's read snapshot. An unreachable endpoint
    or an index of another version degrades to an explicit status instead of
    failing recall. Each item: ref, record, score, start (of the best fragment)
    and question (the stored question that matched best, if one did).
    """
    current = settings(conn)
    if current is None:
        if outdated(conn):
            return [], {"status": "unavailable", "reason": "the semantic index was built by another version. " + REBUILD}
        return None, None
    info = {"status": "ok", "model": current["model"]}
    query_vectors = None
    if isinstance(query_vectors_cache, dict):
        cached = []
        for query in queries:
            hit = query_vectors_cache.get((current["endpoint"], current["model"], current["template"], query))
            if hit is None:
                cached = None
                break
            kind, payload = hit
            if kind == "error":
                info.update(status="unavailable", reason=payload)
                return [], info
            cached.append(payload)
        if cached is not None:
            query_vectors = cached
    if query_vectors is None:
        if not allow_network_io:
            info.update(status="unavailable", reason="semantic network I/O is disabled inside write transactions")
            return [], info
        try:
            endpoint = check_endpoint(current["endpoint"], api)
            query_vectors = embed(endpoint, current["model"],
                                  [TEMPLATES[current["template"]][0].format(query=query) for query in queries], QUERY_TIMEOUT)
        except (Unavailable, api.MemoryError, ValueError) as exc:
            info.update(status="unavailable", reason=str(exc))
            return [], info
    if not query_vectors or len(query_vectors[0]) != current["dims"]:
        info.update(status="unavailable", reason="query vector size differs from the index; rebuild it")
        return [], info
    from . import recall
    stored = {}
    cols = {row[1] for row in conn.execute("PRAGMA table_info(" + TABLE + ")")}
    end_col = "end_char" if "end_char" in cols else "NULL"
    for ref, start, end_val, digest, blob in conn.execute(
        "SELECT ref, start, " + end_col + ", content_hash, vector FROM " + TABLE + " ORDER BY ref, position"
    ):
        stored.setdefault(ref, (digest, []))[1].append((start, end_val, blob))
    # Questions have no creation time and can change independently of the card.
    questions = _questions(conn, vectors=True) if max_edge_dt is None else {}
    scored, stale, compared, asked = [], 0, 0, 0
    families = (("entries", "entry"),) + ((("entities", "entity"),) if _table_exists(conn, "entities") else ())
    for table, family in families:
        for row in recall.filtered_rows(conn, table, states, "e.*", selection_filter):
            ref = family + ":" + row["id"]
            record = recall.decode(row)
            if max_edge_dt is not None and not recall._edge_within_as_of(record, max_edge_dt):
                continue
            hit = stored.get(ref)
            if hit is None or hit[0] != content_hash(current["template"], current["model"], record):
                stale += 1
                continue
            summary = record["summary"]
            best, best_start, best_end = -2.0, 0, min(len(summary), FRAGMENT_CHARS)
            fragment_ranks = [] if passages is not None else None
            for start, end_val, blob in hit[1]:
                end = min(len(summary), start + FRAGMENT_CHARS) if end_val is None else min(len(summary), end_val)
                vector = array.array("f")
                vector.frombytes(blob)
                fragment_score = max(_dot(query_vector, vector) for query_vector in query_vectors)
                if fragment_score > best:
                    best, best_start, best_end = fragment_score, start, end
                if fragment_ranks is not None:
                    fragment_ranks.append((-fragment_score, start, end))
            if passages is not None:
                spans = [(start, end) for _, start, end in sorted(fragment_ranks)[:2]]
                passages[ref] = (record["title"], summary, spans)
            compared += len(hit[1])
            matched = None
            for _, text, digest, blob in questions.get(ref, ()):
                if blob is None or digest != question_hash(current["template"], current["model"], record["title"], text):
                    continue
                vector = array.array("f")
                vector.frombytes(blob)
                asked += 1
                for query_vector in query_vectors:
                    score = _dot(query_vector, vector)
                    if score > best:
                        best, matched = score, text
            scored.append({"ref": ref, "record": record, "score": best, "start": best_start, "end": best_end, "question": matched})
    scored.sort(key=lambda item: (-item["score"], item["ref"]))
    info.update(searched=len(scored), fragments=compared, questions=asked, not_indexed=stale)
    return scored[:depth], info


def fragment_excerpt(summary, start, end=None):
    """The beginning of the matched fragment on one line, and whether the summary has more text."""
    stop = start + FRAGMENT_CHARS if end is None else end
    body = summary[start:stop]
    partial = bool(start) or len(summary) > start + len(body)
    if start:
        # The fragment starts at a fixed offset, usually inside a word.
        cut = re.search(r"\s", body[:80])
        body = body[cut.end():] if cut else body
    text = " ".join(body.split())
    if len(text) > EXCERPT_CHARS:
        text = text[:EXCERPT_CHARS].rsplit(" ", 1)[0].rstrip() + " […]"
        partial = True
    return ("[…] " if start and text else "") + text, partial


def view(conn, ref, record, found_by, states, score=None, start=0, question=None, end=None, *, max_edge_dt=None):
    """A labelled lead: enough to decide whether to read the record, never a result card."""
    summary = record.get("summary", "")
    resolved_end = min(len(summary), start + FRAGMENT_CHARS) if end is None else min(len(summary), end)
    excerpt, partial = fragment_excerpt(summary, start, resolved_end)
    family = ref.partition(":")[0]
    projects = record.get("project_ids")
    if projects is None:
        if family == "entry":
            projects = [row[0] for row in conn.execute("SELECT project_id FROM entry_projects WHERE entry_id = ? ORDER BY project_id",
                                                       (record["id"],))]
        else:
            from . import recall
            projects = recall.entity_projects(conn, ref, record["kind"], states, max_edge_dt=max_edge_dt)
    result = {"ref": ref, "kind": record.get("kind"), "title": record["title"][:200], "found_by": found_by,
              "summary_excerpt": excerpt, "is_excerpt": partial,
              "fragment_start": start, "fragment_end": resolved_end, "summary_chars": len(summary),
              "knowledge_state": record.get("knowledge_state"),
              "project_ids": projects[:8],
              "read_more": {"command": family + " get", "id": record["id"]}}
    if score is not None:
        result["similarity"] = round(score, 3)
    if question:
        result["matched_question"] = question
    if len(record["title"]) > 200:
        result["title_truncated"] = True
    return result


def build_command(body, api):
    """Translate a map index-build form payload into one fixed CLI operation."""
    from urllib.parse import urlsplit

    if body == {"index": "search"}:
        return ["search-index", "build"]
    if (not isinstance(body, dict) or body.get("index") != "semantic"
            or set(body) - {"index", "endpoint", "model", "template", "rebuild"}):
        raise ValueError("Неизвестные параметры индекса.")
    operation = ["semantic-index", "build"]
    for field, limit in (("endpoint", 2048), ("model", 512), ("template", 32)):
        if field not in body:
            continue
        value = body[field]
        if not isinstance(value, str) or not value.strip() or len(value) > limit or not value.isprintable():
            raise ValueError("Проверьте поле " + field + ".")
        value = value.strip()
        if field == "endpoint":
            try:
                address = urlsplit(value)
                if (address.username is not None or address.query or address.fragment or address.port == 0
                        or "\\" in value or any(c.isspace() for c in value)):
                    raise ValueError()
                check_endpoint(value, api)
            except (ValueError, api.MemoryError):
                raise ValueError("Укажите локальный HTTP(S)-адрес сервера эмбеддингов, например http://127.0.0.1:1234/v1.")
        if field == "template" and value not in TEMPLATES:
            raise ValueError("Неизвестный формат модели.")
        operation.append("--" + field + "=" + value)
    if not isinstance(body.get("rebuild", False), bool):
        raise ValueError("Некорректный режим пересборки.")
    if body.get("rebuild"):
        operation.append("--rebuild")
    return operation
