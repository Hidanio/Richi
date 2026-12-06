# Semantic evidence

English | [Русский](SEMANTIC.ru.md)

Lexical recall finds words and their Russian/English word forms. It cannot find
a card that answers the question in other words or in the other language. The
optional semantic index compares meaning instead. It does two things:

- it orders the cards that the words found, so the one closest in meaning comes first;
- it proposes **candidates**: cards the words did not find. They are similar by
  meaning and **not verified answers**.

## Opting in

In the top-right corner of the knowledge map, open **Настройки** (the gear) to inspect the two optional
indexes for the workspace shown in the header. The exact-search index speeds up
lookups and filters without a model. Ordinary text search works before either
index is built. In a map opened for editing, choose **Построить индекс** (Build index). Normal Richi writes maintain the exact-search keys automatically. For semantic search, enter the local endpoint, model ID and input format. Choose **Обновить индекс** (Update index) after editing cards or questions. Changing the server, model or format offers a full rebuild.

```sh
richi search-index status
richi search-index build
```

The map links to an offline setup guide with terminal commands scoped to its
own store. A build continues if you close the browser tab. Stopping or reloading
the map interrupts an active build. Reopen settings to check the status and retry.
The semantic status reports how
many cards have current vectors. It describes stored data even if the local
model server is stopped.

The index is off until a workspace builds it explicitly. It needs a local
OpenAI-compatible embeddings endpoint, such as LM Studio, Ollama or a llama.cpp
server, with an embedding model loaded.

Download an embedding model in your local server, load it, and start its API.
Replace the example URL and model identifier below with the values shown by
the server. Keep it running during indexing and semantic queries.

```sh
richi semantic-index build --endpoint http://127.0.0.1:1234/v1 --model text-embedding-bge-m3
richi semantic-index status
```

- Only loopback endpoints (`127.0.0.1`, `::1`, `localhost`) are accepted; card
  text never leaves the machine.
- The first build records the endpoint, model and prompt template in the index.
  Later `semantic-index build` calls without arguments embed only new and
  changed cards and new questions.
- `--template` selects the query/document format a model expects: `plain`
  (bge-m3 and most models), `gemma` (EmbeddingGemma), `nomic`, `qwen3`.
- Changing the model or template needs `--rebuild`. `semantic-index drop`
  removes the vectors and settings. Knowledge and history are never changed.

Writes never call the endpoint. An edited card keeps its old vectors only until
the next build, and recall never uses vectors whose card text has changed:
`status` and `selection.semantic.not_indexed` show such cards. Run
`semantic-index build` after a batch of writes.

To remove the vectors and settings from this workspace:

```sh
richi semantic-index drop
```

## Fragments

A card is embedded as overlapping fragments of 1500 characters of its summary,
each together with the card title. One vector for a whole long card blurs its
details and attracts unrelated questions. With fragments, a detail deep in a
long card can be found, and the candidate shows where it is.

- A card is as similar to the question as its best fragment and appears among
  the candidates once, reporting exact character boundaries in `fragment_start`
  and `fragment_end`.
- Titles and summaries are embedded. Aliases and tags are not: lexical recall
  already matches them exactly.
- `status` reports `fragments`, the number of stored vectors. On about 300 real
  cards with bge-m3 there were about 1200 fragments and the build took about
  two minutes; the question itself needs one request to the endpoint.
- An index built by an earlier version (one vector per card) is ignored:
  `status` reports `unsupported` and `selection.semantic` says why. Run
  `richi semantic-index build --rebuild`; the recorded endpoint and model are reused.

<a id="вопросы-к-карточке"></a>

## Questions a card answers

A later question matches another question more precisely than it matches a piece
of text. So a card can carry the questions it answers, written by whoever
recorded it:

```sh
richi semantic-index questions --json questions.json
richi semantic-index build
richi semantic-index questions --ref entry:decision:payment-retries
```

```json
[
  {
    "ref": "entry:decision:payment-retries",
    "questions": [
      "Почему покупателя списали дважды?",
      "Why was a customer charged twice?",
      "Сколько раз повторяем создание платежа?",
      "How many times do we retry creating a payment?"
    ]
  }
]
```

- Write two or three questions per card, each in Russian and in English: what a
  colleague who has not read the card would ask about its most important facts.
  One question asks about one concrete fact. Use your own words; some questions
  should describe things by their role instead of the card's own terms.
