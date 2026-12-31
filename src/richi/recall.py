"""Bounded, explainable recall over existing records; read-only with an optional local embedding endpoint."""

import bisect
from datetime import datetime, timedelta, timezone
import functools
import itertools
import json
import math
import re

from . import compact, freshness, measurements, source_anchors, stemming
from .entity_scope import concept_projects, entity_projects


STOPWORDS = set("""
а без бы был была были было быть в вам вас ваш ваша ваши весь во вот все всего всех
вы где да для до его ее её если есть еще ещё же за зачем здесь и из или им их к
как какая какие какой каких когда кто ли либо мы на над нам нас наш наша наши не
него нее неё нет но ну о об он она они оно от по под при про с со так такая такие
такой там те тем то того тоже только том тут ты у уже чего чем через что чтобы это
эта эти этот я мне меня мой можно нужно надо почему сколько ли делали делалось
the a an and or of to in on at by for from with as is are was were be been being
this that these those it its we our us you your they their them i my me do does did
have has had can could should would will what which when where who why how about
any some all ever before please tell know explain whether tried trying try
такое такой такую этой этом этим сделали сделано сделать делает делают делать
работает работают работал работали работать использует используют использовали
использовать обрабатывает обрабатывают обрабатывали обрабатывать означает означают
означало означать происходит происходят происходило происходить расскажи объясни
покажи описать покажи показать устроен устроена устроено устроены
пробовал пробовала пробовали пробовать пробуем пробуют попробовали попробовал
попытка попытки попытку попыток пытались пытался попытались попытаться
проверяли проверял проверяла проверили проверил проверила проверять проверить
исследовали исследовал исследовала исследовать исследуем исследуют
тестировали тестировал тестировала тестировать тестируем тестируют
use uses used using work works worked working handle handles handled handling
process processes processed processing mean means meant happen happens happened
make makes made making doing done describe show shows shown get gets got
attempt attempts attempted attempting test tested testing investigate investigated
investigating check checked checking
""".split())
WORDS = re.compile(r"[^\W_]+(?:[-_.:/][^\W_]+)*", re.UNICODE)
# The form of a token never makes it an issue key: python3, sha256 and gemma-4
# are words unless the store records them. A record declares a key through its
# jira_key or through a task:/jira: ID. A key holds a number and something
# besides it, as tracker keys do: jira_key "N/A", task:backup and a bare 17
# must not turn ordinary words and numbers into keys.
ISSUE_ID = re.compile(r"(?:task|jira):(.+)")
ISSUE_KEY = re.compile(r"[0-9][^0-9]|[^0-9][0-9]")
ISSUE_SERIES = re.compile(r"(.*[^0-9])[0-9]+")
ISSUE_KEY_CHARS = 128
CURRENT = re.compile(
    r"\b(?:сейчас|сегодня|текущ\w*|актуальн\w*|последн\w*|замерж\w*|выпущен\w*|"
    r"развернут\w*|влито|current|currently|latest|now|today|deployed|released|merged)\b|"
    r"\b(?:в|на)\s+(?:проде|production)\b", re.IGNORECASE)
CANDIDATE_LIMIT = 160


class RecallTrace:
    """Observe this retrieval pass; never run another search to infer a cause."""

    def __init__(self, conn, expected_ref, states, api):
        self.counts = {"fts_rows_fetched": 0, "fts_shortlisted": 0,
                       "entries_scanned": 0, "entities_scanned": 0,
                       "entries_scored": 0, "entries_prefiltered": 0,
                       "expected_entry_probes": 0,
                       "direct_rejected": {}, "direct_candidates": 0,
                       "graph_seeds": 0, "graph_links_fetched": 0,
                       "graph_links_examined": 0, "graph_rejected": {},
                       "graph_candidates": 0, "candidates": 0, "selected": 0}
        self.expected = None
        self.selected = {}
        self.fts_truncated = self.graph_truncated = False
        if expected_ref is not None:
            expected_ref = api.string(expected_ref, "expect")
            family, _, identity = expected_ref.partition(":")
            if family not in {"entry", "entity"} or not identity:
                raise api.MemoryError("expect must be a full entry:<id> or entity:<id> reference")
            api.identifier(identity, "expect id")
            table = "entries" if family == "entry" else "entities"
            # One exact metadata lookup distinguishes missing from state-filtered.
            # It does not score the record or query FTS a second time.
            row = (conn.execute("SELECT knowledge_state FROM " + table + " WHERE 1=1 AND id = ?",
                                (identity,)).fetchone() if table_exists(conn, table) else None)
            state = row[0] if row else None
            self.expected = {"ref": expected_ref, "knowledge_state": state,
                             "direct_stage": "missing" if row is None else
                             "filtered_state" if state not in states else "not_evaluated",
                             "graph_stage": "not_reached"}

    def direct(self, node_ref, stage):
        if stage != "candidate":
            rejected = self.counts["direct_rejected"]
            rejected[stage] = rejected.get(stage, 0) + 1
        if self.expected and node_ref == self.expected["ref"]:
            self.expected["direct_stage"] = stage

    def graph(self, node_ref, stage):
        if stage != "candidate":
            rejected = self.counts["graph_rejected"]
            rejected[stage] = rejected.get(stage, 0) + 1
        if (self.expected and node_ref == self.expected["ref"] and
                self.expected["graph_stage"] != "candidate"):
            self.expected["graph_stage"] = stage

    def selection(self, direct, graph, chosen, fts_truncated, graph_truncated):
        self.fts_truncated, self.graph_truncated = fts_truncated, graph_truncated
        self.counts.update(direct_candidates=len(direct), graph_candidates=len(graph),
                           candidates=len({item["ref"] for item in direct} | set(graph)),
                           selected=len(chosen))
        self.selected = {item["ref"]: index + 1 for index, item in enumerate(chosen)}
        if self.expected:
            ranks = {item["ref"]: index + 1 for index, item in enumerate(direct)}
            self.expected["direct_rank"] = ranks.get(self.expected["ref"])

    def view(self, response, detail=0):
        returned = {item["ref"]: index + 1 for index, item in enumerate(response["results"])}
        counts = dict(self.counts, returned=len(returned),
                      budget_omitted=len(self.selected.keys() - returned.keys()))
        value = {"counts": counts, "fts_shortlist_truncated": self.fts_truncated,
                 "graph_links_truncated": self.graph_truncated}
        if detail:
            keep = {"direct_candidates", "graph_candidates", "candidates", "selected", "returned", "budget_omitted"}
            value["counts"] = {key: count for key, count in counts.items() if key in keep}
            value["details_omitted_for_budget"] = True
        if detail > 1:
            value.pop("counts")
        if self.expected:
            expected = dict(self.expected)
            node_ref = expected["ref"]
            expected["selected_position"] = self.selected.get(node_ref)
            expected["returned_position"] = returned.get(node_ref)
            if node_ref in returned:
                outcome = "returned"
            elif node_ref in self.selected:
                outcome = "budget"
            elif expected["direct_stage"] == "candidate" or expected["graph_stage"] == "candidate":
                outcome = "rank_or_limit"
            else:
                outcome = expected["direct_stage"]
            expected["outcome"] = outcome
            value["expected"] = expected
        return value


def fit_explained_response(response, maximum, trace, authored_leads=None):
    """Reserve bounded space for observed diagnostics, then report actual omissions.

    Selection/scoring are already complete. Only the presentation budget changes
    when diagnostics are requested. Compact's fallback may drop arbitrary extra
    fields, so attach the explanation after fitting rather than losing it there.
    """
    ordinary = compact.fit_response(response, maximum, authored_leads)

    def attach(value, detail):
        value["explain"] = trace.view(value, detail)
        value["budget"]["max_chars"] = maximum
        for _ in range(8):
            size = len(compact.rendered(value))
            if value["budget"]["output_chars"] == size:
                break
            value["budget"]["output_chars"] = size
        return value

    # Keep exactly the ordinary cards if the complete explanation already fits.
    if len(compact.rendered(attach(ordinary, 0))) <= maximum:
        return ordinary
    for detail in range(3):
        diagnostic = trace.view(ordinary, detail)
        # Allow for nested indentation and the few digits/positions that change
        # after fitting. The final serialized size, not this estimate, is binding.
        reserve = len(compact.rendered({"explain": diagnostic})) + 160
        value = attach(compact.fit_response(response, max(0, maximum - reserve), authored_leads), detail)
        if len(compact.rendered(value)) <= maximum:
            return value
    # The legal ref length bounds the remaining expected metadata. A tiny
    # fallback can therefore retain an honest outcome even for huge source URLs.
    value = {"results": [], "edges": [], "candidate_count": response["candidate_count"],
             "no_match": response["no_match"], "truncated": True,
             "budget": {"max_chars": maximum, "output_chars": 0,
                        "omitted_results": response["candidate_count"],
                        "omitted_edges": len(response["edges"])}}
    if response.get("selection", {}).get("filter_applied"):
        value["selection"] = {"filter_applied": True}
    if response.get("ambiguity"):
        count = response["ambiguity"]["concept_count"]
        value["ambiguity"] = {"detected": True, "concept_count": count,
                              "candidates": [], "omitted_candidates": count}
    return attach(value, 2)


def normalize(value):
    return str(value or "").casefold().replace("ё", "е")


def phrase(value):
    return " ".join(WORDS.findall(normalize(value)))


def _routed_terms(conn, query, *, history=None):
    # An issue key is one routing key, never an OR search for a generic prefix.
    # Only the store can say which tokens are keys; the rest are words.
    text = normalize(query)
    keys, spans = issue_keys(conn, source_anchors.mask_non_issue_identifiers(text), history=history)
    if spans:
        # Routing offsets are case-folded (ß -> ss), whereas measurement unit
        # symbols must retain their original spelling after the keys are removed.
        offsets = [0, *itertools.accumulate(len(char.casefold()) for char in query)]
        for start, end in reversed(spans):
            first = bisect.bisect_right(offsets, start) - 1
            last = bisect.bisect_left(offsets, end)
            query = query[:first] + " " + query[last:]
    scrubbed_query = source_anchors.scrub_opaque_uris(query)
    text = normalize(scrubbed_query)
    words = dict.fromkeys(term for term in WORDS.findall(text) if len(term) > 1 and term not in STOPWORDS)
    return list(words)[:64], scrubbed_query, keys


def terms_for(conn, query):
    lexical, _, keys = _routed_terms(conn, query)
    return lexical, keys


