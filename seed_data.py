"""Generate a reproducible multilingual product dataset and seed it into
MongoDB (text index) and Meilisearch. POC only.

Re-running drops+recreates the Mongo collection and upserts into Meili.
"""
import os
import random
import time

import requests
from pymongo import MongoClient
# --- connection constants (imported by benchmark.py) ---
# ponytail: directConnection=true is the reliable choice for a single-node rs
# reached via a published port from the host — replicaSet=rs0 would make the
# driver discover the member host "mongo:27017" which doesn't resolve on the
# host. Container services (sync) override MONGO_URL to use "mongo:27017".
MONGO_URL = "mongodb://root:example@localhost:27017/?authSource=admin&directConnection=true"
MEILI_URL = os.environ.get("MEILI_URL", "http://localhost:7700")
MEILI_KEY = os.environ.get("MEILI_KEY", "poctestmasterkey")
DB_NAME = "poc"
COLL_NAME = "products"
MEILI_INDEX = "products"

TARGET_N = 3000
RNG_SEED = 42
LANGS = ["en", "de", "fr"]
LANG_WEIGHTS = [0.60, 0.25, 0.15]
MONGO_LANG = {"en": "english", "de": "german", "fr": "french"}

# --- curated base products (category, en, de, fr, base_price) ---
BASE_PRODUCTS = [
    ("electronics", "Headphones", "Kopfhörer", "Casque", 80),
    ("electronics", "Wireless Gaming Mouse", "Gaming Maus", "Souris gaming", 45),
    ("electronics", "Bluetooth Speaker", "Bluetooth Lautsprecher", "Haut-parleur Bluetooth", 60),
    ("electronics", "Fast Charger", "Schnellladeegerät", "Chargeur rapide", 25),
    ("electronics", "Wireless Keyboard", "Kabellose Tastatur", "Clavier sans fil", 35),
    ("electronics", "Wireless Earbuds", "Kabellose Kopfhörer", "Écouteurs sans fil", 50),
    ("electronics", "Monitor", "Monitor", "Moniteur", 150),
    ("electronics", "Webcam", "Webcam", "Webcam", 40),
    ("electronics", "USB Cable", "USB Kabel", "Câble USB", 10),
    ("electronics", "Power Bank", "Powerbank", "Batterie externe", 30),
    ("books", "Cookbook", "Kochbuch", "Livre de cuisine", 20),
    ("books", "Novel", "Roman", "Roman", 15),
    ("books", "Atlas", "Atlas", "Atlas", 35),
    ("books", "Dictionary", "Wörterbuch", "Dictionnaire", 25),
    ("home", "Kühlschrank", "Kühlschrank", "Réfrigérateur", 500),
    ("home", "Kühlbox", "Kühlbox", "Glacière", 60),
    ("home", "Aspirateur", "Staubsauger", "Aspirateur", 120),
    ("home", "Microwave", "Mikrowelle", "Four à micro-ondes", 90),
    ("home", "Lamp", "Lampe", "Lampe", 20),
    ("home", "Coffee Maker", "Kaffeemaschine", "Cafetière", 70),
    ("home", "Blender", "Mixer", "Mixeur", 45),
    ("toys", "Building Blocks", "Bausteine", "Blocs de construction", 30),
    ("toys", "Puzzle", "Puzzle", "Puzzle", 15),
    ("toys", "Doll", "Puppe", "Poupée", 25),
    ("toys", "Robot Toy", "Roboter Spielzeug", "Jouet robot", 40),
    ("clothing", "T-Shirt", "T-Shirt", "T-shirt", 18),
    ("clothing", "Jacket", "Jacke", "Veste", 60),
    ("clothing", "Socks", "Socken", "Chaussettes", 8),
    ("clothing", "Dress", "Kleid", "Robe", 50),
    ("clothing", "Sneakers", "Turnschuhe", "Baskets", 55),
    ("sports", "Yoga Mat", "Yogamatte", "Tapis de yoga", 25),
    ("sports", "Dumbbell", "Kurzhantel", "Haltère", 30),
    ("sports", "Bicycle", "Fahrrad", "Vélo", 200),
    ("sports", "Tent", "Zelt", "Tente", 90),
    ("sports", "Treadmill", "Laufband", "Tapis de course", 400),
]

