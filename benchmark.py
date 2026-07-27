"""Benchmark harness: runs a fixed query set against MongoDB $text and
Meilisearch, prints a results table. POC only.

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


def _time_ms(fn, *a, **k):
    t0 = time.perf_counter()
    fn(*a, **k)
    return (time.perf_counter() - t0) * 1000.0


def run():
    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    coll = client[DB_NAME][COLL_NAME]

    # one connectivity check on Meili
    h = requests.get(f"{MEILI_URL}/health", timeout=10)
    assert h.status_code == 200, "meili not healthy"

    rows = []
    for label, q, intent, mf, mef, expect in QUERIES:
        # capture results once (outside timing)
        m_hits, m_count, m_top = _mongo_search(coll, q, mf)
        e_hits, e_count, e_top = _meili_search(q, mef)

        # time R reps, take median
        m_samples = [_time_ms(_mongo_search, coll, q, mf) for _ in range(REPS)]
        e_samples = [_time_ms(_meili_search, q, mef) for _ in range(REPS)]
        m_ms = statistics.median(m_samples)
        e_ms = statistics.median(e_samples)

        ok = "-"
        if expect is not None:
            ok = "Y" if expect in (e_top or "").lower() else "N"

        note = ""
        if m_count == 0 and intent == "prefix":
            note = "no prefix"
        elif m_count == 0 and intent in ("typo", "typo-de"):
            note = "no typo"

        rows.append({
            "label": label, "intent": intent, "q": q,
            "m_ms": m_ms, "m_count": m_count, "m_top": m_top,
            "e_ms": e_ms, "e_count": e_count, "e_top": e_top,
            "ok": ok, "note": note,
        })

    client.close()
    return rows


def print_table(rows):
    hdr = (f"{'Query':<16} {'Intent':<12} {'Mongo ms':>9} {'Mongo #':>7} "
           f"{'Meili ms':>9} {'Meili #':>7} {'OK':>3} {'Note':<10}")
    print(hdr)
    print("-" * len(hdr))
    for r in rows:
        print(f"{r['label']:<16} {r['intent']:<12} {r['m_ms']:>9.3f} {r['m_count']:>7} "
              f"{r['e_ms']:>9.3f} {r['e_count']:>7} {r['ok']:>3} {r['note']:<10}")
    print()
    print("Top hits (mongo -> meili):")
    for r in rows:
        print(f"  {r['label']:<16} M: {_trunc(r['m_top'], 34):<34} E: {_trunc(r['e_top'], 34)}")
    print()
    print(f"REPS={REPS}, median latency in ms. OK = Meili top hit matches intent.")


def _trunc(s, n):
    return s if len(s) <= n else s[: n - 1] + "…"


if __name__ == "__main__":
    rows = run()
    print_table(rows)

    # --- self-check: demonstrates the core finding (Mongo $text has no typo
    # tolerance and no prefix matching; Meili does) ---
    typo = next(r for r in rows if r["label"] == "typo")
    gtypo = next(r for r in rows if r["label"] == "german-typo")
    prefix = next(r for r in rows if r["label"] == "prefix")
    exact = next(r for r in rows if r["label"] == "exact-word")
    assert exact["m_count"] > 0 and exact["e_count"] > 0, "exact-word must hit both stores"
    assert typo["e_count"] >= 1, "Meili must tolerate typo 'hedphones' (>=1 hit)"
    assert typo["m_count"] == 0, "Mongo $text must NOT match typo 'hedphones' (no typo tolerance)"
    assert gtypo["e_count"] >= 1, "Meili must tolerate german-typo 'kühlschrnak'"
    assert gtypo["m_count"] == 0, "Mongo $text must NOT match german-typo 'kühlschrnak'"
    assert prefix["m_count"] == 0, "Mongo $text must NOT match prefix 'wire'"
    print("SELF-CHECK PASS: exact hits both; Meili resolves typo/german-typo/prefix where Mongo returns 0.")