def issue_keys(conn, text, *, history=None):
    """Recorded issue keys in a normalized query: canonical keys and their spans.

    A key occurs as a run without whitespace, bounded like matches_key(). It
    is a key in either spelling the store records, whatever its format (AB#123,
    #123, ПРОЕКТ-12), or as another number of a recorded series: DEMO-999999
    beside a recorded DEMO-42 is an unknown issue, not generic words. The
    leftmost longest run wins, so a key is found inside a URL or a branch
    name. A query without digits needs no lookup at all.
    """
    candidates = []
    for chunk in re.finditer(r"\S+", text):
        value = chunk.group(0)
        starts = [match.start() for match in re.finditer(r"(?<!\w)(?=.)", value)]
        ends = [match.start() for match in re.finditer(r"(?<=.)(?!\w)", value)]
        for start in starts:
            longest = bisect.bisect_right(ends, start + ISSUE_KEY_CHARS)
            for end in reversed(ends[bisect.bisect_right(ends, start):longest]):
                if ISSUE_KEY.search(value, start, end):
                    key = canonical_key(value[start:end])
                    candidates.append((chunk.start() + start, chunk.start() + end, key, issue_series(key)))
    if not candidates:
        return [], []
    recorded, series = recorded_issue_keys(
        conn, {variant for _, _, key, _ in candidates for variant in key_variants(key)},
        {prefix for _, _, _, prefix in candidates if prefix}, history=history)
    keys, spans, covered = set(), [], 0
    for start, end, key, prefix in candidates:
        if start >= covered and (recorded.intersection(key_variants(key)) or prefix in series):
            keys.add(key)
            spans.append((start, end))
            covered = end
    return sorted(keys), spans


def issue_series(key):
    # DEMO-42 belongs to the series "demo-"; a bare number belongs to none.
    match = ISSUE_SERIES.fullmatch(key)
    return match.group(1) if match else None


def declared_issue_keys(identities, jira_keys):
    """Normalized keys that records declare, in the spelling they were written."""
    declared = {normalize(value) for value in jira_keys if value}
    for value in identities:
        match = ISSUE_ID.fullmatch(normalize(value))
        if match:
            declared.add(match.group(1))
    return {key for key in declared if ISSUE_KEY.search(key)}


def issue_key_hits(declared, variants, series):
    """The candidate spellings and series that these declared keys confirm."""
    if series:
        series = series & {issue_series(canonical_key(key)) for key in declared}
    return variants & declared, series


def recorded_issue_keys(conn, variants, series, *, history=None):
    """Which candidate spellings and series the store records, in any knowledge state.

    The optional search index answers with point lookups. Otherwise index-only
    reads suffice: entries_jira covers jira_key and the primary keys cover IDs.
    GLOB narrows IDs without SQL lower/NOCASE, whose case rules differ from
    normalize(); its ? admits the long s and the Kelvin sign, which casefold
    to s and k.
    """
    from . import search_index
    if history is not None:
        rows = list(history("entries", "id, jira_key"))
        identities = [row["id"] for row in rows]
        if table_exists(conn, "entities"):
            identities.extend(row["id"] for row in history("entities", "id"))
        return issue_key_hits(declared_issue_keys(identities, (row["jira_key"] for row in rows)), variants, series)
    found = search_index.indexed_issue_keys(conn, variants, series)
    if found is not None:
        return found
    jira_keys = [row[0] for row in conn.execute(
        "SELECT DISTINCT jira_key FROM entries WHERE 1=1 AND jira_key IS NOT NULL AND jira_key GLOB '*[0-9]*'")]
    identities = []
    for table in ("entries", "entities"):
        if table_exists(conn, table):
            identities.extend(row[0] for row in conn.execute(
                "SELECT id FROM " + table + " WHERE 1=1 AND "
                "(id GLOB '[tT][aA]??:*[0-9]*' OR id GLOB '[jJ][iI][rR][aA]:*[0-9]*')"))
    return issue_key_hits(declared_issue_keys(identities, jira_keys), variants, series)


def canonical_key(value):
    value = value.casefold()
    if "-" in value:
        return value
    match = re.fullmatch(r"([^\W\d_][^\W\d]+)([0-9]+)", value)
    return match.group(1) + "-" + match.group(2) if match else value


def key_variants(key):
    # Keep the numeric suffix intact: ABC-17 / ABC17 never matches ABC-170.
    # Only a letters-number key has a compact spelling: REL-1-2 is not REL12.
    compact = key.replace("-", "")
    return (key, compact) if compact != key and canonical_key(compact) == key else (key,)


def search_prefixes(term):
    """Prefixes that admit every record lexical() can match for term.

    The stem admits other word forms (соединениями -> соединен*). English stems
    may end in an inserted i/e (retry -> retri, hoping -> hope), so the shortlist
    prefix drops that letter. FTS unicode61 does not fold ё, while normalize()
    does, so each е position also gets an ё variant.
    """
    prefixes = [term]
    stem = term_stem(term)
    if stem is not None:
        prefix = stem[:-1] if term.isascii() and stem[-1] in "ie" else stem
        if len(prefix) >= stemming.MIN_LENGTH:
            prefixes.append(prefix)
        else:
            # A two-letter prefix such as us* would fill the bounded shortlist
            # with unrelated words. Spell the short stem and its changed ending.
            prefixes.extend((stem, prefix + ("y" if stem.endswith("i") else "ing")))
        if term.isascii():
            prefixes.extend(word for word, exceptional_stem in stemming.EN_EXCEPTIONS.items()
                            if exceptional_stem == stem and not any(word.startswith(p) for p in prefixes))
    spellings = []
    for prefix in dict.fromkeys(prefixes):
        positions = [index for index, char in enumerate(prefix) if char == "е"]
        # Cover every spelling of the first three е's. If there are more,
        # route by the shared beginning and let lexical() check the whole term.
        variants = [prefix[:positions[3]] if len(positions) > 3 else prefix]
        for index in positions[:3]:
            variants += [word[:index] + "ё" + word[index + 1:] for word in variants]
        spellings.extend(variants)
    return list(dict.fromkeys(spellings))


def fts_expression(terms):
    expressions = []
    for term in terms:
        # Numbers and technical tokens with digits are whole-token matches in
        # both the shortlist and the frequency counts for the coverage gate.
        whole = any(char.isdigit() for char in term)
        for prefix in search_prefixes(term):
            suffix = '"' if whole and len(prefix) == len(term) else '"*'
            expressions.append('"' + prefix.replace('"', '""') + suffix)
    return " OR ".join(expressions)


COVERAGE_THRESHOLD = 0.40
# Below this many admissible entries IDF is unstable (every word is either in all
# records or in none), so the gate falls back to counting matched query terms.
COVERAGE_MIN_ENTRIES = 20
COVERAGE_EXEMPT = {"checkpoint", "decision_card", "measurement", "exact_id", "exact_jira_key", "canonical_issue_record",
                   "exact_alias", "alias_phrase", "exact_concept_alias"}
# The whole query names one record, so nothing is searched by meaning.
EXACT_QUERY_ROUTES = {"exact_id", "exact_alias", "exact_concept_alias"}
ALSO_LIMIT = 3
# Unverified leads shown after the results, and how many of each formulation's word matches feed them.
CANDIDATES = 8
FORMULATION_MATCHES = 8
# Reciprocal rank fusion. Measured on real cards: counting meaning twice against
# each other formulation's word matches put the right card among the leads most often.
RRF_K = 60
MEANING_WEIGHT = 2.0
# A lookup of one or two words keeps the lexical order, where an exact title or
# alias match leads: so short a text is a poor sample of meaning.
EVIDENCE_MIN_TERMS = 3
CANDIDATES_NOTE = ("Unverified leads: similar by meaning or matched by another formulation of the question. They are not answers. "
                   "The excerpt is the start of the best-matching fragment. Read the full record and confirm that it states "
                   "the asked detail before relying on it; if none does, report that it is not recorded.")


def term_weights(conn, terms, states, has_fts, *, history=None):
    """BM25-style IDF of each query term over admissible entries; entities are not counted.

    A term no entry contains gets the largest weight, so a card that matches only
    incidental words of a question about something unrecorded stays below the gate.
    With FTS this is one aggregate statement, separate from the ranked shortlist.
    """
    states_sql = ",".join("?" for _ in states)
    admissible = "e.knowledge_state IN (" + states_sql + ")"
    if has_fts and history is None:
        # Look up the state by rowid for each FTS hit. With statistics from a
        # nearly empty store, even an FTS-first join can rescan entries per hit.
        term_count = (
            "(SELECT count(*) FROM entries_fts WHERE entries_fts MATCH ? "
            "AND (SELECT e.knowledge_state FROM entries e WHERE e.rowid = entries_fts.rowid) "
            "IN (" + states_sql + "))"
        )
        values = list(states)
        for term in terms:
            values += [fts_expression([term])] + states
        row = conn.execute("SELECT (SELECT count(*) FROM entries e WHERE 1=1 AND " + admissible + "), " +
                           ", ".join([term_count] * len(terms)), values).fetchone()
        total, counts = row[0], dict(zip(terms, row[1:]))
    else:
        total, counts = 0, dict.fromkeys(terms, 0)
        columns = "id, title, summary, tags, aliases"
        rows = (history("entries", columns, states) if history is not None else
                conn.execute("SELECT " + columns + " FROM entries e WHERE 1=1 AND " + admissible, states))
        for row in rows:
            total += 1
            fields = record_fields(decode(row, ("tags", "aliases")))
            for term in terms:
                counts[term] += bool(term_points(term, fields))
    weights = {term: math.log(1 + (total - count + 0.5) / (count + 0.5)) for term, count in counts.items()}
    return weights, [term for term in terms if not counts[term]], total


def coverage_exempt(item, keys=()):
    if any(reason in COVERAGE_EXEMPT or reason.startswith("concept_alias:") for reason in item["reasons"]):
        return True
    return bool(keys and matches_key(item["record"], keys))


def _admissible_entry_count(conn, states):
    states_sql = ",".join("?" for _ in states)
    return conn.execute(
        "SELECT count(*) FROM entries e WHERE 1=1 AND e.knowledge_state IN (" + states_sql + ")",
        states,
    ).fetchone()[0]


