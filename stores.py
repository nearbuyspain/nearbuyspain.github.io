"""Scrape independent stores listed on LOVEO (formerly TracknTake) in target Madrid zones.

Pipeline:
    1. fetch  -> raw API responses are cached in raw_stores.json
    2. build  -> normalize, classify and flag stores
    3. export -> stores.csv / stores.jsonl (kept) and stores_all.jsonl (everything, with reasons)

Usage:
    python stores.py                 # fetch + build + export
    python stores.py --from-cache    # rebuild outputs from raw_stores.json, no network
    python stores.py --skip-details  # faster fetch without per-store detail pages

Set GOOGLE_MAPS_API_KEY to standardize addresses with Google Places (see README.md).
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import math
import os
import random
import re
import time
import unicodedata
from collections import Counter
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Optional
from urllib.parse import quote

import phonenumbers
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("stores")

# --------------------------------------------------------------------------- config

API_BASE = "https://cms.trackntake.com/api/v2"
LIST_URL = f"{API_BASE}/custom/stores-with-products"
DETAIL_URL = f"{API_BASE}/stores/{{store_id}}"
STORE_URL = "https://www.trackntake.com/store/{store_id}?lang=es"
PLACES_URL = "https://places.googleapis.com/v1/places/{place_id}"
PLACES_FIELDS = "formattedAddress,addressComponents,googleMapsUri,internationalPhoneNumber"

BASE_DIR = Path(__file__).resolve().parent
RAW_CACHE = BASE_DIR / "raw_stores.json"
OUTPUT_CSV = BASE_DIR / "stores.csv"
OUTPUT_JSONL = BASE_DIR / "stores.jsonl"
OUTPUT_ALL_JSONL = BASE_DIR / "stores_all.jsonl"

PAGE_SIZE = 20  # API maximum
PRODUCTS_PER_STORE = 20  # API maximum; used only to classify stores
GEOCODER_URL = "https://www.cartociudad.es/geocoder/api/geocoder/reverseGeocode"
MAX_PAGES = 100
REQUEST_DELAY = (0.8, 1.6)
DETAIL_FIELDS = (
    "phone", "place_id", "instagram_link", "parent_store_id", "status", "business_status",
    "business_closure_status", "business_status_updated_at", "opening_times_update_result",
    "opening_times_updated_at",
)
STALE_REVIEWS_DAYS = 365


@dataclass(frozen=True)
class Zone:
    name: str
    lat: float
    lng: float
    radius_km: int  # the API rejects non-integer distances


ZONES = (
    Zone("Arguelles", 40.431500, -3.716500, 2),
    Zone("Salamanca", 40.427532, -3.680012, 2),
    Zone("Tetuan", 40.455000, -3.702500, 2),
)
TARGET_DISTRICTS = {"Moncloa - Aravaca", "Chamberí", "Salamanca", "Tetuán"}

EXCLUDE_FOOD = True
EXCLUDE_CHAINS = True
MAX_BRANCHES = 2
CLOSED_STATUSES = {"CLOSED_TEMPORARILY", "CLOSED_PERMANENTLY"}
MANUAL_EXCLUSIONS = {2724, 2125, 2712, 2651, 1900, 3231, 2674, 2083, 2825, 2472}

HEADERS = {
    "Accept": "application/json",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
    "User-Agent": "Mozilla/5.0 (compatible; local-stores-student-research/1.0)",
}

DAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")

# Abbreviated street types used in Google-style Spanish addresses.
STREET_TYPES = {
    "c.": "Calle", "cl.": "Calle", "c/": "Calle", "calle": "Calle",
    "av.": "Avenida", "avda.": "Avenida", "avenida": "Avenida",
    "p.º": "Paseo", "pº": "Paseo", "paseo": "Paseo",
    "pl.": "Plaza", "pza.": "Plaza", "plaza": "Plaza",
    "gta.": "Glorieta", "glorieta": "Glorieta",
    "pje.": "Pasaje", "pasaje": "Pasaje",
    "ctra.": "Carretera", "carretera": "Carretera",
    "rda.": "Ronda", "ronda": "Ronda",
    "trav.": "Travesía", "travesia": "Travesía",
}

# Abbreviations inside street names.
NAME_ABBREVIATIONS = {
    "Gral.": "General", "Dr.": "Doctor", "Sta.": "Santa", "Sto.": "Santo",
    "Pdte.": "Presidente", "Cdte.": "Comandante", "Ntra.": "Nuestra", "Sra.": "Señora",
}
NAME_ABBREVIATION_RE = re.compile("|".join(rf"(?<!\w){re.escape(a)}" for a in NAME_ABBREVIATIONS))

LOWERCASE_STREET_WORDS = {"de", "del", "la", "las", "los", "el", "y"}

# Category scoring: LOVEO's store category and a keyword in the store name add a fixed score;
# products add up to SCORE_PRODUCTS in proportion to the share of sample products that match.
SCORE_LOVEO_CATEGORY = 5
SCORE_NAME = 5
SCORE_PRODUCTS = 10
MIN_CATEGORY_SCORE = 2  # e.g. 20% of products; a single stray match is not enough

CSV_FIELDS = [
    "store_id", "store_name", "category", "secondary_category", "zone", "district",
    "address", "street", "street_number", "address_extra", "postal_code", "city", "address_precision",
    "latitude", "longitude", "phone", "phone_display", "phone_type", "opening_hours",
    "rating", "reviews_count", "last_review_date", "operating_status", "status_notes",
    "instagram", "google_place_id", "google_maps_url", "store_url",
]


# --------------------------------------------------------------------------- text helpers

def normalize(text: object) -> str:
    """Lowercase, strip accents and collapse whitespace."""
    clean = unicodedata.normalize("NFKD", str(text or "").strip().lower())
    clean = "".join(c for c in clean if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", clean)


def compact(text: object) -> str:
    return re.sub(r"[^a-z0-9]", "", normalize(text))


def keyword_pattern(words: Iterable[str]) -> re.Pattern:
    """Whole-word matcher (plural allowed); a trailing * turns a keyword into a word prefix."""
    parts = []
    for word in map(normalize, words):
        if word.endswith("*"):
            parts.append(rf"(?<![a-z0-9]){re.escape(word[:-1])}")
        else:
            parts.append(rf"(?<![a-z0-9]){re.escape(word)}(?:s|es)?(?![a-z0-9])")
    return re.compile("|".join(parts)) if parts else re.compile(r"(?!x)x")


TAXONOMY = json.loads((BASE_DIR / "taxonomy.json").read_text(encoding="utf-8"))
MANUAL_CHECKS_FILE = BASE_DIR / "manual_checks.json"
MANUAL_CHECKS = (
    json.loads(MANUAL_CHECKS_FILE.read_text(encoding="utf-8"))["checks"] if MANUAL_CHECKS_FILE.exists() else {}
)
FALLBACK_CATEGORY = TAXONOMY["fallback_category"]
FOOD_CATEGORY = "Food & Drinks"
CATEGORY_RES = {name: keyword_pattern(spec["keywords"]) for name, spec in TAXONOMY["categories"].items()}
LOVEO_TO_CATEGORY = {
    normalize(loveo): name for name, spec in TAXONOMY["categories"].items() for loveo in spec["loveo"]
}
FOOD_RE = keyword_pattern(TAXONOMY["food_keywords"])
CHAIN_RE = keyword_pattern(TAXONOMY["chain_names"])
TARGET_DISTRICT_KEYS = {compact(d) for d in TARGET_DISTRICTS}
POSTAL_CODE_RE = re.compile(r"\b(28\d{3})\b")
ANY_POSTAL_CODE_RE = re.compile(r"\b\d{5}\b")
STREET_NUMBER_RE = re.compile(r"^(\d+[A-Za-z]?|s/n)\b\s*(.*)$", re.IGNORECASE)


def to_float(value: object) -> Optional[float]:
    try:
        return round(float(value), 7)
    except (TypeError, ValueError):
        return None


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lng2 - lng1) / 2) ** 2
    return 2 * 6371.0 * math.asin(math.sqrt(a))


def nearest_zone(lat: Optional[float], lng: Optional[float]) -> Optional[str]:
    if lat is None or lng is None:
        return None
    return min(ZONES, key=lambda z: haversine_km(lat, lng, z.lat, z.lng)).name


# --------------------------------------------------------------------------- http

def make_session() -> requests.Session:
    session = requests.Session()
    session.headers.update(HEADERS)
    retry = Retry(
        total=5,
        backoff_factor=2,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=("GET",),
        respect_retry_after_header=True,
    )
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session


def pause() -> None:
    time.sleep(random.uniform(*REQUEST_DELAY))


def get_json(session: requests.Session, url: str, **kwargs) -> dict:
    response = session.get(url, timeout=20, **kwargs)
    if 400 <= response.status_code < 500:
        raise RuntimeError(f"{response.status_code} from {url}: {response.text[:300]}")
    response.raise_for_status()
    return response.json()


# --------------------------------------------------------------------------- fetch

def fetch_zone(session: requests.Session, zone: Zone) -> list[dict]:
    """Return every store within the zone radius (results are sorted by distance)."""
    stores: list[dict] = []
    for page in range(1, MAX_PAGES + 1):
        params = {
            "page": page,
            "limit": PAGE_SIZE,
            "products_limit": PRODUCTS_PER_STORE,
            "latitude": zone.lat,
            "longitude": zone.lng,
            "distance": zone.radius_km,
        }
        data = get_json(session, LIST_URL, params=params).get("data")
        if not isinstance(data, list):
            raise ValueError(f"Unexpected response on page {page}: {str(data)[:200]}")
        stores.extend(item for item in data if isinstance(item, dict))
        if len(data) < PAGE_SIZE:  # a short page is the last one
            return stores
        pause()
    log.warning("Reached MAX_PAGES in %s; results may be truncated", zone.name)
    return stores


def fetch_details(session: requests.Session, store_ids: list[int]) -> dict[str, dict]:
    details: dict[str, dict] = {}
    for index, store_id in enumerate(store_ids, 1):
        try:
            data = get_json(session, DETAIL_URL.format(store_id=store_id)).get("data") or {}
            detail = {key: data.get(key) for key in DETAIL_FIELDS}
            # Only the newest review date is kept: reviews contain reviewers' personal data.
            review_times = [r["time"] for r in data.get("store_reviews") or [] if isinstance(r.get("time"), int)]
            detail["last_review_at"] = (
                datetime.fromtimestamp(max(review_times), timezone.utc).date().isoformat() if review_times else None
            )
            details[str(store_id)] = detail
        except (requests.RequestException, RuntimeError, ValueError) as err:
            log.warning("Detail %s failed: %s", store_id, err)
        if index % 50 == 0:
            log.info("  details %d/%d", index, len(store_ids))
        pause()
    return details


def fetch_google_places(place_ids: Iterable[str], api_key: str, cached: dict[str, dict]) -> dict[str, dict]:
    """Fetch Google Places data, reusing cached entries so each place is paid for only once."""
    places = dict(cached)
    pending = sorted({pid for pid in place_ids if pid and pid not in places})
    log.info("Google Places: %d cached, %d to fetch", len(places), len(pending))
    with requests.Session() as session:
        session.headers.update({"X-Goog-Api-Key": api_key, "X-Goog-FieldMask": PLACES_FIELDS})
        for place_id in pending:
            try:
                places[place_id] = get_json(
                    session, PLACES_URL.format(place_id=place_id), params={"languageCode": "es", "regionCode": "ES"}
                )
            except (requests.RequestException, RuntimeError, ValueError) as err:
                log.warning("Google Places %s failed: %s", place_id, err)
            time.sleep(0.1)
    return places


def fetch_geocodes(session: requests.Session, stores: dict[str, dict], cached: dict[str, dict]) -> dict[str, dict]:
    """Reverse-geocode stores whose address lacks a street number or postal code (CartoCiudad, IGN)."""
    geocodes = dict(cached)
    for key, store in stores.items():
        address = address_from_text(store.get("location") or "", store.get("district") or "")
        if key in geocodes or (address["street_number"] and address["postal_code"]):
            continue
        lat, lng = to_float(store.get("latitude")), to_float(store.get("longitude"))
        if lat is None or lng is None:
            continue
        try:
            data = get_json(session, GEOCODER_URL, params={"lat": lat, "lon": lng})
            geocodes[key] = {k: data.get(k) for k in ("tip_via", "address", "portalNumber", "postalCode")}
        except (requests.RequestException, RuntimeError, ValueError) as err:
            log.warning("Geocoding %s failed: %s", key, err)
        time.sleep(0.3)
    return geocodes


def in_target_district(store: dict) -> bool:
    return compact(store.get("district")) in TARGET_DISTRICT_KEYS


def fetch_all(with_details: bool) -> dict:
    previous = json.loads(RAW_CACHE.read_text(encoding="utf-8")) if RAW_CACHE.exists() else {}
    stores: dict[str, dict] = {}

    with make_session() as session:
        for zone in ZONES:
            log.info("Zone %s (%d km)", zone.name, zone.radius_km)
            for item in fetch_zone(session, zone):
                key = str(item.get("id") or "")
                if not key.isdigit():
                    continue
                # Overlapping zones return the same store; keep the copy with more sample products.
                if len(item.get("products") or []) >= len((stores.get(key) or {}).get("products") or []):
                    stores[key] = item
            pause()

        details = previous.get("details", {})
        if with_details:
            target_ids = [int(k) for k, s in stores.items() if in_target_district(s)]
            log.info("Fetching details for %d stores", len(target_ids))
            details = fetch_details(session, target_ids)

        target_stores = {k: s for k, s in stores.items() if in_target_district(s)}
        geocodes = fetch_geocodes(session, target_stores, previous.get("geocodes", {}))

    google = previous.get("google", {})
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY")
    if api_key:
        google = fetch_google_places((d.get("place_id") for d in details.values()), api_key, google)

    raw = {
        "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "zones": [asdict(z) for z in ZONES],
        "stores": stores,
        "details": details,
        "google": google,
        "geocodes": geocodes,
    }
    RAW_CACHE.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    log.info("Cached %d unique stores in %s", len(stores), RAW_CACHE.name)
    return raw


# --------------------------------------------------------------------------- normalization

def parse_opening_hours(raw_hours: object) -> tuple[str, dict[str, list[dict]]]:
    """Return ('Mon-Fri: 10:00-20:00 | Sat-Sun: Closed', {'Mon': [{'open', 'close'}], ...})."""
    structured: dict[str, list[dict]] = {}
    for entry in raw_hours if isinstance(raw_hours, list) else []:
        if not isinstance(entry, dict):
            continue
        day = 7 if entry.get("day") == 0 else entry.get("day")  # Sunday may arrive as 0
        if day not in range(1, 8):
            continue
        slots = [
            {"open": slot["opening_time"][:5], "close": slot["closing_time"][:5]}
            for slot in entry.get("hours") or []
            if isinstance(slot, dict) and slot.get("opening_time") and slot.get("closing_time")
        ]
        if slots:
            structured.setdefault(DAY_NAMES[day - 1], []).extend(slots)

    if not structured:
        return "", {}

    groups: list[list[str]] = []  # [first_day, last_day, schedule]
    for day in DAY_NAMES:
        slots = structured.get(day)
        schedule = ", ".join(f"{s['open']}-{s['close']}" for s in slots) if slots else "Closed"
        if groups and groups[-1][2] == schedule:
            groups[-1][1] = day
        else:
            groups.append([day, day, schedule])
    text = " | ".join(f"{a if a == b else f'{a}-{b}'}: {s}" for a, b, s in groups)
    return text, structured


def normalize_phone(raw: object) -> dict:
    """Return the phone in E.164 (for storage), international display format and line type."""
    empty = {"phone": None, "phone_display": None, "phone_type": None}
    digits = re.sub(r"\D", "", str(raw or ""))
    digits = re.sub(r"^00", "", digits)
    digits = re.sub(r"^(34)+(?=\d{9}$)", "", digits)  # drops "34" and duplicated "3434" prefixes
    if not digits:
        return empty
    try:
        number = phonenumbers.parse(digits if len(digits) == 9 else f"+{digits}", "ES")
    except phonenumbers.NumberParseException:
        return empty
    if not phonenumbers.is_valid_number(number):
        return empty
    phone_type = {
        phonenumbers.PhoneNumberType.MOBILE: "mobile",
        phonenumbers.PhoneNumberType.FIXED_LINE: "landline",
    }.get(phonenumbers.number_type(number), "other")
    return {
        "phone": phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164),
        "phone_display": phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.INTERNATIONAL),
        "phone_type": phone_type,
    }


def expand_street(part: str) -> Optional[str]:
    """'C. de Goya' -> 'Calle de Goya'; None if the text does not start with a street type."""
    first, _, rest = part.strip().partition(" ")
    street_type = STREET_TYPES.get(first.lower()) or STREET_TYPES.get(normalize(first))
    if not street_type or not rest:
        return None
    return f"{street_type} {NAME_ABBREVIATION_RE.sub(lambda m: NAME_ABBREVIATIONS[m.group()], rest)}"


def format_address(address: dict) -> Optional[str]:
    """'Calle de Goya, 53, Local 2, 28001 Madrid'."""
    if not address["street"]:
        return None
    locality = " ".join(p for p in (address["postal_code"], address["city"]) if p)
    parts = (address["street"], address["street_number"], address["address_extra"], locality)
    return ", ".join(p for p in parts if p)


def address_from_text(raw: str, district: str) -> dict:
    """Best-effort parse of LOVEO's free-text address (usually a Google-style string)."""
    parts = [p.strip() for p in raw.split(",") if p.strip()]
    postal_match = POSTAL_CODE_RE.search(raw)
    street = number = extra = None

    # Some shops prefix the address with their own name; skip ahead to the street.
    start = next((i for i, p in enumerate(parts) if expand_street(p)), None)
    if start is not None:
        street = expand_street(parts[start])
        tail = parts[start + 1:]
        number_match = STREET_NUMBER_RE.match(tail[0]) if tail else None
        if number_match:
            number = number_match.group(1).upper()
            tail[0] = number_match.group(2)  # e.g. "33 Sótano" keeps "Sótano" as extra info
        noise = {compact(district), "madrid", "spain", "espana"}
        extras = [
            p for p in tail
            if p and compact(p) not in noise and not ANY_POSTAL_CODE_RE.search(p) and not expand_street(p)
        ]
        extra = ", ".join(extras) or None

    return {
        "street": street,
        "street_number": number,
        "address_extra": extra,
        "postal_code": postal_match.group(1) if postal_match else None,
        "city": "Madrid",
        "address_source": "loveo",
    }


