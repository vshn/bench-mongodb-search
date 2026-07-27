"""Benchmark harness: runs a fixed query set against MongoDB $text, Meilisearch,
and MongoDB Atlas Search ($search via mongot), prints a 3-engine results table.
POC only.

ponytail: 20 reps median — increase to 100 for tighter CIs; variance is low
on warm cache. No warmup loop (keeps it simple, ~seconds total).
"""
import statistics
import time

import requests
from pymongo import MongoClient

from seed_data import (
    MONGO_URL, MEILI_URL, MEILI_KEY, DB_NAME, COLL_NAME, MEILI_INDEX,
)

REPS = 20
SEARCH_INDEX = "products_search"

# (label, query, intent, mongo_filter, meili_filter, expected_top_substr)
QUERIES = [
    ("exact-word",     "headphones",            "exact",       None, None, "headphone"),
    ("typo",           "hedphones",             "typo",        None, None, "headphone"),
    ("prefix",         "wire",                  "prefix",      None, None, None),
    ("multiword",      "wireless gaming mouse", "phrase",      None, None, "mouse"),
    ("multiword-weak", "cheap fast charger",    "bagofwords",  None, None, "charger"),
    ("german",         "kühlschrank",           "german",      None, None, "kühlschrank"),
    ("german-typo",    "kühlschrnak",           "typo-de",     None, None, "kühlschrank"),
    ("french",         "aspirateur",            "french",      None, None, "aspirateur"),
    ("filter-cat",     "shirt",                 "filter-cat",  {"category": "clothing"}, 'category = "clothing"', "shirt"),
    ("filter-rating",  "mouse",                 "filter-rate", {"rating": {"$gte": 4}}, 'rating >= 4', "mouse"),
    ("ranking",        "bluetooth speaker",     "ranking",     None, None, "bluetooth"),
]


def _mongo_search(coll, q, mfilter):
    fdoc = {"$text": {"$search": q}}
    if mfilter:
        fdoc.update(mfilter)
    proj = {"title": 1, "category": 1, "language": 1, "_id": 0, "score": {"$meta": "textScore"}}
    cur = coll.find(fdoc, proj).sort([("score", {"$meta": "textScore"})]).limit(50)
    hits = list(cur)
    count = coll.count_documents(fdoc)
    top = hits[0]["title"] if hits else "<none>"
    return hits, count, top


def _meili_search(q, mfilter):
    body = {"q": q, "limit": 50}
    if mfilter:
        body["filter"] = mfilter
    r = requests.post(
        f"{MEILI_URL}/indexes/{MEILI_INDEX}/search",
        headers={"Authorization": f"Bearer {MEILI_KEY}"},
        json=body, timeout=30,
    )
    r.raise_for_status()
    data = r.json()
    hits = data["hits"]
    count = data.get("estimatedTotalHits", len(hits))
    top = hits[0]["title"] if hits else "<none>"
    return hits, count, top


def _atlas_pipeline(label, q, mfilter, for_count):
    # ponytail: autocomplete path must be a single string (not array); text
    # supports arrays. Fuzzy adds maxEdits to the text operator.
    paths = ["title", "description"]
    if label == "prefix":
        search = {"$search": {"index": SEARCH_INDEX, "autocomplete": {"query": q, "path": "title"}}}
    elif label in ("typo", "german-typo"):
        search = {"$search": {"index": SEARCH_INDEX, "text": {"query": q, "path": paths, "fuzzy": {"maxEdits": 2}}}}
    else:
        search = {"$search": {"index": SEARCH_INDEX, "text": {"query": q, "path": paths}}}
    pipeline = [search]
    if mfilter:
        pipeline.append({"$match": mfilter})
    if for_count:
        pipeline.append({"$count": "count"})
    else:
        pipeline.append({"$project": {"title": 1, "score": {"$meta": "searchScore"}, "_id": 0}})
        pipeline.append({"$sort": {"score": -1}})
        pipeline.append({"$limit": 50})
    return pipeline


def _atlas_search(coll, label, q, mfilter):
    hits = list(coll.aggregate(_atlas_pipeline(label, q, mfilter, for_count=False)))
    count_r = list(coll.aggregate(_atlas_pipeline(label, q, mfilter, for_count=True)))
    count = count_r[0]["count"] if count_r else 0
    top = hits[0]["title"] if hits else "<none>"
    return hits, count, top