def coverage_gate(conn, direct, terms, keys, states, has_fts, trace=None, *, anchors=(), history=None):
    """Split ranked direct candidates into confident and weak by IDF-weighted query coverage.

    Coverage is the share of the query's informative weight that a card matches.
    Brief matches against structured decisions and measurements have their own
    evidence checks. Exact IDs, issue keys and curated aliases are exempt; Jira-key queries keep
    their whole-key guard instead. In a store with fewer than COVERAGE_MIN_ENTRIES
    entries a card needs two matched terms when the query has three or more.
    Returns (confident, weak, absent_terms, rule). The rule is absent when
    every candidate bypasses the gate.
    """
    anchor_labels = list(dict.fromkeys(a["label"] for a in (anchors or ())))
    if (not terms and not anchor_labels) or all(coverage_exempt(item, keys) for item in direct):
        return direct, [], [], None
    if terms:
        weights, absent, entries = term_weights(conn, terms, states, has_fts, history=history)
    elif history is not None:
        weights, absent, entries = {}, [], sum(1 for _ in history("entries", "id", states))
    else:
        weights, absent, entries = {}, [], _admissible_entry_count(conn, states)
    unseen_weight = math.log(1 + (entries + 0.5) / 0.5)
    if not anchor_labels:
        total = sum(weights.values())
        minimum_terms = 2 if len(terms) >= 3 else 1
        small = entries < COVERAGE_MIN_ENTRIES
        rule = {"min_matched_terms": minimum_terms} if small else {"threshold": COVERAGE_THRESHOLD}
        confident, weak = [], []
        for item in direct:
            if coverage_exempt(item, keys):
                confident.append(item)
                continue
            fields = item.get("fields") or record_fields(item["record"])
            matched = [term for term in terms if term_points(term, fields)]
            value = sum(weights[term] for term in matched) / total if total else 0.0
            passed = len(matched) >= minimum_terms if small else value >= COVERAGE_THRESHOLD
            if passed:
                item["reasons"].append("coverage:%.2f" % value)
                confident.append(item)
                continue
            item.update(coverage=value, matched_terms=matched, unmatched_terms=[term for term in terms if term not in matched])
            weak.append(item)
            if trace:
                trace.direct(item["ref"], "coverage_guard")
        return confident, weak, absent, rule

    claimed = set()
    anchor_units = []
    anchor_term_map = {}
    key_re = key_pattern(tuple(keys))[1] if keys else None
    for label in anchor_labels:
        norm_label = normalize(label)
        label_words = set(WORDS.findall(norm_label))
        if key_re is not None:
            label_words.update(WORDS.findall(key_re.sub(" ", norm_label)))
        own_terms = tuple(t for t in terms if t not in claimed and (t == norm_label or t in label_words))
        claimed.update(own_terms)
        anchor_term_map[label] = own_terms
        unit_weight = max((weights[t] for t in own_terms), default=unseen_weight)
        anchor_units.append(("anchor", label, own_terms, unit_weight))
    units = [("term", term, (term,), weights[term]) for term in terms if term not in claimed] + anchor_units
    if not terms and len(units) <= 1:
        return direct, [], [], None
    matched_labels_anywhere = {
        hit
        for item in direct
        for hit in (item.get("fields") or {}).get("matched_anchors", ())
    }
    covered_by_anchor = {t for label in matched_labels_anywhere for t in anchor_term_map.get(label, ())}
    absent = [term for term in absent if term not in covered_by_anchor]
    total = sum(unit[3] for unit in units)
    minimum_terms = 2 if len(units) >= 3 else 1
    small = entries < COVERAGE_MIN_ENTRIES
    rule = {"min_matched_terms": minimum_terms} if small else {"threshold": COVERAGE_THRESHOLD}
    confident, weak = [], []
    for item in direct:
        if coverage_exempt(item, keys):
            confident.append(item)
            continue
        fields = item.get("fields") or record_fields(item["record"])
        hit_anchors = set(fields.get("matched_anchors", ()))
        matched, unmatched = [], []
        matched_weight = 0.0
        for kind, name, own_terms, unit_weight in units:
            is_hit = (
                bool(term_points(name, fields))
                if kind == "term"
                else (name in hit_anchors or any(term_points(t, fields) for t in own_terms))
            )
            display = own_terms[0] if (kind == "anchor" and len(own_terms) == 1) else name
            if is_hit:
                matched.append(display)
                matched_weight += unit_weight
            else:
                unmatched.append(display)
        value = matched_weight / total if total else 0.0
        passed = len(matched) >= minimum_terms if small else value >= COVERAGE_THRESHOLD
        if passed:
            item["reasons"].append("coverage:%.2f" % value)
            confident.append(item)
            continue
        item.update(coverage=value, matched_terms=matched, unmatched_terms=unmatched)
        weak.append(item)
        if trace:
            trace.direct(item["ref"], "coverage_guard")
    return confident, weak, absent, rule


def weak_view(item, rule):
    """A labelled non-answer: enough to judge relevance, never a result card."""
    record = item["record"]
    family = item["ref"].partition(":")[0]
    view = {"ref": item["ref"], "kind": record.get("kind"), "title": record["title"][:200],
            "knowledge_state": record.get("knowledge_state"), "coverage": round(item["coverage"], 3),
            **rule, "matched_terms": [term[:64] for term in item["matched_terms"][:8]],
            "unmatched_terms": [term[:64] for term in item["unmatched_terms"][:8]],
            "read_more": {"command": family + " get", "id": record["id"]}}
    if len(record["title"]) > 200:
        view["title_truncated"] = True
    return view


def decode(row, arrays=("sources", "tags", "aliases")):
    result = dict(row)
    for field in arrays:
        result[field] = json.loads(result[field])
    return result


def table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE 1=1 AND type = 'table' AND name = ?", (name,)).fetchone() is not None


@functools.lru_cache(maxsize=256)
def key_pattern(keys):
    """Every spelling of the keys, and one expression that finds any of them as a whole key."""
    spellings = tuple(variant for key in keys for variant in key_variants(key))
    return spellings, re.compile(r"(?<![\w])(?:" + "|".join(map(re.escape, spellings)) + r")(?![\w])")


def holds_key(text, keys):
    # Few texts contain a spelling at all; the plain test spares the rest the expression.
    spellings, pattern = key_pattern(tuple(keys))
    return any(spelling in text for spelling in spellings) and pattern.search(text) is not None


def matches_key(record, keys):
    if not keys:
        return True
    texts = [record.get(field, "") for field in ("id", "jira_key", "title", "summary")]
    texts += record.get("aliases", [])
    return any(holds_key(normalize(text), keys) for text in texts)


def satisfies_keys(record, keys, matched_anchors=()):
    if not keys:
        return True
    if matches_key(record, keys):
        return True
    if not matched_anchors:
        return False
    return any(holds_key(normalize(str(hit)), keys) for hit in matched_anchors)


def matches_term(term, text):
    # A meaningful term must start at a lexical boundary. Prefix matching keeps
    # the same recall affordance as FTS without accepting arbitrary infixes.
    # Terms with digits are whole tokens: 30 must not match ATL-3010 or 300.
    # Plain string search: this runs for every term, field and candidate.
    whole = any(char.isdigit() for char in term)
    start = text.find(term)
    while start != -1:
        if not (start and text[start - 1].isalnum()):
            end = start + len(term)
            if not whole or end == len(text) or not text[end].isalnum():
                return True
        start = text.find(term, start + 1)
    return False


def technical_subjects(query):
    # Explicit names/identifiers provide a stronger anchor than question verbs:
    # mixed-case names, acronyms, qualified names and version-bearing tokens.
    # Recognized issue keys need no removal: the subject guard is off with them.
    scrubbed = source_anchors.scrub_opaque_uris(query)
    result = []
    for raw in WORDS.findall(scrubbed):
        term = normalize(raw)
        if term in STOPWORDS or len(term) < 2 or not re.search(r"[A-Za-z]", raw):
            continue
        if re.search(r"[A-Z0-9_.:/-]", raw) and term not in result:
            result.append(term)
    for uri in source_anchors.opaque_uri_tokens(query):
        norm_uri = normalize(uri)
        if norm_uri and norm_uri not in result:
            result.append(norm_uri)
    return result


def matches_subject(record, subjects, *, matched_anchors=()):
    if not subjects:
        return True
    texts = [record.get(field, "") for field in ("id", "title", "summary")]
    texts += record.get("aliases", []) + record.get("tags", [])
    texts += [str(anchor) for anchor in matched_anchors]
    texts = [normalize(text) for text in texts]
    return any(matches_term(subject, text) for subject in subjects for text in texts)


def short_subjects(query):
    # Symbols qualify meaningful lexical matches; never use them as FTS prefixes.
    scrubbed = source_anchors.scrub_opaque_uris(query)
    return {term for term in WORDS.findall(normalize(scrubbed))
            if len(term) == 1 and term.isalpha() and term not in STOPWORDS}


def matches_short_subjects(record, subjects, *, matched_anchors=()):
    # A symbol can qualify a longer question through an existing factual text.
    # This guard never adds lexical score: bare Y / "what is Y" still need a
    # deliberate alias and cannot retrieve every incidental single-letter use.
    if not subjects:
        return True
    texts = [normalize(record.get(field, "")) for field in ("title", "summary")]
    texts += [normalize(alias) for alias in record.get("aliases", [])]
    anchor_texts = [normalize(str(anchor)) for anchor in matched_anchors]
    return all(
        any(re.search(r"(?<![\w])" + re.escape(subject) + r"(?![\w])", text) for text in texts)
        or any(re.search(r"(?<![^\W_])" + re.escape(subject) + r"(?![^\W_])", text) for text in anchor_texts)
        for subject in subjects
    )


def concept_alias_matches(record, query):
    if record.get("kind") != "concept":
        return []
    query_phrase = " " + phrase(query) + " "
    # Exact token/phrase boundaries distinguish Y from Yandex and BIT from BITSET.
    return sorted({alias for value in record.get("aliases", [])
                   if (alias := phrase(value)) and (" " + alias + " ") in query_phrase
                   and (alias not in STOPWORDS or phrase(query) == alias)})


def project_match_reason(conn, ref, record, states, project, max_edge_dt=None):
    if not project:
        return None
    if project in record.get("project_ids", ()):
        if ref.startswith("entity:"):
            return {"concept": "confirmed_concept_scope", "tool": "confirmed_tool_usage", "artifact":"artifact_project"}.get(record["kind"])
        return "project_match"
    target = "project:" + project
    if ref.startswith("edge:") and target in (record["from_ref"], record["to_ref"]):
        if max_edge_dt is not None and not _edge_within_as_of(record, max_edge_dt):
            return None
        return "explicit_project_link"
    if ref.startswith("entity:") and record["kind"] not in {"concept", "tool", "artifact"}:
        marks = ",".join("?" for _ in states)
        if max_edge_dt is None:
            linked = conn.execute("SELECT 1 FROM graph_edges WHERE knowledge_state IN (" + marks + ") "
                                  "AND ((from_ref = ? AND to_ref = ?) OR (to_ref = ? AND from_ref = ?)) LIMIT 1",
                                  [*states, ref, target, ref, target]).fetchone()
            if linked:
                return "explicit_project_link"
        else:
            rows = conn.execute("SELECT created_at, updated_at FROM graph_edges WHERE knowledge_state IN (" + marks + ") "
                                "AND ((from_ref = ? AND to_ref = ?) OR (to_ref = ? AND from_ref = ?))",
                                [*states, ref, target, ref, target]).fetchall()
            if any(_edge_within_as_of(r, max_edge_dt) for r in rows):
                return "explicit_project_link"


