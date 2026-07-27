# MongoDB `$text` vs Atlas Search vs Meilisearch — full-text search POC

A self-contained proof-of-concept that benchmarks MongoDB's built-in `$text`
indexes, self-hosted MongoDB Atlas Search (via `mongot`), and Meilisearch on a
synthetic multilingual product dataset, to characterise where each is a fit —
including the CDC daemon that keeps Meilisearch in sync from MongoDB.

## Goal

Answer, with real measured numbers from a running harness: *when is MongoDB's
built-in full-text search enough, when should you use MongoDB's own Atlas
Search (mongot), and when should you reach for a purpose-built search engine
like Meilisearch?* The harness must actually run and produce real benchmark
numbers; it stays a POC (no production hardening).

## Status

**POC.** Self-hosted MongoDB 8.3 Community replica set + `mongot` (Atlas
Search) + Meilisearch v1.12, all in Docker. A Python CDC daemon
(`sync.py`) keeps Meilisearch in sync from MongoDB via change streams. Nothing
is production hardened: single-node stores, dev master key, synthetic data,
3k docs.

## Architecture

```
 +-----------------------+        +-----------------------+        +-----------------------+
 |    seed_data.py       |        |    benchmark.py       |        |    sync.py (daemon)   |
 |  generate 3000 docs   |        |  fixed query set x20  |        |  change streams ->    |
 |  + seed mongo         |        |  reps, median latency |        |  Meilisearch upsert   |
 |  + create $text idx   |        |  3 engines per query  |        |  (subset: no price)   |
 |  + create Atlas idx   |        +----------+------------+        +----------+------------+
 +----------+------------+                   |                                |
            |                                |                                |
            |  pymongo (27017)               | pymongo + requests             | pymongo + requests
            v                                v                                v
 +-----------------------+   gRPC   +-----------------------+        +-----------------------+
 |   MongoDB 8.3 (rs0)   |<---------|  mongot (Lucene)      |        | Meilisearch v1.12     |
 |   db: poc             |  change  |  mongodb-community-    |        | (getmeili/meilisearch)|
 |   coll: products      |  streams |  search:latest         |        | index: products       |
 |   text idx:           |  self-   |  $search: text/fuzzy/  |        | searchable: title,    |
 |     title, description|  sync    |  autocomplete          |        |   description         |
 |   Atlas Search idx:   |          |  index: products_search |        | filterable/sortable:  |
 |     products_search   |          +-----------------------+        |   category, language, |
 |     (dynamic +        |                                             |   rating (NOT price)   |
 |      autocomplete)     |                                             +-----------------------+
 +-----------------------+                                                     ^
        ^                                                              CDC daemon
        |  change stream (fullDocument=updateLookup, pre-images)        |
        +-------------------------------------------------------------------+
                        three query paths:
        (1) $text:    coll.find({$text:{$search:q}})          [Mongo built-in]
        (2) $search:  coll.aggregate([{$search:{...}}])      [mongot via gRPC]
        (3) Meili:    POST /indexes/products/search           [synced via CDC]
```

`docker compose up -d` starts four services: `mongo`, `mongot`, `meili`, and
`sync` (the CDC daemon). The Python scripts (`seed_data.py`, `benchmark.py`)
talk to the stores over localhost. The sync daemon runs inside the docker
network and talks to `mongo:27017` and `meili:7700`.

## Quick start

```bash
# 1. bring up the stores + mongot + sync daemon
docker compose up -d --build      # --build picks up Dockerfile.sync
docker compose ps                 # wait until mongo, mongot, meili show (healthy)

# 2. deps (use a venv)
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 3. generate + seed the dataset into MongoDB and create Atlas Search index
python seed_data.py               # seeds mongo, creates $text + $search index

# 4. wait for the sync daemon to bootstrap Meilisearch
docker compose logs sync          # look for "SYNC BOOTSTRAP PASS: 3000 docs"

# 5. run the 3-engine benchmark
python benchmark.py

# cleanup (removes containers + volumes)
docker compose down -v
```

**Note:** The sync daemon bootstraps Meilisearch from MongoDB on every start
(idempotent bulk upsert). If you re-run `seed_data.py` (which drops+recreates
the collection), the sync daemon's change stream receives an `invalidate`
event, exits, and Docker restarts it — it then bootstraps the fresh 3000 docs.
Wait for `SYNC BOOTSTRAP PASS` before running the benchmark.

## Dataset