def address_from_google(place: dict) -> Optional[dict]:
    components = {
        component_type: component.get("longText")
        for component in place.get("addressComponents") or []
        for component_type in component.get("types") or []
    }
    if not components.get("route"):
        return None
    return {
        "street": components["route"],
        "street_number": components.get("street_number"),
        "address_extra": components.get("subpremise"),
        "postal_code": components.get("postal_code"),
        "city": components.get("locality") or "Madrid",
        "address_source": "google",
    }


def complete_address(address: dict, geocode: Optional[dict]) -> dict:
    """Fill a missing street number or postal code from the nearest official address portal."""
    complete = bool(address["street"] and address["street_number"] and address["postal_code"])
    if complete or not geocode or address["address_source"] == "google":
        return {**address, "address_precision": "exact" if complete else "incomplete"}

    filled = dict(address)
    geo_street = " ".join(
        word if word in LOWERCASE_STREET_WORDS else word.capitalize()
        for word in f"{geocode.get('tip_via') or ''} {geocode.get('address') or ''}".lower().split()
    )
    portal = str(geocode["portalNumber"]) if geocode.get("portalNumber") else None
    if not filled["street"]:
        filled.update(street=geo_street or None, street_number=portal, address_source="cartociudad")
    elif not filled["street_number"] and compact(geocode.get("address")) in compact(filled["street"]):
        filled["street_number"] = portal  # only when the nearest portal is on the same street
    filled["postal_code"] = filled["postal_code"] or geocode.get("postalCode")

    changed = filled != address
    still_complete = bool(filled["street"] and filled["street_number"] and filled["postal_code"])
    filled["address_precision"] = "approximate" if changed and still_complete else "incomplete"
    return filled