FIELD_POINTS = (("title", 12), ("aliases", 8), ("tags", 6), ("summary", 2), ("identity", 4))
STEM_WEIGHT = 0.75


def word_stems(texts):
    """Stems of every plain word, including the parts of compounds such as access-токен."""
    result = set()
    for text in texts:
        for token in WORDS.findall(text):
            for part in re.split(r"[-_.:/]", token):
                value = stemming.stem(part)
                if len(value) >= stemming.MIN_LENGTH:
                    result.add(value)
    return result


def lexical_fields(title, aliases, tags, summary, identity):
    """Normalized field texts with lazily computed stems, shared by scoring and coverage.

    "points" remembers what each query term scored in this record, so the
    coverage gate does not match the same term against the same texts again.
    """
    texts = {"title": [title], "aliases": aliases, "tags": tags, "summary": [summary], "identity": [identity]}
    fields = {name: {"texts": values, "stems": None} for name, values in texts.items()}
    fields["points"] = {}
    fields["matched_anchors"] = []
    return fields


def term_stem(term):
    """The stem used for equality matching, or None for IDs, numbers and short words."""
    if not term.isalpha():
        return None
    value = stemming.stem(term)
    return value if len(value) >= stemming.MIN_LENGTH else None


def term_points(term, fields):
    """Prefix match at a word boundary scores fully; an equal stem scores STEM_WEIGHT."""
    known = fields["points"].get(term)
    if known is not None:
        return known
    stem, points = term_stem(term), 0.0
    for name, weight in FIELD_POINTS:
        field = fields[name]
        if any(matches_term(term, text) for text in field["texts"]):
            points += weight
        elif stem is not None:
            if field["stems"] is None:
                field["stems"] = word_stems(field["texts"])
            if stem in field["stems"]:
                points += weight * STEM_WEIGHT
    fields["points"][term] = points
    return points


def record_fields(record):
    return lexical_fields(normalize(record["title"]), [phrase(value) for value in record.get("aliases", [])],
                          [normalize(value) for value in record.get("tags", [])], normalize(record["summary"]),
                          normalize(record["id"]))


def lexical(
    record, query, terms, keys, family, fields=None, *, conn=None, anchors=None, anchor_project=None, max_edge_dt=None
):
    reasons, score = [], 0.0
    if fields is None:
        fields = record_fields(record)
    if anchors is None:
        anchors = source_anchors.query_anchors(conn, query, project=anchor_project, max_edge_dt=max_edge_dt)
    anchor_hits = (
        source_anchors.record_matches(conn, family, record, anchors, project=anchor_project, max_edge_dt=max_edge_dt)
        if anchors
        else []
    )
    fields["matched_anchors"] = anchor_hits
    if not satisfies_keys(record, keys, anchor_hits):
        return score, reasons
    identity = normalize(record["id"])
    normalized_query = normalize(query).strip()
    if normalized_query in {identity, family + ":" + identity}:
        score += 1000
        reasons.append("exact_id")
    record_key = normalize(record.get("jira_key"))
    variants = {variant for key in keys for variant in key_variants(key)}
    canonical_identity = any(identity in {key, "task:" + key, "jira:" + key} for key in variants)
    if keys and (record_key in variants or canonical_identity):
        score += 800
        reasons.append("exact_jira_key")
        if canonical_identity:
            score += 150
            reasons.append("canonical_issue_record")
    title, summary = fields["title"]["texts"][0], fields["summary"]["texts"][0]
    aliases = fields["aliases"]["texts"]
    query_phrase = phrase(query)
    exact_aliases = [alias for alias in aliases if alias and alias == query_phrase]
    if exact_aliases:
        score += 200
        reasons.append("exact_alias")
    alias_phrases = [alias for alias in aliases if " " in alias and (" " + alias + " ") in (" " + query_phrase + " ")]
    if alias_phrases and not exact_aliases:
        score += 60
        reasons.append("alias_phrase")
    concept_aliases = concept_alias_matches(record, query)
    if concept_aliases:
        significant = " ".join(term for term in WORDS.findall(query_phrase) if term not in STOPWORDS)
        if significant in concept_aliases:
            if not exact_aliases:
                score += 200
            reasons.append("exact_concept_alias")
        elif not (exact_aliases or alias_phrases):
            score += 60
        reasons.extend("concept_alias:" + alias[:64] for alias in concept_aliases[:8])
    matched = []
    for term in terms:
        points = term_points(term, fields)
        if points:
            score += points
            matched.append(term)
    mentions = [title, summary, identity] + [normalize(value) for value in record.get("aliases", [])] if keys else []
    for key in keys:
        # Whole Jira keys may be mentioned in another record's evidence or summary.
        # Aliases are read as written, and a jira_key that holds the key among other
        # text is a mention too, so no record passes the guard with no score.
        texts = mentions if record_key in key_variants(key) else mentions + [record_key]
        if any(holds_key(text, (key,)) for text in texts):
            score += 25
            matched.append(key)
    if matched:
        score += 30 * len(set(matched)) / max(1, len(terms) + len(keys))
        reasons.append("keywords:" + ",".join(word[:64] for word in matched[:8]))
    if anchor_hits:
        score += 35 * len(anchor_hits)
        for hit in anchor_hits[:8]:
            reasons.append("source_anchor:" + hit[:64])
    if score and record.get("kind") == "decision" and re.search(r"\b(?:почему|причин\w*|why|reason\w*)\b", normalized_query):
        score += 18
        reasons.append("decision_question")
    return score, reasons


def lexical_rejection(record, score, reasons, keys, subjects, symbols, *, matched_anchors=None):
    if matched_anchors is None:
        matched_anchors = [reason[len("source_anchor:"):] for reason in reasons if reason.startswith("source_anchor:")]
    if not score:
        return "jira_guard" if keys and not satisfies_keys(record, keys, matched_anchors) else "weak_lexical"
    if not (keys and matches_key(record, keys)) and "exact_id" not in reasons:
        if not matches_subject(record, subjects, matched_anchors=matched_anchors):
            return "subject_guard"
        if not matches_short_subjects(record, symbols, matched_anchors=matched_anchors):
            return "short_subject_guard"
    return None


def routing_keys(normalized_query, keys, family):
    """Prepare the exact IDs and issue spellings for both index lookup and row checks."""
    variants = {variant for key in keys for variant in key_variants(key)}
    identities = {normalized_query}
    prefix = family + ":"
    if normalized_query.startswith(prefix):
        identities.add(normalized_query[len(prefix):])
    identities.update(value for key in variants for value in (key, "task:" + key, "jira:" + key))
    return identities, variants


def entry_routing_match(row, query_phrase, variants, *, routing_ids):
    """A conservative metadata gate for lexical()'s existing FTS exceptions.

    Whole-key and subject guards still run on the full record. Do not use SQL
    lower/NOCASE here: existing Unicode casefold and ё/е semantics differ.
    """
    if normalize(row["id"]) in routing_ids or (variants and normalize(row["jira_key"]) in variants):
        return True
    if row["aliases"] == "[]":
        return False
    padded_query = " " + query_phrase + " "
    for value in json.loads(row["aliases"]):
        alias = phrase(value)
        if alias and (alias == query_phrase or
                      (" " in alias and " " + alias + " " in padded_query)):
            return True
    return False


def filtered_rows(conn, table, states, fields="*", selection_filter=None, identities=None, *, provenance_only=False):
    """Intersect candidates and mandatory predicates before materializing payloads."""
    family = "entry" if table == "entries" else "entity"
    clause, values = selection_filter.sql(family, provenance_only=provenance_only) if selection_filter else ("1", [])
    sql = ("SELECT " + fields + " FROM " + table + " e WHERE 1=1 AND e.knowledge_state IN (" +
           ",".join("?" for _ in states) + ") AND (" + clause + ")")
    if identities is None:
        yield from conn.execute(sql, states + values)
    else:
        # Stay below the older SQLite 999-variable limit, even with a filter.
        ids = sorted(identities)
        for start in range(0, len(ids), 200):
            batch = ids[start:start + 200]
            yield from conn.execute(sql + " AND e.id IN (" + ",".join("?" for _ in batch) + ")",
                                    states + values + batch)


def _historical_rows(conn, cutoff, selection_filter, table, columns, states=None):
    """Build the historical corpus before applying output filters, as in live recall."""
    states = states or ["confirmed", "hypothesis", "superseded"]
    rows = filtered_rows(conn, table, states, columns + ", created_at, updated_at", selection_filter,
                         provenance_only=True)
    for row in rows:
        if _edge_within_as_of(row, cutoff):
            yield row


def entry_candidate_rows(
    conn, query, keys, states, fts_ranks, has_fts, trace,
    selection_filter=None, anchors=None, anchor_project=None, max_edge_dt=None,
):
    """Read full entries only after routing; preserve the no-FTS fallback.

    recall() keeps a read snapshot while metadata and PK lookups run.
    An excluded --expect target may be read once to explain its old lexical
    guard, but that diagnostic probe never enters retrieval's candidate set.
    """
    from . import search_index
    if anchors is None:
        anchors = source_anchors.query_anchors(conn, query, project=anchor_project, max_edge_dt=max_edge_dt)
    fields = ("id, jira_key, aliases, sources" if anchors else "id, jira_key, aliases") if has_fts else "*"
    identities = None
    if has_fts:
        routing_ids, variants = routing_keys(normalize(query).strip(), keys, "entry")
        identities = search_index.entry_ids(conn, query, keys, anchors=anchors, routing=(routing_ids, variants))
        query_phrase = phrase(query)
    if identities is not None:
        identities.update(fts_ranks)
        if trace and trace.expected and trace.expected["ref"].startswith("entry:"):
            identities.add(trace.expected["ref"][len("entry:"):])
    rows = filtered_rows(conn, "entries", states, fields, selection_filter, identities)
    for row in rows:
        if trace:
            # Count each visited entry once, even when its full payload is read.
            trace.counts["entries_scanned"] += 1
        if not has_fts:
            yield row, False
            continue
        admitted = (
            row["id"] in fts_ranks
            or entry_routing_match(row, query_phrase, variants, routing_ids=routing_ids)
            or bool(
                anchors
                and source_anchors.record_matches(
                    conn, "entry", dict(row), anchors, project=anchor_project, max_edge_dt=max_edge_dt
                )
            )
        )
        node_ref = "entry:" + row["id"]
        probe = False
        if not admitted:
            if trace:
                trace.counts["entries_prefiltered"] += 1
                probe = bool(trace.expected and trace.expected["ref"] == node_ref)
                if not probe:
                    trace.direct(node_ref, "routing_prefilter")
            if not probe:
                continue
        full = conn.execute("SELECT * FROM entries WHERE 1=1 AND id = ?", (row["id"],)).fetchone()
        if probe:
            trace.counts["expected_entry_probes"] += 1
        yield full, probe


