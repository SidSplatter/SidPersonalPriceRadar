#!/usr/bin/env python3
import json
import logging
import os
import shutil
import sqlite3
import subprocess
import time
import zipfile
from datetime import datetime
from pathlib import Path

import httpx

BASE_DIR = Path("/opt/price-agent")
DB_PATH = BASE_DIR / "prices.db"
CONFIG_PATH = BASE_DIR / "config.json"
CUSTOM_WATCHES_PATH = BASE_DIR / "custom_watches.json"
BACKUPS_DIR = BASE_DIR / "backups"
MCP_DIR = BASE_DIR / "mcp-groceries"
ENV_PATH = BASE_DIR / ".env"
STATUS_PATH = BASE_DIR / "maintenance_status.json"

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("price-agent-maintenance")


def load_env(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


def ensure_maintenance_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS maintenance_status (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            last_run_at TEXT,
            last_ok_at TEXT,
            last_status TEXT,
            last_message TEXT,
            last_backup_file TEXT,
            last_integrity TEXT,
            last_db_size_bytes INTEGER,
            last_history_rows INTEGER,
            last_sent_alert_rows INTEGER,
            last_free_bytes INTEGER,
            last_free_pct REAL,
            last_mcp_status TEXT
        )
        """
    )
    conn.execute("INSERT OR IGNORE INTO maintenance_status (id) VALUES (1)")
    conn.commit()


def save_status(result: dict) -> None:
    # JSON (einfach lesbar)
    STATUS_PATH.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    # DB (für /status)
    if not DB_PATH.exists():
        return
    conn = sqlite3.connect(DB_PATH)
    try:
        ensure_maintenance_table(conn)
        conn.execute(
            """
            UPDATE maintenance_status SET
                last_run_at=?,
                last_ok_at=?,
                last_status=?,
                last_message=?,
                last_backup_file=?,
                last_integrity=?,
                last_db_size_bytes=?,
                last_history_rows=?,
                last_sent_alert_rows=?,
                last_free_bytes=?,
                last_free_pct=?,
                last_mcp_status=?
            WHERE id=1
            """,
            (
                result.get("run_at"),
                result.get("ok_at") if result.get("ok") else None,
                "ok" if result.get("ok") else "error",
                (result.get("message") or "")[:500],
                result.get("backup_file"),
                result.get("integrity"),
                result.get("db_size_bytes"),
                result.get("history_rows"),
                result.get("sent_alert_rows"),
                result.get("free_bytes"),
                result.get("free_pct"),
                (result.get("mcp_status") or "")[:300],
            ),
        )
        conn.commit()
    finally:
        conn.close()


def fmt_bytes(n: int | None) -> str:
    if n is None:
        return "?"
    units = ["B", "KB", "MB", "GB"]
    v = float(n)
    for u in units:
        if v < 1024 or u == units[-1]:
            return f"{v:.1f} {u}" if u != "B" else f"{int(v)} B"
        v /= 1024
    return f"{n} B"


def create_db_snapshot(src: Path, dst: Path) -> None:
    src_conn = sqlite3.connect(src)
    try:
        dst_conn = sqlite3.connect(dst)
        try:
            src_conn.backup(dst_conn)
            dst_conn.commit()
        finally:
            dst_conn.close()
    finally:
        src_conn.close()


def integrity_check(db_path: Path) -> str:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute("PRAGMA integrity_check;").fetchone()
        return str(row[0]) if row else "unknown"
    finally:
        conn.close()


def count_rows(db_path: Path, table: str) -> int | None:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()
        return int(row[0]) if row else 0
    except Exception:
        return None
    finally:
        conn.close()


def check_disk(path: str = "/") -> dict:
    usage = shutil.disk_usage(path)
    free_pct = (usage.free / usage.total * 100) if usage.total else 0.0
    warn = usage.free < 1 * 1024**3 or free_pct < 15.0
    return {
        "total_bytes": usage.total,
        "used_bytes": usage.used,
        "free_bytes": usage.free,
        "free_pct": round(free_pct, 2),
        "warning": warn,
    }


def _run(cmd: list[str], cwd: Path | None = None, timeout: int = 20) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd) if cwd else None, capture_output=True, text=True, timeout=timeout)


def check_mcp_update() -> str:
    if not MCP_DIR.exists():
        return "mcp-groceries nicht gefunden"

    # npm install
    pkg = MCP_DIR / "package.json"
    if pkg.exists():
        try:
            data = json.loads(pkg.read_text(encoding="utf-8"))
        except Exception:
            data = {}
        deps = {}
        deps.update(data.get("dependencies") or {})
        deps.update(data.get("devDependencies") or {})
        # find package name
        pkg_name = None
        for name in deps.keys():
            if "swissgroceries-mcp" in name:
                pkg_name = name
                break
        if not pkg_name:
            # fallback common name
            pkg_name = "@nicktcode/swissgroceries-mcp" if "@nicktcode/swissgroceries-mcp" in json.dumps(data) else None
        if not pkg_name:
            return "npm: swissgroceries-mcp Paket nicht gefunden"

        installed = (deps.get(pkg_name) or "").strip().lstrip("^~")
        # try to get installed version from node_modules
        nm_pkg = MCP_DIR / "node_modules" / pkg_name / "package.json"
        if nm_pkg.exists():
            try:
                installed = str((json.loads(nm_pkg.read_text(encoding="utf-8")) or {}).get("version") or installed)
            except Exception:
                pass

        try:
            cp = _run(["npm", "view", pkg_name, "version"], cwd=MCP_DIR, timeout=20)
            if cp.returncode != 0:
                err = (cp.stderr or cp.stdout or "").strip()[:120]
                return f"npm update-check fehlgeschlagen: {err or cp.returncode}"
            latest = (cp.stdout or "").strip()
            if not latest:
                return "npm: keine Versionsinfo"
            if installed and latest == installed:
                return f"aktuell ({installed})"
            if installed:
                return f"Update verfügbar: {installed} -> {latest}"
            return f"neueste Version: {latest}"
        except Exception as exc:
            return f"npm update-check fehlgeschlagen: {exc}" 

    # git install
    if (MCP_DIR / ".git").exists():
        try:
            cp = _run(["git", "fetch", "--dry-run"], cwd=MCP_DIR, timeout=20)
            out = ((cp.stderr or "") + "\n" + (cp.stdout or "")).strip()
            if cp.returncode != 0:
                return f"git fetch fehlgeschlagen: {out[:120]}"
            if out:
                return f"Update verfügbar (git remote hat Änderungen)"
            # compare heads if possible
            head = _run(["git", "rev-parse", "--short", "HEAD"], cwd=MCP_DIR, timeout=10)
            return f"aktuell (git { (head.stdout or '').strip() or 'ok' })"
        except Exception as exc:
            return f"git update-check fehlgeschlagen: {exc}"

    return "kein npm/git Repo erkannt"


def rotate_backups(backups_dir: Path, keep: int = 4) -> list[Path]:
    files = sorted(backups_dir.glob("price-agent-backup-*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    for old in files[keep:]:
        try:
            old.unlink()
            log.info("Altes Backup gelöscht: %s", old.name)
        except Exception as exc:
            log.warning("Konnte altes Backup nicht löschen (%s): %s", old, exc)
    return files[:keep]


def send_document(token: str, chat_id: str, file_path: Path, caption_html: str) -> None:
    url = f"https://api.telegram.org/bot{token}/sendDocument"
    with file_path.open("rb") as f:
        resp = httpx.post(
            url,
            data={"chat_id": chat_id, "caption": caption_html[:1024], "parse_mode": "HTML"},
            files={"document": (file_path.name, f, "application/zip")},
            timeout=120,
        )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("ok"):
        raise RuntimeError(f"Telegram sendDocument fehlgeschlagen: {data}")


def build_caption(result: dict) -> str:
    status = "✅ OK" if result.get("ok") else "⚠️ Fehler"
    integrity = result.get("integrity") or "?"
    disk = result.get("disk") or {}
    disk_warn = " ⚠️" if disk.get("warning") else ""
    lines = [
        f"<b>Price-Agent Wartung/Backup</b> {status}",
        f"Zeit: {html_escape(result.get('run_at',''))}",
        f"Backup: <code>{html_escape(result.get('backup_file') or '-')}</code>",
        f"DB: {fmt_bytes(result.get('db_size_bytes'))} | Integrity: <code>{html_escape(str(integrity))}</code>",
        f"Einträge: price_history={result.get('history_rows','?')} | sent_alerts={result.get('sent_alert_rows','?')}",
        f"SD frei: {fmt_bytes(disk.get('free_bytes'))} ({disk.get('free_pct','?')}%){disk_warn}",
        f"swissgroceries-mcp: {html_escape(result.get('mcp_status') or '?')}",
    ]
    if result.get("message"):
        lines.append(f"Hinweis: {html_escape(str(result.get('message'))[:250])}")
    return "\n".join(lines)


def html_escape(text: str) -> str:
    return str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def main() -> int:
    load_env(ENV_PATH)
    run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    BACKUPS_DIR.mkdir(parents=True, exist_ok=True)

    result: dict = {
        "run_at": run_at,
        "ok": False,
        "message": "",
        "backup_file": None,
        "integrity": None,
        "db_size_bytes": DB_PATH.stat().st_size if DB_PATH.exists() else None,
        "history_rows": None,
        "sent_alert_rows": None,
        "disk": None,
        "free_bytes": None,
        "free_pct": None,
        "mcp_status": None,
    }

    backup_path = None
    try:
        # Disk check (darf fehlschlagen, aber wir versuchen)
        try:
            result["disk"] = check_disk("/")
            result["free_bytes"] = result["disk"]["free_bytes"]
            result["free_pct"] = result["disk"]["free_pct"]
        except Exception as exc:
            result["disk"] = {"warning": True}
            result["message"] = f"Disk-Check fehlgeschlagen: {exc}"

        # DB snapshot + checks
        snap_path = None
        if DB_PATH.exists():
            snap_path = BACKUPS_DIR / f".prices-snapshot-{datetime.now().strftime('%Y%m%d-%H%M%S')}.db"
            create_db_snapshot(DB_PATH, snap_path)
            result["integrity"] = integrity_check(snap_path)
            result["db_size_bytes"] = DB_PATH.stat().st_size
            result["history_rows"] = count_rows(snap_path, "price_history")
            result["sent_alert_rows"] = count_rows(snap_path, "sent_alerts")
            if result["integrity"] != "ok":
                raise RuntimeError(f"Integrity-Check fehlgeschlagen: {result['integrity']}")
        else:
            result["message"] = (result.get("message") + " DB fehlt.").strip()

        # MCP update check (read-only, Fehler nicht fatal)
        try:
            result["mcp_status"] = check_mcp_update()
        except Exception as exc:
            result["mcp_status"] = f"Update-Check fehlgeschlagen: {exc}"

        # ZIP erstellen
        backup_path = BACKUPS_DIR / f"price-agent-backup-{datetime.now().strftime('%Y-%m-%d')}.zip"
        if backup_path.exists():
            backup_path = BACKUPS_DIR / f"price-agent-backup-{datetime.now().strftime('%Y-%m-%d_%H%M%S')}.zip"
        with zipfile.ZipFile(backup_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            if snap_path and snap_path.exists():
                zf.write(snap_path, arcname="prices.db")
            if CONFIG_PATH.exists():
                zf.write(CONFIG_PATH, arcname="config.json")
            if CUSTOM_WATCHES_PATH.exists():
                zf.write(CUSTOM_WATCHES_PATH, arcname="custom_watches.json")
            # .env explizit NIE hinzufügen

        # snapshot löschen
        if snap_path and snap_path.exists():
            snap_path.unlink()

        result["backup_file"] = backup_path.name
        rotate_backups(BACKUPS_DIR, keep=4)
        result["ok"] = True
        result["ok_at"] = run_at
        if not result.get("message"):
            result["message"] = "Backup erstellt"

    except Exception as exc:
        log.error("Wartung fehlgeschlagen: %s", exc)
        result["ok"] = False
        result["message"] = str(exc)[:500]
        # trotzdem Rotation nicht aggressiv; Backup-Datei kann existieren

    # Status speichern (auch bei Fehler)
    try:
        save_status(result)
    except Exception as exc:
        log.warning("Status konnte nicht gespeichert werden: %s", exc)

    # Telegram senden (auch bei Teilfehlern versuchen, wenn ZIP existiert)
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat_id = os.environ.get("TELEGRAM_BACKUP_CHAT_ID") or os.environ.get("TELEGRAM_CHAT_ID")
    caption = build_caption(result)
    try:
        if token and chat_id and backup_path and backup_path.exists():
            send_document(token, chat_id, backup_path, caption)
            log.info("Backup an Telegram gesendet: %s", backup_path.name)
        elif token and chat_id:
            # kein ZIP -> Textmeldung
            url = f"https://api.telegram.org/bot{token}/sendMessage"
            httpx.post(url, json={"chat_id": chat_id, "text": caption, "parse_mode": "HTML"}, timeout=20)
        else:
            log.warning("Kein Telegram-Versand (Token/Chat-ID fehlt).")
    except Exception as exc:
        log.error("Telegram-Versand fehlgeschlagen: %s", exc)
        result["telegram_error"] = str(exc)[:300]
        try:
            save_status(result)
        except Exception:
            pass

    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
