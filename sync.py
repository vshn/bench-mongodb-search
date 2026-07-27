"""Meilisearch sync daemon: tails the MongoDB change stream on poc.products and
keeps a Meilisearch index in sync. Syncs a SUBSET of fields — price is EXCLUDED
to demonstrate field-level projection in the CDC path.

Runs as a docker-compose service. Uses only pymongo + requests + stdlib.
"""
import json
import os
import time

import requests
from pymongo import MongoClient

MONGO_URL = os.environ.get("MONGO_URL", "mongodb://root:example@localhost:27017/?authSource=admin&replicaSet=rs0")
MEILI_URL = os.environ.get("MEILI_URL", "http://localhost:7700")
MEILI_KEY = os.environ.get("MEILI_KEY", "poctestmasterkey")
DB_NAME = "poc"
COLL_NAME = "products"
MEILI_INDEX = "products"
TOKEN_FILE = "sync_state.json"

# Fields synced to Meili — price is EXCLUDED (field-level projection in CDC).
SYNC_FIELDS = {"_id": 1, "id": 1, "title": 1, "description": 1, "category": 1, "language": 1, "rating": 1}


# --- Meili helpers ---
def _meili(method, path, body=None):
    url = f"{MEILI_URL}{path}"
    headers = {"Authorization": f"Bearer {MEILI_KEY}"}
    if body is None:
        r = requests.request(method, url, headers=headers, timeout=30)
    else:
        r = requests.request(method, url, headers=headers, json=body, timeout=30)
    return r


def _wait_task(task_uid):
    for _ in range(240):
        r = _meili("GET", f"/tasks/{task_uid}")
        data = r.json()
        if data["status"] in ("succeeded", "failed"):
            if data["status"] == "failed":
                raise RuntimeError(f"Meili task {task_uid} failed: {data.get('error')}")
            return
        time.sleep(0.5)
    raise TimeoutError(f"Meili task {task_uid} did not finish")


def ensure_meili_index():
    r = _meili("GET", f"/indexes/{MEILI_INDEX}")
    if r.status_code == 404:
        r = _meili("POST", "/indexes", {"uid": MEILI_INDEX, "primaryKey": "id"})
        r.raise_for_status()
        _wait_task(r.json()["taskUid"])
    elif r.status_code != 200:
        r.raise_for_status()
    # ponytail: price NOT in filterable/sortable — it's excluded from the sync
    # entirely. category/language are strings (not sortable in Meili v1.12).
    settings = {
        "searchableAttributes": ["title", "description"],
        "filterableAttributes": ["category", "language", "rating"],
        "sortableAttributes": ["rating"],
    }
    r = _meili("PATCH", f"/indexes/{MEILI_INDEX}/settings", settings)
    _wait_task(r.json()["taskUid"])


def _project(doc):
    """Project only the synced subset of fields (exclude price)."""
    return {k: doc[k] for k in ("id", "title", "description", "category", "language", "rating") if k in doc}


def meili_count():
    r = _meili("GET", f"/indexes/{MEILI_INDEX}/stats")
    return r.json().get("numberOfDocuments", 0)


def meili_upsert(doc, wait=False):
    r = _meili("POST", f"/indexes/{MEILI_INDEX}/documents?primaryKey=id", [doc])
    r.raise_for_status()
    if wait:
        _wait_task(r.json()["taskUid"])


def meili_delete(doc_id):
    r = _meili("DELETE", f"/indexes/{MEILI_INDEX}/documents/{doc_id}")
    r.raise_for_status()


# --- resume token ---
def save_token(token):
    with open(TOKEN_FILE, "w") as f:
        json.dump({"resume_token": token}, f)


def load_token():
    try:
        with open(TOKEN_FILE) as f:
            data = json.load(f)
            return data.get("resume_token")
    except (FileNotFoundError, json.JSONDecodeError):
        return None


# --- bootstrap ---
# ponytail: bootstrap-every-start is fine for 3k docs; for larger corpora,
# resume from token without full re-bootstrap.
def bootstrap(coll):
    # clear Meili first so stale docs (e.g. deleted from Mongo) don't linger
    r = _meili("DELETE", f"/indexes/{MEILI_INDEX}/documents")
    _wait_task(r.json()["taskUid"])
    docs = [_project(d) for d in coll.find({}, SYNC_FIELDS)]
    r = _meili("POST", f"/indexes/{MEILI_INDEX}/documents?primaryKey=id", docs)
    _wait_task(r.json()["taskUid"])
    return len(docs)


# --- change stream tail ---
def tail(coll):
    # enable pre-images so delete events carry fullDocumentBeforeChange
    # (needed to get the 'id' field for Meili deletion — documentKey only has _id)
    try:
        coll.database.command("collMod", COLL_NAME,
                              changeStreamPreAndPostImages={"enabled": True})
    except Exception as e:
        print(f"WARN: could not enable pre-images: {e}")

    token = load_token()
    watch_opts = {"full_document": "updateLookup",
                  "full_document_before_change": "whenAvailable"}
    if token:
        print("resuming from saved token")
        stream = coll.watch(resume_after=token, **watch_opts)
    else:
        print("no saved token, tailing from now")
        stream = coll.watch(**watch_opts)

    op_count = 0
    for event in stream:
        op = event["operationType"]
        if op in ("insert", "replace"):
            meili_upsert(_project(event["fullDocument"]))
        elif op == "update":
            doc = event.get("fullDocument")
            if doc:
                meili_upsert(_project(doc))
        elif op == "delete":
            pre = event.get("fullDocumentBeforeChange")
            if pre and "id" in pre:
                meili_delete(pre["id"])
            else:
                print(f"delete without pre-image, cannot sync: {event['documentKey']}")
        elif op == "invalidate":
            print("change stream invalidated, exiting")
            # delete token so the next start doesn't replay into another invalidate
            # (e.g. string of drop+invalidate events from seed_data.py re-runs)
            try:
                os.remove(TOKEN_FILE)
            except FileNotFoundError:
                pass
            return
        else:
            print(f"ignoring {op} event")
            continue
        save_token(event["_id"])
        op_count += 1
        if op_count % 100 == 0 or op in ("delete",):
            print(f"synced {op_count} ops total (last: {op})")


def main():
    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    coll = client[DB_NAME][COLL_NAME]

    ensure_meili_index()
    n_mongo = coll.count_documents({})
    n_boot = bootstrap(coll)
    n_meili = meili_count()
    assert n_meili == n_mongo, f"SYNC BOOTSTRAP FAIL: mongo={n_mongo} meili={n_meili}"
    print(f"SYNC BOOTSTRAP PASS: {n_meili} docs (bootstrapped {n_boot})")
    print("tailing change stream...")
    tail(coll)


if __name__ == "__main__":
    main()