def candidates(
    conn, query, terms, keys, states, project, api, trace=None, selection_filter=None, *, max_edge_dt=None, anchor_project=None
):
    states_sql = ",".join("?" for _ in states)
    candidates_by_ref, fts_ranks, discarded_weak = {}, {}, 0
    subjects = technical_subjects(query)
    symbols = short_subjects(query)
    anchors = source_anchors.query_anchors(conn, query, project=anchor_project, max_edge_dt=max_edge_dt)
    # FTS5 computes BM25 against the whole live index, even with a date
    # predicate. Use the scan backend for historical evaluations so newer
    # records cannot change the shortlist, scores or coverage threshold.
    has_fts = max_edge_dt is None and table_exists(conn, "entries_fts")
    fts_truncated = False
    clause, values = selection_filter.sql("entry") if selection_filter else ("1", [])
    if has_fts and (terms or keys):
        expression = fts_expression(terms)
        key_expressions = ['"' + variant.replace('"', '""') + '"' for key in keys for variant in key_variants(key)]
        expression = " OR ".join(key_expressions) if keys else expression

        def shortlist(columns, limit):
            return conn.execute("""
            SELECT """ + columns + """
            FROM entries e
                JOIN entries_fts ON entries_fts.rowid = e.rowid
            WHERE 1=1 AND entries_fts MATCH ? AND e.knowledge_state IN (""" + states_sql + ") AND (" + clause + """ )
            ORDER BY bm25(entries_fts, 8.0, 6.0, 1.0, 10.0, 3.0, 5.0), e.id
            LIMIT ?
        """, [expression] + states + values + [limit])

        if keys:
            # FTS cannot spell every key: it keeps only "12" of #12, and the phrase
            # for DEMO-42 also matches "demo 42". Take the ranked rows that hold a
            # key themselves, so no other row crowds them out of the shortlist.
            rows, fetched, cursor = [], 0, shortlist("e.id, e.jira_key, e.title, e.summary, e.aliases", -1)
            for row in cursor:
                fetched += 1
                if matches_key(decode(row, ("aliases",)), keys):
                    rows.append(row)
                    if len(rows) > CANDIDATE_LIMIT:
                        break
            cursor.close()
            discarded_weak += fetched - len(rows)
        else:
            rows = shortlist("e.id", CANDIDATE_LIMIT + 1).fetchall()
            fetched = len(rows)
        fts_truncated = len(rows) > CANDIDATE_LIMIT
        fts_ranks = {row[0]: rank for rank, row in enumerate(rows[:CANDIDATE_LIMIT])}
        if trace:
            trace.counts.update(fts_rows_fetched=fetched, fts_shortlisted=len(fts_ranks))

    # Preserve all FTS exceptions without loading/scoring unrelated full texts.
    for row, probe in entry_candidate_rows(
        conn, query, keys, states, fts_ranks, has_fts, trace, selection_filter, anchors, anchor_project, max_edge_dt
    ):
        record = decode(row)
        if max_edge_dt is not None and not _edge_within_as_of(record, max_edge_dt):
            continue
        node_ref = "entry:" + record["id"]
        if trace and not probe:
            trace.counts["entries_scored"] += 1
        fields = record_fields(record)
        score, reasons = lexical(
            record,
            query,
            terms,
            keys,
            "entry",
            fields,
            conn=conn,
            anchors=anchors,
            anchor_project=anchor_project,
            max_edge_dt=max_edge_dt,
        )
        rank = fts_ranks.get(record["id"])
        # FTS rank and project proximity can rank evidence, but cannot turn an
        # absent substantive lexical anchor into evidence for the question.
        rejection = lexical_rejection(
            record, score, reasons, keys, subjects, symbols, matched_anchors=fields.get("matched_anchors", ())
        )
        if probe:
            # Explain only this excluded target against the executed shortlist.
            # Do not change candidates, rankings, or discarded_weak reporting.
            trace.direct(node_ref, rejection or "fts_not_shortlisted")
            continue
        if rejection:
            discarded_weak += int(rank is not None)
            if trace:
                trace.direct(node_ref, rejection)
            continue
        exact = any(
            reason in {"exact_id", "exact_jira_key", "exact_alias", "alias_phrase"}
            or reason.startswith("source_anchor:")
            for reason in reasons
        )
        if has_fts and rank is None and not exact:
            if trace:
                # This proves absence from the executed shortlist, not whether
                # a hypothetical unbounded FTS search would have matched it.
                trace.direct(node_ref, "fts_not_shortlisted")
            continue
        if rank is not None:
            score += 15 / (1 + rank / 8)
            reasons.append("weighted_fts")
        record["project_ids"] = [r[0] for r in conn.execute("SELECT project_id FROM entry_projects WHERE 1=1 AND entry_id = ? ORDER BY project_id", (record["id"],))]
        if project and project in record["project_ids"]:
            score += 18
            reasons.append("project_match")
        candidates_by_ref[node_ref] = {"record": record, "ref": node_ref, "score": score, "reasons": reasons, "fields": fields}
        if trace:
            trace.direct(node_ref, "candidate")

    if table_exists(conn, "entities"):
        from . import search_index
        identities = search_index.entity_ids(conn, query, terms, keys, anchors=anchors)
        if identities is not None and trace and trace.expected and trace.expected["ref"].startswith("entity:"):
            identities.add(trace.expected["ref"][len("entity:"):])
        for row in filtered_rows(conn, "entities", states, selection_filter=selection_filter, identities=identities):
            record = decode(row)
            if max_edge_dt is not None and not _edge_within_as_of(record, max_edge_dt):
                continue
            node_ref = "entity:" + record["id"]
            if trace:
                trace.counts["entities_scanned"] += 1
            fields = record_fields(record)
            score, reasons = lexical(
                record,
                query,
                terms,
                keys,
                "entity",
                fields,
                conn=conn,
                anchors=anchors,
                anchor_project=anchor_project,
                max_edge_dt=max_edge_dt,
            )
            rejection = lexical_rejection(
                record, score, reasons, keys, subjects, symbols, matched_anchors=fields["matched_anchors"]
            )
            if rejection:
                if trace:
                    trace.direct(node_ref, rejection)
                continue
            record.update(project_ids=entity_projects(conn, node_ref, record["kind"], states, max_edge_dt=max_edge_dt), work_state=None)
            reason = project_match_reason(conn, node_ref, record, states, project, max_edge_dt=max_edge_dt)
            if reason:
                score += 18
                reasons.append(reason)
            reasons.append("entity_lexical")
            candidates_by_ref[node_ref] = {"record": record, "ref": node_ref, "score": score, "reasons": reasons,
                                           "fields": fields, "concept_aliases": concept_alias_matches(record, query)}
            if trace:
                trace.direct(node_ref, "candidate")
    return candidates_by_ref, fts_truncated, "fts5" if has_fts else "scan", discarded_weak


def load_node(conn, node_ref, states, api, *, counts_only=False, max_edge_dt=None):
    family, _, identity = node_ref.partition(":")
    if family == "entry":
        record = api.entry_record(conn, identity, counts_only=counts_only)
    elif family == "entity" and table_exists(conn, "entities"):
        row = conn.execute("SELECT * FROM entities WHERE 1=1 AND id = ?", (identity,)).fetchone()
        record = decode(row) if row else None
        if record:
            measurements.restore(conn, family, record, counts_only=counts_only)
            record.update(project_ids=entity_projects(conn, node_ref, record["kind"], states, max_edge_dt=max_edge_dt), work_state=None)
    else:
        return None
    if not record or record["knowledge_state"] not in states:
        return None
    if max_edge_dt is not None and not _edge_within_as_of(record, max_edge_dt):
        return None
    return record


def load_record(conn, ref, states, api, *, counts_only=False, max_edge_dt=None):
    if ref.startswith("edge:"):
        record = api.graph.get(conn, "edge", ref[5:], api, history=False, counts_only=counts_only)
        record.update(title=record["kind"], summary=record["description"], work_state=None)
        if record["knowledge_state"] not in states:
            return None
        if max_edge_dt is not None and not _edge_within_as_of(record, max_edge_dt):
            return None
        return record
    return load_node(conn, ref, states, api, counts_only=counts_only, max_edge_dt=max_edge_dt)