ADJ = {
    "en": ["Wireless", "Pro", "Mini", "Compact", "Premium", "Smart", "Portable", "Lightweight", "Budget", "Heavy"],
    "de": ["Kabellos", "Profi", "Mini", "Kompakt", "Premium", "Smart", "Tragbar", "Leicht", "Billig", "Schwer"],
    "fr": ["Sans fil", "Pro", "Mini", "Compact", "Premium", "Smart", "Portable", "Leger", "Economique", "Lourd"],
}

DESC_TPL = {
    "en": [
        "A high quality {lower}. Great value for everyday use.",
        "Top rated {lower} with full warranty and fast shipping.",
        "Affordable {lower} - cheap and reliable for your home.",
        "{title}: a cheap, fast, reliable {lower} for daily use.",
    ],
    "de": [
        "Hochwertiger {lower}. Top Qualität zum kleinen Preis.",
        "{title}: {lower} mit bester Leistung und langer Garantie.",
        "{title}:Effizienter {lower}, bleibt kühl und sparsam.",
        "Billig und zuverlässig - {lower} für jeden Tag.",
    ],
    "fr": [
        "Un {lower} de haute qualité. Excellent rapport qualité-prix.",
        "{title}: {lower} très bien noté, garantie incluse.",
        "{title}: {lower} pas cher et rapide pour un usage quotidien.",
        "{title}: {lower} économique et fiable pour la maison.",
    ],
}

def _make_typo(word, rng):
    """Introduce one typo: delete, swap, or duplicate a char (not the first)."""
    if len(word) < 4:
        return word + rng.choice("abcde")
    i = rng.randint(1, len(word) - 1)
    op = rng.randint(0, 2)
    chars = list(word)
    if op == 0 and i < len(chars) - 1:        # delete
        del chars[i]
    elif op == 1 and i < len(chars) - 1:      # swap adjacent
        chars[i], chars[i + 1] = chars[i + 1], chars[i]
    else:                                     # duplicate
        chars.insert(i, chars[i])
    return "".join(chars)


def generate_docs():
    """Return a list of dicts (no _id) of length TARGET_N, reproducibly."""
    rng = random.Random(RNG_SEED)
    docs = []

    # 40 typo docs (incl. the named ones)
    # ponytail: typo titles are deliberately DIFFERENT from the benchmark typo
    # queries ("hedphones", "kühlschrnak"). If a typo doc literally contained
    # the query string, Mongo $text would match it (1 hit) and the benchmark
    # self-check (mongo typo == 0, demonstrating no typo tolerance) would break.
    # The misspellings below still prove Meili indexes faulty data; the query
    # side proves Meili tolerates typos while Mongo cannot.
    named_typos = [
        ("electronics", "Wireless Headphones", "Wireless Hedfones", "en", 89),
        ("home", "Kühlschrank", "Kühlschrankk", "de", 510),
        ("home", "Aspirateur", "Aspirateaur", "fr", 125),
    ]
    for cat, correct, typo_title, lang, price in named_typos:
        docs.append(_doc(rng, len(docs) + 1, cat, typo_title, lang, price,
                         desc_extra=f"Typo of {correct.lower()}."))
    # ponytail: exclude Headphones/Kühlschrank from RANDOM typos so a random
    # delete/swap can never produce the literal benchmark typo queries
    # ("hedphones", "kühlschrnak"). Named typos above cover those products with
    # different misspellings. Ceiling: none — deterministic; upgrade path none.
    typo_pool = [b for b in BASE_PRODUCTS if b[1] not in ("Headphones", "Kühlschrank")]
    while len(docs) < 40:
        base = rng.choice(typo_pool)
        cat = base[0]
        lang = rng.choices(LANGS, weights=LANG_WEIGHTS)[0]
        name = base[{"en": 1, "de": 2, "fr": 3}[lang]]
        typo_title = _make_typo(name, rng)
        price = round(base[4] * rng.uniform(0.7, 1.3), 2)
        docs.append(_doc(rng, len(docs) + 1, cat, typo_title, lang, price,
                         desc_extra=""))

    # 2960 normal docs: pick base, language, adjective, description, rating, price
    while len(docs) < TARGET_N:
        base = rng.choice(BASE_PRODUCTS)
        cat = base[0]
        lang = rng.choices(LANGS, weights=LANG_WEIGHTS)[0]
        name = base[{"en": 1, "de": 2, "fr": 3}[lang]]
        if rng.random() < 0.5:
            title = f"{rng.choice(ADJ[lang])} {name}"
        else:
            title = name
        price = round(base[4] * rng.uniform(0.7, 1.3), 2)
        docs.append(_doc(rng, len(docs) + 1, cat, title, lang, price, ""))

    return docs


