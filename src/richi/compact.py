"""Bounded reading views. Excerpts are verbatim evidence, never new summaries."""
import argparse
import copy
import re

from .output import rendered


OPTIONAL_TIERS = ("weak_candidates", "candidates")
EXCERPT_NOTE = "Partial verbatim excerpt; limitations may be omitted. Read the full record before drawing a conclusion."
CAUTION = re.compile(r"\b(?:not|no|never|only|failed|without|limit\w*|caveat\w*|unverified|historical|unknown|не|нет|только|без|огранич\w*|неудач\w*|историчес\w*|неподтверж\w*|неизвест\w*)\b", re.I)


def bounded(low, high, label):
    """An integer argument type that accepts LOW to HIGH; help pages print its
    bounds, so the documented range cannot drift from the checked one."""
    def parse(value):
        number = int(value)
        if not low <= number <= high:
            raise argparse.ArgumentTypeError("%s must be between %d and %d" % (label, low, high))
        return number
    parse.__name__ = label.replace("-", "_")
    parse.bounds = (low, high)
    return parse


max_chars = bounded(2000, 100000, "max-chars")


def excerpt(text, limit):
    if len(text) <= limit:
        return text, False
    if not limit:
        return "", True
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+(?!\d)|\n+", text) if s.strip()]
    if not sentences:
        return "", bool(text)
    # Keep complete sentences. Leading context, explicit cautions and final outcome
    # have priority; omitted ranges remain visibly separated.
    eligible = [i for i, sentence in enumerate(sentences) if sentence != "[…]"]
    if not eligible:
        return "", True
    priorities = [eligible[0]] + [i for i in eligible if CAUTION.search(sentences[i])]
    priorities += [eligible[-1]] + eligible
    chosen = set()
    def join(indices):
        pieces, previous = [], -1
        for index in sorted(indices):
            if index != previous + 1:
                pieces.append("[…]")
            pieces.append(sentences[index])
            previous = index
        if previous != len(sentences) - 1:
            pieces.append("[…]")
        return "\n".join(pieces)
    for index in priorities:
        if index not in chosen and len(join(chosen | {index})) <= limit:
            chosen.add(index)
    return join(chosen) if chosen else "", True


def source_headers(sources, limit=2):
    """A compact witness retains its complete citation, with a count of omitted observations."""
    result = []
    for source in sources[:limit]:
        header = copy.deepcopy({key: value for key, value in source.items() if key != "measurements"})
        if source.get("measurements"):
            header["measurements_omitted"] = len(source["measurements"])
        result.append(header)
    return result


def partial_sources(card):
    return card.get("sources_omitted") or any(source.get("measurements_omitted") for source in card.get("sources", []))


def card(record, ref, summary_chars=1100):
    summary, partial = excerpt(record.get("summary", ""), summary_chars)
    title = record.get("title", record.get("name", ""))
    sources = record.get("sources", [])
    projects = record.get("project_ids", [])
    result = {"id": record["id"], "ref": ref, "kind": record.get("kind", "project"),
              "title": title[:300] + ("…" if len(title) > 300 else ""),
              "summary_excerpt": summary, "is_excerpt": partial,
              "summary_chars": len(record.get("summary", "")),
              "knowledge_state": record.get("knowledge_state"), "work_state": record.get("work_state"),
              "verified_at": record.get("verified_at"), "updated_at": record.get("updated_at"),
              "project_ids": projects[:8], "sources": source_headers(sources), "source_count": len(sources),
              "sources_omitted": max(0, len(sources) - 2),
              "read_more": {"command": ref.split(":", 1)[0] + " get", "id": record["id"]}}
    if partial:
        result["excerpt_note"] = EXCERPT_NOTE
    if len(title) > 300:
        result["title_truncated"] = True
    if len(projects) > 8:
        result["project_ids_omitted"] = len(projects) - 8
    return result


