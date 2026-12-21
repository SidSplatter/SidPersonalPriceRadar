#!/usr/bin/env python3
import argparse
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Optional

import httpx
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from google import genai
from google.genai import types

from models import AppConfig, ExtractedOffer, OfferList, WatchItem
import grocery_mcp

# --- Pfade & Logging ---
BASE_DIR = Path("/opt/price-agent")
CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "prices.db"
ENV_PATH = BASE_DIR / ".env"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("price-agent")


# --- Hilfsfunktionen ---
def load_env(path: Path) -> None:
    """Lädt .env-Variablen für manuelle Testläufe (systemd nutzt EnvironmentFile)."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS price_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            watch_id TEXT NOT NULL,
            shop TEXT NOT NULL,
            product_name TEXT NOT NULL,
            price_chf REAL NOT NULL,
            quantity_value REAL DEFAULT 1.0,
            quantity_unit TEXT DEFAULT 'piece',
            normalized_price REAL NOT NULL,
            normalized_unit TEXT NOT NULL,
            url TEXT,
            fetched_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS sent_alerts (
            offer_hash TEXT PRIMARY KEY,
            watch_id TEXT NOT NULL,
            shop TEXT NOT NULL,
            product_name TEXT NOT NULL,
            price_chf REAL NOT NULL,
            last_notified_at DATETIME DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_history_watch_date
            ON price_history (watch_id, fetched_at);
        """
    )
    # Automatische Migration für Schema v2
    ensure_column(conn, "price_history", "category", "TEXT")
    ensure_column(conn, "price_history", "source_id", "TEXT")
    conn.commit()


def normalize_price(
    price_chf: float, qty: float, qty_unit: str, target_unit: str
) -> Optional[float]:
    """Berechnet den normierten Preis in Python (keine LLM-Arithmetik)."""
    if price_chf <= 0 or qty <= 0:
        return None
    if target_unit == "piece":
        return round(price_chf / qty if qty_unit == "piece" else price_chf, 2)
    if target_unit == "kg":
        if qty_unit == "kg":
            return round(price_chf / qty, 2)
        if qty_unit == "g":
            return round(price_chf / (qty / 1000.0), 2)
    if target_unit == "l":
        if qty_unit == "l":
            return round(price_chf / qty, 2)
        if qty_unit == "ml":
            return round(price_chf / (qty / 1000.0), 2)
    if target_unit == "m":
        if qty_unit == "m":
            return round(price_chf / qty, 2)
        if qty_unit == "cm":
            return round(price_chf / (qty / 100.0), 2)
        if qty_unit == "mm":
            return round(price_chf / (qty / 1000.0), 2)
    return None


