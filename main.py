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
CUSTOM_WATCHES_PATH = BASE_DIR / "custom_watches.json"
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
        CREATE TABLE IF NOT EXISTS run_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            finished_at TEXT NOT NULL,
            duration_s REAL NOT NULL,
            watches_checked INTEGER NOT NULL,
            offers_found INTEGER NOT NULL,
            alerts_sent INTEGER NOT NULL,
            errors_count INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_status (
            source_id TEXT PRIMARY KEY,
            last_checked_at TEXT,
            last_ok_at TEXT,
            last_error_at TEXT,
            last_status TEXT,
            last_error TEXT,
            consecutive_failures INTEGER DEFAULT 0,
            last_warning_at TEXT
        );
        CREATE TABLE IF NOT EXISTS watch_overrides (
            watch_id TEXT PRIMARY KEY,
            enabled INTEGER,
            muted_until TEXT,
            target_price REAL,
            updated_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_history_watch_date
            ON price_history (watch_id, fetched_at);
        """
    )
    # Automatische Migration für Schema v2
    ensure_column(conn, "price_history", "category", "TEXT")
    ensure_column(conn, "price_history", "source_id", "TEXT")
    # Migration für source_status (falls Tabelle alt)
    ensure_column(conn, "source_status", "last_warning_at", "TEXT")
    # Migration für watch_overrides (falls Tabelle alt)
    ensure_column(conn, "watch_overrides", "enabled", "INTEGER")
    ensure_column(conn, "watch_overrides", "muted_until", "TEXT")
    ensure_column(conn, "watch_overrides", "target_price", "REAL")
    ensure_column(conn, "watch_overrides", "updated_at", "TEXT")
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


def load_watch_overrides(conn: sqlite3.Connection) -> dict[str, dict]:
    rows = conn.execute(
        "SELECT watch_id, enabled, muted_until, target_price, updated_at FROM watch_overrides"
    ).fetchall()
    out: dict[str, dict] = {}
    for watch_id, enabled, muted_until, target_price, updated_at in rows:
        out[str(watch_id)] = {
            "enabled": enabled,
            "muted_until": muted_until,
            "target_price": target_price,
            "updated_at": updated_at,
        }
    return out


def is_muted(override: dict | None) -> bool:
    if not override:
        return False
    muted_until = override.get("muted_until")
    if not muted_until:
        return False
    row = None
    try:
        # compare as SQLite datetime
        # use a lightweight check via sqlite in caller not available here; parse simply
        from datetime import datetime
        # accept "YYYY-MM-DD HH:MM:SS" or ISO
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S.%f"):
            try:
                dt = datetime.strptime(str(muted_until), fmt)
                return dt > datetime.utcnow()
            except Exception:
                pass
        # fallback: try fromisoformat
        dt = datetime.fromisoformat(str(muted_until))
        return dt > datetime.utcnow()
    except Exception:
        return False


def effective_watch_settings(watch: WatchItem, overrides: dict[str, dict]) -> dict:
    ov = overrides.get(watch.id) or {}
    enabled = watch.enabled
    if ov.get("enabled") is not None:
        enabled = bool(int(ov["enabled"]))
    target_price = watch.target_price
    if ov.get("target_price") is not None:
        try:
            target_price = float(ov["target_price"])
        except Exception:
            target_price = watch.target_price
    muted = is_muted(ov)
    return {"enabled": enabled, "target_price": target_price, "muted": muted}


def record_source_result(conn: sqlite3.Connection, source_id: str, ok: bool, error: str = "") -> int:
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    row = conn.execute(
        "SELECT consecutive_failures FROM source_status WHERE source_id = ?",
        (source_id,),
    ).fetchone()
    consec = (row[0] or 0) if row else 0
    consec = 0 if ok else consec + 1
    conn.execute(
        """
        INSERT INTO source_status (source_id, last_checked_at, last_ok_at, last_error_at, last_status, last_error, consecutive_failures, last_warning_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, COALESCE((SELECT last_warning_at FROM source_status WHERE source_id = ?), NULL))
        ON CONFLICT(source_id) DO UPDATE SET
            last_checked_at=excluded.last_checked_at,
            last_ok_at=CASE WHEN excluded.last_status='ok' THEN excluded.last_checked_at ELSE source_status.last_ok_at END,
            last_error_at=CASE WHEN excluded.last_status='error' THEN excluded.last_checked_at ELSE source_status.last_error_at END,
            last_status=excluded.last_status,
            last_error=excluded.last_error,
            consecutive_failures=excluded.consecutive_failures
        """,
        (
            source_id,
            now,
            now if ok else None,
            None if ok else now,
            "ok" if ok else "error",
            "" if ok else str(error)[:500],
            consec,
            source_id,
        ),
    )
    conn.commit()
    return consec


def maybe_warn_source_failure(
    conn: sqlite3.Connection,
    tg_token: str,
    tg_chat_id: str,
    source_id: str,
    error: str,
) -> bool:
    """Sendet Quellen-Warnung mit 24h-Cooldown pro Quelle."""
    row = conn.execute(
        "SELECT last_warning_at FROM source_status WHERE source_id = ?",
        (source_id,),
    ).fetchone()
    last_warning_at = row[0] if row else None
    if last_warning_at:
        # simple cooldown check via SQLite
        recent = conn.execute(
            "SELECT 1 WHERE datetime(?) >= datetime('now', '-24 hours')",
            (last_warning_at,),
        ).fetchone()
        if recent:
            return False
    msg = (
        f"⚠️ <b>Quellen-Warnung:</b> <code>{html.escape(source_id)}</code> ist ausgefallen\n"
        f"Fehler: {html.escape(str(error)[:300])}"
    )
    if send_telegram(tg_token, tg_chat_id, msg):
        conn.execute(
            "UPDATE source_status SET last_warning_at = ? WHERE source_id = ?",
            (time.strftime("%Y-%m-%d %H:%M:%S"), source_id),
        )
        conn.commit()
        log.warning("Quellen-Warnung gesendet: %s (%s)", source_id, error)
        return True
    return False


# --- Modul 1: Direkte URLs (curl_cffi + BeautifulSoup + Gemini) ---
def fetch_clean_text(url: str, max_chars: int = 25000) -> str:
    max_attempts = 3
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            resp = cffi_requests.get(url, impersonate="chrome", timeout=20)
            status = getattr(resp, "status_code", 0) or 0
            if status in (403, 404):
                raise RuntimeError(f"HTTP {status} für {url}")
            if 500 <= status <= 599:
                raise RuntimeError(f"HTTP {status} für {url}")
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
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            is_403_404 = "HTTP 403" in msg or "HTTP 404" in msg
            is_5xx = any(f"HTTP {c}" in msg for c in range(500, 600))
            is_timeout = "timeout" in msg.lower() or "timed out" in msg.lower()
            is_conn = any(k in msg.lower() for k in ["connection", "connect", "dns", "resolve", "network", "curl"])
            retryable = (is_5xx or is_timeout or is_conn) and not is_403_404
            if is_403_404:
                log.warning("Quellenfehler (kein Retry): %s", exc)
                raise
            if retryable and attempt < max_attempts:
                wait_s = 2 * attempt  # 2s, 4s
                log.warning("HTTP-Abruf fehlgeschlagen (%s), Versuch %d/%d, Retry in %ds: %s", url, attempt, max_attempts, wait_s, exc)
                time.sleep(wait_s)
                continue
            raise
    if last_exc:
        raise last_exc
    raise RuntimeError(f"Unbekannter Fehler beim Abruf: {url}")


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
) -> tuple[list[ExtractedOffer], str | None]:
    """Gibt (offers, error) zurück. error=None bedeutet erfolgreicher Abruf/Parse."""
    log.info("Lade URL: %s", url)
    try:
        page_text = fetch_clean_text(url)
    except Exception as exc:
        log.warning("Fehler beim Abruf von %s: %s", url, exc)
        return [], str(exc)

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
            return parsed.offers, None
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
            return [], str(exc)
    return [], "unknown error"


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


def send_telegram(token: str, chat_id: str, text_html: str, reply_markup: dict | None = None) -> bool:
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text_html,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup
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
    target_price: float | None = None,
) -> list[str]:
    """Baut gebündelte Telegram-Nachrichten (max. 4096 Zeichen) pro Watch."""
    unit_label = {"piece": "Stk.", "kg": "kg", "l": "L", "m": "m"}.get(
        watch.unit, watch.unit
    )
    tp = watch.target_price if target_price is None else target_price
    header = (
        f"<b>Preis-Alarm: {html.escape(watch.name)}</b>\n"
        f"<i>Kategorie: {html.escape(watch.category)} | Ziel: ≤ CHF {tp:.2f} / {unit_label}</i>"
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


def run_adhoc_search(
    config: AppConfig,
    client: genai.Client,
    model: str,
    query: str,
    category: str,
) -> list[dict]:
    """Ad-hoc Suche: nutzt Kategorie-Quellen, schreibt nichts in DB/Alerts."""
    cat_key = (category or "").strip().lower()
    # validate category exists (case-insensitive)
    resolved_cat = None
    for k in config.categories.keys():
        if k.strip().lower() == cat_key:
            resolved_cat = k
            break
    if resolved_cat is None:
        # allow direct use but warn; create synthetic empty category
        resolved_cat = cat_key or "general"

    watch = WatchItem(
        id=f"adhoc_{int(time.time())}",
        name=query[:80],
        query=query,
        category=resolved_cat,
        enabled=True,
        min_price=0.0,
        target_price=10**9,
        unit="piece",
        include_keywords=[],
        include_match_mode="all",
        exclude_keywords=[],
        llm_hint="Ad-hoc Preissuche: finde passende aktuelle Angebote in der Schweiz.",
        sources=None,
        grocery_stores=None,
        extra_urls=[],
        search_query=query,
        use_web_search=False,
    )

    offers: list[tuple[str, ExtractedOffer]] = []
    # sources from category
    for entry in config.resolve_urls(watch):
        source_id = entry["source_id"]
        url = entry["url"]
        extracted, _err = extract_from_url(client, model, watch, url)
        for offer in extracted:
            offers.append((source_id, offer))
        time.sleep(10)

    grocery_stores = config.resolve_grocery_stores(watch)
    if grocery_stores:
        try:
            mcp_offers, _statuses = grocery_mcp.query_grocery_offers_detailed(
                watch.effective_search_query(),
                grocery_stores,
            )
            for offer in mcp_offers:
                offers.append(("grocery_mcp", offer))
        except Exception as exc:
            log.warning("[adhoc] grocery_mcp fehlgeschlagen: %s", exc)

    # normalize/filter/sort
    results: list[dict] = []
    seen: set[str] = set()
    q_tokens = [t.lower() for t in re.findall(r"[A-Za-zÀ-ÿ0-9]+", query) if len(t) >= 3]
    for source_id, offer in offers:
        if offer.price_chf is None or float(offer.price_chf) <= 0:
            continue
        hay = f"{offer.shop} {offer.product_name}".lower()
        match_score = sum(1 for t in q_tokens if t in hay) if q_tokens else 0
        # try to normalize into common units; prefer kg/l/piece if obvious
        norm_price = None
        norm_unit = None
        for u in ("kg", "l", "piece", "m"):
            np = normalize_price(offer.price_chf, offer.quantity_value, offer.quantity_unit, u)
            if np is not None:
                norm_price = np
                norm_unit = u
                break
        if norm_price is None:
            norm_price = float(offer.price_chf)
            norm_unit = offer.quantity_unit or "piece"

        dedupe = f"{_norm_hash_text(offer.shop)}|{_norm_hash_text(offer.product_name)}|{float(offer.price_chf):.2f}|{offer.url}"
        if dedupe in seen:
            continue
        seen.add(dedupe)

        results.append({
            "shop": offer.shop,
            "product_name": offer.product_name,
            "price_chf": round(float(offer.price_chf), 2),
            "quantity_value": offer.quantity_value,
            "quantity_unit": offer.quantity_unit,
            "normalized_price": round(float(norm_price), 2),
            "normalized_unit": norm_unit,
            "url": offer.url,
            "source_id": source_id,
            "_match_score": match_score,
        })

    # prefer token-matching results when available
    if q_tokens:
        matched = [r for r in results if r.get("_match_score", 0) > 0]
        if matched:
            results = matched

    # sort: relevance desc, then normalized price asc, then total
    units = {r["normalized_unit"] for r in results}
    mixed_units = len(units) > 1
    results.sort(key=lambda r: (-int(r.get("_match_score", 0)), r["price_chf"] if mixed_units else r["normalized_price"], r["price_chf"]))
    for r in results:
        r.pop("_match_score", None)
    return results[:8]


# --- Hauptablauf ---
def main() -> None:
    parser = argparse.ArgumentParser(description="Price Radar Agent")
    parser.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="Anti-Spam-Prüfung überspringen und Treffer erneut senden.",
    )
    parser.add_argument("--adhoc-query", help="Ad-hoc Preissuche für einen Suchbegriff.")
    parser.add_argument("--adhoc-category", default="", help="Kategorie für Ad-hoc Suche (aus config.json).")
    parser.add_argument("--adhoc-json", action="store_true", help="Ad-hoc Ergebnis als JSON auf stdout ausgeben.")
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

    # Optionale per Telegram hinzugefügte Watches laden und mergen
    custom_watches: list[dict] = []
    if CUSTOM_WATCHES_PATH.exists():
        try:
            raw_custom = json.loads(CUSTOM_WATCHES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw_custom, dict):
                custom_watches = raw_custom.get("watches", []) or []
            elif isinstance(raw_custom, list):
                custom_watches = raw_custom
            if not isinstance(custom_watches, list):
                log.warning("custom_watches.json hat ungültiges Format (watches-Liste erwartet).")
                custom_watches = []
        except Exception as exc:
            log.warning("custom_watches.json konnte nicht geladen werden: %s", exc)
            custom_watches = []

    if custom_watches:
        merged: list[dict] = list(raw_config.get("watches", []) or [])
        by_id = {w.get("id"): i for i, w in enumerate(merged) if isinstance(w, dict) and w.get("id")}
        for cw in custom_watches:
            if not isinstance(cw, dict):
                continue
            cid = cw.get("id")
            if cid and cid in by_id:
                merged[by_id[cid]] = cw  # custom überschreibt
            else:
                merged.append(cw)
        raw_config["watches"] = merged
        log.info("%d custom watch(es) aus custom_watches.json geladen.", len(custom_watches))

    config = AppConfig.model_validate(raw_config)
    settings = config.settings
    model = settings.llm_model
    cooldown_days = settings.alert_cooldown_days

    client = genai.Client(api_key=api_key)

    # Ad-hoc Suche (kein DB-Schreiblauf, keine sent_alerts/custom_watches)
    if args.adhoc_query:
        query = str(args.adhoc_query).strip()
        category = str(args.adhoc_category or "").strip().lower()
        if not query:
            print(json.dumps({"ok": False, "error": "Leerer Suchbegriff"}, ensure_ascii=False))
            return
        if not category:
            # fallback: nahrung wenn vorhanden
            category = "nahrung" if "nahrung" in {k.lower() for k in config.categories.keys()} else (next(iter(config.categories.keys()), "general"))
        try:
            results = run_adhoc_search(config, client, model, query, category)
            payload = {"ok": True, "query": query, "category": category, "results": results}
        except Exception as exc:
            log.error("Ad-hoc Suche fehlgeschlagen: %s", exc)
            payload = {"ok": False, "query": query, "category": category, "error": str(exc), "results": []}

        if args.adhoc_json:
            print(json.dumps(payload, ensure_ascii=False))
        else:
            # Direktversand als einfache Nachricht
            if not payload.get("ok"):
                send_telegram(tg_token, tg_chat_id, f"⚠️ Ad-hoc Suche fehlgeschlagen: {html.escape(str(payload.get('error','')))}")
            elif not payload.get("results"):
                send_telegram(tg_token, tg_chat_id, f"🔎 Keine Treffer für <b>{html.escape(query)}</b> ({html.escape(category)})")
            else:
                lines = [f"🔎 <b>Ad-hoc Preise: {html.escape(query)}</b>", f"<i>Kategorie: {html.escape(category)}</i>"]
                for r in payload["results"]:
                    lines.append("")
                    lines.append(f"• <b>{html.escape(str(r['product_name']))}</b>")
                    lines.append(f"  Shop: {html.escape(str(r['shop']))} | Preis: <b>CHF {r['price_chf']:.2f}</b> (CHF {r['normalized_price']:.2f}/{html.escape(str(r['normalized_unit']))})")
                    if r.get("url"):
                        lines.append(f"  <a href=\"{html.escape(str(r['url']))}\">Link</a>")
                send_telegram(tg_token, tg_chat_id, "\n".join(lines)[:4000])
        return

    conn = sqlite3.connect(DB_PATH)
    init_db(conn)
    watch_overrides = load_watch_overrides(conn)

    run_started = time.time()
    run_started_at = time.strftime("%Y-%m-%d %H:%M:%S")
    watches_checked = 0
    total_offers_found = 0
    total_alerts_sent = 0
    total_errors = 0
    source_results: dict[str, dict[str, Any]] = {}

    for watch in config.watches:
        eff = effective_watch_settings(watch, watch_overrides)
        if not eff["enabled"]:
            log.info("[%s] Übersprungen (disabled/override).", watch.id)
            continue

        # Historischer Tiefstpreis VOR diesem Lauf (für Tiefstpreis-Markierung)
        row = conn.execute(
            "SELECT MIN(normalized_price) FROM price_history WHERE watch_id = ?",
            (watch.id,),
        ).fetchone()
        previous_low = float(row[0]) if row and row[0] is not None else None

        offers: list[tuple[str, ExtractedOffer]] = []

        watches_checked += 1

        # Modul 1: Direkte URLs (sources + extra_urls)
        for entry in config.resolve_urls(watch):
            source_id = entry["source_id"]
            url = entry["url"]
            extracted, err = extract_from_url(client, model, watch, url)
            sr = source_results.setdefault(source_id, {"ok": 0, "fail": 0, "errors": []})
            if err:
                sr["fail"] += 1
                sr["errors"].append(str(err)[:300])
                total_errors += 1
            else:
                sr["ok"] += 1
            for offer in extracted:
                offers.append((source_id, offer))
            time.sleep(10)

        # Modul 2: Generische Web-Suche
        if watch.use_web_search:
            try:
                web_offers = search_web_ch(client, model, watch)
                for offer in web_offers:
                    offers.append(("web_search", offer))
            except Exception as exc:
                log.warning("[%s] web_search fehlgeschlagen: %s", watch.id, exc)
                total_errors += 1

        # Quelle A: swissgroceries-mcp (CH-Supermärkte/Wochenaktionen)
        grocery_stores = config.resolve_grocery_stores(watch)
        if grocery_stores:
            try:
                mcp_offers, mcp_statuses = grocery_mcp.query_grocery_offers_detailed(
                    watch.effective_search_query(),
                    grocery_stores,
                )
                for offer in mcp_offers:
                    offers.append(("grocery_mcp", offer))
                for chain, st in mcp_statuses.items():
                    sr = source_results.setdefault(chain, {"ok": 0, "fail": 0, "errors": []})
                    if st.get("ok"):
                        sr["ok"] += 1
                    else:
                        sr["fail"] += 1
                        if st.get("error"):
                            sr["errors"].append(str(st["error"])[:300])
                        total_errors += 1
            except Exception as exc:
                log.warning("[%s] grocery_mcp fehlgeschlagen: %s", watch.id, exc)
                total_errors += 1
                for chain in grocery_stores:
                    sr = source_results.setdefault(chain, {"ok": 0, "fail": 0, "errors": []})
                    sr["fail"] += 1
                    sr["errors"].append(str(exc)[:300])

        log.info("[%s] %d Roh-Angebote gefunden.", watch.id, len(offers))
        total_offers_found += len(offers)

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
            eff_target = eff["target_price"]
            if norm_price > eff_target:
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
            if eff["muted"] and not ignore_cooldown:
                log.info("[%s] %d Treffer, aber Watch ist stummgeschaltet – kein Alert.", watch.id, len(pending_alerts))
            else:
                messages = build_watch_alert_messages(watch, pending_alerts, target_price=eff["target_price"])
                reply_markup = {
                    "inline_keyboard": [[
                        {"text": "🛒 Gekauft / Pausieren", "callback_data": f"alert_pause:{watch.id}"[:64]},
                        {"text": "🔕 14 Tage stumm", "callback_data": f"alert_mute14:{watch.id}"[:64]},
                    ]]
                }
                all_sent = True
                for msg in messages:
                    if not send_telegram(tg_token, tg_chat_id, msg, reply_markup=reply_markup):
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
                    total_alerts_sent += len(pending_alerts)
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

    # Quellenstatus speichern + Warnungen bei Komplettausfall
    for source_id, sr in source_results.items():
        ok_count = sr.get("ok", 0)
        fail_count = sr.get("fail", 0)
        errors = sr.get("errors") or []
        last_error = errors[-1] if errors else ""
        if ok_count == 0 and fail_count == 0:
            continue
        run_ok = ok_count > 0
        record_source_result(conn, source_id, run_ok, "" if run_ok else last_error)
        if ok_count == 0 and fail_count > 0:
            maybe_warn_source_failure(conn, tg_token, tg_chat_id, source_id, last_error or "unbekannter Fehler")

    # Lauf-Historie speichern
    finished_at = time.strftime("%Y-%m-%d %H:%M:%S")
    duration_s = round(time.time() - run_started, 2)
    conn.execute(
        """
        INSERT INTO run_history (started_at, finished_at, duration_s, watches_checked, offers_found, alerts_sent, errors_count)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            run_started_at,
            finished_at,
            duration_s,
            watches_checked,
            total_offers_found,
            total_alerts_sent,
            total_errors,
        ),
    )
    conn.commit()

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