- `questions --json` replaces all questions of each listed card; an empty list
  removes them. A card holds at most eight questions of 300 characters.
- Questions are search hints, not knowledge. They are stored beside the vectors
  and are not part of the card, its history or lexical search. They are never
  shown as evidence.
- A question is used after the next `semantic-index build` embeds it. It is
  embedded together with the card title: after the title changes, `status`
  counts it in `questions_without_vector` until the next build.
- `semantic-index drop` removes vectors and keeps the question texts.
- In a private evaluation on about 300 real cards, three stored questions per
  card raised the share of held-out questions without shared words whose card
  is among the first eight positions from 20% to 41% for a single question.

## Optional reading order

With a built semantic index and a local reranker serving `POST /v1/rerank`, ask for a reading order:

```sh
richi recall "How long can a stopped export wait?" --read-order http://127.0.0.1:1234/v1
```

The default reranking model is `bge-reranker-v2-m3`. Use `--rerank-model NAME` for another served name. Richi alternates between visible recall cards and the semantic ranking until it has eight distinct indexed cards, or runs out. It sends the original query, each title and its best body fragment to the loopback endpoint. The reranker orders these sources. `--limit` bounds the number displayed.

Read `read_order[0].passages` for up to two verbatim slices of the first card’s summary. Offsets count Unicode characters, with an exclusive end. `found_in` records each source’s retrieval channel. Check the text for the fact you need and fetch the full record when necessary. A suggested source can appear even when `no_match` is true. `--where` restricts eligible sources. Exact lookups skip the second pass. Inspect `selection.read_order.status` for unavailable services and `budget` for omitted passages or sources.

## What recall returns

When the index exists, `recall` and `discover` embed the question and every
`--also` formulation in one request.

**Order of results.** Richi selects lexical matches and their graph evidence
within `--limit`, then uses semantic rank to reorder the selected lexical cards.
The graph connections stay with their lexical sources. A tight output budget can
shorten either list. `selection.order` is then `words_and_meaning`, and a lexical result that is
among the twenty nearest by meaning carries `semantic_rank:N` in `match_reasons`.
A lookup of one or two words keeps the lexical order, where an exact title or
alias match leads.

**Candidates.** Up to eight cards follow in `candidates` with
`candidates_note`. A candidate is near in meaning, or matches the words of an
`--also` formulation, or both; cards that several sources agree on come first.
Each candidate has:

- `found_by`: `meaning`, and `also:N` for the N-th `--also` formulation;
- `similarity` of its best fragment or stored question, when found by meaning;
- `matched_question`: the stored question that matched best, if one did;
- `summary_excerpt`: the start of the best-matching fragment, at most 300 characters;
- `fragment_start`: the fragment's character offset in the summary, and
  `summary_chars`: the summary length, so you know where to look in a long record;
- a `read_more` pointer to the full record.

Candidates are a separate tier:

- never mixed into `results` and never counted in `candidate_count` or `no_match`;
- never repeat a card already in `results`;
- respect the same knowledge states, `--include-*` flags and `--where` filters;
- not produced for exact ID and alias lookups, for a bare issue key and for a
  lookup of one or two words with an issue key;
- given up before results under a tight `--max-chars` (`budget.omitted_candidates`).

`--no-semantic` leaves the index out of one call: results keep their lexical
order and only `--also` formulations produce candidates.

`selection.semantic` reports `status` (`ok` or `unavailable` with a reason),
the model, how many admissible cards, fragments and questions were compared and
how many cards are not yet indexed. An unreachable endpoint never fails recall:
lexical results stay as they are.

## How an agent should use them

Similarity does not mean the card answers. In measurements the nearest card for
an unanswerable question was as similar as the right card for an answerable one.
For each candidate that looks relevant:

1. Read the full record (`fetch --ref` or the `read_more` command). In a long
   record, start near `fragment_start`.
2. Check that it states the specific detail the question asks for, not only the topic.
3. Cite it only then.

Give the other formulations in the first call, as
[RECALL.md](RECALL.md#если-первый-запрос-не-нашёл) describes: key terms, the
other language and a rewording with synonyms. If neither the results nor the
candidates state the detail, say that it is not recorded.

After you create a card or change what it states, store its questions and run
`semantic-index build`.

Similarity scores are not comparable between models and are not confidence.
