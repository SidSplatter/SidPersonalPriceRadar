#!/usr/bin/env python3
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import httpx

BASE_DIR = Path("/opt/price-agent")
ENV_PATH = BASE_DIR / ".env"
DB_PATH = BASE_DIR / "prices.db"
CONFIG_PATH = BASE_DIR / "config.json"
VENV_PYTHON = str(BASE_DIR / "venv" / "bin" / "python")
MAIN_PY = str(BASE_DIR / "main.py")
POLL_TIMEOUT = 30

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("price-agent-bot")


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
    resp = httpx.post(url, json=payload, timeout=POLL_TIMEOUT + 15)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram API error: {data}")
    return data


def send_message(token: str, chat_id: str, text: str) -> None:
    try:
        tg_api(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": text, "disable_web_page_preview": True},
        )
    except Exception as exc:
        log.error("Telegram sendMessage fehlgeschlagen: %s", exc)


def is_command(text: str, command: str) -> bool:
    text = (text or "").strip()
    return text == command or text.startswith(command + "@")


def load_active_watch_count() -> int:
    try:
        cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        watches = cfg.get("watches", [])
        return sum(1 for w in watches if w.get("enabled", True))
    except Exception:
        return 0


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

        active = load_active_watch_count()
        if active:
            lines.append(f"Aktive Watches (Config): {active}")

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
    finally:
        conn.close()

    text = "\n".join(lines)
    if len(text) > 3900:
        text = text[:3897] + "..."
    return text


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
            json={"timeout": 0, "offset": -1},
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

    running = threading.Event()
    log.info("Bot-Listener gestartet (Chat-ID: %s).", allowed_chat_id)

    while True:
        try:
            payload = {"timeout": POLL_TIMEOUT}
            if offset is not None:
                payload["offset"] = offset
            data = tg_api(token, "getUpdates", payload)
            for update in data.get("result", []):
                offset = update["update_id"] + 1
                msg = update.get("message") or update.get("edited_message") or {}
                chat = msg.get("chat") or {}
                chat_id = str(chat.get("id", ""))
                text = (msg.get("text") or "").strip()

                if chat_id != allowed_chat_id:
                    continue
                if not text:
                    continue

                if is_command(text, "/status"):
                    try:
                        send_message(token, chat_id, build_status_message())
                    except Exception as exc:
                        log.error("/status fehlgeschlagen: %s", exc)
                        send_message(token, chat_id, f"Status konnte nicht gelesen werden: {exc}")
                    continue

                is_searchnew = is_command(text, "/searchnew")
                is_search = is_command(text, "/search") and not is_searchnew
                if not (is_search or is_searchnew):
                    continue

                ignore_cooldown = is_searchnew

                # Doppelte Ausführung verhindern
                if running.is_set():
                    log.info("Suche läuft bereits, Befehl ignoriert: %s", text)
                    send_message(token, chat_id, "Eine Suche läuft bereits. Bitte warten.")
                    continue

                running.set()
                thread = threading.Thread(
                    target=run_search,
                    args=(token, chat_id, ignore_cooldown, running),
                    daemon=True,
                    name="price-agent-search",
                )
                thread.start()
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            log.warning("Netzwerkfehler beim Polling: %s", exc)
            time.sleep(5)
        except Exception as exc:
            log.error("Unerwarteter Fehler im Polling-Loop: %s", exc)
            time.sleep(5)


if __name__ == "__main__":
    main()