def _norm_hash_text(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def make_offer_hash(shop: str, product_name: str, price_chf: float) -> str:
    raw = f"{_norm_hash_text(shop)}|{_norm_hash_text(product_name)}|{price_chf:.2f}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# --- Modul 1: Direkte URLs (curl_cffi + BeautifulSoup + Gemini) ---
def fetch_clean_text(url: str, max_chars: int = 25000) -> str:
    resp = cffi_requests.get(url, impersonate="chrome", timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    # Strukturierte JSON-LD Daten sichern, bevor Skripte entfernt werden
    json_ld_blocks = [
        tag.get_text(strip=True)
        for tag in soup.find_all("script", type="application/ld+json")
    ]

    for tag in soup(["script", "style", "nav", "footer", "header", "svg", "noscript"]):
        tag.decompose()

    text = " ".join(soup.get_text(separator=" ").split())
    combined = "\n".join(json_ld_blocks[:3]) + "\n" + text
    return combined[:max_chars]


def build_prompt(watch: WatchItem, url: str, page_text: str) -> str:
    lines = [
        f"Extrahiere alle aktuellen Schweizer Angebote in CHF für das gesuchte Produkt: '{watch.query}'.",
        f"Kategorie: {watch.category}",
        f"Quelle-URL: {url}",
    ]
    if watch.include_keywords:
        lines.append(
            "Relevante Keywords (Produkt muss dazu passen): "
            + ", ".join(watch.include_keywords)
        )
    if watch.exclude_keywords:
        lines.append("Auszuschliessen: " + ", ".join(watch.exclude_keywords))
    if watch.llm_hint:
        lines.append(f"Hinweis: {watch.llm_hint}")
    lines.extend(
        [
            "Ignoriere Zubehör oder unpassende Produkte. Falls kein Preis in CHF sichtbar ist, gib eine leere Liste zurück.",
            "Rechne Multipacks in die Gesamtmenge um (z.B. 6x1.5L -> quantity_value=9.0, quantity_unit='l').",
            "",
            "SEITENINHALT:",
            page_text,
        ]
    )
    return "\n".join(lines)


def is_transient_gemini_error(exc: Exception) -> bool:
    msg = str(exc).upper()
    transient_markers = [
        "503",
        "UNAVAILABLE",
        "429",
        "RESOURCE_EXHAUSTED",
        "RATE LIMIT",
        "TEMPORARILY",
        "HIGH DEMAND",
        "INTERNAL",
        "500",
        "502",
        "504",
    ]
    return any(marker in msg for marker in transient_markers)


def extract_from_url(
    client: genai.Client, model: str, watch: WatchItem, url: str
) -> list[ExtractedOffer]:
    log.info("Lade URL: %s", url)
    try:
        page_text = fetch_clean_text(url)
    except Exception as exc:
        log.warning("Fehler beim Abruf von %s: %s", url, exc)
        return []

    prompt = build_prompt(watch, url, page_text)

    max_attempts = 3
    for attempt in range(1, max_attempts + 1):
        try:
            response = client.models.generate_content(
                model=model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=OfferList,
                    temperature=0.0,
                ),
            )
            parsed = OfferList.model_validate_json(response.text)
            for offer in parsed.offers:
                if not offer.url:
                    offer.url = url
            return parsed.offers
        except Exception as exc:
            transient = is_transient_gemini_error(exc)
            if transient and attempt < max_attempts:
                wait_s = 3 * (2 ** (attempt - 1))  # 3s, 6s
                log.warning(
                    "LLM-Extraktion transient fehlgeschlagen (%s), Versuch %d/%d, Retry in %ds: %s",
                    url,
                    attempt,
                    max_attempts,
                    wait_s,
                    exc,
                )
                time.sleep(wait_s)
                continue
            log.error("LLM-Extraktion fehlgeschlagen (%s): %s", url, exc)
            return []
    return []


# --- Modul 2: Generische Web-Suche (Gemini Search Grounding) ---
def search_web_ch(
    client: genai.Client, model: str, watch: WatchItem
) -> list[ExtractedOffer]:
    log.info("Starte Web-Suche (CH) für: %s", watch.query)
    prompt = (
        f"Suche nach aktuellen Angeboten und Aktionen in der Schweiz (in CHF) für: '{watch.query}'.\n"
        f"Kategorie: {watch.category}\n"
    )
    if watch.include_keywords:
        prompt += "Relevante Keywords: " + ", ".join(watch.include_keywords) + "\n"
    if watch.exclude_keywords:
        prompt += "Auszuschliessen: " + ", ".join(watch.exclude_keywords) + "\n"
    if watch.llm_hint:
        prompt += f"Hinweis: {watch.llm_hint}\n"
    prompt += (
        "Berücksichtige Schweizer Online-Shops (z.B. Galaxus, Digitec, Brack, Fressnapf, 3DJake) "
        "sowie aktuelle Schweizer Wochenaktionen (Aldi Suisse, Lidl, Coop, Migros, Denner).\n"
        "Antworte AUSSCHLIESSLICH mit einem validen JSON-Objekt nach diesem Schema (ohne Markdown-Erklärung):\n"
        '{"offers": [{"shop": "Name", "product_name": "Name inkl. Menge", "price_chf": 12.90, '
        '"quantity_value": 1.0, "quantity_unit": "piece|kg|g|l|ml|m|cm|mm", "url": "https://..."}]}\n'
        "Gib nur verifizierte, aktuell gefundene Preise zurück. Keine geschätzten Preise."
    )

    try:
        response = client.models.generate_content(
            model=model,
            contents=prompt,
            config=types.GenerateContentConfig(
                tools=[types.Tool(google_search=types.GoogleSearch())],
                temperature=0.0,
            ),
        )
        raw = response.text or ""
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if not match:
            log.warning("Kein JSON in Search-Antwort für '%s'", watch.query)
            return []
        parsed = OfferList.model_validate_json(match.group(0))
        return parsed.offers
    except Exception as exc:
        log.error("Web-Suche fehlgeschlagen (%s): %s", watch.query, exc)
        return []


# --- Telegram-Versand ---
TELEGRAM_MAX_LEN = 4096


def send_telegram(token: str, chat_id: str, text_html: str) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        resp = httpx.post(url, json=payload, timeout=15)
        resp.raise_for_status()
        return True
    except Exception as exc:
        log.error("Telegram-Versand fehlgeschlagen: %s", exc)
        return False


def build_watch_alert_messages(
    watch: WatchItem,
    alerts: list[dict],
) -> list[str]:
    """Baut gebündelte Telegram-Nachrichten (max. 4096 Zeichen) pro Watch."""
    unit_label = {"piece": "Stk.", "kg": "kg", "l": "L", "m": "m"}.get(
        watch.unit, watch.unit
    )
    header = (
        f"<b>Preis-Alarm: {html.escape(watch.name)}</b>\n"
        f"<i>Kategorie: {html.escape(watch.category)} | Ziel: ≤ CHF {watch.target_price:.2f} / {unit_label}</i>"
    )

    sorted_alerts = sorted(alerts, key=lambda a: (a["norm_price"], a["offer"].price_chf))
    messages: list[str] = []
    current = header
    for item in sorted_alerts:
        offer = item["offer"]
        norm_price = item["norm_price"]
        prev_low = item["previous_low"]
        is_new_low = item["is_new_low"]

        lines = [
            "",
            f"• <b>{html.escape(offer.product_name)}</b>",
            f"  Shop: {html.escape(offer.shop)}",
            (
                f"  Preis: <b>CHF {offer.price_chf:.2f}</b> "
                f"(CHF {norm_price:.2f} / {unit_label})"
            ),
        ]
        if is_new_low and prev_low is not None:
            lines.append(
                f"  🔥 <b>Neuer Tiefstpreis!</b> Bisher: CHF {prev_low:.2f} / {unit_label}"
            )
        if offer.url:
            lines.append(f'  <a href="{html.escape(offer.url)}">Zum Angebot</a>')

        block = "\n".join(lines)

        if len(current) + len(block) > TELEGRAM_MAX_LEN:
            if current.strip():
                messages.append(current)
            # Neuer Chunk beginnt mit kompakter Kopfzeile
            cont_header = (
                f"<b>Preis-Alarm: {html.escape(watch.name)}</b> <i>(Fortsetzung)</i>"
            )
            current = cont_header + block
            # Falls ein einzelner Block trotzdem zu gross ist, hart kürzen
            if len(current) > TELEGRAM_MAX_LEN:
                messages.append(current[: TELEGRAM_MAX_LEN - 20] + "\n…")
                current = cont_header
        else:
            current += block

    if current.strip():
        messages.append(current)
    return messages


# --- Hauptablauf ---
def main() -> None:
    parser = argparse.ArgumentParser(description="Price Radar Agent")
    parser.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="Anti-Spam-Prüfung überspringen und Treffer erneut senden.",
    )
    args = parser.parse_args()
    ignore_cooldown = args.ignore_cooldown

    load_env(ENV_PATH)

    api_key = os.environ.get("GEMINI_API_KEY")
    tg_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    tg_chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if not all([api_key, tg_token, tg_chat_id]):
        log.error("Fehlende Umgebungsvariablen in .env (GEMINI_API_KEY / TELEGRAM_*).")
        return

    raw_config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    config = AppConfig.model_validate(raw_config)
    settings = config.settings
    model = settings.llm_model
    cooldown_days = settings.alert_cooldown_days

    client = genai.Client(api_key=api_key)
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    for watch in config.watches:
        if not watch.enabled:
            log.info("[%s] Übersprungen (disabled).", watch.id)
            continue

        # Historischer Tiefstpreis VOR diesem Lauf (für Tiefstpreis-Markierung)
        row = conn.execute(
            "SELECT MIN(normalized_price) FROM price_history WHERE watch_id = ?",
            (watch.id,),
        ).fetchone()
        previous_low = float(row[0]) if row and row[0] is not None else None

        offers: list[tuple[str, ExtractedOffer]] = []

        # Modul 1: Direkte URLs (sources + extra_urls)
        for entry in config.resolve_urls(watch):
            source_id = entry["source_id"]
            url = entry["url"]
            for offer in extract_from_url(client, model, watch, url):
                offers.append((source_id, offer))
            time.sleep(10)

        # Modul 2: Generische Web-Suche
        if watch.use_web_search:
            for offer in search_web_ch(client, model, watch):
                offers.append(("web_search", offer))

        # Quelle A: swissgroceries-mcp (CH-Supermärkte/Wochenaktionen)
        if watch.grocery_stores:
            try:
                mcp_offers = grocery_mcp.query_grocery_offers(
                    watch.effective_search_query(),
                    watch.grocery_stores,
                )
                for offer in mcp_offers:
                    offers.append(("grocery_mcp", offer))
            except Exception as exc:
                log.warning("[%s] grocery_mcp fehlgeschlagen: %s", watch.id, exc)

        log.info("[%s] %d Roh-Angebote gefunden.", watch.id, len(offers))

        pending_alerts: list[dict] = []
        seen_hashes: set[str] = set()

        for source_id, offer in offers:
            name_lower = offer.product_name.lower()
            haystack = f"{offer.shop.lower()} {name_lower}"

            if watch.include_keywords:
                kws = [kw.lower() for kw in watch.include_keywords]
                if watch.include_match_mode == "all":
                    matched = all(kw in haystack for kw in kws)
                else:
                    matched = any(kw in haystack for kw in kws)
                if not matched:
                    continue
            if any(ex.lower() in name_lower for ex in watch.exclude_keywords):
                continue
            if offer.price_chf < watch.min_price:
                continue

            norm_price = normalize_price(
                offer.price_chf, offer.quantity_value, offer.quantity_unit, watch.unit
            )
            if norm_price is None:
                continue

            # Preisverlauf immer speichern
            conn.execute(
                """
                INSERT INTO price_history
                (watch_id, category, source_id, shop, product_name, price_chf, quantity_value, quantity_unit, normalized_price, normalized_unit, url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    watch.id,
                    watch.category,
                    source_id,
                    offer.shop,
                    offer.product_name,
                    offer.price_chf,
                    offer.quantity_value,
                    offer.quantity_unit,
                    norm_price,
                    watch.unit,
                    offer.url,
                ),
            )
            conn.commit()

            # Zielpreis-Prüfung
            if norm_price > watch.target_price:
                continue

            # Anti-Spam-Prüfung (SQLite)
            offer_hash = make_offer_hash(offer.shop, offer.product_name, offer.price_chf)
            if offer_hash in seen_hashes:
                continue
            seen_hashes.add(offer_hash)

            if not ignore_cooldown:
                row = conn.execute(
                    """
                    SELECT 1 FROM sent_alerts
                    WHERE offer_hash = ?
                      AND last_notified_at >= datetime('now', ?)
                    """,
                    (offer_hash, f"-{cooldown_days} days"),
                ).fetchone()

                if row:
                    log.info("[%s] Bereits gemeldet (Cooldown): %s", watch.id, offer.product_name)
                    continue

            is_new_low = previous_low is not None and norm_price < previous_low
            pending_alerts.append(
                {
                    "offer": offer,
                    "norm_price": norm_price,
                    "offer_hash": offer_hash,
                    "is_new_low": is_new_low,
                    "previous_low": previous_low,
                }
            )

        # Gebündelte Telegram-Nachricht(en) pro Watch senden
        if pending_alerts:
            messages = build_watch_alert_messages(watch, pending_alerts)
            all_sent = True
            for msg in messages:
                if not send_telegram(tg_token, tg_chat_id, msg):
                    all_sent = False
                    break

            if all_sent:
                for item in pending_alerts:
                    offer = item["offer"]
                    conn.execute(
                        """
                        INSERT INTO sent_alerts (offer_hash, watch_id, shop, product_name, price_chf, last_notified_at)
                        VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                        ON CONFLICT(offer_hash) DO UPDATE SET last_notified_at = CURRENT_TIMESTAMP
                        """,
                        (item["offer_hash"], watch.id, offer.shop, offer.product_name, offer.price_chf),
                    )
                conn.commit()
                log.info(
                    "[%s] Telegram-Alarm gesendet: %d Treffer (gebündelt in %d Nachricht(en)).",
                    watch.id,
                    len(pending_alerts),
                    len(messages),
                )
            else:
                log.warning(
                    "[%s] Telegram-Versand unvollständig – sent_alerts nicht aktualisiert.",
                    watch.id,
                )

    # Altes Preisverlauf aufräumen (SD-Karte schonen)
    retention_days = settings.history_retention_days
    cur = conn.execute(
        "DELETE FROM price_history WHERE fetched_at < datetime('now', ?)",
        (f"-{retention_days} days",),
    )
    conn.commit()
    if cur.rowcount:
        log.info(
            "price_history bereinigt: %d alte Einträge gelöscht (>%d Tage).",
            cur.rowcount,
            retention_days,
        )

    conn.close()
    log.info("Durchlauf abgeschlossen.")


if __name__ == "__main__":
    main()
