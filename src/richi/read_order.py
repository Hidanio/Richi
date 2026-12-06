"""Suggest which eligible source to read first using a local cross-encoder."""

from itertools import zip_longest
import math

from . import semantic_index

LIMIT = 8
DEFAULT_MODEL = "bge-reranker-v2-m3"


def ordered_indices(payload, size):
    rows = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) != size:
        raise semantic_index.Unavailable("reranker must score every document once")
    scores = {}
    for row in rows:
        if not isinstance(row, dict):
            raise semantic_index.Unavailable("invalid reranker result")
        index, score = row.get("index"), row.get("relevance_score")
        if (type(index) is not int or not 0 <= index < size or index in scores or
                type(score) not in (int, float) or not -math.inf < score < math.inf):
            raise semantic_index.Unavailable("invalid reranker index or score")
        scores[index] = score
    return sorted(range(size), key=lambda i: -scores[i])


def suggest(query, visible, nearest, passages, endpoint, model, limit):
    sources = {r["ref"]: "result" for r in visible.get("results", [])}
    sources.update({r["ref"]: "candidate" for r in visible.get("candidates", [])})
    pool = []
    for pair in zip_longest(list(sources)[:LIMIT], (r["ref"] for r in nearest)):
        for ref in pair:
            if ref in passages and ref not in pool:
                pool.append(ref)
            if len(pool) == LIMIT:
                break
        if len(pool) == LIMIT:
            break
    if not pool:
        return [], {"status": "no_indexed_candidates"}
    documents = []
    for ref in pool:
        title, body, spans = passages[ref]
        first_start, first_end = spans[0] if isinstance(spans[0], tuple) else (spans[0], min(len(body), spans[0] + semantic_index.FRAGMENT_CHARS))
        documents.append(title[:1000] + "\n" + body[first_start:first_end])
    info = {"status": "ok", "model": model, "scored": len(pool)}
    try:
        payload = semantic_index.local_request(endpoint, "/rerank",
            {"model": model, "query": query, "documents": documents, "top_n": len(pool)},
            semantic_index.QUERY_TIMEOUT, maximum=65536)
        order = ordered_indices(payload, len(pool))
    except semantic_index.Unavailable as exc:
        info.update(status="unavailable", reason=str(exc))
        return [], info
    cards = [{"ref": pool[i], "found_in": sources.get(pool[i], "meaning")} for i in order[:limit]]
    title, body, spans = passages[cards[0]["ref"]]
    cards[0]["title"] = title[:200]
    cards[0]["passages"] = [
        {"start": start, "end": end, "text": body[start:end]}
        for start, end in (
            span if isinstance(span, tuple) else (span, min(len(body), span + semantic_index.FRAGMENT_CHARS))
            for span in spans
        )
    ]
    return cards, info