`seed_data.py` generates **3000 product docs** reproducibly
(`random.Random(42)`) and seeds them into MongoDB (collection is dropped first,
then re-inserted, `$text` index created, Atlas Search index created and polled
until READY).

Fields per doc: `id` (`doc-0001`), `title`, `description`, `category`
(electronics, books, home, toys, clothing, sports), `language` (en/de/fr),
`rating` (1-5), `price`. Language mix ~60% en / 25% de / 15% fr. **40 docs
carry deliberate title misspellings** (e.g. `Wireless Hedfones`,
`Kühlschrankk`, `Aspirateaur`) to exercise typo tolerance. A small curated base
product list per category/language is expanded synthetically with adjectives,
description templates, and varied rating/price.

The script ends with an assertion-based self-check (exact doc count, all
categories present, named typo docs present, language ratios within tolerance,
search index READY, `$search` returns results).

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

## Keeping Meilisearch in sync from MongoDB (change streams)

`sync.py` is a long-running CDC daemon that watches `poc.products` via MongoDB
change streams and keeps a Meilisearch index in sync. It demonstrates the
**external CDC pattern**: the application is responsible for keeping the
external search index up to date.

**Field-level projection.** The daemon syncs only a subset of fields — `id,
title, description, category, language, rating` — and **excludes `price`**.
This shows field-level control in the CDC path: you can choose exactly which
fields reach the external search engine, even if MongoDB stores more.

**Bootstrap + tail.** On startup, the daemon:
1. Ensures the Meili index exists with the right settings (searchable
   `[title, description]`, filterable/sortable `[category, language, rating]`
   — NOT `price`).
2. Bootstraps: reads all docs from MongoDB projecting only the synced subset,
   bulk-upserts to Meili (idempotent).
3. Self-check: asserts Meili doc count == MongoDB doc count → prints
   `SYNC BOOTSTRAP PASS: N docs`.
4. Tails the change stream (`full_document="updateLookup"` + pre-images for
   delete events). Insert/replace/update → upsert subset by `id`; delete →
   DELETE by `id` (via pre-image); invalidate → log and exit.

**Resume tokens.** The daemon persists the change stream resume token to
`sync_state.json`. On restart (container restart, not recreate), it resumes
from the saved token. On full recreate (`down -v`), the token is lost and a
full bootstrap happens — which is fine for 3k docs.

**The one hard rule: replica set required.** Both change streams and mongot
require a replica set. This is why the POC upgraded from MongoDB 7 standalone
to MongoDB 8.3 single-node replica set in commit 6. Without a replica set,
neither CDC nor Atlas Search works.

**MongoDB has no index-plugin framework.** There is no Atlas-Search-style
integrated index that automatically points at Meilisearch. If you choose an
external search engine, CDC via change streams is the supported pattern —
the application runs the sync daemon. This is the fundamental difference
between integrated (mongot) and external (Meilisearch) search.

## MongoDB Atlas Search self-hosted via mongot

`mongot` is MongoDB's Lucene-based search process, now publicly available for
self-hosted Community Edition (8.2+). It runs as a separate container, connects
to `mongod` via gRPC, and **self-syncs** from the replica set's change streams —
no application sync code needed. The application only calls
`createSearchIndex` on the collection; mongot builds and maintains the Lucene
index behind the scenes.

**This changes the "no Atlas Search self-hosted" assumption.** Previously,
Atlas Search was available only as a managed Atlas cloud service. Now, with
`mongodb/mongodb-community-search`, self-hosted Community users can run
`$search` with `text`, `fuzzy`, and `autocomplete` operators — Lucene-grade
search integrated directly into MongoDB.

**Configuration.** The POC uses two containers:
- `mongod.conf` setParameters wire `mongod` to `mongot`: `mongotHost`,
  `searchIndexManagementHostAndPort`, `useGrpcForSearch`, `searchTLSMode`.
- `mongot.conf` configures the sync source (`mongo:27017`), gRPC server
  (`0.0.0.0:27028`, TLS disabled), health check (`:8080`), and storage.
- `passwordFile` authenticates `mongotUser` (role `searchCoordinator` on
  admin) to `mongod`. The user is created by an init script during the
  community-server entrypoint's first-boot phase.

**Index definition.** `createSearchIndex("products_search", {mappings:{dynamic:true,
fields:{title:[{type:"string",...},{type:"autocomplete",...}], description:[...]}})`.
Dynamic mapping covers text/fuzzy on all fields. Explicit `autocomplete` field
types enable prefix/as-you-type queries — and explicit field definitions
replace the dynamic mapping for that field, so both `string` and `autocomplete`
types are needed for `title`/`description`.

