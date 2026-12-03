# Local stores scraper

Collects independent stores listed on LOVEO (formerly TracknTake) in the Argüelles, Salamanca and
Tetuán zones of Madrid. Educational project (ESCP Option E).

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Usage

```bash
python stores.py                 # fetch from the API, then build the outputs (~5 min)
python stores.py --from-cache    # rebuild the outputs from raw_stores.json, no network
python stores.py --skip-details  # faster fetch, but no phones or Google place IDs
```

Categories and keywords are in `taxonomy.json`. Filters and zones are constants at the top of `stores.py` (`ZONES`, `TARGET_DISTRICTS`,
`EXCLUDE_FOOD`, `EXCLUDE_CHAINS`, `MANUAL_EXCLUSIONS`). After changing them, use `--from-cache`.

## Outputs

| File | Content |
|---|---|
| `stores.csv` | Stores that pass the filters (UTF-8 with BOM, opens correctly in Excel) |
| `stores.jsonl` | Same stores, plus structured opening hours and sample products |
| `stores_all.jsonl` | Every store in the target districts, with `excluded` and `exclusion_reasons` |
| `raw_stores.json` | Raw API cache used by `--from-cache` |

## Field formats

| Field | Format | Example |
|---|---|---|
| `store_id` | LOVEO store ID, primary key | `3155` |
| `address` | `street, number[, extra], postal_code city` | `Calle de Rodríguez San Pedro, 71, 28015 Madrid` |
| `street` | Full street type, no abbreviations | `Calle del General Oráa` |
| `street_number`, `address_extra`, `postal_code`, `city` | Address components | `71`, `Local 2`, `28015`, `Madrid` |
| `address_precision` | `exact` (complete in the source), `approximate` (number or postal code taken from the nearest official address portal) or `incomplete` | `exact` |
| `address_source` | `google`, `loveo` (parsed from LOVEO text) or `cartociudad` (JSONL only) | `loveo` |
| `phone` | [E.164](https://en.wikipedia.org/wiki/E.164), for storage, links and matching | `+34912542858` |
| `phone_display` | International format, for people | `+34 912 54 28 58` |
| `phone_type` | `mobile`, `landline` or `other` | `landline` |
| `opening_hours` | Consecutive days with identical hours grouped | `Mon-Fri: 10:00-20:00 \| Sat-Sun: Closed` |
| `category`, `secondary_category` | Our taxonomy (see below); secondary is empty unless clearly relevant | `Footwear`, `Jewelry & Accessories` |
| `google_maps_url` | Opens the exact Google Maps place | |
| `last_review_date` | Newest Google review date known to LOVEO | `2026-11-16` |
| `operating_status` | `active`, `verify` (doubtful, check by hand) or `closed` (excluded) | `active` |
| `status_notes` | Why a store needs checking, or the manual check result | `no_reviews_last_year` |

## Categories

Categories, keywords, food keywords and chain names live in `taxonomy.json`, so they can be edited
without touching the code. Each store is scored from three signals:

- LOVEO's own store category, mapped to ours through the `loveo` lists (5 points)
- a keyword in the store name (5 points)
- the share of its 20 sample products that match a keyword (up to 10 points)

Categories below 2 points are ignored; stores without enough evidence get `Other Retail`.
Store categories are provisional until the products scraper adds LOVEO's per-product categories.

## Address completion

When LOVEO's address lacks a street number or postal code, the store coordinates are
reverse-geocoded with [CartoCiudad](https://www.cartociudad.es) (Instituto Geográfico Nacional,
free, no key). The number is only used when the nearest portal is on the same street.
Data © Instituto Geográfico Nacional, CC BY 4.0.

## Operating status

A store is marked `verify` when LOVEO's daily sync with Google fails (`google_sync_failed`), it has
no reviews (`no_reviews`) or no review in the last year (`no_reviews_last_year`); `closed` when
Google reports it closed. Results of checking stores by hand go in `manual_checks.json`
(`active`, `verify` or `closed`, with a date and a note) and override the automatic status.

## Google Places (optional)

LOVEO's addresses are free text: some lack the postal code or street number. With a Google Maps
API key, addresses are taken from Google Places using each store's `place_id`, and missing phones
are filled in from Google:

```bash
export GOOGLE_MAPS_API_KEY="your-key"   # Google Cloud Console > enable "Places API (New)"
python stores.py
```

Responses are cached in `raw_stores.json`, so each place is requested only once. Check Google's
current pricing and terms before running it.

## Website catalog

`build_catalog.py` joins the scraped products (`../products.jsonl`) with `stores.jsonl` and writes
`catalog.json` into the website folder. The site's chatbot loads that file and searches it in the
browser (no API key, answers only from the real inventory). Closed stores are skipped.

```bash
python build_catalog.py                                  # default paths
python build_catalog.py path/to/products.jsonl out.json  # custom paths
```