def classify(name: str, loveo_category: str, products: list[str], is_food: bool) -> tuple[str, Optional[str]]:
    """Return (category, secondary_category) by scoring LOVEO's category, the name and the products."""
    scores: dict[str, int] = {}

    def add(category: Optional[str], points: int) -> None:
        if category and points > 0:
            scores[category] = scores.get(category, 0) + points

    add(LOVEO_TO_CATEGORY.get(normalize(loveo_category)), SCORE_LOVEO_CATEGORY)
    normalized_name = normalize(name)
    normalized_products = [normalize(p) for p in products]
    for category, regex in CATEGORY_RES.items():
        if regex.search(normalized_name):
            add(category, SCORE_NAME)
        if normalized_products:
            share = sum(1 for p in normalized_products if regex.search(p)) / len(normalized_products)
            add(category, SCORE_PRODUCTS * share)
    if is_food:
        scores[FOOD_CATEGORY] = max(scores.values(), default=0) + 1

    ranked = [(c, s) for c, s in sorted(scores.items(), key=lambda kv: -kv[1]) if s >= MIN_CATEGORY_SCORE]
    if not ranked:
        return FALLBACK_CATEGORY, None
    secondary = ranked[1][0] if len(ranked) > 1 and ranked[1][1] >= ranked[0][1] / 2 else None
    return ranked[0][0], secondary