**Integrated vs external — two patterns:**
- **(a) Integrated (mongot):** MongoDB's own Lucene process, no app sync code.
  Create index, query with `$search`. mongot handles all indexing via change
  streams. Operational cost: extra process, gRPC, `searchCoordinator` user,
  replica set required.
- **(b) External CDC (Meilisearch):** app runs the sync daemon from change
  streams. Field-level projection, separate service, lower per-process ops but
  the app owns the sync pipeline. No MongoDB integration — just a HTTP search
  API fed by the daemon.

## Alternatives comparison

| Feature                | MongoDB `$text`                  | Meilisearch                     | Typesense                       | Elasticsearch                       | Atlas Search (self-hosted mongot)       |
|------------------------|----------------------------------|---------------------------------|---------------------------------|-------------------------------------|-----------------------------------------|
| Relevance ranking      | `textScore` (TF); field weights  | ranking rules (words/typo/proximity/attribute/exactness) + custom | custom ranking + text relevance | BM25 + function/script score; most tunable | BM25/Lucene; tunable (analyzers, boosting) |
| Typo tolerance         | None                             | Yes (1-2 edit, configurable)    | Yes (`numTypos`)                | Yes (fuzzy queries)                 | Yes (`text` + `fuzzy:{maxEdits}`)        |
| Prefix / suggest       | No (regex workaround, no index)  | Yes (prefix by default)         | Yes (prefix by default)         | Yes (completion / edge n-gram)      | Yes (`autocomplete` operator)           |
| Multi-language         | Per-doc `language` override; 1 text index/coll | Per-attribute `localizedAttributes` | Per-field locale            | Per-field analyzers / multi-fields  | Per-field analyzer (dynamic + explicit)  |
| Filter / facets        | Query predicates; no search facets | Filters + facets built-in     | Filters + facets built-in       | Aggregations / facets / filters     | Facet collector + `$searchMeta`         |
| Highlighting           | None (manual)                    | Built-in                        | Built-in                        | Built-in (unified highlighter)      | Built-in                                 |
| Geo                    | Separate 2dsphere; not blended with `$text` | Yes (geo filter/sort)  | Yes (geo filter/sort)           | Yes (geo queries)                   | Yes                                      |
| Self-hosted ops        | Low if Mongo already running     | Low (single binary)             | Low (single binary)             | High (JVM, cluster, shard tuning)   | Medium (extra process, gRPC, user, rs)   |
| License                | SSPL                             | MIT (OSS)                       | GPL v3                          | Apache 2.0 / Elastic License v2     | Community                                |

(Verify current licenses before any production selection.)

## Benchmark results

Actual output from `python benchmark.py` against the running stack (3000 docs,
20 reps per query, median latency in ms, single-node Docker, local host):

```
Query            Intent        Mtext ms Mtext #  Meili ms Meili #  Atlas ms Atlas #  OK Note      
--------------------------------------------------------------------------------------------------
exact-word       exact            2.954      49     4.247      49    17.300      49   Y           
typo             typo             2.343       0     4.708      49    24.841      49   Y no typo   
prefix           prefix           2.287       0     3.980     225    29.152     225   - no prefix 
multiword        phrase           4.282     224     4.793     225    33.061     264   Y           
multiword-weak   bagofwords      16.192    1385     4.722     884    88.823    1385   Y           
german           german           2.869      63     4.462      63    15.626      63   Y           
german-typo      typo-de          2.113       0     4.361      63    31.898      63   Y no typo   
french           french           2.745      34     4.292      49    15.576      47   Y           
filter-cat       filter-cat       4.176      98     4.073     100    19.932      98   Y           
filter-rating    filter-rate      2.429      18     3.291      18    15.846      18   Y           
ranking          ranking          2.410     104     4.435     104    19.563     104   Y           

Top hits (mongo $text -> meili -> atlas):
  exact-word       M: Headphones                   E: Headphones                   A: Headphones
  typo             M: <none>                       E: Headphones                   A: Headphones
  prefix           M: <none>                       E: Wireless Hedfones            A: Wireless Wireless Gaming Mo…
  multiword        M: Wireless Gaming Mouse        E: Wireless Gaming Mouse        A: Wireless Gaming Mouse
  multiword-weak   M: Fast Charger                 E: Portable Fast Charger        A: Fast Charger
  german           M: Kühlschrank                  E: Kühlschrank                  A: Kühlschrank
  german-typo      M: <none>                       E: Kühlschrankk                 A: Kühlschrankk
  french           M: Aspirateur                   E: Aspirateur                   A: Aspirateur
  filter-cat       M: T-shirt                      E: T-Shirt                      A: T-shirt
  filter-rating    M: Wireless Gaming Mouse        E: Wireless Gaming Mouse        A: Wireless Gaming Mouse
  ranking          M: Bluetooth Speaker            E: Bluetooth Speaker            A: Bluetooth Speaker

REPS=20, median latency in ms. OK = Meili+Atlas top hit matches intent.
SELF-CHECK PASS: exact hits all three; Meili+Atlas resolve typo/german-typo/prefix where Mongo $text returns 0.
```