def _time_ms(fn, *a, **k):
    t0 = time.perf_counter()
    fn(*a, **k)
    return (time.perf_counter() - t0) * 1000.0


def run():
    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    coll = client[DB_NAME][COLL_NAME]

    h = requests.get(f"{MEILI_URL}/health", timeout=10)
    assert h.status_code == 200, "meili not healthy"

    rows = []
    for label, q, intent, mf, mef, expect in QUERIES:
        m_hits, m_count, m_top = _mongo_search(coll, q, mf)
        e_hits, e_count, e_top = _meili_search(q, mef)
        a_hits, a_count, a_top = _atlas_search(coll, label, q, mf)

        m_samples = [_time_ms(_mongo_search, coll, q, mf) for _ in range(REPS)]
        e_samples = [_time_ms(_meili_search, q, mef) for _ in range(REPS)]
        a_samples = [_time_ms(_atlas_search, coll, label, q, mf) for _ in range(REPS)]
        m_ms = statistics.median(m_samples)
        e_ms = statistics.median(e_samples)
        a_ms = statistics.median(a_samples)

        ok = "-"
        if expect is not None:
            ok = "Y" if (expect in (e_top or "").lower() and expect in (a_top or "").lower()) else "N"

        note = ""
        if m_count == 0 and intent == "prefix":
            note = "no prefix"
        elif m_count == 0 and intent in ("typo", "typo-de"):
            note = "no typo"

        rows.append({
            "label": label, "intent": intent, "q": q,
            "m_ms": m_ms, "m_count": m_count, "m_top": m_top,
            "e_ms": e_ms, "e_count": e_count, "e_top": e_top,
            "a_ms": a_ms, "a_count": a_count, "a_top": a_top,
            "ok": ok, "note": note,
        })

    client.close()
    return rows


def print_table(rows):
    hdr = (f"{'Query':<16} {'Intent':<12} {'Mtext ms':>9} {'Mtext #':>7} "
           f"{'Meili ms':>9} {'Meili #':>7} {'Atlas ms':>9} {'Atlas #':>7} "
           f"{'OK':>3} {'Note':<10}")
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        print(f"{r['label']:<16} {r['intent']:<12} {r['m_ms']:>9.3f} {r['m_count']:>7} "
              f"{r['e_ms']:>9.3f} {r['e_count']:>7} {r['a_ms']:>9.3f} {r['a_count']:>7} "
              f"{r['ok']:>3} {r['note']:<10}")
    print()
    print("Top hits (mongo $text -> meili -> atlas):")
    for r in rows:
        print(f"  {r['label']:<16} M: {_trunc(r['m_top'], 28):<28} "
              f"E: {_trunc(r['e_top'], 28):<28} A: {_trunc(r['a_top'], 28)}")
    print()
    print(f"REPS={REPS}, median latency in ms. OK = Meili+Atlas top hit matches intent.")


def _trunc(s, n):
    return s if len(s) <= n else s[: n - 1] + "…"


if __name__ == "__main__":
    rows = run()
    print_table(rows)

    # --- self-check: Mongo $text has no typo tolerance and no prefix matching;
    # both Meili and Atlas Search resolve them ---
    typo = next(r for r in rows if r["label"] == "typo")
    gtypo = next(r for r in rows if r["label"] == "german-typo")
    prefix = next(r for r in rows if r["label"] == "prefix")
    exact = next(r for r in rows if r["label"] == "exact-word")
    assert exact["m_count"] > 0 and exact["e_count"] > 0 and exact["a_count"] > 0, \
        "exact-word must hit all three engines"
    assert typo["e_count"] >= 1 and typo["a_count"] >= 1, \
        "Meili AND Atlas must tolerate typo 'hedphones' (>=1 hit each)"
    assert typo["m_count"] == 0, "Mongo $text must NOT match typo 'hedphones'"
    assert gtypo["e_count"] >= 1 and gtypo["a_count"] >= 1, \
        "Meili AND Atlas must tolerate german-typo 'kühlschrnak'"
    assert gtypo["m_count"] == 0, "Mongo $text must NOT match german-typo 'kühlschrnak'"
    assert prefix["a_count"] >= 1, "Atlas prefix (autocomplete) must return >=1"
    assert prefix["m_count"] == 0, "Mongo $text must NOT match prefix 'wire'"
    print("SELF-CHECK PASS: exact hits all three; Meili+Atlas resolve typo/german-typo/prefix where Mongo $text returns 0.")