def is_food_store(name: str, loveo_category: str, products: list[str]) -> bool:
    # A florist selling one bouquet with chocolates is not a food store: products must be a majority.
    if LOVEO_TO_CATEGORY.get(normalize(loveo_category)) == FOOD_CATEGORY or FOOD_RE.search(normalize(name)):
        return True
    food_products = sum(1 for product in products if FOOD_RE.search(normalize(product)))
    return bool(products) and food_products / len(products) >= 0.5


def exclusion_reasons(store_id: int, name: str, is_food: bool, detail: dict, name_count: int) -> list[str]:
    reasons = []
    if store_id in MANUAL_EXCLUSIONS:
        reasons.append("manual")
    if CHAIN_RE.search(normalize(name)):
        reasons.append("chain:blacklist")
    if name_count > MAX_BRANCHES:
        reasons.append(f"chain:{name_count}_branches")
    if detail.get("parent_store_id"):
        reasons.append("chain:parent_store")
    if is_food:
        reasons.append("food")
    closure = google_business_status(detail)
    if closure in CLOSED_STATUSES:
        reasons.append(f"closed:{closure}")
    elif detail.get("status") not in (None, "active"):
        reasons.append(f"inactive:{detail.get('status')}")
    return reasons


def google_business_status(detail: dict) -> str:
    return (detail.get("business_status") or detail.get("business_closure_status") or "").upper()