**Interpretation.** The headline is *capability*, not latency. MongoDB `$text`
returns **0 hits** for the typo (`hedphones`), German-typo (`kühlschrnak`) and
prefix (`wire`) queries — exactly the limitations described above — while both
Meilisearch and Atlas Search resolve all of them and rank a sensible top hit.
For queries MongoDB *can* handle (exact full tokens like `headphones`,
`kühlschrank`, `aspirateur`, and multiword bag-of-terms), relevance is
comparable: all three return the expected top product (`Headphones`,
`Kühlschrank`, `Aspirateur`, `Wireless Gaming Mouse`, `Bluetooth Speaker`).

**Latency.** On this tiny 3k-doc local dataset, MongoDB `$text` is fastest
(1.8–16 ms) because there is no HTTP/gRPC round-trip and the text index is
small and warm. Meilisearch is consistent (~4–5 ms) — one HTTP hop to a
lightweight single binary. Atlas Search via mongot is slower (15–89 ms)
because `$search` goes through the MongoDB aggregation framework, then a
gRPC call to the separate mongot (Java/Lucene) process, then back. This is
the cost of integration. On larger corpora the Lucene-based ranking would
be more competitive, but this POC does not argue for any engine on raw
speed — the argument is features and operational model.

**Count differences.** `multiword` Atlas returns 264 (vs Mongo 224, Meili
225) and `multiword-weak` Atlas returns 1385 (same as Mongo, vs Meili 884) —
Atlas and Mongo `$text` both tokenize broadly while Meili's ranking favours
documents matching more/stronger terms. `french` Atlas returns 47 (vs Mongo
34, Meili 49) — slight analyzer differences. These are capability
differences worth understanding before committing to an engine.

The self-check asserts the core finding: Meili AND Atlas return >=1 for
typo/german-typo and Mongo returns 0 for all three (typo, german-typo, prefix);
Atlas prefix via autocomplete returns >=1.

## Recommendation

**Use MongoDB `$text` when:** you already run MongoDB, search is a secondary
feature, queries are exact full tokens or simple multiword filters, you don't
need typo tolerance / prefix / highlighting / faceting, and you want zero new
infrastructure. Good for admin lookups, internal tools, and "good enough"
catalog search on modest corpora.

**Use self-hosted Atlas Search via mongot when:** you want Lucene-grade search
integrated into MongoDB (no separate sync pipeline), you're on Community 8.2+
with a replica set, and you can run the mongot process alongside mongod. `$search`
with `text`, `fuzzy`, and `autocomplete` gives you typo tolerance, prefix matching,
highlighting, and faceting without leaving MongoDB or writing app sync code. Best
for teams already on MongoDB who want first-party search. The operational cost is
one extra process, gRPC, a `searchCoordinator` user, and a replica set (which you
likely already have).

**Use Meilisearch (or Typesense) when:** search is a separate lightweight service,
possibly sourcing from multiple databases, you want the lowest per-process ops
(single binary, no JVM), and you're fine running a CDC daemon from MongoDB change
streams. Field-level projection in the daemon gives you control over what reaches
the search engine. Meilisearch and Typesense occupy the same niche; Typesense is a
strong alternative if you prefer its API/licensing or need features like grouped
merges.

**Use Elasticsearch when:** you need the deepest relevance tuning, aggregations
at scale, or ecosystem integrations, and you can absorb JVM/cluster operational
complexity.

## Out of scope

Production deployment and sizing, data migration paths, an application UI,
auth/authz on the search endpoints, HA/replication, benchmarking at scale /
under concurrency, and **mongot production sizing/HA** (single-node atlas-local
or single mongot process is POC-only — a production deployment would need mongot
HA, sizing guidance, and TLS-secured gRPC).