def _doc(rng, n, cat, title, lang, price, desc_extra):
    lower = title.lower()
    tpl = rng.choice(DESC_TPL[lang])
    desc = tpl.format(title=title, lower=lower)
    if desc_extra:
        desc = desc + " " + desc_extra
    rating = rng.randint(1, 5)
    return {
        "id": f"doc-{n:04d}",
        "title": title,
        "description": desc,
        "category": cat,
        "language": lang,
        "mongo_lang": MONGO_LANG[lang],
        "rating": rating,
        "price": price,
    }


# --- Mongo seeding ---
def seed_mongo(docs):
    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    client.admin.command("ping")
    coll = client[DB_NAME][COLL_NAME]
    coll.drop()
    coll.insert_many([dict(d) for d in docs])  # copies: insert_many adds _id
    count = coll.count_documents({})
    # compound text index over (title, description); per-doc language via mongo_lang override.
    coll.create_index(
        [("title", "text"), ("description", "text")],
        name="text_search",
        default_language="english",
        language_override="mongo_lang",
    )
    client.close()
    return count


# --- Atlas Search index (mongot) ---
# mongot self-syncs from mongod via change streams over gRPC — creating the
# search index on the collection is ALL the app does. mongot builds and maintains
# the Lucene index behind the scenes; no manual document sync needed.
SEARCH_INDEX_NAME = "products_search"


def create_atlas_search_index():
    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    coll = client[DB_NAME][COLL_NAME]
    # ponytail: dynamic:true covers text/fuzzy on all fields EXCEPT those with
    # explicit definitions (which replace the dynamic mapping for that field).
    # So title+description need BOTH string (for text/fuzzy) AND autocomplete
    # (for prefix/as-you-type) types explicitly. Other fields stay dynamic.
    coll.create_search_index({"name": SEARCH_INDEX_NAME, "definition": {
        "mappings": {
            "dynamic": True,
            "fields": {
                "title": [
                    {"type": "string", "analyzer": "lucene.standard"},
                    {"type": "autocomplete", "analyzer": "lucene.standard"},
                ],
                "description": [
                    {"type": "string", "analyzer": "lucene.standard"},
                    {"type": "autocomplete", "analyzer": "lucene.standard"},
                ],
            },
        },
    }})
    # poll until READY (mongot builds the Lucene index async)
    deadline = time.time() + 60
    while time.time() < deadline:
        for idx in coll.list_search_indexes():
            if idx["name"] == SEARCH_INDEX_NAME:
                status = idx.get("status", "UNKNOWN")
                if status == "READY":
                    client.close()
                    return status
                print(f"  search index status: {status}...")
        time.sleep(2)
    client.close()
    raise TimeoutError(f"search index '{SEARCH_INDEX_NAME}' did not become READY in 60s")


# --- Meili seeding ---
def _meili(method, path, body=None):
    url = f"{MEILI_URL}{path}"
    headers = {"Authorization": f"Bearer {MEILI_KEY}"}
    if body is None:
        r = requests.request(method, url, headers=headers, timeout=30)
    else:
        r = requests.request(method, url, headers=headers, json=body, timeout=30)
    return r