def operating_status(detail: dict, fetched_at: Optional[str]) -> tuple[str, list[str]]:
    """Return ('closed' | 'verify' | 'active', notes) from Google's status and activity signals."""
    if google_business_status(detail) in CLOSED_STATUSES:
        return "closed", [google_business_status(detail).lower()]
    if not detail:
        return "verify", ["no_details"]

    notes = []
    sync = detail.get("opening_times_update_result")
    if sync and sync != "Updated":  # LOVEO's daily sync with Google no longer finds the place
        notes.append("google_sync_failed")
    last_review = detail.get("last_review_at")
    reference = datetime.fromisoformat(fetched_at).date() if fetched_at else datetime.now(timezone.utc).date()
    if not last_review:
        notes.append("no_reviews")
    elif (reference - datetime.fromisoformat(last_review).date()).days > STALE_REVIEWS_DAYS:
        notes.append("no_reviews_last_year")
    return ("verify" if notes else "active"), notes


def is_excluded(reasons: list[str]) -> bool:
    return any(
        reason.startswith(("manual", "closed", "inactive"))
        or (EXCLUDE_CHAINS and reason.startswith("chain"))
        or (EXCLUDE_FOOD and reason == "food")
        for reason in reasons
    )


def build_record(store_id: int, store: dict, sources: dict, name_count: int, fetched_at: str) -> dict:
    detail, place = sources["detail"], sources["place"]
    name = (store.get("name") or "").strip()
    district = (store.get("district") or "").strip()
    raw_address = (store.get("location") or "").strip()
    lat, lng = to_float(store.get("latitude")), to_float(store.get("longitude"))
    loveo_category = ((store.get("main_category") or {}).get("name_locale") or "").strip()
    products = [p["name"].strip() for p in store.get("products") or [] if isinstance(p, dict) and p.get("name")]
    hours_text, hours_structured = parse_opening_hours(store.get("open_hours"))

    address = address_from_google(place) or address_from_text(raw_address, district)
    address = complete_address(address, sources["geocode"])
    phone = normalize_phone(detail.get("phone"))
    if not phone["phone"]:
        phone = normalize_phone(place.get("internationalPhoneNumber"))

    place_id = detail.get("place_id")
    maps_url = place.get("googleMapsUri") or (
        f"https://www.google.com/maps/search/?api=1&query={quote(name)}&query_place_id={place_id}"
        if place_id else None
    )
    is_food = is_food_store(name, loveo_category, products)
    category, secondary_category = classify(name, loveo_category, products, is_food)
    reasons = exclusion_reasons(store_id, name, is_food, detail, name_count)
    status, status_notes = operating_status(detail, fetched_at)
    manual = MANUAL_CHECKS.get(str(store_id))
    if manual:
        status, status_notes = manual["status"], [f"manual check {manual['checked']}: {manual['note']}"]
    if status == "closed" and not any(r.startswith("closed") for r in reasons):
        reasons.append("closed:verified")

    return {
        "store_id": store_id,
        "store_name": name,
        "category": category,
        "secondary_category": secondary_category,
        "loveo_category": loveo_category,
        "zone": nearest_zone(lat, lng),
        "district": district,
        "address": format_address(address) or raw_address,
        **address,
        "address_raw": raw_address,
        "latitude": lat,
        "longitude": lng,
        **phone,
        "opening_hours": hours_text,
        "opening_hours_structured": hours_structured,
        "rating": store.get("rating"),
        "reviews_count": store.get("reviews_count"),
        "last_review_date": detail.get("last_review_at"),
        "operating_status": status,
        "status_notes": ", ".join(status_notes),
        "instagram": detail.get("instagram_link"),
        "google_place_id": place_id,
        "google_maps_url": maps_url,
        "store_url": STORE_URL.format(store_id=store_id),
        "sample_products": products,
        "is_food": is_food,
        "excluded": is_excluded(reasons),
        "exclusion_reasons": reasons,
        "fetched_at": fetched_at,
    }


