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
from typing import Literal, Optional

import httpx
from bs4 import BeautifulSoup
from curl_cffi import requests as cffi_requests
from google import genai
from google.genai import types
from pydantic import BaseModel, Field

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


# --- Datenmodelle ---
class ExtractedOffer(BaseModel):
    shop: str = Field(description="Name des Schweizer Shops oder Händlers")
    product_name: str = Field(description="Vollständiger Produktname inkl. Packungsgrösse")
    price_chf: float = Field(description="Gesamtpreis in CHF als Zahl")
    quantity_value: float = Field(
        default=1.0,
        description="Gesamtmenge (z.B. 1.0 für 1 Stück, 4080 für 48x85g, 9.0 für 6x1.5L)",
    )
    quantity_unit: Literal["piece", "kg", "g", "l", "ml"] = Field(
        default="piece",
        description="Einheit der extrahierten Menge",
    )
    url: str = Field(default="", description="Direktlink zum Angebot oder zur Suchseite")


class OfferList(BaseModel):
    offers: list[ExtractedOffer] = Field(default_factory=list)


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
    return None


def make_offer_hash(shop: str, product_name: str, price_chf: float) -> str:
    raw = f"{shop.strip().lower()}|{product_name.strip().lower()}|{price_chf:.2f}"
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


def extract_from_url(
    client: genai.Client, model: str, watch: dict, url: str
) -> list[ExtractedOffer]:
    log.info("Lade URL: %s", url)
    try:
        page_text = fetch_clean_text(url)
    except Exception as exc:
        log.warning("Fehler beim Abruf von %s: %s", url, exc)
        return []

    prompt = (
        f"Extrahiere alle aktuellen Schweizer Angebote in CHF für das gesuchte Produkt: '{watch['query']}'.\n"
        f"Quelle-URL: {url}\n"
        f"Ignoriere Zubehör oder unpassende Produkte. Falls kein Preis in CHF sichtbar ist, gib eine leere Liste zurück.\n"
        f"Rechne Multipacks in die Gesamtmenge um (z.B. 6x1.5L -> quantity_value=9.0, quantity_unit='l').\n\n"
        f"SEITENINHALT:\n{page_text}"
    )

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
        log.error("LLM-Extraktion fehlgeschlagen (%s): %s", url, exc)
        return []


# --- Modul 2: Generische Web-Suche (Gemini Search Grounding) ---
def search_web_ch(
    client: genai.Client, model: str, watch: dict
) -> list[ExtractedOffer]:
    log.info("Starte Web-Suche (CH) für: %s", watch["query"])
    prompt = (
        f"Suche nach aktuellen Angeboten und Aktionen in der Schweiz (in CHF) für: '{watch['query']}'.\n"
        f"Berücksichtige Schweizer Online-Shops (z.B. Galaxus, Digitec, Brack, Fressnapf, 3DJake) "
        f"sowie aktuelle Schweizer Wochenaktionen (Aldi Suisse, Lidl, Coop, Migros, Denner).\n"
        f"Antworte AUSSCHLIESSLICH mit einem validen JSON-Objekt nach diesem Schema (ohne Markdown-Erklärung):\n"
        f'{{"offers": [{{"shop": "Name", "product_name": "Name inkl. Menge", "price_chf": 12.90, '
        f'"quantity_value": 1.0, "quantity_unit": "piece|kg|g|l|ml", "url": "https://..."}}]}}\n'
        f"Gib nur verifizierte, aktuell gefundene Preise zurück. Keine geschätzten Preise."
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
            log.warning("Kein JSON in Search-Antwort für '%s'", watch["query"])
            return []
        parsed = OfferList.model_validate_json(match.group(0))
        return parsed.offers
    except Exception as exc:
        log.error("Web-Suche fehlgeschlagen (%s): %s", watch["query"], exc)
        return []


# --- Telegram-Versand ---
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

    config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    settings = config.get("settings", {})
    model = settings.get("llm_model", "gemini-3.5-flash-lite")
    cooldown_days = int(settings.get("alert_cooldown_days", 7))

    client = genai.Client(api_key=api_key)
    conn = sqlite3.connect(DB_PATH)
    init_db(conn)

    for watch in config.get("watches", []):
        watch_id = watch["id"]
        target_price = float(watch["target_price"])
        target_unit = watch.get("unit", "piece")
        excludes = [kw.lower() for kw in watch.get("exclude_keywords", [])]

        offers: list[ExtractedOffer] = []

        # Modul 1: Direkte URLs
        for url in watch.get("urls", []):
            offers.extend(extract_from_url(client, model, watch, url))
            time.sleep(10)

        # Modul 2: Generische Web-Suche
        if watch.get("use_web_search", False):
            offers.extend(search_web_ch(client, model, watch))

        log.info("[%s] %d Roh-Angebote gefunden.", watch_id, len(offers))

        for offer in offers:
            name_lower = offer.product_name.lower()
            if any(ex in name_lower for ex in excludes):
                continue

            norm_price = normalize_price(
                offer.price_chf, offer.quantity_value, offer.quantity_unit, target_unit
            )
            if norm_price is None:
                continue

            # Preisverlauf immer speichern
            conn.execute(
                """
                INSERT INTO price_history
                (watch_id, shop, product_name, price_chf, quantity_value, quantity_unit, normalized_price, normalized_unit, url)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    watch_id,
                    offer.shop,
                    offer.product_name,
                    offer.price_chf,
                    offer.quantity_value,
                    offer.quantity_unit,
                    norm_price,
                    target_unit,
                    offer.url,
                ),
            )
            conn.commit()

            # Zielpreis-Prüfung
            if norm_price > target_price:
                continue

            # Anti-Spam-Prüfung (SQLite)
            offer_hash = make_offer_hash(offer.shop, offer.product_name, offer.price_chf)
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
                    log.info("[%s] Bereits gemeldet (Cooldown): %s", watch_id, offer.product_name)
                    continue

            # Telegram-Nachricht senden
            unit_label = {"piece": "Stk.", "kg": "kg", "l": "L"}.get(target_unit, target_unit)
            msg = (
                f"<b>Preis-Alarm: {html.escape(watch['name'])}</b>\n"
                f"Shop: {html.escape(offer.shop)}\n"
                f"Produkt: {html.escape(offer.product_name)}\n"
                f"Preis: <b>CHF {offer.price_chf:.2f}</b> "
                f"(normiert: CHF {norm_price:.2f} / {unit_label}, Ziel: ≤ {target_price:.2f})\n"
            )
            if offer.url:
                msg += f'<a href="{html.escape(offer.url)}">Zum Angebot</a>'

            if send_telegram(tg_token, tg_chat_id, msg):
                conn.execute(
                    """
                    INSERT INTO sent_alerts (offer_hash, watch_id, shop, product_name, price_chf, last_notified_at)
                    VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT(offer_hash) DO UPDATE SET last_notified_at = CURRENT_TIMESTAMP
                    """,
                    (offer_hash, watch_id, offer.shop, offer.product_name, offer.price_chf),
                )
                conn.commit()
                log.info("[%s] Telegram-Alarm gesendet: %s", watch_id, offer.product_name)

    conn.close()
    log.info("Durchlauf abgeschlossen.")


if __name__ == "__main__":
    main()

