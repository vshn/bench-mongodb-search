# MongoDB `$text` vs Meilisearch — full-text search POC

A self-contained proof-of-concept that benchmarks MongoDB's built-in `$text`
indexes against Meilisearch on a synthetic multilingual product dataset, to
characterise where each is a fit.

## Goal

Answer, with real measured numbers from a running harness: *when is MongoDB's
built-in full-text search enough, and when should you reach for a purpose-built
search engine like Meilisearch?* The harness must actually run and produce real
benchmark numbers; it stays a POC (no production hardening).

## Status

**POC — fake it until you make it.** Self-hosted MongoDB 7 in Docker
(**no Atlas**). Meilisearch v1.12 self-hosted in Docker. Nothing is production
hardened: single-node stores, dev master key, synthetic data, 3k docs.

## Architecture

```
 +-----------------------+        +-----------------------+
 |    seed_data.py       |        |    benchmark.py       |
 |  generate 3000 docs   |        |  fixed query set x20  |
 |  + seed both stores   |        |  reps, median latency |
 +----------+------------+        +----------+------------+
            |                                |
            |  pymongo (27017)   requests (7700)
            v                                v
 +-----------------------+        +-----------------------+
 |   MongoDB 7 (mongo:7) |        | Meilisearch v1.12     |
 |   db: poc             |        | (getmeili/meilisearch)|
 |   coll: products      |        | index: products       |
 |   text idx:           |        | searchable: title,    |
 |     title, description|        |   description         |
 |   language_override:  |        | filterable/sortable:  |
 |     mongo_lang        |        |   category, language, |
 |                       |        |   rating, price       |
 +-----------------------+        +-----------------------+
        docker volume mongo_data      docker volume meili_data
```

`docker-compose.yml` runs both services; the Python scripts talk to them over
localhost. No app/UI layer.

## Quick start

```bash
# 1. bring up the stores
docker compose up -d
docker compose ps          # wait until both show (healthy)

# 2. deps (use a venv)
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 3. generate + seed the dataset into BOTH stores (idempotent)
python seed_data.py

# 4. run the benchmark
python benchmark.py

# cleanup (removes containers + volumes)
docker compose down -v
```

## Dataset

`seed_data.py` generates **3000 product docs** reproducibly
(`random.Random(42)`) and seeds them into both stores (Mongo collection is
dropped first; Meili documents are upserted by `id`).

Fields per doc: `id` (`doc-0001`), `title`, `description`, `category`
(electronics, books, home, toys, clothing, sports), `language` (en/de/fr),
`rating` (1-5), `price`. Language mix ~60% en / 25% de / 15% fr. **40 docs
carry deliberate title misspellings** (e.g. `Wireless Hedfones`,
`Kühlschrankk`, `Aspirateaur`) to exercise typo tolerance. A small curated base
product list per category/language is expanded synthetically with adjectives,
description templates, and varied rating/price.

The script ends with an assertion-based self-check (exact doc count, all
categories present, named typo docs present, language ratios within tolerance).

## MongoDB text index: capabilities & limitations

The collection has **one compound text index** on `(title, description)` with
`language_override="mongo_lang"`, so each document is stemmed by its own
language (`english`/`german`/`french`). Query side uses the index default
language stemmer unless `$language` is passed.

**Capabilities**
- Full-token matching with stemming and stop words per language.
- Per-document language via `language_override` (set `mongo_lang` per doc).
- Relevance score via `$meta: "textScore"` (TF-based); sortable.
- Combine with normal query predicates (filters) in an `$and`.
- No extra service to run if you already have MongoDB.

**Limitations (the point of this POC)**
- **One text index per collection.** You cannot have different text-index
  configurations over different field sets on the same collection.
- **No prefix / wildcard matching.** `$text` matches whole stemmed tokens;
  `wire` does not match `wireless`. (Regex works but bypasses the text index.)
- **No typo tolerance.** `hedphones` does not match `headphones`.
- **Query stemming uses the index default language**; per-doc language only
  governs how each *document* is stemmed. Mixed-language queries need `$language`.