def build(raw: dict) -> list[dict]:
    stores, details, google = raw["stores"], raw.get("details", {}), raw.get("google", {})
    geocodes = raw.get("geocodes", {})

    # Counted over every fetched store (other districts included): a stronger chain signal.
    name_counts: dict[str, int] = {}
    for store in stores.values():
        key = normalize(store.get("name"))
        name_counts[key] = name_counts.get(key, 0) + 1

    records = []
    for key, store in stores.items():
        if not in_target_district(store):
            continue
        detail = details.get(key, {})
        sources = {
            "detail": detail,
            "place": google.get(detail.get("place_id") or "", {}),
            "geocode": geocodes.get(key),
        }
        name_count = name_counts[normalize(store.get("name"))]
        records.append(build_record(int(key), store, sources, name_count, raw.get("fetched_at")))

    records.sort(key=lambda r: (normalize(r["zone"]), normalize(r["store_name"])))
    return records


# --------------------------------------------------------------------------- export

def write_jsonl(path: Path, rows: list[dict]) -> None:
    with path.open("w", encoding="utf-8") as file:
        file.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def log_summary(records: list[dict], kept: list[dict]) -> None:
    flags = Counter(reason.split(":")[0] for r in records for reason in r["exclusion_reasons"])
    log.info("%d stores in target districts -> %d exported", len(records), len(kept))
    log.info("  zones: %s", dict(Counter(r["zone"] for r in kept)))
    log.info("  exclusion flags: %s", dict(flags))
    log.info("  categories: %s", dict(Counter(r["category"] for r in kept).most_common()))
    log.info("  address precision: %s", dict(Counter(r["address_precision"] for r in kept)))
    log.info("  operating status: %s", dict(Counter(r["operating_status"] for r in kept)))
    log.info("  valid phones: %d | missing opening hours: %d",
             sum(1 for r in kept if r["phone"]), sum(1 for r in kept if not r["opening_hours"]))


def export(records: list[dict]) -> None:
    kept = [r for r in records if not r["excluded"]]
    write_jsonl(OUTPUT_ALL_JSONL, records)
    write_jsonl(OUTPUT_JSONL, kept)
    with OUTPUT_CSV.open("w", newline="", encoding="utf-8-sig") as file:  # BOM so Excel detects UTF-8
        writer = csv.DictWriter(file, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(kept)
    log_summary(records, kept)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--from-cache", action="store_true", help="rebuild outputs from raw_stores.json")
    parser.add_argument("--skip-details", action="store_true", help="skip per-store detail pages (no phones)")
    args = parser.parse_args()

    if args.from_cache:
        if not RAW_CACHE.exists():
            raise SystemExit(f"{RAW_CACHE.name} not found; run without --from-cache first")
        raw = json.loads(RAW_CACHE.read_text(encoding="utf-8"))
        log.info("Using cache from %s", raw.get("fetched_at"))
    else:
        raw = fetch_all(with_details=not args.skip_details)

    export(build(raw))


if __name__ == "__main__":
    main()
