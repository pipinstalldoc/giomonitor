#!/usr/bin/env python3
"""Scarica il catalogo Mega Comics, conserva l'ultimo snapshot e avvisa Discord."""

from __future__ import annotations

import csv
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
PRODUCTS_FILE = DATA_DIR / "products.json"
PRICE_HISTORY_FILE = DATA_DIR / "price_history.csv"
DEFAULT_SITE = "https://megacomics.eu"
PAGE_SIZE = 100
PAGE_DELAY_SECONDS = 0.25
REQUEST_TIMEOUT_SECONDS = 30
MAX_RETRIES = 5
CSV_COLUMNS = [
    "observed_at",
    "event",
    "product_id",
    "name",
    "url",
    "franchises",
    "currency",
    "old_current_price",
    "new_current_price",
    "old_regular_price",
    "new_regular_price",
]

FRANCHISES = {
    "One Piece": re.compile(r"one[\s-]*piece", re.IGNORECASE),
    "Pokémon": re.compile(r"pok[eé]mon", re.IGNORECASE),
    "Dragon Ball": re.compile(r"dragon[\s-]*ball", re.IGNORECASE),
}
FRANCHISE_COLORS = {
    "One Piece": 0xD73535,
    "Pokémon": 0xE2B829,
    "Dragon Ball": 0xE87928,
    "Altro": 0x5865F2,
}


def now_utc() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def decode_text(value: Any) -> str:
    return html.unescape(str(value or "")).strip()


def format_minor_units(value: Any, minor_unit: Any) -> str | None:
    if value in (None, ""):
        return None
    try:
        digits = int(minor_unit) if minor_unit not in (None, "") else 2
        amount = Decimal(str(value)) / (Decimal(10) ** digits)
        return f"{amount:.{digits}f}"
    except (InvalidOperation, ValueError, TypeError):
        return None


def detect_franchises(raw: dict[str, Any]) -> list[str]:
    searchable = " ".join(
        [
            decode_text(raw.get("name")),
            decode_text(raw.get("slug")),
            decode_text(raw.get("description")),
            *(decode_text(item.get("name")) for item in raw.get("categories", [])),
            *(decode_text(item.get("name")) for item in raw.get("tags", [])),
        ]
    )
    return [label for label, pattern in FRANCHISES.items() if pattern.search(searchable)]


def normalize_product(raw: dict[str, Any]) -> dict[str, Any]:
    prices = raw.get("prices") or {}
    minor_unit = prices.get("currency_minor_unit", 2)
    images = raw.get("images") or []
    return {
        "id": int(raw["id"]),
        "name": decode_text(raw.get("name")),
        "slug": decode_text(raw.get("slug")),
        "sku": decode_text(raw.get("sku")),
        "url": decode_text(raw.get("permalink")),
        "current_price": format_minor_units(prices.get("price"), minor_unit),
        "regular_price": format_minor_units(prices.get("regular_price"), minor_unit),
        "currency": decode_text(prices.get("currency_code")) or "EUR",
        "on_sale": bool(raw.get("on_sale")),
        "in_stock": bool(raw.get("is_in_stock")),
        "categories": [decode_text(item.get("name")) for item in raw.get("categories", [])],
        "tags": [decode_text(item.get("name")) for item in raw.get("tags", [])],
        "franchises": detect_franchises(raw),
        "image": decode_text(images[0].get("src")) if images else "",
    }


def retry_delay(response_headers: Any, attempt: int) -> float:
    if response_headers:
        raw = response_headers.get("Retry-After")
        if raw:
            try:
                return min(max(float(raw), 0.5), 60.0)
            except ValueError:
                pass
    return min(2**attempt, 30)