def _parse_utc_ts(ts):
    if ts is None:
        return None
    if isinstance(ts, datetime):
        return ts.astimezone(timezone.utc) if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)
    try:
        dt = datetime.fromisoformat(str(ts).strip().replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _edge_within_as_of(row, max_edge_dt):
    if max_edge_dt is None:
        return True
    cdt = _parse_utc_ts(row["created_at"])
    udt = _parse_utc_ts(row["updated_at"])
    return cdt is not None and udt is not None and cdt <= max_edge_dt and udt <= max_edge_dt


def _edge_matches_filter(conn, edge_id, selection_filter, max_edge_dt):
    if not table_exists(conn, "graph_edges"):
        return False
    row = conn.execute(
        "SELECT created_at, updated_at, from_ref, to_ref FROM graph_edges WHERE id = ?",
        (edge_id,),
    ).fetchone()
    if row is None or not _edge_within_as_of(row, max_edge_dt):
        return False
    if selection_filter:
        for ep in (row["from_ref"], row["to_ref"]):
            if not isinstance(ep, str):
                return False
            if ep.startswith(("entry:", "entity:")):
                if not selection_filter.matches_ref(conn, ep):
                    return False
            elif ep.startswith("project:"):
                continue
            else:
                return False
    return True


def graph_candidates(conn, direct, states, api, keys=(), trace=None, selection_filter=None, *, max_edge_updated_at=None):
    result, edges, truncated = {}, {}, False
    if not table_exists(conn, "graph_edges"):
        return result, edges, truncated
    max_edge_dt = _parse_utc_ts(max_edge_updated_at) if max_edge_updated_at is not None else None
    if max_edge_updated_at is not None and max_edge_dt is None:
        return result, edges, truncated
    states_sql = ",".join("?" for _ in states)
    for anchor in itertools.islice((item for item in direct if not item["ref"].startswith("edge:")), 3):
        if trace:
            trace.counts["graph_seeds"] += 1
        seed_record = anchor.get("record")
        enforce_seed_keys = bool(keys and (seed_record is None or matches_key(seed_record, keys)))
        if max_edge_dt is None:
            links = conn.execute(
                "SELECT * FROM graph_edges WHERE 1=1 AND (from_ref = ? OR to_ref = ?) "
                "AND knowledge_state IN (" + states_sql + ") AND kind <> 'belongs_to_project' ORDER BY id LIMIT 101",
                [anchor["ref"], anchor["ref"]] + states,
            ).fetchall()
            truncated = truncated or len(links) > 100
        else:
            max_dt = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc)
            padded = min(max_dt, max_edge_dt + timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            cursor = conn.execute(
                "SELECT * FROM graph_edges WHERE 1=1 AND (from_ref = ? OR to_ref = ?) "
                "AND knowledge_state IN (" + states_sql + ") AND kind <> 'belongs_to_project' "
                "AND (julianday(created_at) IS NULL OR julianday(created_at) <= julianday(?)) "
                "AND (julianday(updated_at) IS NULL OR julianday(updated_at) <= julianday(?)) ORDER BY id",
                [anchor["ref"], anchor["ref"]] + states + [padded, padded],
            )
            links = []
            for row in cursor:
                if not _edge_within_as_of(row, max_edge_dt):
                    continue
                links.append(row)
                if len(links) > 100:
                    truncated = True
                    break
        if trace:
            trace.counts["graph_links_fetched"] += len(links)
        for row in links[:100]:
            neighbor = row["to_ref"] if row["from_ref"] == anchor["ref"] else row["from_ref"]
            if trace:
                trace.counts["graph_links_examined"] += 1
            if not json.loads(row["sources"]):
                if trace:
                    trace.graph(neighbor, "unbacked_edge")
                continue
            if neighbor == anchor["ref"]:
                if trace:
                    trace.graph(neighbor, "self_link")
                continue
            if selection_filter and not selection_filter.matches_ref(conn, neighbor):
                if trace:
                    trace.graph(neighbor, "filtered_where")
                continue
            record = load_node(conn, neighbor, states, api, counts_only=True, max_edge_dt=max_edge_dt)
            if record is None or (enforce_seed_keys and not matches_key(record, keys)):
                if trace:
                    trace.graph(neighbor, "node_unavailable" if record is None else "jira_guard")
                continue
            if trace:
                trace.graph(neighbor, "candidate")
            reason = "graph:" + row["kind"] + ":" + anchor["ref"]
            score = min(70, anchor["score"] * 0.45)
            candidate = result.get(neighbor)
            if candidate is None:
                result[neighbor] = {"record": record, "ref": neighbor, "score": score, "reasons": [reason]}
            else:
                candidate["score"] = max(score, candidate["score"])
                candidate["reasons"].append(reason)
            witness = {"id": row["id"], "updated_at": row["updated_at"], "sources": json.loads(row["sources"])}
            measurements.restore(conn, "edge", witness, counts_only=True)
            evidence = witness["sources"]
            edge_record = {key: row[key] for key in ("from_ref", "to_ref", "kind", "knowledge_state", "verified_at")}
            edge_record.update(id="edge:" + row["id"], origin="explicit", description=row["description"][:500],
                               description_is_excerpt=len(row["description"]) > 500,
                               sources=compact.source_headers(evidence), source_count=len(evidence), sources_omitted=max(0, len(evidence) - 2))
            edges[edge_record["id"]] = edge_record
    return result, edges, truncated


def rank(items):
    return sorted(items, key=lambda item: (-item["score"], item["ref"]))


def concept_ambiguity(direct):
    """Describe competing recorded meanings before --limit or budget truncation."""
    by_alias = {}
    for item in direct:
        for alias in item.get("concept_aliases", []):
            by_alias.setdefault(alias, set()).add(item["ref"])
    shared = {alias: refs for alias, refs in by_alias.items() if len(refs) > 1}
    if not shared:
        return None
    refs = set().union(*shared.values())
    matches = [item for item in direct if item["ref"] in refs]
    candidates = []
    for item in matches[:16]:
        record = item["record"]
        projects = record["project_ids"]
        candidate = {"ref": item["ref"], "title": record["title"][:200],
                     "project_ids": projects[:8], "knowledge_state": record["knowledge_state"]}
        if len(record["title"]) > 200:
            candidate["title_truncated"] = True
        if len(projects) > 8:
            candidate["project_ids_omitted"] = len(projects) - 8
        candidates.append(candidate)
    aliases = sorted(shared)
    return {"detected": True, "matched_aliases": [alias[:200] for alias in aliases[:8]],
            "aliases_truncated": len(aliases) > 8 or any(len(alias) > 200 for alias in aliases[:8]),
            "concept_count": len(matches), "candidates": candidates,
            "omitted_candidates": max(0, len(matches) - len(candidates)),
            "note": "Several recorded concepts share the queried alias. Project context ranks scopes; it does not establish a single meaning."}


def other_formulations(args, api, query):
    """Extra wordings of the same question given with --also; repeats of the query are dropped."""
    values = getattr(args, "also", None) or []
    if len(values) > ALSO_LIMIT:
        raise api.MemoryError("At most %d --also formulations are allowed" % ALSO_LIMIT)
    result, seen = [], {normalize(query).strip()}
    for value in values:
        text = api.string(value, "also").strip()
        if len(text) > 2000:
            raise api.MemoryError("An --also formulation must be at most 2000 characters")
        if normalize(text) not in seen:
            seen.add(normalize(text))
            result.append(text)
    return result


def evidence_order(direct, ranked):
    """Order the selected lexical cards by words and meaning together.

    Reciprocal rank fusion of the lexical order with the semantic ranking. The
    set of cards is unchanged: meaning only moves a card the words already found.
    """
    nearest = {item["ref"]: index + 1 for index, item in enumerate(ranked)}
    place = {item["ref"]: index + 1 for index, item in enumerate(direct)}

    def fused(item):
        near = nearest.get(item["ref"])
        return 1 / (RRF_K + place[item["ref"]]) + (1 / (RRF_K + near) if near else 0)

    for item in direct:
        if item["ref"] in nearest:
            item["reasons"].append("semantic_rank:%d" % nearest[item["ref"]])
    return sorted(direct, key=lambda item: (-fused(item), place[item["ref"]]))


def formulation_matches(conn, text, states, project, api, options, *, history=None):
    """Confident lexical matches of another formulation of the question, best first."""
    terms, _, keys = _routed_terms(conn, text, history=history)
    anchor_project = options.get("anchor_project")
    max_edge_dt = options.get("max_edge_dt")
    anchors = source_anchors.query_anchors(conn, text, project=anchor_project, max_edge_dt=max_edge_dt)
    by_ref, _, backend, _ = candidates(conn, text, terms, keys, states, project, api, None, **options)
    direct, _, _, _ = coverage_gate(
        conn, rank(by_ref.values()), terms, keys, states, backend == "fts5", anchors=anchors, history=history
    )
    return direct[:FORMULATION_MATCHES]


def fused_leads(conn, sources, shown, limit, states, *, max_edge_dt=None):
    """Unverified leads from several ranked lists; a card that several lists agree on rises.

    sources: (label, weight, items). Cards already shown as results are skipped
    after fusion, so a result does not change the order of the rest.
    """
    from . import semantic_index
    score, found, meaning, words = {}, {}, {}, {}
    for label, weight, rows in sources:
        for index, item in enumerate(rows):
            ref = item["ref"]
            score[ref] = score.get(ref, 0.0) + weight / (RRF_K + index + 1)
            found.setdefault(ref, []).append(label)
            (meaning if label == "meaning" else words).setdefault(ref, item)
    views = []
    for ref in sorted((ref for ref in score if ref not in shown), key=lambda ref: (-score[ref], ref))[:limit]:
        near = meaning.get(ref)
        if near:
            views.append(
                semantic_index.view(
                    conn,
                    ref,
                    near["record"],
                    found[ref],
                    states,
                    near["score"],
                    near["start"],
                    near["question"],
                    end=near.get("end"),
                    max_edge_dt=max_edge_dt,
                )
            )
        else:
            views.append(semantic_index.view(conn, ref, words[ref]["record"], found[ref], states, max_edge_dt=max_edge_dt))
    return views


def recall(conn, args, api, *, bounded=True, additional_matches=None):
    response, _ = recall_with_terms(conn, args, api, bounded=bounded, additional_matches=additional_matches)
    return response


def _task_checkpoints(conn, item, record, project, checked_project):
    """Only a direct task lookup or scoped checkpoint hit identifies whose current decisions to show."""
    if (record.get("kind") != "task" or not item["ref"].startswith("entry:")
            or not {"exact_id", "exact_jira_key", "checkpoint"}.intersection(item["reasons"])):
        return None
    # Project is a ranking boost for ordinary recall. For a checkpoint it is
    # a strict scope, including when a task belongs to more than one project.
    if checked_project and project and checked_project != project:
        return None
    projects = record["project_ids"]
    scope = checked_project or project or (projects[0] if len(projects) == 1 else None)
    if not scope or scope not in projects:
        return None
    from . import checkpoints
    preview = checkpoints.preview(conn, record["id"], scope, preferred=item.get("checkpoint_id"))
    if preview and "checkpoint" in item["reasons"]:
        for match in ("exact", "approximate"):
            if "checkpoint_condition_" + match in item["reasons"]:
                preview["condition_match"] = match
    return preview


def _prefer_exact_conditions(items):
    """Keep actual inputs ahead of similar prose, including after semantic reranking."""
    preferred = EXACT_QUERY_ROUTES | {"checkpoint_condition_exact"}

    def priority(item):
        if not preferred.isdisjoint(item["reasons"]):
            return 0
        return 1 if "checkpoint_condition_punctuation" in item["reasons"] else 2

    if any("checkpoint_condition_exact" in item["reasons"] or "checkpoint_condition_punctuation" in item["reasons"]
           for item in items):
        items.sort(key=priority)


def _condition_pairs(question):
    """Preserve values like decimal(18,2), batch[0] and 2,000 verbatim."""
    wrappers = {"(": ")", "[": "]", "{": "}", '"': '"', "'": "'", "`": "`"}
    # A comma or semicolon separates two assignments only when a key follows.
    # A value ends at whitespace or the next assignment, never at punctuation
    # inside it. Remove a matching wrapper only if it opened before the key.
    markers = list(re.finditer(r"""(?:^|\s|[,;]\s*)([(\[{"'`]?)([\w.-]+)\s*=\s*""", question))
    pairs = []
    for i, marker in enumerate(markers):
        opener, key = marker.groups()
        stop = markers[i + 1].start() if i + 1 < len(markers) else len(question)
        tokens = question[marker.end():stop].split(maxsplit=1)
        value = tokens[0] if tokens else ""
        if opener and value.endswith(wrappers[opener]):
            value = value[:-1]
        pairs.append((key, value))
    return pairs, bool(pairs) and len(pairs) == question.count("=") and all(v for _, v in pairs)


def _checkpoint_matches(conn, query, question_text, terms, keys, states, project, anchor_project, api):
    """Match tasks through their current scoped topic checkpoints (never historical snapshots)."""
    if project and anchor_project and project != anchor_project:
        return
    if not table_exists(conn, "metadata"):
        return
    from . import checkpoints, search_index
    scope_project = anchor_project or project
    cp_terms = [normalize(term) for term in terms if len(term) > 1]
    measured = measurements.MeasurementQuery(question_text)
    conditions, complete = _condition_pairs(question_text)
    if conditions:
        # A structured match shares at least one key. Even one-letter keys
        # and stop words have prefixes, while punctuation-only keys may not.
        words = [WORDS.search(normalize(key)) for key, _ in conditions]
        probes = {word.group() for word in words} if all(words) else set()
    else:
        probes = measured.lookup_terms().union(cp_terms)
        for term in cp_terms:
            probes.update(search_prefixes(term))
        if not probes:
            return
    gate, patterns = search_index.annotation_gate(conn, probes) if probes else ("", [])
    subjects, symbols = technical_subjects(query), short_subjects(query)
    anchors = source_anchors.query_anchors(conn, query, project=anchor_project)
    best_by_ref = {}
    records = {}
    for proj, task_id, point in checkpoints.current_points(conn, scope_project, gate=gate, patterns=patterns):
        recorded = point.get("conditions", {})
        if conditions and not any(key in recorded for key, _ in conditions):
            continue
        ref = "entry:" + task_id
        if ref not in records:
            records[ref] = load_record(conn, ref, states, api)
        record = records[ref]
        if record is None or record.get("kind") != "task" or proj not in record.get("project_ids", ()):
            continue
        if not scope_project and len(record["project_ids"]) != 1:
            continue
        matched_anchors = source_anchors.record_matches(conn, "entry", record, anchors, project=anchor_project) if anchors else []
        if not satisfies_keys(record, keys, matched_anchors):
            continue
        cp_norm = normalize(" ".join(checkpoints.search_fields(point)))
        cp_stems = word_stems([cp_norm])
        term_hits = {t for t in cp_terms if matches_term(t, cp_norm) or (term_stem(t) and term_stem(t) in cp_stems)}
        rows = [row for src in (point.get("sources") or ()) if isinstance(src, dict)
                for row in (src.get("measurements") or ()) if isinstance(row, dict)]
        lexical_m = (" ".join(measurements.lexical_text(row[f], measured.unit_words)
                              for row in rows for f in measurements.NARRATIVE_FIELDS if isinstance(row.get(f), str))
                     if measured.words and rows else "")
        units = {row["unit"].strip() for row in rows if isinstance(row.get("unit"), str)}
        measurement_hits = set(measured.word_hits(lexical_m, units)) if rows else set()
        exact_units = set()
        for row in rows:
            if all(isinstance(row.get(f), str) for f in measurements.FIELDS):
                nums, sp_units = measured.quantity_hits(row)
                measurement_hits.update(nums)
                exact_units.update(sp_units)
        if measured.numbers and not measured.has_quantity_hit(measurement_hits):
            if any(unit for _, unit in measured.numbers) and "=" not in question_text:
                continue
            measurement_hits.clear()
            exact_units.clear()
        matched = term_hits | measurement_hits
        exact = complete and all(recorded.get(k) == v for k, v in conditions)
        # A sentence may end in workers=2? The literal value wins if it
        # exists. Otherwise keep this near match ahead of unrelated inputs.
        near = complete and not exact and all(
            recorded.get(k) in (v, v.rstrip("?!.,;:…")) for k, v in conditions)
        if exact or near:
            matched.update(k + "=" + recorded[k] for k, _ in conditions)
        if not matched:
            continue
        if not (exact or near) and cp_terms and not (measured.numbers and measurement_hits):
            rec_fields = record_fields(record)
            combined_hits = set(term_hits) | {t for t in cp_terms if term_points(t, rec_fields)}
            min_terms = 2 if len(cp_terms) >= 3 else 1
            if len(combined_hits) < min_terms or (len(combined_hits) / len(cp_terms)) < COVERAGE_THRESHOLD:
                continue
        written_units = measured.matched_quantity_units(measurement_hits) if rows else ()
        annotated = dict(record, summary=" ".join((record["summary"], cp_norm, *units, *measurement_hits, *written_units, *exact_units)))
        if not (exact or near) and not (keys and matches_key(record, keys)) and (
            not matches_subject(annotated, subjects, matched_anchors=matched_anchors)
            or not matches_short_subjects(annotated, symbols, matched_anchors=matched_anchors)
        ):
            continue
        score = 2 * len(matched) + 28 * len(matched) / max(len(terms), len(cp_terms), len(matched))
        reasons = ["checkpoint"]
        if conditions:
            reasons.append("checkpoint_condition_exact" if exact else "checkpoint_condition_approximate")
            if near:
                reasons.append("checkpoint_condition_punctuation")
        if measurement_hits:
            reasons.append("measurement")
        for hit in matched_anchors:
            score += 35
            reasons.append("source_anchor:" + hit[:64])
        if exact_units and terms:
            score += 0.5 * len(exact_units) / len(terms)
        p_reason = project_match_reason(conn, ref, record, states, project)
        if p_reason:
            score += 18
            reasons.append(p_reason)
        prev = best_by_ref.get(ref)
        if prev is None or (exact, near, score, point["created_at"]) > (
                "checkpoint_condition_exact" in prev["reasons"], "checkpoint_condition_punctuation" in prev["reasons"],
                prev["score"], prev["checkpoint_time"]):
            best_by_ref[ref] = {"ref": ref, "record": record, "score": score, "reasons": reasons,
                                "checkpoint_id": point["id"], "checkpoint_time": point["created_at"]}
    for item in best_by_ref.values():
        del item["checkpoint_time"]
        yield item


def recall_with_terms(conn, args, api, *, bounded=True, additional_matches=None, planning_matches=None):
    """Return the response and the measurement query with issue routing keys removed."""
    # CLI callers already own a read transaction. Direct API callers need the
    # same snapshot across routing, payload lookup, and graph expansion. Never
    # commit or roll back a transaction owned by the caller.
    options = dict(bounded=bounded, additional_matches=additional_matches, planning_matches=planning_matches)
    if conn.in_transaction:
        return _recall(conn, args, api, **options)
    with api.transaction(conn, write=False):
        return _recall(conn, args, api, **options)


def _recall(conn, args, api, *, bounded=True, additional_matches=None, planning_matches=None):
    query = api.string(args.query, "query").strip()
    if len(query) > 2000:
        raise api.MemoryError("Recall query must be at most 2000 characters")
    if not 1 <= args.limit <= 200:
        raise api.MemoryError("Recall limit must be between 1 and 200")
    if not 2000 <= args.max_chars <= 100000:
        raise api.MemoryError("max_chars must be between 2000 and 100000")
    project = getattr(args, "project", None)
    if project:
        api.require_project(conn, project)
    states = ["confirmed"]
    if getattr(args, "include_hypotheses", False):
        states.append("hypothesis")
    if getattr(args, "include_superseded", False):
        states.append("superseded")
    expected_ref = getattr(args, "expect", None)
    trace = RecallTrace(conn, expected_ref, states, api) if getattr(args, "explain", False) or expected_ref is not None else None
    from . import query_filters
    selection_filter = query_filters.parse(getattr(args, "where", None), api)
    if selection_filter:
        selection_filter.prepare(conn)
        if trace and trace.expected and trace.expected["direct_stage"] == "not_evaluated":
            if not selection_filter.matches_ref(conn, trace.expected["ref"]):
                trace.expected["direct_stage"] = "filtered_where"
    from . import read_order, semantic_index
    endpoint = getattr(args, "read_order", None)
    model = getattr(args, "rerank_model", None)
    if model is not None and endpoint is None:
        raise api.MemoryError("--rerank-model requires --read-order")
    passages = None
    if endpoint is not None:
        if getattr(args, "no_semantic", False):
            raise api.MemoryError("--read-order requires semantic recall; remove --no-semantic")
        endpoint = semantic_index.check_endpoint(endpoint, api)
        model = api.string(model, "rerank_model") if model is not None else read_order.DEFAULT_MODEL
        passages = {}
    also = other_formulations(args, api, query)
    max_edge_updated_at = getattr(args, "max_edge_updated_at", None)
    if max_edge_updated_at is not None:
        max_edge_dt = _parse_utc_ts(max_edge_updated_at) or datetime(1, 1, 1, tzinfo=timezone.utc)
    else:
        max_edge_dt = None
    history = functools.partial(_historical_rows, conn, max_edge_dt, selection_filter) if max_edge_dt else None
    terms, question_text, keys = _routed_terms(conn, query, history=history)
    observation_query = measurements.MeasurementQuery(question_text) if additional_matches is not None else None
    anchor_project = getattr(args, "checked_project", None)
    anchors = source_anchors.query_anchors(conn, query, project=anchor_project, max_edge_dt=max_edge_dt)
    options = {"selection_filter": selection_filter} if selection_filter else {}
    cand_options = dict(options)
    if max_edge_dt is not None:
        cand_options["max_edge_dt"] = max_edge_dt
    if anchor_project is not None:
        cand_options["anchor_project"] = anchor_project
    direct_by_ref, fts_truncated, backend, discarded_weak = candidates(
        conn, query, terms, keys, states, project, api, trace, **cand_options
    )
    extra_streams = []
    if max_edge_dt is None:
        extra_streams.append(_checkpoint_matches(conn, query, question_text, terms, keys, states, project, anchor_project, api))
    if additional_matches is not None:
        extra_streams.append(additional_matches(conn, query, observation_query.terms, keys, states, project, api,
                                                decision_terms=terms, measured=observation_query))
    for stream in extra_streams:
        for item in stream:
            ref = item["ref"]
            if selection_filter or max_edge_updated_at is not None:
                if ref.startswith("edge:"):
                    if not _edge_matches_filter(conn, ref[5:], selection_filter, max_edge_dt):
                        continue
                elif ref.startswith(("entry:", "entity:")):
                    if selection_filter and not selection_filter.matches_ref(conn, ref):
                        continue
                    if max_edge_dt is not None and item.get("record") is not None and not _edge_within_as_of(item["record"], max_edge_dt):
                        continue
                elif selection_filter:
                    continue
            existing = direct_by_ref.get(ref)
            if existing is None:
                if item.get("record") is None:
                    loaded = load_record(conn, ref, states, api, counts_only=True, max_edge_dt=max_edge_dt)
                    if loaded is None:
                        continue
                    item = dict(item, record=loaded)
                direct_by_ref[ref] = item
            else:
                if "checkpoint_id" in item:
                    existing["checkpoint_id"] = item["checkpoint_id"]
                existing["score"] = max(existing["score"], item["score"])
                existing["reasons"].extend(reason for reason in item["reasons"] if reason not in existing["reasons"])
    # Weak cards never seed the graph and never count as candidates or answers.
    direct, weak, absent_terms, coverage_rule = coverage_gate(
        conn, rank(direct_by_ref.values()), terms, keys, states, backend == "fts5", trace, anchors=anchors, history=history
    )
    _prefer_exact_conditions(direct)
    # Meaning orders what the words found and proposes unverified leads. It is not
    # consulted when the query names a record exactly, is an opaque anchor, or is only an issue key.
    exact_query = (
        any(reason in EXACT_QUERY_ROUTES for item in direct[:args.limit] for reason in item["reasons"])
        or (not terms and not keys and bool(anchors))
    )
    # Brief can use this ranked list after selecting the diff and graph cards.
    # Keep it out of the response and never use these matches as graph seeds.
    if planning_matches is not None and not (exact_query or keys):
        labels = {normalize(a["label"]) for a in anchors}
        if all(source_anchors.SYMBOL_RE.fullmatch(label) and
               label.rpartition(".")[2] not in source_anchors.FILE_EXTENSIONS for label in labels):
            planning_matches.extend((item, coverage_rule) for item in weak
                                    if item["ref"].startswith("entry:")
                                    and labels.issubset(map(normalize, item["matched_terms"])))
    # A bare issue key or a short lookup with one is scoped to that issue; a
    # question that merely mentions a key still gets leads beyond its cards.
    wants_leads = not exact_query and (not keys or len(terms) >= EVIDENCE_MIN_TERMS)
    wants_order = bool(direct) and not exact_query and len(terms) >= EVIDENCE_MIN_TERMS
    allow_network_io = getattr(args, "allow_network_io", True)
    query_vectors_cache = getattr(args, "query_vectors_cache", None)
    ranked = semantic_info = None
    if (wants_leads or wants_order) and not getattr(args, "no_semantic", False):
        ranked, semantic_info = semantic_index.rank(
            conn, [query] + also, states, selection_filter, api,
            passages=passages, query_vectors_cache=query_vectors_cache,
            allow_network_io=allow_network_io, max_edge_dt=max_edge_dt,
        )
    reordered = bool(ranked) and wants_order
    graph_options = dict(options, max_edge_updated_at=max_edge_updated_at) if max_edge_updated_at is not None else options
    graph_by_ref, edges_by_id, graph_truncated = graph_candidates(conn, direct, states, api, keys, trace, **graph_options)
    # Reserve at most two places for connected evidence; keep exact/lexical hits first.
    graph_only = rank(item for node_ref, item in graph_by_ref.items() if node_ref not in {x["ref"] for x in direct[:args.limit]})
    protected = sum(
        any(
            reason in {"exact_id", "exact_jira_key", "exact_alias", "exact_concept_alias",
                          "checkpoint_condition_exact", "checkpoint_condition_punctuation"}
            or reason.startswith("source_anchor:")
            for reason in item["reasons"]
        )
        for item in direct[:args.limit]
    )
    # A related card is useful only together with its lexical seed and the
    # connecting evidence. Reserving a slot must not evict that same seed.
    additions = []
    for count in range(min(2, max(0, args.limit - max(1, protected))), 0, -1):
        seeds = {item["ref"] for item in direct[:args.limit - count]}
        eligible = [item for item in graph_only if any(
            (edge["from_ref"] == item["ref"] and edge["to_ref"] in seeds) or
            (edge["to_ref"] == item["ref"] and edge["from_ref"] in seeds)
            for edge in edges_by_id.values())]
        if len(eligible) >= count:
            additions = eligible[:count]
            break
    selected_direct = direct[:args.limit - len(additions)]
    if reordered:
        selected_direct = evidence_order(selected_direct, ranked)
        _prefer_exact_conditions(selected_direct)
    chosen = selected_direct + additions
    if trace:
        trace.selection(direct, graph_by_ref, chosen, fts_truncated, graph_truncated)
    selected = {item["ref"] for item in chosen}
    results = []
    asks_current = bool(CURRENT.search(query))
    authored_leads = {}
    freshness_store = freshness.load_store(conn, max_updated_at=max_edge_dt)
    for item in chosen:
        record = item.get("record")
        if record is None:
            record = load_record(conn, item["ref"], states, api, counts_only=True, max_edge_dt=max_edge_dt)
        elif item["ref"] in direct_by_ref:
            measurements.restore(conn, item["ref"].partition(":")[0], record, counts_only=True)
        # Live topic heads cannot be used to reconstruct a historical answer.
        preview = _task_checkpoints(conn, item, record, project, anchor_project) if max_edge_dt is None else None
        output = compact.card(record, item["ref"], summary_chars=1100, checkpoints=preview)
        lead = compact.authored_lead(record.get("summary") or "")
        if lead and len(lead) <= 1100:
            authored_leads[item["ref"]] = lead
        reasons = list(item["reasons"])
        if item["ref"] in graph_by_ref:
            reasons.extend(reason for reason in graph_by_ref[item["ref"]]["reasons"] if reason not in reasons)
        f_pids = freshness.freshness_project_ids(conn, item["ref"], record, max_edge_dt=max_edge_dt)
        ev = freshness.evaluate_record(
            record, item["ref"], freshness_store,
            as_of=max_edge_dt.date() if max_edge_dt is not None else None,
            project_ids=f_pids,
        )
        rechecks = []
        if asks_current:
            rechecks.append("Question asks about current status; recorded evidence must be checked against its authoritative source.")
        is_artifact = item["ref"].startswith("entity:") and record.get("kind") == "artifact"
        if not record.get("verified_at") and not is_artifact:
            rechecks.append("No verified_at is recorded.")
        if ev["needs_recheck"] and ev["recheck_reason"] and ev["recheck_reason"] not in rechecks:
            rechecks.append(ev["recheck_reason"])
        output.update(match_reasons=reasons, retrieval_score=round(item["score"], 3),
                      needs_recheck=bool(rechecks), recheck_reasons=rechecks,
                      freshness=freshness.compact_card_view(ev))
        results.append(output)
    response = {
        "query": query[:500], "query_is_excerpt": len(query) > 500, "project": project, "results": results,
        "edges": [edge for edge in edges_by_id.values() if edge["from_ref"] in selected and edge["to_ref"] in selected],
        "no_match": not bool(results), "candidate_count": len({item["ref"] for item in direct} | set(graph_by_ref)),
        "truncated": fts_truncated or graph_truncated,
        "selection": {"method": "weighted_lexical_then_explicit_1hop",
                      "search_backend": backend, "terms": [term[:64] for term in terms[:16]], "jira_keys": keys[:20],
                      "knowledge_states": states, "project_mode": "boost", "graph_depth": 1,
                      "result_limit": args.limit},
    }
    ambiguity = concept_ambiguity(direct)
    if selection_filter:
        response["selection"]["filter_applied"] = True
    if ambiguity:
        response["ambiguity"] = ambiguity
    if len(terms) > 16 or len(keys) > 20:
        response["selection"].update(terms_omitted=max(0, len(terms) - 16), jira_keys_omitted=max(0, len(keys) - 20))
    if fts_truncated or graph_truncated:
        response["selection"].update(fts_candidate_limit=CANDIDATE_LIMIT, fts_candidates_truncated=fts_truncated,
                                      graph_links_per_seed=100, graph_candidates_truncated=graph_truncated)
    if asks_current:
        response["selection"]["current_status_requested"] = True
    if discarded_weak:
        response["selection"]["discarded_weak_matches"] = discarded_weak
    if keys:
        response["selection"]["jira_mode"] = "required_whole_key"
    response["selection"]["stemming"] = stemming.VERSION
    if coverage_rule is not None:
        response["selection"]["coverage_gate"] = {**coverage_rule, "below_threshold": len(weak)}
    if absent_terms:
        response["selection"]["absent_terms"] = [term[:64] for term in absent_terms[:8]]
    # Unverified leads: nearest by meaning, and what the other formulations match by words.
    # Never for an issue key or an exact route, and never mixed into results.
    leads = []
    if wants_leads:
        sources = [("meaning", MEANING_WEIGHT, ranked)] if ranked else []
        for index, text in enumerate(also, 1):
            matches = formulation_matches(conn, text, states, project, api, cand_options, history=history)
            sources.append(("also:%d" % index, 1.0, matches))
        leads = fused_leads(conn, sources, selected, CANDIDATES, states, max_edge_dt=max_edge_dt)
    if semantic_info is not None:
        semantic_info["candidates"] = sum("meaning" in lead["found_by"] for lead in leads)
        response["selection"]["semantic"] = semantic_info
    if reordered and results:
        response["selection"]["order"] = "words_and_meaning"
    if also:
        response["selection"]["formulations"] = 1 + len(also)
    if not results:
        response["coverage_note"] = "No indexed record found; this does not prove that the work never happened."
        response["selection"]["abstention_reason"] = "no_matching_issue_key" if keys else "no_meaningful_lexical_anchor"
        if weak:
            response["selection"]["abstention_reason"] = "below_coverage_threshold"
            shown = {lead["ref"] for lead in leads}
            views = [weak_view(item, coverage_rule) for item in rank(weak) if item["ref"] not in shown][:3]
            if views:
                response["weak_candidates"] = views
                response["weak_candidates_note"] = ("Weak lexical matches below the coverage threshold. They are not answers; "
                                                    "read one only to confirm that nothing relevant is recorded.")
    if leads:
        response["candidates"] = leads
        response["candidates_note"] = CANDIDATES_NOTE
    if endpoint is not None:
        if not wants_leads:
            info = {"status": "protected_lookup"}
        elif not ranked:
            info = {"status": "no_indexed_candidates" if semantic_info and semantic_info["status"] == "ok"
                    else "semantic_unavailable"}
        elif not allow_network_io:
            info = {"status": "semantic_unavailable", "reason": "network I/O is disabled inside write transactions"}
        else:
            visible = compact.fit_response(response, args.max_chars, authored_leads)
            order, info = read_order.suggest(query, visible, ranked, passages, endpoint, model, args.limit)
            if order:
                response["read_order"] = order
        response["selection"]["read_order"] = info
    if not bounded:
        # In-process composition applies its own single output budget. Selection,
        # guards and excerpts are exactly the same as for standalone recall.
        return response, observation_query
    response = (fit_explained_response(response, args.max_chars, trace, authored_leads) if trace
                else compact.fit_response(response, args.max_chars, authored_leads))
    return response, observation_query
