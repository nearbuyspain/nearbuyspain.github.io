"""Build the compact product catalog used by the website chatbot.

Joins products.jsonl (one product per line) with stores.jsonl (store details) and writes
catalog.json, a compact file the static site loads and searches in the browser.

Usage: python build_catalog.py [products.jsonl] [output catalog.json]
"""

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).parent
PRODUCTS = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE.parent / "products.jsonl"
OUTPUT = Path(sys.argv[2]) if len(sys.argv) > 2 else HERE.parent / "nearbuyspain.github.io-main" / "catalog.json"
STORES = HERE / "stores.jsonl"

IMAGE_PREFIX = "https://cms.trackntake.com/image/productfinder/images/product/"
IMAGE_SUFFIX = "?filter=q60_fill_webp"
DISTRICTS = {"Arguelles": "Argüelles", "Salamanca": "Salamanca", "Tetuan": "Tetuán"}


def read_jsonl(path):
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def main():
    stores = {s["store_name"]: s for s in read_jsonl(STORES)}
    store_index, store_rows, categories, products = {}, [], [], []
    skipped = 0

    for p in read_jsonl(PRODUCTS):
        store = stores.get(p["store_name"])
        if store is None or store.get("operating_status") == "closed" or not p.get("stock") or p.get("price") is None:
            skipped += 1
            continue

        name = p["store_name"]
        if name not in store_index:
            store_index[name] = len(store_rows)
            store_rows.append({
                "n": name,
                "d": DISTRICTS.get(p["district"], p["district"]),
                "a": store.get("address") or "",
                "h": store.get("opening_hours_structured") or {},
                "m": store.get("google_maps_url") or "",
                # Coordinates for the walking-time estimate shown on product cards
                "y": round(float(store["latitude"]), 6) if store.get("latitude") else None,
                "x": round(float(store["longitude"]), 6) if store.get("longitude") else None,
            })

        category = p.get("product_category") or ""
        if category not in categories:
            categories.append(category)

        image = p.get("image_url") or ""
        if image.startswith(IMAGE_PREFIX):
            image = image[len(IMAGE_PREFIX):]
        if image.endswith(IMAGE_SUFFIX):
            image = image[: -len(IMAGE_SUFFIX)]

        products.append([" ".join(p["product_name"].split()), store_index[name], round(p["price"], 2),
                         int(p["stock"]), categories.index(category), image])

    catalog = {
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "image_prefix": IMAGE_PREFIX,
        "image_suffix": IMAGE_SUFFIX,
        "categories": categories,
        "stores": store_rows,
        "products": products,
    }
    OUTPUT.write_text(json.dumps(catalog, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(products)} products from {len(store_rows)} stores -> {OUTPUT} "
          f"({OUTPUT.stat().st_size / 1e6:.1f} MB, {skipped} skipped)")


if __name__ == "__main__":
    main()