def get_json(url: str) -> tuple[Any, Any]:
    for attempt in range(MAX_RETRIES + 1):
        request = Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "MegaComicsCatalogWatcher/1.0 (+https://megacomics.eu/shop/)",
            },
        )
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
                return payload, response.headers
        except HTTPError as exc:
            retryable = exc.code == 429 or 500 <= exc.code < 600
            if not retryable or attempt == MAX_RETRIES:
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                raise RuntimeError(f"Risposta HTTP {exc.code} da Mega Comics: {detail}") from exc
            delay = retry_delay(exc.headers, attempt)
            print(f"HTTP {exc.code}: nuovo tentativo tra {delay:g}s", file=sys.stderr)
            time.sleep(delay)
        except (URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt == MAX_RETRIES:
                raise RuntimeError(f"Impossibile leggere l'API di Mega Comics: {exc}") from exc
            delay = min(2**attempt, 30)
            print(f"Richiesta non riuscita: nuovo tentativo tra {delay}s", file=sys.stderr)
            time.sleep(delay)
    raise RuntimeError("Numero massimo di tentativi raggiunto")


def read_total_pages(headers: Any) -> int | None:
    for header in ("X-WC-Store-API-TotalPages", "X-WP-TotalPages"):
        value = headers.get(header) if headers else None
        if value:
            try:
                return int(value)
            except ValueError:
                return None
    return None


def fetch_catalog() -> list[dict[str, Any]]:
    site = os.getenv("MEGACOMICS_SITE_URL", DEFAULT_SITE).rstrip("/")
    endpoint = f"{site}/wp-json/wc/store/v1/products"
    products: dict[int, dict[str, Any]] = {}
    page = 1
    total_pages: int | None = None

    while True:
        query = urlencode({"per_page": PAGE_SIZE, "page": page})
        batch, headers = get_json(f"{endpoint}?{query}")
        if not isinstance(batch, list):
            raise RuntimeError(f"Risposta inattesa dall'API alla pagina {page}")
        if page == 1:
            total_pages = read_total_pages(headers)
        if not batch:
            if total_pages is not None and page <= total_pages:
                raise RuntimeError(f"Pagina {page} vuota prima della fine del catalogo")
            break
        for item in batch:
            if not isinstance(item, dict) or "id" not in item:
                raise RuntimeError(f"Prodotto non valido nella pagina {page}")
            product = normalize_product(item)
            products[product["id"]] = product
        print(f"Letta pagina {page}: {len(batch)} prodotti ({len(products)} unici)")

        if total_pages is not None:
            if page >= total_pages:
                break
        elif len(batch) < PAGE_SIZE:
            break
        page += 1
        if page > 10000:
            raise RuntimeError("Interrotto: paginazione oltre 10.000 pagine")
        time.sleep(PAGE_DELAY_SECONDS)

    if not products:
        raise RuntimeError("L'API ha restituito un catalogo vuoto; lo snapshot esistente è stato preservato")
    return [products[key] for key in sorted(products)]


def load_previous() -> dict[int, dict[str, Any]] | None:
    if not PRODUCTS_FILE.exists():
        return None
    try:
        data = json.loads(PRODUCTS_FILE.read_text(encoding="utf-8"))
        if data.get("schema_version") != 1 or not isinstance(data.get("products"), list):
            raise ValueError("formato dati non riconosciuto")
        return {int(item["id"]): item for item in data["products"]}
    except (OSError, json.JSONDecodeError, AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RuntimeError(f"Il file {PRODUCTS_FILE} non è leggibile: {exc}") from exc


def classify_changes(
    current: list[dict[str, Any]], previous: dict[int, dict[str, Any]] | None
) -> tuple[list[dict[str, Any]], list[tuple[dict[str, Any], dict[str, Any]]], list[dict[str, str]]]:
    if previous is None:
        return [], [], []

    new_products: list[dict[str, Any]] = []
    price_changes: list[tuple[dict[str, Any], dict[str, Any]]] = []
    history_rows: list[dict[str, str]] = []
    observed_at = now_utc()

    for product in current:
        old = previous.get(product["id"])
        if old is None:
            new_products.append(product)
            history_rows.append(history_row(observed_at, "new_product", product, None))
            continue
        changed = any(
            old.get(key) != product.get(key)
            for key in ("current_price", "regular_price", "currency")
        )
        if changed:
            price_changes.append((old, product))
            history_rows.append(history_row(observed_at, "price_change", product, old))
    return new_products, price_changes, history_rows


def history_row(
    observed_at: str,
    event: str,
    product: dict[str, Any],
    old: dict[str, Any] | None,
) -> dict[str, str]:
    return {
        "observed_at": observed_at,
        "event": event,
        "product_id": str(product["id"]),
        "name": product["name"],
        "url": product["url"],
        "franchises": ", ".join(product["franchises"]),
        "currency": product["currency"],
        "old_current_price": (old or {}).get("current_price") or "",
        "new_current_price": product.get("current_price") or "",
        "old_regular_price": (old or {}).get("regular_price") or "",
        "new_regular_price": product.get("regular_price") or "",
    }


def price_label(product: dict[str, Any]) -> str:
    currency = product.get("currency") or "EUR"
    current = product.get("current_price")
    regular = product.get("regular_price")
    if current is None:
        return "Prezzo non disponibile"
    if regular and regular != current:
        return f"{current} {currency} (prezzo di listino {regular} {currency})"
    return f"{current} {currency}"


def build_embed(
    product: dict[str, Any],
    event: str,
    old: dict[str, Any] | None = None,
) -> dict[str, Any]:
    brands = product.get("franchises") or []
    label = ", ".join(brands) if brands else "Catalogo generale"
    emoji = "🆕" if event == "new_product" else "💶"
    title_prefix = "Nuovo prodotto" if event == "new_product" else "Variazione prezzo"
    description = f"**Prezzo attuale:** {price_label(product)}"
    if event == "price_change" and old:
        description = (
            f"**Prezzo:** {old.get('current_price') or 'n/d'} {old.get('currency') or product['currency']}"
            f" → **{product.get('current_price') or 'n/d'} {product['currency']}**"
        )
        if old.get("regular_price") != product.get("regular_price"):
            description += (
                f"\n**Listino:** {old.get('regular_price') or 'n/d'} "
                f"→ {product.get('regular_price') or 'n/d'} {product['currency']}"
            )
    categories = ", ".join(product.get("categories", [])[:3])
    description += f"\n**Franchise:** {label}"
    if categories:
        description += f"\n**Categoria:** {categories}"
    description += f"\n**Disponibilità:** {'disponibile' if product.get('in_stock') else 'esaurito'}"

    embed: dict[str, Any] = {
        "title": f"{emoji} {title_prefix}: {product['name']}"[:256],
        "url": product.get("url") or DEFAULT_SITE,
        "description": description[:4096],
        "color": FRANCHISE_COLORS.get(brands[0] if brands else "Altro", FRANCHISE_COLORS["Altro"]),
        "footer": {"text": "Mega Comics · monitor catalogo"},
    }
    if product.get("image"):
        embed["thumbnail"] = {"url": product["image"]}
    return embed


def post_discord_batch(webhook_url: str, embeds: list[dict[str, Any]]) -> None:
    payload = json.dumps(
        {"embeds": embeds, "allowed_mentions": {"parse": []}}, ensure_ascii=False
    ).encode("utf-8")
    for attempt in range(MAX_RETRIES + 1):
        request = Request(
            webhook_url,
            data=payload,
            headers={"Content-Type": "application/json", "User-Agent": "MegaComicsCatalogWatcher/1.0"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                if 200 <= response.status < 300:
                    return
                raise RuntimeError(f"Discord ha risposto con HTTP {response.status}")
        except HTTPError as exc:
            if exc.code != 429 and not (500 <= exc.code < 600):
                detail = exc.read().decode("utf-8", errors="replace")[:300]
                raise RuntimeError(f"Invio Discord fallito (HTTP {exc.code}): {detail}") from exc
            if attempt == MAX_RETRIES:
                raise RuntimeError(f"Discord continua a rispondere con HTTP {exc.code}") from exc
            delay = retry_delay(exc.headers, attempt)
            print(f"Discord HTTP {exc.code}: nuovo tentativo tra {delay:g}s", file=sys.stderr)
            time.sleep(delay)
        except URLError as exc:
            if attempt == MAX_RETRIES:
                raise RuntimeError(f"Impossibile contattare Discord: {exc}") from exc
            delay = min(2**attempt, 30)
            time.sleep(delay)


def notify_discord(
    new_products: list[dict[str, Any]],
    price_changes: list[tuple[dict[str, Any], dict[str, Any]]],
) -> None:
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        if new_products or price_changes:
            print("DISCORD_WEBHOOK_URL non configurato: notifiche saltate.", file=sys.stderr)
        return

    events = [(item, "new_product", None) for item in new_products]
    events.extend((new, "price_change", old) for old, new in price_changes)
    embeds = [build_embed(product, event, old) for product, event, old in events]
    for offset in range(0, len(embeds), 5):
        batch = embeds[offset : offset + 5]
        post_discord_batch(webhook_url, batch)
        if offset + 5 < len(embeds):
            time.sleep(0.5)


def save_snapshot(products: list[dict[str, Any]], observed_at: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    document = {
        "schema_version": 1,
        "source": DEFAULT_SITE,
        "updated_at": observed_at,
        "product_count": len(products),
        "products": products,
    }
    temporary = PRODUCTS_FILE.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(PRODUCTS_FILE)


def append_history(rows: list[dict[str, str]]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    needs_header = not PRICE_HISTORY_FILE.exists() or PRICE_HISTORY_FILE.stat().st_size == 0
    if needs_header:
        with PRICE_HISTORY_FILE.open("w", encoding="utf-8", newline="") as handle:
            csv.DictWriter(handle, fieldnames=CSV_COLUMNS).writeheader()
    if not rows:
        return
    with PRICE_HISTORY_FILE.open("a", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=CSV_COLUMNS)
        writer.writerows(rows)


def main() -> int:
    observed_at = now_utc()
    catalog = fetch_catalog()
    previous = load_previous()
    new_products, price_changes, history_rows = classify_changes(catalog, previous)

    if previous is None:
        print(f"Primo avvio: salvati {len(catalog)} prodotti come baseline; notifiche iniziali disattivate.")
    else:
        print(
            f"Catalogo: {len(catalog)} prodotti; nuovi: {len(new_products)}; "
            f"variazioni prezzo: {len(price_changes)}."
        )
        notify_discord(new_products, price_changes)

    save_snapshot(catalog, observed_at)
    append_history(history_rows)
    print(f"Snapshot aggiornato: {PRODUCTS_FILE.relative_to(ROOT)}")
    if history_rows:
        print(f"Storico eventi aggiornato: {PRICE_HISTORY_FILE.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as exc:
        print(f"ERRORE: {exc}", file=sys.stderr)
        raise SystemExit(1)
