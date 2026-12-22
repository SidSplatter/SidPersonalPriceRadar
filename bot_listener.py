#!/usr/bin/env python3
import json
import logging
import os
import re
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

import html as _html
import httpx


def html_escape(text: str) -> str:
    return _html.escape(str(text))

BASE_DIR = Path("/opt/price-agent")
ENV_PATH = BASE_DIR / ".env"
DB_PATH = BASE_DIR / "prices.db"
CONFIG_PATH = BASE_DIR / "config.json"
CUSTOM_WATCHES_PATH = BASE_DIR / "custom_watches.json"
VENV_PYTHON = str(BASE_DIR / "venv" / "bin" / "python")
MAIN_PY = str(BASE_DIR / "main.py")
MAINTENANCE_PY = str(BASE_DIR / "maintenance.py")
POLL_TIMEOUT = 30
GUIDE_TIMEOUT_S = 10 * 60
FORCE_REPLY = {"force_reply": True, "selective": True, "input_field_placeholder": "z. B. 5.50"}

from watch_store import (
    load_config as _store_load_config,
    load_custom_watches as _store_load_custom_watches,
    save_custom_watches_atomic as _store_save_custom_watches_atomic,
    load_merged_config as _store_load_merged_config,
    get_custom_watch_ids as _store_get_custom_watch_ids,
    WatchStoreError,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("price-agent-bot")

USER_STATE: dict[str, dict[str, Any]] = {}


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def tg_api(token: str, method: str, payload: dict) -> dict:
    url = f"https://api.telegram.org/bot{token}/{method}"
    resp = httpx.post(url, json=payload, timeout=POLL_TIMEOUT + 20)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data


def send_message(token: str, chat_id: str, text: str, **extra: Any) -> dict:
    payload = {"chat_id": chat_id, "text": text, "disable_web_page_preview": True}
    payload.update(extra)
    try:
        return tg_api(token, "sendMessage", payload)
    except Exception as exc:
        log.error("Telegram sendMessage fehlgeschlagen: %s", exc)
        return {}


def edit_message_text(token: str, chat_id: str, message_id: int, text: str, **extra: Any) -> None:
    payload = {"chat_id": chat_id, "message_id": message_id, "text": text, "disable_web_page_preview": True}
    payload.update(extra)
    try:
        tg_api(token, "editMessageText", payload)
    except Exception as exc:
        log.warning("editMessageText fehlgeschlagen: %s", exc)


def answer_callback(token: str, callback_query_id: str, text: str = "", show_alert: bool = False) -> None:
    try:
        tg_api(token, "answerCallbackQuery", {
            "callback_query_id": callback_query_id,
            "text": text[:200],
            "show_alert": show_alert,
        })
    except Exception as exc:
        log.warning("answerCallbackQuery fehlgeschlagen: %s", exc)


def is_command(text: str, command: str) -> bool:
    text = (text or "").strip()
    return text == command or text.startswith(command + "@") or text.startswith(command + " ")


def command_args(text: str, command: str) -> str:
    t = (text or "").strip()
    if t == command or t.startswith(command + "@") or t.startswith(command + " "):
        parts = t.split(None, 1)
        return parts[1].strip() if len(parts) > 1 else ""
    return ""


def load_config() -> dict:
    return _store_load_config()


def load_categories() -> dict[str, dict]:
    cfg = load_config()
    cats = cfg.get("categories") or {}
    return cats if isinstance(cats, dict) else {}


def load_custom_watches(*, strict: bool = False) -> list[dict]:
    return _store_load_custom_watches(strict=strict)


def save_custom_watches_atomic(watches: list[dict]) -> None:
    _store_save_custom_watches_atomic(watches)


def load_all_watches() -> list[dict]:
    merged, _config_watches, custom_watches = _store_load_merged_config(strict_custom=False)
    if CUSTOM_WATCHES_PATH.exists():
        # ensure broken JSON was surfaced in logs by load_custom_watches() call above;
        # _store_load_merged_config already did that.
        pass
    return [w for w in (merged.get("watches") or []) if isinstance(w, dict)]

def ensure_watch_overrides_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS watch_overrides (
            watch_id TEXT PRIMARY KEY,
            enabled INTEGER,
            muted_until TEXT,
            target_price REAL,
            updated_at TEXT
        )
        """
    )
    conn.commit()


def db_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    ensure_watch_overrides_table(conn)
    return conn


def get_watch_overrides() -> dict[str, dict]:
    if not DB_PATH.exists():
        return {}
    conn = db_connect()
    try:
        rows = conn.execute("SELECT watch_id, enabled, muted_until, target_price, updated_at FROM watch_overrides").fetchall()
        return {str(r["watch_id"]): dict(r) for r in rows}
    finally:
        conn.close()


def upsert_watch_override(watch_id: str, **fields: Any) -> None:
    conn = db_connect()
    try:
        existing = conn.execute("SELECT watch_id FROM watch_overrides WHERE watch_id=?", (watch_id,)).fetchone()
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        if existing:
            sets = ["updated_at=?"]
            vals: list[Any] = [now]
            for k, v in fields.items():
                sets.append(f"{k}=?")
                vals.append(v)
            vals.append(watch_id)
            conn.execute(f"UPDATE watch_overrides SET {', '.join(sets)} WHERE watch_id=?", vals)
        else:
            cols = ["watch_id", "enabled", "muted_until", "target_price", "updated_at"]
            data = {"watch_id": watch_id, "enabled": None, "muted_until": None, "target_price": None, "updated_at": now}
            data.update(fields)
            conn.execute(
                f"INSERT INTO watch_overrides ({', '.join(cols)}) VALUES ({', '.join(['?']*len(cols))})",
                [data[c] for c in cols],
            )
        conn.commit()
    finally:
        conn.close()


def apply_overrides_to_watch(w: dict, overrides: dict[str, dict]) -> dict:
    out = dict(w)
    ov = overrides.get(str(out.get("id")))
    if not ov:
        return out
    if ov.get("enabled") is not None:
        out["enabled"] = bool(int(ov["enabled"]))
    if ov.get("target_price") is not None:
        try:
            out["target_price"] = float(ov["target_price"])
        except Exception:
            pass
    out["_muted_until"] = ov.get("muted_until")
    return out


def load_all_watches_with_overrides() -> list[dict]:
    watches = load_all_watches()
    overrides = get_watch_overrides()
    return [apply_overrides_to_watch(w, overrides) for w in watches]


def slugify(text: str) -> str:
    s = (text or "").lower().strip()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = re.sub(r"_+", "_", s).strip("_")
    return s[:50] or f"watch_{int(time.time())}"


def unique_watch_id(base: str, existing_ids: set[str]) -> str:
    base = slugify(base)
    cid = base
    n = 2
    while cid in existing_ids:
        cid = f"{base}_{n}"
        n += 1
    return cid


def guess_keywords(name: str) -> list[str]:
    words = re.findall(r"[A-Za-zÀ-ÿ0-9]+", name or "")
    stop = {"der", "die", "das", "mit", "und", "ohne", "für", "the", "a", "an"}
    out = []
    seen = set()
    for w in words:
        if len(w) < 3:
            continue
        lw = w.lower()
        if lw in stop or lw in seen:
            continue
        seen.add(lw)
        out.append(w)
    return out[:4] or [name.strip()] if name.strip() else []


def parse_price(text: str) -> float | None:
    t = (text or "").strip().replace("CHF", "").replace("chf", "").replace(" ", "")
    t = t.replace("'", "")
    if "," in t and "." in t:
        # assume comma decimal when last separator is comma
        if t.rfind(",") > t.rfind("."):
            t = t.replace(".", "").replace(",", ".")
        else:
            t = t.replace(",", "")
    else:
        t = t.replace(",", ".")
    m = re.search(r"-?\d+(?:\.\d+)?", t)
    if not m:
        return None
    try:
        val = float(m.group(0))
    except Exception:
        return None
    return val if val > 0 else None


def get_category_defaults(category: str) -> dict[str, Any]:
    cats = load_categories()
    key = (category or "").strip().lower()
    cat = cats.get(key)
    if cat is None:
        for k, v in cats.items():
            if k.strip().lower() == key:
                cat = v
                break
    if not isinstance(cat, dict):
        return {"sources": [], "grocery_stores": []}
    sources = cat.get("sources") or []
    grocery = cat.get("grocery_stores") or []
    return {"sources": list(sources), "grocery_stores": list(grocery)}


def format_watch_preview(watch: dict, title: str = "Vorschau") -> str:
    cat = watch.get("category", "general")
    defaults = get_category_defaults(cat)
    sources = watch.get("sources") if watch.get("sources") is not None else defaults["sources"]
    grocery = watch.get("grocery_stores") if watch.get("grocery_stores") is not None else defaults["grocery_stores"]
    lines = [
        f"🧾 {title}",
        f"Name: {watch.get('name','')}",
        f"ID: {watch.get('id','')}",
        f"Kategorie: {cat}",
        f"Zielpreis: CHF {float(watch.get('target_price',0)):.2f} / {watch.get('unit','')}",
        f"Min-Preis: CHF {float(watch.get('min_price',0)):.2f}",
        f"Keywords: {', '.join(watch.get('include_keywords') or []) or '-'}",
        f"Shops: {', '.join(sources) or '-'}",
        f"Discounter/MCP: {', '.join(grocery) or '-'}",
    ]
    return "\n".join(lines)


def make_inline_keyboard(rows: list[list[dict[str, str]]]) -> dict:
    return {"inline_keyboard": rows}


def clear_state(user_id: str) -> None:
    USER_STATE.pop(str(user_id), None)


def get_state(user_id: str) -> dict | None:
    st = USER_STATE.get(str(user_id))
    if not st:
        return None
    if st.get("expires_at", 0) < time.time():
        USER_STATE.pop(str(user_id), None)
        return None
    return st


def set_state(user_id: str, state: dict) -> None:
    state["expires_at"] = time.time() + GUIDE_TIMEOUT_S
    USER_STATE[str(user_id)] = state


def save_watch_and_confirm(token: str, chat_id: str, message_id: int | None, watch: dict) -> None:
    # validate via models + merged config
    from models import WatchItem, AppConfig
    watch_obj = WatchItem.model_validate(watch)
    try:
        custom = load_custom_watches(strict=True)
    except WatchStoreError as exc:
        raise WatchStoreError(f"custom_watches.json kann nicht sicher gelesen werden: {exc}") from exc
    existing_ids = {w.get("id") for w in load_all_watches() if w.get("id")}
    by_id = {w.get("id"): i for i, w in enumerate(custom) if w.get("id")}
    candidate = json.loads(watch_obj.model_dump_json())
    if watch_obj.id in by_id:
        custom[by_id[watch_obj.id]] = candidate
    else:
        # if collides with config watch id, make unique
        config_ids = {w.get("id") for w in (load_config().get("watches") or []) if isinstance(w, dict)}
        if watch_obj.id in config_ids:
            candidate["id"] = unique_watch_id(watch_obj.id, existing_ids)
            WatchItem.model_validate(candidate)
        custom.append(candidate)

    # validate merged config (categories/sources resolution etc.)
    merged_cfg = load_config()
    base = list(merged_cfg.get("watches") or [])
    by = {w.get("id"): i for i, w in enumerate(base) if isinstance(w, dict) and w.get("id")}
    for cw in custom:
        cid = cw.get("id")
        if cid and cid in by:
            base[by[cid]] = cw
        else:
            base.append(cw)
    merged_cfg["watches"] = base
    AppConfig.model_validate(merged_cfg)

    save_custom_watches_atomic(custom)
    log.info("Watch gespeichert: id=%s name=%s custom_count=%d", candidate.get("id"), candidate.get("name"), len(custom))

    text = "✅ Watch gespeichert:\n" + format_watch_preview(candidate, title="Gespeichert")
    if message_id:
        edit_message_text(token, chat_id, message_id, text)
    else:
        send_message(token, chat_id, text)


def build_add_preview_keyboard() -> dict:
    return make_inline_keyboard([
        [{"text": "✅ Speichern", "callback_data": "add:save"}, {"text": "🧭 Geführt (/addguide)", "callback_data": "add:guide"}],
        [{"text": "❌ Abbrechen", "callback_data": "add:cancel"}],
    ])


def build_guide_category_keyboard() -> dict:
    cats = load_categories()
    keys = list(cats.keys())
    if not keys:
        keys = ["nahrung", "werkzeug", "3d-druck"]
    rows = []
    row = []
    for k in keys:
        row.append({"text": k, "callback_data": f"ag:cat:{k[:40]}"})
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([{"text": "❌ Abbrechen", "callback_data": "ag:cancel"}])
    return make_inline_keyboard(rows)


def build_unit_keyboard() -> dict:
    return make_inline_keyboard([
        [{"text": "Stück (piece)", "callback_data": "ag:unit:piece"}, {"text": "kg", "callback_data": "ag:unit:kg"}],
        [{"text": "Liter (l)", "callback_data": "ag:unit:l"}, {"text": "Meter (m)", "callback_data": "ag:unit:m"}],
        [{"text": "❌ Abbrechen", "callback_data": "ag:cancel"}],
    ])


def build_guide_confirm_keyboard() -> dict:
    return make_inline_keyboard([
        [{"text": "✅ Speichern", "callback_data": "ag:save"}, {"text": "❌ Abbrechen", "callback_data": "ag:cancel"}],
    ])


def start_addguide(token: str, chat_id: str, user_id: str) -> None:
    set_state(user_id, {"mode": "addguide", "step": "category", "data": {}})
    send_message(token, chat_id, "🧭 Neues Produkt (Schritt 1/4)\nKategorie wählen:", reply_markup=json.dumps(build_guide_category_keyboard()))


def handle_add_command(token: str, chat_id: str, user_id: str, text: str) -> None:
    freetext = command_args(text, "/add")
    if not freetext:
        send_message(
            token,
            chat_id,
            "Nutze: /add <Produkttext>\nBeispiel: /add Ovomaltine 500g max 5.50\nOder nutze den geführten Assistenten:",
            reply_markup=json.dumps(make_inline_keyboard([[{"text": "🧭 /addguide starten", "callback_data": "add:guide"}]])),
        )
        return
    try:
        draft = parse_add_with_gemini(freetext)
    except Exception as exc:
        log.warning("/add Gemini-Parsing fehlgeschlagen: %s", exc)
        send_message(
            token,
            chat_id,
            "Konnte den Text nicht automatisch verstehen. Bitte /addguide nutzen:",
            reply_markup=json.dumps(make_inline_keyboard([[{"text": "🧭 /addguide starten", "callback_data": "add:guide"}]])),
        )
        return

    set_state(user_id, {"mode": "add_preview", "draft": draft})
    send_message(token, chat_id, format_watch_preview(draft, title="Vorschau (/add)"), reply_markup=json.dumps(build_add_preview_keyboard()))


def parse_add_with_gemini(freetext: str) -> dict:
    from google import genai
    from google.genai import types
    from pydantic import BaseModel, Field
    from typing import Literal

    class AddDraft(BaseModel):
        name: str
        query: str
        category: str
        target_price: float
        min_price: float = 0.0
        unit: Literal["piece", "kg", "l", "m"]
        include_keywords: list[str] = Field(default_factory=list)

    cats = list(load_categories().keys())
    prompt = (
        "Extrahiere aus diesem Wunsch einen Produkt-Watch-Eintrag für einen Schweizer Preis-Agenten. "
        "Antworte nur als JSON passend zum Schema. "
        f"Gültige Kategorien: {cats}. Wenn unklar, waehle die passendste Kategorie. "
        "include_keywords sollen kurz und sinnvoll sein.\n\n"
        f"Text: {freetext}"
    )
    client = genai.Client(api_key=os.environ.get("GEMINI_API_KEY"))
    resp = client.models.generate_content(
        model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=AddDraft,
            temperature=0.0,
        ),
    )
    draft = AddDraft.model_validate_json(resp.text).model_dump()
    if float(draft.get("target_price", 0)) <= 0:
        raise ValueError("target_price muss > 0 sein")
    if float(draft.get("min_price", 0)) < 0:
        draft["min_price"] = 0.0
    # normalize
    draft["category"] = str(draft["category"]).strip().lower()
    if cats and draft["category"] not in cats:
        # case-insensitive map
        low = {c.lower(): c for c in cats}
        draft["category"] = low.get(draft["category"].lower(), cats[0])
    name = draft["name"].strip() or freetext.strip()[:60]
    draft["name"] = name
    draft["query"] = (draft.get("query") or name).strip()
    existing_ids = {w.get("id") for w in load_all_watches() if w.get("id")}
    draft["id"] = unique_watch_id(name, existing_ids)
    draft["include_match_mode"] = "all"
    draft.setdefault("exclude_keywords", [])
    draft.setdefault("llm_hint", "")
    draft.setdefault("sources", None)
    draft.setdefault("grocery_stores", None)
    draft.setdefault("extra_urls", [])
    draft.setdefault("search_query", None)
    draft.setdefault("use_web_search", False)
    draft.setdefault("enabled", True)
    return draft


def handle_list_command(token: str, chat_id: str) -> None:
    custom_error = None
    try:
        custom_watches = load_custom_watches(strict=True)
    except WatchStoreError as exc:
        custom_error = str(exc)
        custom_watches = []
        log.error("/list: %s", custom_error)

    watches = load_all_watches_with_overrides()
    custom_ids = {str(w.get("id")) for w in custom_watches if w.get("id")}
    if not watches:
        msg = "Keine Watches gefunden."
        if custom_error:
            msg += f"\n⚠️ custom_watches.json konnte nicht gelesen werden: {custom_error}"
        send_message(token, chat_id, msg)
        return
    grouped: dict[str, list[dict]] = {}
    for w in watches:
        cat = str(w.get("category", "general"))
        grouped.setdefault(cat, []).append(w)
    lines = ["📋 Aktive Watches"]
    if custom_error:
        lines.append(f"⚠️ custom_watches.json Fehler: {custom_error}")
    for cat in sorted(grouped.keys()):
        lines.append("")
        lines.append(f"[{cat}]")
        for w in grouped[cat]:
            name = w.get("name", w.get("id", "?"))
            tp = w.get("target_price")
            unit = w.get("unit", "")
            try:
                tp_s = f"CHF {float(tp):.2f}/{unit}"
            except Exception:
                tp_s = f"CHF ?/{unit}"
            flags = []
            if str(w.get("id")) in custom_ids:
                flags.append("custom")
            if not w.get("enabled", True):
                flags.append("pausiert")
            mu = w.get("_muted_until")
            if mu:
                try:
                    from datetime import datetime
                    dt = None
                    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
                        try:
                            dt = datetime.strptime(str(mu), fmt); break
                        except Exception:
                            pass
                    if dt is None:
                        dt = datetime.fromisoformat(str(mu))
                    if dt > datetime.utcnow():
                        flags.append(f"stumm bis {dt.strftime('%d.%m.')}")
                except Exception:
                    pass
            flag_s = f" [{' ,'.join(flags)}]" if flags else ""
            lines.append(f"• {name} — {tp_s} ({w.get('id')}){flag_s}")
    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3897] + "..."
    send_message(token, chat_id, text)


def handle_remove_command(token: str, chat_id: str, user_id: str) -> None:
    try:
        custom = load_custom_watches(strict=True)
    except WatchStoreError as exc:
        log.error("/remove: %s", exc)
        send_message(token, chat_id, f"⚠️ custom_watches.json kann nicht gelesen werden: {exc}")
        return
    if not custom:
        send_message(token, chat_id, "Keine custom watches in custom_watches.json vorhanden.")
        return
    rows = []
    for idx, w in enumerate(custom[:40]):
        label = (w.get("name") or w.get("id") or f"#{idx+1}")[:40]
        rows.append([{"text": f"🗑 {label}", "callback_data": f"rm:{idx}"}])
    rows.append([{"text": "❌ Abbrechen", "callback_data": "rm:cancel"}])
    set_state(user_id, {"mode": "remove", "ids": [w.get("id") for w in custom]})
    send_message(token, chat_id, "Welche custom Watch entfernen?", reply_markup=json.dumps(make_inline_keyboard(rows)))


def _sparkline(values: list[float]) -> str:
    if not values:
        return ""
    blocks = "▁▂▃▄▅▆▇█"
    lo, hi = min(values), max(values)
    if hi == lo:
        return blocks[0] * len(values)
    out = []
    for v in values:
        idx = int((v - lo) / (hi - lo) * (len(blocks) - 1))
        idx = max(0, min(idx, len(blocks) - 1))
        out.append(blocks[idx])
    return "".join(out)


def _find_watch_for_history(term: str) -> dict | None:
    term_l = term.strip().lower()
    if not term_l:
        return None
    watches = load_all_watches_with_overrides()
    # exact id
    for w in watches:
        if str(w.get("id", "")).lower() == term_l:
            return w
    # name/id contains
    matches = [w for w in watches if term_l in str(w.get("name", "")).lower() or term_l in str(w.get("id", "")).lower()]
    if len(matches) == 1:
        return matches[0]
    # prefer startswith
    starts = [w for w in matches if str(w.get("name", "")).lower().startswith(term_l)]
    if len(starts) == 1:
        return starts[0]
    return matches[0] if matches else None


def build_history_message(term: str) -> str:
    if not DB_PATH.exists():
        return "Keine DB gefunden."
    watch = _find_watch_for_history(term)
    conn = db_connect()
    try:
        if watch:
            watch_id = str(watch.get("id"))
            rows = conn.execute(
                """
                SELECT normalized_price, normalized_unit, shop, product_name, fetched_at
                FROM price_history
                WHERE watch_id = ?
                  AND fetched_at >= datetime('now', '-90 days')
                ORDER BY fetched_at ASC
                """,
                (watch_id,),
            ).fetchall()
            title = f"📈 Preisverlauf: {watch.get('name', watch_id)}"
            unit = watch.get("unit", "")
        else:
            rows = conn.execute(
                """
                SELECT normalized_price, normalized_unit, shop, product_name, fetched_at
                FROM price_history
                WHERE lower(product_name) LIKE ?
                  AND fetched_at >= datetime('now', '-90 days')
                ORDER BY fetched_at ASC
                """,
                (f"%{term.lower()}%",),
            ).fetchall()
            title = f"📈 Preisverlauf: {term}"
            unit = rows[-1]["normalized_unit"] if rows else ""

        if not rows:
            return f"{title}\nKeine Daten in den letzten 90 Tagen gefunden."

        prices = [float(r["normalized_price"]) for r in rows]
        latest = rows[-1]
        min_p, max_p = min(prices), max(prices)
        avg_p = sum(prices) / len(prices)
        # sparkline over last 14 points (downsample if needed)
        series = prices[-14:]
        if len(prices) > 14:
            # sample 14 evenly
            step = len(prices) / 14
            series = [prices[int(i * step)] for i in range(14)]
        spark = _sparkline(series)
        unit_label = latest["normalized_unit"] or unit or ""
        lines = [
            title,
            f"Zeitraum: letzte 90 Tage ({len(prices)} Messpunkte)",
            f"Min: CHF {min_p:.2f} | Ø: CHF {avg_p:.2f} | Max: CHF {max_p:.2f} / {unit_label}",
            f"Aktuell: CHF {float(latest['normalized_price']):.2f} / {unit_label} bei {latest['shop']}",
            f"Datum: {latest['fetched_at']}",
        ]
        if spark:
            lines.append(f"Trend (14 Pkt): {spark}")
        if not watch:
            # show matched product sample
            names = []
            seen = set()
            for r in rows[-10:]:
                n = str(r["product_name"])
                if n not in seen:
                    seen.add(n); names.append(n)
            if names:
                lines.append("Produkte: " + ", ".join(names[:3]))
        return "\n".join(lines)
    finally:
        conn.close()


def handle_history_command(token: str, chat_id: str, text: str) -> None:
    term = command_args(text, "/history")
    if not term:
        watches = load_all_watches_with_overrides()
        active = [w for w in watches if w.get("enabled", True)]
        if not active:
            send_message(token, chat_id, "Keine aktiven Watches gefunden.")
            return
        rows = []
        row = []
        for w in active[:30]:
            label = (w.get("name") or w.get("id") or "?")[:35]
            cb = f"hist:pick:{str(w.get('id'))[:45]}"
            row.append({"text": label, "callback_data": cb})
            if len(row) == 2:
                rows.append(row); row = []
        if row:
            rows.append(row)
        rows.append([{"text": "❌ Abbrechen", "callback_data": "hist:cancel"}])
        send_message(token, chat_id, "📈 Verlauf für welchen Watch anzeigen?", reply_markup=json.dumps(make_inline_keyboard(rows)))
        return
    try:
        send_message(token, chat_id, build_history_message(term))
    except Exception as exc:
        log.error("/history fehlgeschlagen: %s", exc)
        send_message(token, chat_id, f"History konnte nicht geladen werden: {exc}")


def handle_edit_command(token: str, chat_id: str, user_id: str) -> None:
    watches = load_all_watches_with_overrides()
    active = [w for w in watches if w.get("enabled", True)]
    if not active:
        send_message(token, chat_id, "Keine aktiven Watches gefunden.")
        return
    rows = []
    for w in active[:40]:
        name = (w.get("name") or w.get("id") or "?")[:28]
        tp = w.get("target_price", 0)
        unit = w.get("unit", "")
        try:
            label = f"{name} (CHF {float(tp):.2f}/{unit})"[:60]
        except Exception:
            label = name
        rows.append([{"text": label, "callback_data": f"edit:pick:{str(w.get('id'))[:45]}"}])
    rows.append([{"text": "❌ Abbrechen", "callback_data": "edit:cancel"}])
    send_message(token, chat_id, "✏️ Zielpreis für welchen Watch ändern?", reply_markup=json.dumps(make_inline_keyboard(rows)))


def _unit_from_qty_unit(qty_unit: str) -> str:
    u = (qty_unit or "").lower()
    if u in ("kg", "g"):
        return "kg"
    if u in ("l", "ml"):
        return "l"
    if u in ("m", "cm", "mm"):
        return "m"
    return "piece"


def _build_adhoc_draft(query: str, category: str, results: list[dict]) -> dict:
    existing_ids = {w.get("id") for w in load_all_watches() if w.get("id")}
    name = query.strip()[:80] or "Ad-hoc Watch"
    # derive unit/keywords from top result when possible
    top = results[0] if results else {}
    unit = _unit_from_qty_unit(str(top.get("normalized_unit") or top.get("quantity_unit") or "piece"))
    return {
        "id": unique_watch_id(name, existing_ids),
        "name": name,
        "query": name,
        "category": (category or "nahrung").strip().lower(),
        "enabled": True,
        "min_price": 0.0,
        "target_price": float(top.get("normalized_price") or top.get("price_chf") or 1.0),
        "unit": unit,
        "include_keywords": guess_keywords(name),
        "include_match_mode": "all",
        "exclude_keywords": [],
        "llm_hint": "",
        "sources": None,
        "grocery_stores": None,
        "extra_urls": [],
        "search_query": None,
        "use_web_search": False,
    }


def format_adhoc_results(query: str, category: str, results: list[dict]) -> str:
    lines = [f"🔎 <b>Ad-hoc Preise: {html_escape(query)}</b>", f"<i>Kategorie: {html_escape(category)} | Top {min(len(results),8)} Treffer</i>"]
    if not results:
        lines.append("")
        lines.append("Keine gültigen Preise gefunden.")
        return "\n".join(lines)
    for r in results[:8]:
        price = float(r.get("price_chf") or 0)
        np = float(r.get("normalized_price") or price)
        nu = r.get("normalized_unit") or r.get("quantity_unit") or ""
        lines.append("")
        lines.append(f"• <b>{html_escape(str(r.get('product_name','')))}</b>")
        lines.append(f"  Shop: {html_escape(str(r.get('shop','')))}")
        lines.append(f"  Preis: <b>CHF {price:.2f}</b> (CHF {np:.2f} / {html_escape(str(nu))})")
        url = r.get("url")
        if url:
            lines.append(f"  <a href=\"{html_escape(str(url))}\">Link</a>")
    text = "\n".join(lines)
    if len(text) > 3800:
        text = text[:3797] + "..."
    return text


def run_adhoc_price_search(token: str, chat_id: str, user_id: str, query: str, category: str, running: threading.Event) -> None:
    try:
        send_message(token, chat_id, f"🔎 Suche aktuelle Preise für: {query} ({category}) ...")
        cmd = [VENV_PYTHON, MAIN_PY, "--adhoc-query", query, "--adhoc-category", category, "--adhoc-json"]
        try:
            result = subprocess.run(cmd, cwd=str(BASE_DIR), capture_output=True, text=True, timeout=900)
        except Exception as exc:
            send_message(token, chat_id, f"⚠️ /price fehlgeschlagen: {exc}")
            return
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "")[-500:]
            log.error("/price main.py Fehler: %s", err)
            send_message(token, chat_id, f"⚠️ /price fehlgeschlagen.\n{err[:300]}")
            return
        # parse last JSON line
        payload = None
        for line in reversed((result.stdout or "").splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    payload = json.loads(line)
                    break
                except Exception:
                    continue
        if not payload or not payload.get("ok"):
            err = (payload or {}).get("error") or "Unbekannter Fehler"
            send_message(token, chat_id, f"⚠️ /price fehlgeschlagen: {html_escape(str(err))}")
            return
        results = payload.get("results") or []
        text = format_adhoc_results(query, category, results)
        draft = _build_adhoc_draft(query, category, results)
        set_state(user_id, {"mode": "price_result", "draft": draft, "query": query, "category": category})
        kb = make_inline_keyboard([[{"text": "🔔 Als Watch überwachen", "callback_data": "price:watch"}], [{"text": "❌ Schliessen", "callback_data": "price:cancel"}]])
        send_message(token, chat_id, text, reply_markup=json.dumps(kb), parse_mode="HTML")
    finally:
        running.clear()


def start_adhoc_price_search(token: str, chat_id: str, user_id: str, query: str, category: str) -> None:
    if RUNNING.is_set():
        send_message(token, chat_id, "Eine Suche läuft bereits. Bitte warten.")
        return
    RUNNING.set()
    thread = threading.Thread(target=run_adhoc_price_search, args=(token, chat_id, user_id, query, category, RUNNING), daemon=True, name="price-agent-adhoc")
    thread.start()


def handle_price_command(token: str, chat_id: str, user_id: str, text: str) -> None:
    args = command_args(text, "/price")
    if not args:
        send_message(token, chat_id, "Nutze: /price <Produkt>\nBeispiel: /price Rivella Rot\nOder mit Kategorie: /price nahrung Rivella Rot")
        return
    cats = load_categories()
    cat_keys = list(cats.keys())
    cat_lookup = {k.lower(): k for k in cat_keys}
    parts = args.split(None, 1)
    first = parts[0].lower()
    if first in cat_lookup and len(parts) > 1:
        category = cat_lookup[first]
        query = parts[1].strip()
        start_adhoc_price_search(token, chat_id, user_id, query, category)
        return
    # no category given -> ask with buttons
    query = args.strip()
    rows = []
    row = []
    for k in cat_keys[:12]:
        row.append({"text": k, "callback_data": f"price:cat:{k[:30]}"})
        if len(row) == 2:
            rows.append(row); row = []
    if row:
        rows.append(row)
    rows.append([{"text": "❌ Abbrechen", "callback_data": "price:cancel"}])
    set_state(user_id, {"mode": "price_pick_cat", "query": query})
    send_message(token, chat_id, f"🔎 Kategorie für \"{query}\" wählen:", reply_markup=json.dumps(make_inline_keyboard(rows)))


def handle_callback(token: str, chat_id: str, user_id: str, callback: dict) -> None:
    cb_id = callback.get("id")
    data = (callback.get("data") or "").strip()
    msg = callback.get("message") or {}
    message_id = msg.get("message_id")
    state = get_state(user_id)

    # ADD preview actions
    if data == "add:cancel":
        clear_state(user_id)
        answer_callback(token, cb_id, "Abgebrochen")
        if message_id:
            edit_message_text(token, chat_id, message_id, "❌ Abgebrochen.")
        return
    if data == "add:guide":
        clear_state(user_id)
        answer_callback(token, cb_id, "Guide gestartet")
        if message_id:
            edit_message_text(token, chat_id, message_id, "🧭 Geführter Assistent wird gestartet…")
        start_addguide(token, chat_id, user_id)
        return
    if data == "add:save":
        if not state or state.get("mode") != "add_preview":
            answer_callback(token, cb_id, "Keine aktive Vorschau", show_alert=True)
            return
        draft = state.get("draft")
        if not isinstance(draft, dict):
            answer_callback(token, cb_id, "Vorschau ungültig", show_alert=True)
            return
        try:
            clear_state(user_id)
            save_watch_and_confirm(token, chat_id, message_id, draft)
            answer_callback(token, cb_id, "Gespeichert")
        except Exception as exc:
            log.error("Add save fehlgeschlagen: %s", exc)
            answer_callback(token, cb_id, "Fehler beim Speichern", show_alert=True)
        return

    # ADDGUIDE
    if data == "ag:cancel":
        clear_state(user_id)
        answer_callback(token, cb_id, "Abgebrochen")
        if message_id:
            edit_message_text(token, chat_id, message_id, "❌ /addguide abgebrochen.")
        return
    if data.startswith("ag:cat:"):
        if not state or state.get("mode") != "addguide" or state.get("step") != "category":
            answer_callback(token, cb_id, "Keine aktive /addguide-Sitzung", show_alert=True)
            return
        cat = data.split(":", 2)[2]
        cats = load_categories()
        if cat not in cats and cats:
            # allow case-insensitive
            low = {k.lower(): k for k in cats.keys()}
            cat = low.get(cat.lower(), cat)
        state["data"]["category"] = cat
        state["step"] = "name"
        set_state(user_id, state)
        answer_callback(token, cb_id, f"Kategorie: {cat}")
        if message_id:
            edit_message_text(token, chat_id, message_id, f"🧭 Schritt 1/4: Kategorie = {cat}")
        send_message(
            token, chat_id,
            "🧭 Schritt 2/4: Produktname eingeben (z. B. \"Ovomaltine 500g\")\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)",
            reply_markup=json.dumps(FORCE_REPLY),
        )
        return
    if data.startswith("ag:unit:"):
        if not state or state.get("mode") != "addguide" or state.get("step") != "unit":
            answer_callback(token, cb_id, "Nicht im Unit-Schritt", show_alert=True)
            return
        unit = data.split(":", 2)[2]
        if unit not in {"piece", "kg", "l", "m"}:
            answer_callback(token, cb_id, "Ungültige Einheit", show_alert=True)
            return
        state["data"]["unit"] = unit
        # build draft
        d = state["data"]
        name = d.get("name", "Produkt")
        existing_ids = {w.get("id") for w in load_all_watches() if w.get("id")}
        draft = {
            "id": unique_watch_id(name, existing_ids),
            "name": name,
            "query": name,
            "category": d.get("category", "general"),
            "enabled": True,
            "min_price": 0.0,
            "target_price": float(d.get("target_price", 0)),
            "unit": unit,
            "include_keywords": guess_keywords(name),
            "include_match_mode": "all",
            "exclude_keywords": [],
            "llm_hint": "",
            "sources": None,
            "grocery_stores": None,
            "extra_urls": [],
            "search_query": None,
            "use_web_search": False,
        }
        state["mode"] = "addguide_preview"
        state["step"] = "confirm"
        state["draft"] = draft
        set_state(user_id, state)
        answer_callback(token, cb_id, f"Einheit: {unit}")
        if message_id:
            edit_message_text(token, chat_id, message_id, f"🧭 Schritt 4/4: Einheit = {unit}")
        send_message(token, chat_id, format_watch_preview(draft, title="Vorschau (/addguide)"), reply_markup=json.dumps(build_guide_confirm_keyboard()))
        return
    if data == "ag:save":
        if not state or state.get("mode") != "addguide_preview":
            answer_callback(token, cb_id, "Keine aktive Vorschau", show_alert=True)
            return
        draft = state.get("draft")
        if not isinstance(draft, dict):
            answer_callback(token, cb_id, "Vorschau ungültig", show_alert=True)
            return
        try:
            clear_state(user_id)
            save_watch_and_confirm(token, chat_id, message_id, draft)
            answer_callback(token, cb_id, "Gespeichert")
        except Exception as exc:
            log.error("addguide save fehlgeschlagen: %s", exc)
            answer_callback(token, cb_id, "Fehler beim Speichern", show_alert=True)
        return

    # REMOVE
    if data == "rm:cancel":
        clear_state(user_id)
        answer_callback(token, cb_id, "Abgebrochen")
        if message_id:
            edit_message_text(token, chat_id, message_id, "❌ Entfernen abgebrochen.")
        return
    if data.startswith("rm:"):
        if not state or state.get("mode") != "remove":
            answer_callback(token, cb_id, "Keine aktive /remove-Liste", show_alert=True)
            return
        try:
            idx = int(data.split(":", 1)[1])
        except Exception:
            answer_callback(token, cb_id, "Ungültige Auswahl", show_alert=True)
            return
        try:
            custom = load_custom_watches(strict=True)
        except WatchStoreError as exc:
            log.error("/remove callback: %s", exc)
            answer_callback(token, cb_id, "custom_watches.json defekt", show_alert=True)
            return
        if idx < 0 or idx >= len(custom):
            answer_callback(token, cb_id, "Eintrag nicht mehr vorhanden", show_alert=True)
            return
        removed = custom.pop(idx)
        try:
            save_custom_watches_atomic(custom)
            clear_state(user_id)
            answer_callback(token, cb_id, "Entfernt")
            if message_id:
                edit_message_text(token, chat_id, message_id, f"🗑 Entfernt: {removed.get('name') or removed.get('id')}")
        except Exception as exc:
            log.error("remove fehlgeschlagen: %s", exc)
            answer_callback(token, cb_id, "Fehler beim Entfernen", show_alert=True)
        return

    # ALERT ACTIONS
    if data.startswith("alert_pause:") or data.startswith("alert_mute14:"):
        watch_id = data.split(":", 1)[1].strip()
        if not watch_id:
            answer_callback(token, cb_id, "Ungültige Watch-ID", show_alert=True)
            return
        original = (msg.get("text") or msg.get("caption") or "").strip()
        try:
            if data.startswith("alert_pause:"):
                upsert_watch_override(watch_id, enabled=0)
                status_line = f"\n\n✅ Watch <code>{html_escape(watch_id)}</code> pausiert."
                cb_text = "Watch pausiert"
            else:
                from datetime import datetime, timedelta
                muted_until = (datetime.utcnow() + timedelta(days=14)).strftime("%Y-%m-%d %H:%M:%S")
                upsert_watch_override(watch_id, muted_until=muted_until)
                status_line = f"\n\n🔕 <code>{html_escape(watch_id)}</code> für 14 Tage stummgeschaltet (bis {muted_until} UTC)."
                cb_text = "14 Tage stummgeschaltet"
            if message_id:
                # original is plain text from Telegram callback; escape for HTML parse_mode
                new_text = (html_escape(original) + status_line).strip()
                # Telegram edit limit
                if len(new_text) > 4000:
                    new_text = new_text[:3997] + "..."
                edit_message_text(token, chat_id, message_id, new_text, parse_mode="HTML", reply_markup=json.dumps({"inline_keyboard": []}))
            answer_callback(token, cb_id, cb_text)
        except Exception as exc:
            log.error("Alert-Callback fehlgeschlagen: %s", exc)
            answer_callback(token, cb_id, "Fehler beim Speichern", show_alert=True)
        return

    # EDIT
    if data == "edit:cancel":
        clear_state(user_id)
        answer_callback(token, cb_id, "Abgebrochen")
        if message_id:
            edit_message_text(token, chat_id, message_id, "❌ /edit abgebrochen.")
        return
    if data.startswith("edit:pick:"):
        watch_id = data.split(":", 2)[2]
        watches = load_all_watches_with_overrides()
        target = next((w for w in watches if str(w.get("id")) == watch_id), None)
        if not target:
            answer_callback(token, cb_id, "Watch nicht gefunden", show_alert=True)
            return
        set_state(user_id, {"mode": "edit_price", "watch_id": watch_id, "watch_name": target.get("name", watch_id), "unit": target.get("unit", "")})
        answer_callback(token, cb_id, "Watch gewählt")
        if message_id:
            edit_message_text(token, chat_id, message_id, f"✏️ {target.get('name', watch_id)}\nAktueller Zielpreis: CHF {float(target.get('target_price', 0)):.2f} / {target.get('unit','')}")
        send_message(token, chat_id, f"Neuen Zielpreis in CHF für \"{target.get('name', watch_id)}\" eingeben (z. B. 5.50):\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)", reply_markup=json.dumps(FORCE_REPLY))
        return

    # HISTORY
    if data == "hist:cancel":
        clear_state(user_id)
        answer_callback(token, cb_id, "Abgebrochen")
        if message_id:
            edit_message_text(token, chat_id, message_id, "❌ /history abgebrochen.")
        return
    if data.startswith("hist:pick:"):
        watch_id = data.split(":", 2)[2]
        answer_callback(token, cb_id, "Lade Verlauf...")
        if message_id:
            edit_message_text(token, chat_id, message_id, "⏳ Lade Preisverlauf...")
        try:
            text = build_history_message(watch_id)
            if message_id:
                edit_message_text(token, chat_id, message_id, text)
            else:
                send_message(token, chat_id, text)
        except Exception as exc:
            log.error("/history callback fehlgeschlagen: %s", exc)
            send_message(token, chat_id, f"History konnte nicht geladen werden: {exc}")
        return

    # PRICE
    if data == "price:cancel":
        clear_state(user_id)
        answer_callback(token, cb_id, "Abgebrochen")
        if message_id:
            edit_message_text(token, chat_id, message_id, (msg.get("text") or "❌ Abgebrochen.") + "\n\n❌ Geschlossen.")
        return
    if data.startswith("price:cat:"):
        if not state or state.get("mode") != "price_pick_cat":
            answer_callback(token, cb_id, "Keine aktive /price-Auswahl", show_alert=True)
            return
        category = data.split(":", 2)[2]
        query = str(state.get("query") or "").strip()
        clear_state(user_id)
        answer_callback(token, cb_id, f"Kategorie: {category}")
        if message_id:
            edit_message_text(token, chat_id, message_id, f"🔎 Kategorie gewählt: {category}\nSuche: {query}")
        start_adhoc_price_search(token, chat_id, user_id, query, category)
        return
    if data == "price:watch":
        if not state or state.get("mode") != "price_result":
            answer_callback(token, cb_id, "Keine aktive /price-Suche", show_alert=True)
            return
        draft = dict(state.get("draft") or {})
        if not draft:
            answer_callback(token, cb_id, "Kontext fehlt", show_alert=True)
            return
        state["mode"] = "price_watch_price"
        state["draft"] = draft
        set_state(user_id, state)
        answer_callback(token, cb_id, "Zielpreis eingeben")
        if message_id:
            # remove button by editing markup only via message edit; keep text
            try:
                edit_message_text(token, chat_id, message_id, (msg.get("text") or ""), reply_markup=json.dumps({"inline_keyboard": []}))
            except Exception:
                pass
        send_message(
            token,
            chat_id,
            f"🔔 Zielpreis in CHF für \"{draft.get('name','')}\" eingeben (z. B. 5.50). Einheit: {draft.get('unit','piece')}\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)",
            reply_markup=json.dumps(FORCE_REPLY),
        )
        return

    answer_callback(token, cb_id, "Unbekannte Aktion")


def handle_text_message(token: str, chat_id: str, user_id: str, msg: dict) -> None:
    text = (msg.get("text") or "").strip()
    if not text:
        return

    state = get_state(user_id)

    # Slash-Befehle immer zuerst routen (auch bei aktiver Eingabe-Session)
    is_slash = text.startswith("/") or text == "?"
    if is_slash:
        if is_command(text, "/cancel"):
            if state:
                clear_state(user_id)
                send_message(token, chat_id, "✅ Eingabe abgebrochen.")
            else:
                send_message(token, chat_id, "Keine aktive Eingabe zum Abbrechen.")
            return
        if text.strip() in ("?", "/?") or is_command(text, "/help"):
            send_message(token, chat_id, build_help_message(), parse_mode="HTML")
            return
        if is_command(text, "/status"):
            try:
                send_message(token, chat_id, build_status_message())
            except Exception as exc:
                log.error("/status fehlgeschlagen: %s", exc)
                send_message(token, chat_id, f"Status konnte nicht gelesen werden: {exc}")
            return
        if is_command(text, "/backup"):
            handle_backup_command(token, chat_id)
            return
        if is_command(text, "/add"):
            handle_add_command(token, chat_id, user_id, text)
            return
        if is_command(text, "/addguide"):
            start_addguide(token, chat_id, user_id)
            return
        if is_command(text, "/list"):
            handle_list_command(token, chat_id)
            return
        if is_command(text, "/remove"):
            handle_remove_command(token, chat_id, user_id)
            return
        if is_command(text, "/history"):
            handle_history_command(token, chat_id, text)
            return
        if is_command(text, "/edit"):
            handle_edit_command(token, chat_id, user_id)
            return
        if is_command(text, "/price"):
            handle_price_command(token, chat_id, user_id, text)
            return

        is_searchnew = is_command(text, "/searchnew")
        is_search = is_command(text, "/search") and not is_searchnew
        if is_search or is_searchnew:
            ignore_cooldown = is_searchnew
            if RUNNING.is_set():
                log.info("Suche läuft bereits, Befehl ignoriert: %s", text)
                send_message(token, chat_id, "Eine Suche läuft bereits. Bitte warten.")
                return
            RUNNING.set()
            thread = threading.Thread(
                target=run_search,
                args=(token, chat_id, ignore_cooldown, RUNNING),
                daemon=True,
                name="price-agent-search",
            )
            thread.start()
            return
        # unbekannter Slash-Befehl: bei aktiver Session nicht als Preis werten
        if state:
            send_message(token, chat_id, "Unbekannter Befehl. Aktive Eingabe läuft noch – abbrechen mit /cancel.")
            return
        return

    # Geführte Texteingaben (force_reply)
    if state and state.get("mode") == "addguide":
        step = state.get("step")
        if step == "name":
            name = text.strip()
            if len(name) < 2:
                send_message(token, chat_id, "Name zu kurz. Bitte erneut eingeben (oder /cancel):", reply_markup=json.dumps(FORCE_REPLY))
                return
            state["data"]["name"] = name[:120]
            state["step"] = "price"
            set_state(user_id, state)
            send_message(token, chat_id, "🧭 Schritt 3/4: Zielpreis in CHF eingeben (z. B. 5.50 oder 5,50)\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)", reply_markup=json.dumps(FORCE_REPLY))
            return
        if step == "price":
            price = parse_price(text)
            if price is None:
                send_message(token, chat_id, "Ungültiger Preis. Bitte Zahl > 0 eingeben (z. B. 5.50).\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)", reply_markup=json.dumps(FORCE_REPLY))
                return
            state["data"]["target_price"] = price
            state["step"] = "unit"
            set_state(user_id, state)
            send_message(token, chat_id, "🧭 Schritt 4/4: Einheit wählen:", reply_markup=json.dumps(build_unit_keyboard()))
            return

    if state and state.get("mode") == "edit_price":
        price = parse_price(text)
        if price is None:
            send_message(token, chat_id, "Ungültiger Preis. Bitte Zahl > 0 eingeben (z. B. 5.50).\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)", reply_markup=json.dumps(FORCE_REPLY))
            return
        watch_id = state.get("watch_id")
        watch_name = state.get("watch_name", watch_id)
        unit = state.get("unit", "")
        try:
            upsert_watch_override(str(watch_id), target_price=float(price))
            clear_state(user_id)
            send_message(token, chat_id, f"✅ Zielpreis aktualisiert: {watch_name} → CHF {price:.2f} / {unit}")
        except Exception as exc:
            log.error("/edit speichern fehlgeschlagen: %s", exc)
            send_message(token, chat_id, f"Fehler beim Speichern: {exc}")
        return

    if state and state.get("mode") == "price_watch_price":
        price = parse_price(text)
        if price is None:
            send_message(token, chat_id, "Ungültiger Preis. Bitte Zahl > 0 eingeben (z. B. 5.50).\n(Bitte direkt auf diese Nachricht antworten – Abbrechen mit /cancel)", reply_markup=json.dumps(FORCE_REPLY))
            return
        draft = dict(state.get("draft") or {})
        if not draft:
            clear_state(user_id)
            send_message(token, chat_id, "❌ Ad-hoc Kontext abgelaufen. Bitte /price erneut ausführen.")
            return
        draft["target_price"] = float(price)
        try:
            clear_state(user_id)
            save_watch_and_confirm(token, chat_id, None, draft)
        except Exception as exc:
            log.error("/price watch save fehlgeschlagen: %s", exc)
            send_message(token, chat_id, f"Fehler beim Speichern: {exc}")
        return


def build_status_message() -> str:
    lines: list[str] = ["📊 Price-Agent Status"]
    if not DB_PATH.exists():
        lines.append("Keine DB gefunden.")
        return "\n".join(lines)

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        run = conn.execute(
            """
            SELECT started_at, finished_at, duration_s, watches_checked, offers_found, alerts_sent, errors_count
            FROM run_history ORDER BY id DESC LIMIT 1
            """
        ).fetchone()
        if run:
            lines.append(f"Letzter Lauf: {run['finished_at']} ({run['duration_s']:.1f}s)")
            lines.append(
                f"Geprüfte Watches: {run['watches_checked']} | Treffer: {run['offers_found']} | Alerts: {run['alerts_sent']} | Fehler: {run['errors_count']}"
            )
        else:
            lines.append("Letzter Lauf: noch keine run_history vorhanden")

        active = 0
        try:
            watches = load_all_watches_with_overrides()
            active = sum(1 for w in watches if w.get("enabled", True))
        except Exception:
            active = 0
        if active:
            lines.append(f"Aktive Watches (Config+Custom): {active}")

        sources = conn.execute(
            """
            SELECT source_id, last_status, consecutive_failures, last_error, last_checked_at
            FROM source_status
            ORDER BY CASE WHEN last_status='error' THEN 0 ELSE 1 END, source_id
            """
        ).fetchall()
        if sources:
            lines.append("")
            lines.append("Quellen:")
            for s in sources:
                sid = s["source_id"]
                status = s["last_status"] or "unbekannt"
                if status == "ok":
                    lines.append(f"✅ {sid}: OK ({s['last_checked_at'] or '-'})")
                else:
                    err = (s["last_error"] or "unbekannter Fehler").strip()
                    if len(err) > 120:
                        err = err[:117] + "..."
                    lines.append(f"⚠️ {sid}: FEHLER x{s['consecutive_failures'] or 0} ({err})")
        else:
            lines.append("Quellen: noch keine Statusdaten")

        # Wartung / Backup
        try:
            mrow = conn.execute(
                """SELECT name FROM sqlite_master WHERE type='table' AND name='maintenance_status'"""
            ).fetchone()
            if mrow:
                m = conn.execute(
                    """SELECT last_run_at, last_status, last_backup_file, last_mcp_status FROM maintenance_status WHERE id=1"""
                ).fetchone()
                if m and m["last_run_at"]:
                    st = "OK" if m["last_status"] == "ok" else "FEHLER"
                    lines.append("")
                    lines.append(f"Backup: {st} ({m['last_run_at']}) {m['last_backup_file'] or ''}".strip())
                    if m["last_mcp_status"]:
                        lines.append(f"MCP: {m['last_mcp_status']}")
        except Exception:
            pass
    finally:
        conn.close()

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3897] + "..."
    return text


def handle_backup_command(token: str, chat_id: str) -> None:
    if BACKUP_RUNNING.is_set():
        send_message(token, chat_id, "Ein Backup/Wartungslauf läuft bereits. Bitte warten.")
        return
    BACKUP_RUNNING.set()
    def _run():
        try:
            send_message(token, chat_id, "🛠️ Wartung/Backup gestartet...")
            cmd = [VENV_PYTHON, MAINTENANCE_PY]
            result = subprocess.run(cmd, cwd=str(BASE_DIR), capture_output=True, text=True, timeout=900)
            out = (result.stdout or "").strip()
            status = "ok"
            msg = ""
            for line in reversed(out.splitlines()):
                line=line.strip()
                if line.startswith("{") and line.endswith("}"):
                    try:
                        payload=json.loads(line)
                        status = "ok" if payload.get("ok") else "fehler"
                        msg = payload.get("backup_file") or payload.get("message") or ""
                        break
                    except Exception:
                        pass
            if result.returncode != 0 and status == "ok":
                status = "fehler"
            if status == "ok":
                send_message(token, chat_id, f"✅ Wartung/Backup abgeschlossen. {msg}".strip())
            else:
                err = (result.stderr or result.stdout or "")[-300:]
                send_message(token, chat_id, f"⚠️ Wartung/Backup mit Fehler beendet. {msg}\n{err[:300]}".strip())
        except Exception as exc:
            log.error("/backup fehlgeschlagen: %s", exc)
            send_message(token, chat_id, f"⚠️ /backup fehlgeschlagen: {exc}")
        finally:
            BACKUP_RUNNING.clear()
    threading.Thread(target=_run, daemon=True, name="price-agent-backup").start()


def run_search(token: str, chat_id: str, ignore_cooldown: bool, running: threading.Event) -> None:
    try:
        if ignore_cooldown:
            send_message(
                token,
                chat_id,
                "Starte ausserplanmässige Suche (inkl. bereits gemeldeter Treffer)...",
            )
            cmd = [VENV_PYTHON, MAIN_PY, "--ignore-cooldown"]
        else:
            send_message(token, chat_id, "Starte ausserplanmässige Suche...")
            cmd = [VENV_PYTHON, MAIN_PY]

        log.info("Starte Suche: %s", " ".join(cmd))
        try:
            result = subprocess.run(
                cmd,
                cwd=str(BASE_DIR),
                capture_output=True,
                text=True,
                timeout=900,
            )
            if result.returncode != 0:
                log.error(
                    "main.py beendet mit Code %s\nSTDOUT:\n%s\nSTDERR:\n%s",
                    result.returncode,
                    (result.stdout or "")[-2000:],
                    (result.stderr or "")[-2000:],
                )
            else:
                log.info("main.py erfolgreich beendet.")
        except Exception as exc:
            log.error("Fehler beim Ausführen von main.py: %s", exc)
        finally:
            send_message(token, chat_id, "Ausserplanmässige Suche beendet")
    finally:
        running.clear()


RUNNING = threading.Event()
BACKUP_RUNNING = threading.Event()

BOT_COMMANDS = [
    {"group": "Preise & Suche", "command": "price", "description": "Ad-hoc Preisabfrage", "usage": "/price <Produkt>", "example": "/price nahrung Rivella Rot"},
    {"group": "Preise & Suche", "command": "history", "description": "Preisverlauf (90 Tage)", "usage": "/history [Produkt]", "example": "/history Rivella"},
    {"group": "Preise & Suche", "command": "search", "description": "Normale Suche jetzt starten", "usage": "/search", "example": "/search"},
    {"group": "Preise & Suche", "command": "searchnew", "description": "Suche inkl. Cooldown-Treffern", "usage": "/searchnew", "example": "/searchnew"},
    {"group": "Produkte verwalten", "command": "add", "description": "Watch per Freitext anlegen", "usage": "/add <Text>", "example": "/add Ovomaltine 500g max 5.50"},
    {"group": "Produkte verwalten", "command": "addguide", "description": "Watch gefuehrt anlegen", "usage": "/addguide", "example": "/addguide"},
    {"group": "Produkte verwalten", "command": "edit", "description": "Zielpreis aendern", "usage": "/edit", "example": "/edit"},
    {"group": "Produkte verwalten", "command": "list", "description": "Aktive Watches anzeigen", "usage": "/list", "example": "/list"},
    {"group": "Produkte verwalten", "command": "remove", "description": "Custom Watch entfernen", "usage": "/remove", "example": "/remove"},
    {"group": "System & Hilfe", "command": "status", "description": "Lauf- und Quellenstatus", "usage": "/status", "example": "/status"},
    {"group": "System & Hilfe", "command": "backup", "description": "Backup/Wartung jetzt starten", "usage": "/backup", "example": "/backup"},
    {"group": "System & Hilfe", "command": "cancel", "description": "Aktive Eingabe abbrechen", "usage": "/cancel", "example": "/cancel"},
    {"group": "System & Hilfe", "command": "help", "description": "Diese Hilfe anzeigen", "usage": "/help", "example": "/help"},
]


def register_bot_commands(token: str) -> None:
    commands = [{"command": c["command"], "description": c["description"][:256]} for c in BOT_COMMANDS if c.get("command")]
    try:
        tg_api(token, "setMyCommands", {"commands": commands})
        log.info("Telegram setMyCommands erfolgreich (%d Befehle).", len(commands))
    except Exception as exc:
        log.warning("setMyCommands fehlgeschlagen: %s", exc)


def build_help_message() -> str:
    lines = ["<b>🤖 Price Radar Hilfe</b>", "Verfügbare Befehle (auch per Telegram-Menü /):", ""]
    groups = ["Preise & Suche", "Produkte verwalten", "System & Hilfe"]
    for group in groups:
        items = [c for c in BOT_COMMANDS if c.get("group") == group]
        if not items:
            continue
        lines.append(f"<b>{html_escape(group)}</b>")
        for c in items:
            usage = html_escape(c.get("usage") or f"/{c['command']}")
            desc = html_escape(c.get("description", ""))
            lines.append(f"• <code>{usage}</code> — {desc}")
        lines.append("")
    lines.append("<b>Hinweise</b>")
    lines.append("• <code>/?</code> zeigt diese Hilfe ebenfalls an.")
    lines.append("• Beispiel: <code>/add Ovomaltine 500g max 5.50</code>")
    lines.append("• Beispiel: <code>/price nahrung Rivella Rot</code>")
    return "\n".join(lines).strip()


def main() -> None:
    load_env(ENV_PATH)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    allowed_chat_id = os.environ.get("TELEGRAM_CHAT_ID")

    if not token or not allowed_chat_id:
        raise SystemExit("Fehlende TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID in .env")
    allowed_chat_id = str(allowed_chat_id).strip()

    # Alte Nachrichten beim Start überspringen
    offset = None
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/getUpdates",
            json={"timeout": 0, "offset": -1, "allowed_updates": ["message", "callback_query"]},
            timeout=20,
        )
        resp.raise_for_status()
        data = resp.json()
        updates = data.get("result", []) if data.get("ok") else []
        if updates:
            offset = updates[-1]["update_id"] + 1
            log.info("Alte Nachrichten übersprungen, Start-Offset: %s", offset)
        else:
            log.info("Keine ausstehenden Nachrichten beim Start.")
    except Exception as exc:
        log.warning("Konnte alte Updates nicht verwerfen: %s", exc)

    register_bot_commands(token)
    log.info("Bot-Listener gestartet (Chat-ID: %s).", allowed_chat_id)

    while True:
        try:
            payload: dict[str, Any] = {"timeout": POLL_TIMEOUT, "allowed_updates": ["message", "callback_query"]}
            if offset is not None:
                payload["offset"] = offset
            data = tg_api(token, "getUpdates", payload)
            for update in data.get("result", []):
                offset = update["update_id"] + 1

                callback = update.get("callback_query")
                if callback:
                    from_user = callback.get("from") or {}
                    user_id = str(from_user.get("id", ""))
                    msg = callback.get("message") or {}
                    chat = msg.get("chat") or {}
                    chat_id = str(chat.get("id", ""))
                    if chat_id != allowed_chat_id:
                        # ignore silently
                        try:
                            answer_callback(token, callback.get("id", ""), "Nicht autorisiert", show_alert=True)
                        except Exception:
                            pass
                        continue
                    handle_callback(token, chat_id, user_id or chat_id, callback)
                    continue

                msg = update.get("message") or update.get("edited_message") or {}
                chat = msg.get("chat") or {}
                chat_id = str(chat.get("id", ""))
                from_user = msg.get("from") or {}
                user_id = str(from_user.get("id", chat_id))
                text = (msg.get("text") or "").strip()

                if chat_id != allowed_chat_id:
                    continue
                if not text:
                    continue

                handle_text_message(token, chat_id, user_id, msg)
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            log.warning("Netzwerkfehler beim Polling: %s", exc)
            time.sleep(5)
        except Exception as exc:
            log.error("Unerwarteter Fehler im Polling-Loop: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