def _wait_task(task_uid):
    for _ in range(120):
        r = _meili("GET", f"/tasks/{task_uid}")
        data = r.json()
        if data["status"] in ("succeeded", "failed"):
            if data["status"] == "failed":
                raise RuntimeError(f"Meili task {task_uid} failed: {data.get('error')}")
            return
        time.sleep(0.5)
    raise TimeoutError(f"Meili task {task_uid} did not finish")


def seed_meili(docs):
    # ensure index exists; create only if missing (avoid the index_already_exists task failure)
    r = _meili("GET", f"/indexes/{MEILI_INDEX}")
    if r.status_code == 404:
        r = _meili("POST", "/indexes", {"uid": MEILI_INDEX, "primaryKey": "id"})
        r.raise_for_status()
        _wait_task(r.json()["taskUid"])
    elif r.status_code != 200:
        r.raise_for_status()

    # settings: searchable / filterable / sortable
    settings = {
        "searchableAttributes": ["title", "description"],
        "filterableAttributes": ["category", "language", "rating", "price"],
        "sortableAttributes": ["price", "rating"],
    }
    r = _meili("PATCH", f"/indexes/{MEILI_INDEX}/settings", settings)
    _wait_task(r.json()["taskUid"])

    # add documents (upsert by id)
    r = _meili("POST", f"/indexes/{MEILI_INDEX}/documents?primaryKey=id", docs)
    _wait_task(r.json()["taskUid"])

    # count via stats
    r = _meili("GET", f"/indexes/{MEILI_INDEX}/stats")
    return r.json().get("numberOfDocuments", 0)


def main(seed=True):
    docs = generate_docs()
    if seed:
        n_mongo = seed_mongo(docs)
        search_status = create_atlas_search_index()
        n_meili = seed_meili(docs)
        print(f"Generated {len(docs)} docs")
        print(f"Mongo  seeded: {n_mongo} docs in '{DB_NAME}.{COLL_NAME}'")
        print(f"Atlas Search index '{SEARCH_INDEX_NAME}': {search_status}")
        print(f"Meili  seeded: {n_meili} docs in index '{MEILI_INDEX}'")
    return docs


if __name__ == "__main__":
    docs = main(seed=True)
    # --- self-check ---
    assert len(docs) == TARGET_N, f"expected {TARGET_N}, got {len(docs)}"
    cats = set(d["category"] for d in docs)
    assert cats == {"electronics", "books", "home", "toys", "clothing", "sports"}, cats
    typo_titles = [d["title"] for d in docs if "hedfones" in d["title"].lower()
                   or "kühlschrankk" in d["title"].lower()
                   or "aspirateaur" in d["title"].lower()]
    assert len(typo_titles) >= 1, "no known typo doc found"
    n = len(docs)
    en = sum(1 for d in docs if d["language"] == "en") / n
    de = sum(1 for d in docs if d["language"] == "de") / n
    fr = sum(1 for d in docs if d["language"] == "fr") / n
    assert 0.55 <= en <= 0.65, f"en ratio {en:.3f} out of tolerance"
    assert 0.20 <= de <= 0.30, f"de ratio {de:.3f} out of tolerance"
    assert 0.10 <= fr <= 0.20, f"fr ratio {fr:.3f} out of tolerance"
    # verify Atlas Search index is READY and $search returns results
    client = MongoClient(MONGO_URL, serverSelectionTimeoutMS=5000)
    coll = client[DB_NAME][COLL_NAME]
    idxs = list(coll.list_search_indexes())
    assert any(i["name"] == SEARCH_INDEX_NAME and i["status"] == "READY" for i in idxs), \
        f"search index not READY: {idxs}"
    # smoke-test $search returns results
    hit = list(coll.aggregate([
        {"$search": {"index": SEARCH_INDEX_NAME, "text": {"query": "headphones", "path": ["title", "description"]}}},
        {"$limit": 1},
    ]))
    assert len(hit) >= 1, "$search for 'headphones' returned 0 hits"
    client.close()
    print(f"SELF-CHECK PASS: {n} docs, all 6 categories, typo docs={len(typo_titles)}, "
          f"lang ratios en={en:.2f} de={de:.2f} fr={fr:.2f}, search index READY, $search hits={len(hit)}")