def fit_response(response, maximum):
    """Bound the actual JSON stdout, keeping original source objects intact.

    Over-budget cards are omitted rather than presenting a chopped source URL or
    pretending an excerpt is a complete record. No-match concerns retrieval, not
    whether a matching record could be represented under the requested budget.
    """
    value = copy.deepcopy(response)
    original_results = len(value.get("results", []))
    original_edges = len(value.get("edges", []))
    original_entry = value.get("entry") is not None
    original_omitted = value.get("omitted_results", max(0, value.get("candidate_count", original_results) - original_results))
    original_ambiguity = copy.deepcopy(value.get("ambiguity"))
    # Optional labelled tiers, in the order they are given up under a tight budget.
    original_tiers = {tier: len(value.get(tier, [])) for tier in OPTIONAL_TIERS if value.get(tier)}
    if value.get("read_order"):
        original_tiers["read_order"] = len(value["read_order"])
    value["budget"] = {"max_chars": maximum, "output_chars": 0, "omitted_results": 0, "omitted_edges": 0}
    for tier in original_tiers:
        value["budget"]["omitted_" + tier] = 0
    value["truncated"] = bool(value.get("truncated") or original_omitted)

    def cards():
        return value.get("results", []) + ([value["entry"]] if value.get("entry") else [])

    def prune_connections():
        # Graph-only recall cards must keep their seed and an intact witness.
        # This also prevents dangling edges after a budget removes a card.
        results = value.get("results", [])
        retained = {item["ref"] for item in results}
        seeds = {item["ref"] for item in results if any(
            not reason.startswith("graph:") for reason in item.get("match_reasons", []))}
        edges = [edge for edge in value.get("edges", [])
                 if edge["from_ref"] in retained and edge["to_ref"] in retained]
        for item in list(results):
            reasons = item.get("match_reasons", [])
            if not reasons or not all(reason.startswith("graph:") for reason in reasons):
                continue
            if not any((edge["from_ref"] == item["ref"] and edge["to_ref"] in seeds) or
                       (edge["to_ref"] == item["ref"] and edge["from_ref"] in seeds)
                       for edge in edges):
                results.remove(item)
        if "edges" in value:
            retained = {item["ref"] for item in results}
            value["edges"] = [edge for edge in edges
                              if edge["from_ref"] in retained and edge["to_ref"] in retained]

    def measure():
        prune_connections()
        value["budget"]["omitted_results"] = original_omitted + original_results - len(value.get("results", []))
        value["budget"]["omitted_edges"] = original_edges - len(value.get("edges", []))
        for tier, count in original_tiers.items():
            value["budget"]["omitted_" + tier] = count - len(value.get(tier, []))
        value["truncated"] = bool(value["truncated"] or value.get("query_is_excerpt") or
                                  any(value["budget"]["omitted_" + tier] for tier in original_tiers) or
                                  value["budget"]["omitted_results"] or value["budget"]["omitted_edges"] or
                                  any(c.get("is_excerpt") or partial_sources(c) or c.get("title_truncated") or c.get("project_ids_omitted") for c in cards()) or
                                  any(edge.get("description_is_excerpt") or partial_sources(edge)
                                      for edge in value.get("edges", [])))
        if value.get("ambiguity"):
            ambiguity = value["ambiguity"]
            ambiguity["omitted_candidates"] = ambiguity["concept_count"] - len(ambiguity["candidates"])
            value["truncated"] = bool(value["truncated"] or ambiguity["omitted_candidates"] or
                                      ambiguity.get("aliases_truncated") or
                                      any(c.get("title_truncated") or c.get("project_ids_omitted")
                                          for c in ambiguity["candidates"]))
        for _ in range(8):
            size = len(rendered(value))
            if value["budget"]["output_chars"] == size:
                return size
            value["budget"]["output_chars"] = size
        return len(rendered(value))

    if measure() <= maximum:
        return value
    value["truncated"] = True
    # First shorten excerpts. Evidence objects and IDs are not chopped.
    for length in (650, 300):
        for item in cards():
            text = item.get("summary_excerpt", "")
            if len(text) > length:
                item["summary_excerpt"], _ = excerpt(text, length)
                item["is_excerpt"] = True
                item["excerpt_note"] = EXCERPT_NOTE
        if measure() <= maximum:
            return value
    for item in cards():
        if len(item.get("sources", [])) > 1:
            item["sources"] = item["sources"][:1]
            item["sources_omitted"] = item.get("source_count", 1) - 1
    # Weak candidates are labelled non-answers: the first thing to give up.
    for tier in OPTIONAL_TIERS:
        while value.get(tier) and measure() > maximum:
            value[tier].pop()
    # Ambiguity survives even when the requested result limit is one. Extra
    # alternatives can be omitted explicitly without choosing a single meaning.
    while len(value.get("ambiguity", {}).get("candidates", [])) > 2 and measure() > maximum:
        value["ambiguity"]["candidates"].pop()
    while measure() > maximum and value.get("edges"):
        value["edges"].pop()
    if measure() > maximum:
        for item in cards():
            item.pop("freshness", None)
    if measure() > maximum:
        for item in cards():
            reasons = item.get("recheck_reasons")
            if reasons:
                kept = [r for r in reasons if "TTL expired (" not in r and "quarantine expired (" not in r]
                if not kept and item.get("needs_recheck"):
                    kept = ["Quarantine expired." if any("quarantine expired (" in r for r in reasons) else "TTL expired."]
                item["recheck_reasons"] = kept
    while len(value.get("results", [])) > 1 and measure() > maximum:
        value["results"].pop()
    if value.get("read_order"):
        passages = value["read_order"][0]["passages"]
        while passages and measure() > maximum:
            passages.pop()
            value["budget"]["omitted_passages"] = value["budget"].get("omitted_passages", 0) + 1
        while value["read_order"] and measure() > maximum:
            value["read_order"].pop()
    while value.get("ambiguity", {}).get("candidates") and measure() > maximum:
        value["ambiguity"]["candidates"].pop()
    if measure() <= maximum:
        return value
    for item in cards():
        if item.get("summary_excerpt"):
            item["summary_excerpt"] = ""
            item["is_excerpt"] = True
            item["excerpt_note"] = EXCERPT_NOTE
    if measure() <= maximum:
        return value
    # The remaining metadata/source itself is too large. Preserve an honest
    # retrieval outcome and an exact command for targeted full reading.
    read_more = [c["read_more"] for c in cards() if c.get("read_more")][:1]
    candidate_count = value.get("candidate_count", original_results or int(original_entry))
    value = {"results": [], "edges": [], "candidate_count": candidate_count,
             "no_match": response.get("no_match", candidate_count == 0), "truncated": True,
             "notice": "Matching data could not fit this budget; increase --max-chars or read the record directly.",
             "read_more": read_more,
             "budget": {"max_chars": maximum, "output_chars": 0,
                        "omitted_results": original_omitted + original_results, "omitted_edges": original_edges}}
    if response.get("selection", {}).get("filter_applied"):
        value["selection"] = {"filter_applied": True}
    for tier, count in original_tiers.items():
        value["budget"]["omitted_" + tier] = count
    if response.get("selection", {}).get("read_order"):
        value.setdefault("selection", {})["read_order"] = {"status": "omitted_for_budget"}
        value["budget"].setdefault("omitted_read_order", 0)
        if response.get("read_order"):
            value["budget"]["omitted_passages"] = len(response["read_order"][0]["passages"])
    if original_entry:
        value["entry"] = None
        value["entry_omitted"] = True
    if original_ambiguity:
        value["ambiguity"] = {"detected": True, "concept_count": original_ambiguity["concept_count"],
                              "candidates": [], "omitted_candidates": original_ambiguity["concept_count"],
                              "note": "Several recorded meanings exist; ambiguity details could not fit this budget."}
    for _ in range(8):
        size = len(rendered(value))
        if value["budget"]["output_chars"] == size:
            break
        value["budget"]["output_chars"] = size
    return value