- **No built-in highlighting**, no search-specific faceting, no typo/typo
  boosting, limited relevance tuning (field weights at index time, that's it).
- **Performance** is fine on small corpora but the text index is not a
  purpose-built search engine; relevance and features plateau as corpus/traffic
  grow.

## Alternatives comparison

| Feature                | MongoDB `$text`                  | Meilisearch                     | Typesense                       | Elasticsearch                       |
|------------------------|----------------------------------|---------------------------------|---------------------------------|-------------------------------------|
| Relevance ranking      | `textScore` (TF); field weights  | ranking rules (words/typo/proximity/attribute/exactness) + custom | custom ranking + text relevance | BM25 + function/script score; most tunable |
| Typo tolerance         | None                             | Yes (1-2 edit, configurable)    | Yes (`numTypos`)                | Yes (fuzzy queries)                 |
| Prefix / suggest       | No (regex workaround, no index)  | Yes (prefix by default)         | Yes (prefix by default)         | Yes (completion / edge n-gram)      |
| Multi-language         | Per-doc `language` override; 1 text index/coll | Per-attribute `localizedAttributes` | Per-field locale            | Per-field analyzers / multi-fields  |
| Filter / facets        | Query predicates; no search facets | Filters + facets built-in     | Filters + facets built-in       | Aggregations / facets / filters     |
| Highlighting           | None (manual)                    | Built-in                        | Built-in                        | Built-in (unified highlighter)      |
| Geo                    | Separate 2dsphere; not blended with `$text` | Yes (geo filter/sort)  | Yes (geo filter/sort)           | Yes (geo queries)                   |
| Self-hosted ops        | Low if Mongo already running     | Low (single binary)             | Low (single binary)             | High (JVM, cluster, shard tuning)   |
| License                | SSPL                             | MIT (OSS)                       | GPL v3                          | Apache 2.0 / Elastic License v2     |

(Verify current licenses before any production selection.)

## Benchmark results

Actual output from `python benchmark.py` against the running stack (3000 docs,
20 reps per query, median latency in ms, single-node Docker, local host):

```
Query            Intent        Mongo ms Mongo #  Meili ms Meili #  OK Note      
--------------------------------------------------------------------------------
exact-word       exact            2.370      49     4.959      49   Y           
typo             typo             1.328       0     4.436      49   Y no typo   
prefix           prefix           1.413       0     4.079     225   - no prefix 
multiword        phrase           3.224     224     4.241     225   Y           
multiword-weak   bagofwords      10.752    1385     4.708     884   Y           
german           german           1.704      63     4.383      63   Y           
german-typo      typo-de          1.652       0     4.415      63   Y no typo   
french           french           2.384      34     4.927      49   Y           
filter-cat       filter-cat       2.824      98     4.184     100   Y           
filter-rating    filter-rate      2.228      18     3.124      18   Y           
ranking          ranking          2.358     104     4.597     104   Y           

Top hits (mongo -> meili):
  exact-word       M: Headphones                         E: Headphones
  typo             M: <none>                             E: Headphones
  prefix           M: <none>                             E: Wireless Hedfones
  multiword        M: Wireless Gaming Mouse              E: Wireless Gaming Mouse
  multiword-weak   M: Fast Charger                       E: Portable Fast Charger
  german           M: Kühlschrank                        E: Kühlschrank
  german-typo      M: <none>                             E: Kühlschrankk
  french           M: Aspirateur                         E: Aspirateur
  filter-cat       M: T-shirt                            E: T-Shirt
  filter-rating    M: Wireless Gaming Mouse              E: Wireless Gaming Mouse
  ranking          M: Bluetooth Speaker                  E: Bluetooth Speaker

REPS=20, median latency in ms. OK = Meili top hit matches intent.
SELF-CHECK PASS: exact hits both; Meili resolves typo/german-typo/prefix where Mongo returns 0.
```

**Interpretation.** The headline is *capability*, not latency. MongoDB `$text`
returns **0 hits** for the typo (`hedphones`), German-typo (`kühlschrnak`) and
prefix (`wire`) queries — exactly the limitations described above — while
Meilisearch resolves all of them and ranks a sensible top hit. For queries
MongoDB *can* handle (exact full tokens like `headphones`, `kühlschrank`,
`aspirateur`, and multiword bag-of-terms), relevance is comparable: both
return the expected top product (`Headphones`, `Kühlschrank`, `Aspirateur`,
`Wireless Gaming Mouse`, `Bluetooth Speaker`). On this tiny 3k-doc local
dataset MongoDB is in fact a few ms faster per query than Meilisearch because
there is no HTTP round-trip and the text index is small and warm — so this POC
does **not** argue for Meilisearch on raw speed. The argument for a
purpose-built engine is the features MongoDB lacks: typo tolerance, prefix
matching, highlighting, and faceting. Note the `multiword-weak` count gap
(1385 vs 884): MongoDB `$text` ORs the terms broadly, while Meilisearch's
ranking favours documents matching more/stronger terms. The self-check asserts
the core finding: Meili returns >=1 for typo/german-typo and Mongo returns 0
for typo/german-typo/prefix.

## Recommendation

**Use MongoDB `$text` when:** you already run MongoDB, search is a secondary
feature, queries are exact full tokens or simple multiword filters, you don't
need typo tolerance / prefix / highlighting / faceting, and you want zero new
infrastructure. Good for admin lookups, internal tools, and "good enough"
catalog search on modest corpora.

**Use Meilisearch (or Typesense) when:** the search box is user-facing and you
need typo tolerance, prefix/as-you-type, highlighting, facets, and tunable
relevance — with low operational cost (single self-hosted binary). Meilisearch
and Typesense occupy the same niche; Typesense is a strong alternative if you
prefer its API/licensing or need features like grouped merges. Reach for
**Elasticsearch** when you need the deepest relevance tuning, aggregations at
scale, or ecosystem integrations, and you can absorb JVM/cluster operational
complexity.

## Out of scope

Production deployment and sizing, data migration paths, an application UI,
auth/authz on the search endpoints, HA/replication, Atlas Search (this POC is
strictly self-hosted MongoDB), and benchmarking at scale / under concurrency.
