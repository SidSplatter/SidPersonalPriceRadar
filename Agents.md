# AGENTS.md — Price-Agent (Raspberry Pi 3 B+, Laptop-Git-Repo -> Raspi via SSH/rsync) 

Dieses Dokument beschreibt Architektur, aktuellen Stand, Tech-Stack und strikte Rahmenbedingungen für KI-Coding-Agenten (z. B. OpenCode), die an diesem Projekt arbeiten.

---

## 1. Projektziel

Ein leichtgewichtiger, generischer Preis- und Angebots-Agent für die Schweiz (CHF), der beliebige Produktkategorien (Filament, Werkzeug, Elektronik, Lebensmittel, Tierbedarf etc.) 1–2× täglich überwacht und bei Unterschreitung definierter Zielpreise Benachrichtigungen in eine Telegram-Gruppe sendet.

**Harte Rahmenbedingungen:**
* **Hardware:** Raspberry Pi 3 B+ (1 GB RAM, ARMv8 64-bit).
* **Kosten:** 100 % kostenloser Betrieb (ausschliesslich Gemini Free Tier, keine kostenpflichtigen Search-APIs).
* **Kein Dauer-Loop für Preis-Checks:** Die Preissuche läuft über `systemd`-Timer (`Type=oneshot`), damit zwischen den Läufen 0 MB RAM belegt werden. Ausnahme: der optionale Telegram-Bot-Listener (`bot_listener.py`) läuft als leichter Long-Polling-Dienst (nur `httpx`).
* **Kein Headless-Browser & kein lokales LLM:** Tools wie Playwright, Selenium oder Puppeteer sowie lokale LLMs sind wegen des 1-GB-RAM-Limits strikt ausgeschlossen.

---

## 2. Architektur (Hybrid-Ansatz)

Der Agent trennt die lokale Datenbeschaffung/Logik auf dem Raspberry Pi von der unstrukturierten Text-Extraktion in der Cloud:

1. **Fetcher (Pi):** Lädt Ziel-URLs (Shop-Suchseiten, Preisvergleiche, Deal-Portale) per `curl_cffi` mit Chrome-TLS-Imitation (`impersonate="chrome"`), um WAF-/Bot-Sperren ohne Browser-Overhead (< 30 MB RAM) zu umgehen. HTTP-Abrufe nutzen Retry (max. 3 Versuche, Backoff 2s/4s) bei Timeouts/Verbindungsfehlern/5xx; 403/404 werden nicht wiederholt.
2. **Quelle A (Pi, MCP):** `grocery_mcp.py` startet bei Bedarf `swissgroceries-mcp` (Node.js, stdio JSON-RPC) unter `/opt/price-agent/mcp-groceries`, fragt Produkt-/Aktions-Tools für die aufgelösten `grocery_stores` der Watches ab, mappt Treffer mit Preis > 0 direkt in `ExtractedOffer` (ohne Gemini) und beendet den Node-Prozess danach.
3. **Pre-Filter (Pi):** Extrahiert `<script type="application/ld+json">` und entfernt via `BeautifulSoup4` Skripte, Styles, Navigation, Footer und SVGs. Reduziert HTML auf max. 25'000 Zeichen Reintext.
4. **Extraktion (Cloud-LLM):** `gemini-3.5-flash-lite` (über `google-genai`) extrahiert Angebote strikt typisiert in ein Pydantic-Schema (`OfferList` → `ExtractedOffer`: `shop`, `product_name`, `price_chf`, `quantity_value`, `quantity_unit`, `url`).
5. **Normierung & Filter (Pi):** Preisberechnungen (`CHF/kg`, `CHF/l`, `CHF/m`, `CHF/Stück`) erfolgen **ausschliesslich in Python** (`normalize_price`), niemals durch das LLM. `include_keywords` (mit `include_match_mode: all|any`), `exclude_keywords`, `min_price` und `enabled` werden in Python ausgewertet. Kategorie-Defaults (`categories.*.sources`/`grocery_stores`) werden pro Watch vererbt; explizite Watch-Listen überschreiben. Transiente Gemini-503/Serverfehler werden in `extract_from_url()` bis 3× mit Backoff (3s/6s) wiederholt. Ad-hoc-Modus (`--adhoc-query`) nutzt dieselben Quellen/Retry-Logik, filtert Preise <= 0, sortiert nach normiertem Preis und schreibt keine `sent_alerts`/`custom_watches` (optional keine `price_history`).
6. **Persistenz & Anti-Spam (Pi):** Alle gefundenen Preise landen in SQLite (`price_history`). Vor einem Telegram-Versand wird ein SHA-256-Hash (`shop|product_name|price_chf`) gegen `sent_alerts` und `alert_cooldown_days` geprüft (Shop/Produktname werden dafür alphanumerisch normalisiert). Mit `--ignore-cooldown` kann die Cooldown-Prüfung für einen manuellen Lauf übersprungen werden (Alerts werden erneut gesendet, `last_notified_at` wird aktualisiert). Alte `price_history`-Einträge werden automatisch nach `history_retention_days` bereinigt. Pro Lauf/Quelle werden Statusdaten in `run_history` und `source_status` gespeichert. `watch_overrides` (Pause/Mute/Zielpreis) werden beim Laden angewendet; muted Watches überspringen Benachrichtigungen (ausser `--ignore-cooldown`).
7. **Benachrichtigung (Pi):** Versand als HTML-formatierte Nachricht per `httpx` an die Telegram Bot API. Treffer werden pro Watch gebündelt (sortiert nach normiertem Preis), mit historischem Tiefstpreis-Hinweis (`🔥 Neuer Tiefstpreis!`) bei neuem Rekord. `sent_alerts` wird erst nach erfolgreichem Versand aktualisiert; lange Nachrichten werden am 4096-Zeichen-Limit sauber gesplittet. Jeder Alarm enthält Inline-Buttons (`🛒 Gekauft / Pausieren`, `🔕 14 Tage stumm`) die `watch_overrides` setzen. Bei komplettem Quellen-Ausfall sendet `main.py` eine ⚠️ Quellen-Warnung (24h-Cooldown pro Quelle).
8. **Telegram-Bot-Listener (Pi, optional):** `bot_listener.py` pollt per `httpx` (Long Polling) Telegram-Updates und reagiert nur auf Befehle aus `TELEGRAM_CHAT_ID`. `/search` startet `main.py` normal, `/searchnew` startet `main.py --ignore-cooldown`, `/status` liest Lauf-/Quellenstatus direkt aus `prices.db`. `/backup` startet Backup/Wartung manuell. `/add <Freitext>` parst per Gemini (`gemini-3.5-flash-lite`) einen Watch-Draft (mit Vorschau/Inline-Buttons), `/addguide` führt deterministisch durch Kategorie/Name/Preis/Einheit. `/list` zeigt aktive Watches (Config+Custom), `/remove` entfernt Einträge aus `custom_watches.json` per Inline-Button. `/history <Suchbegriff>` zeigt 90-Tage-Min/Max/Ø/aktuell + Sparkline (ohne Begriff: Watch-Auswahl). `/edit` ändert den Zielpreis per Inline-Auswahl + Force-Reply. `/cancel` bricht aktive Eingaben ab. `/price <Produkt>` startet eine Ad-hoc-Preissuche (Kategorie per 1. Wort oder Inline-Button) via `main.py --adhoc-query ... --adhoc-category ... --adhoc-json` und kann Treffer per Button als Watch speichern. Alarm-Buttons und /edit schreiben `watch_overrides` (Pause/Mute/Zielpreis). Alle Befehle/Callbacks sind auf `TELEGRAM_CHAT_ID` beschränkt; während einer laufenden Suche werden weitere Suchbefehle abgewiesen.

---

## 3. Tech-Stack & Systemumgebung

* **OS:** DietPi 64-bit (ARMv8 / `aarch64`), `DietPi-RAMlog` aktiv, Swapfile (512–1024 MB).
* **Runtime:** Python 3.13 nativ in `/opt/price-agent/venv` (kein Docker zur RAM-Einsparung).
* **Node.js:** Node.js 20 LTS (`node`/`npm`) für `swissgroceries-mcp` (Quelle A), lokal installiert unter `/opt/price-agent/mcp-groceries`.
* **Python-Pakete (im `venv`):**
  * `curl_cffi` (HTTP-Client mit Browser-TLS-Fingerprint)
  * `beautifulsoup4` (HTML-Bereinigung & JSON-LD-Extraktion)
  * `google-genai` (Gemini API SDK)
  * `pydantic` (Strukturierte LLM-Outputs)
  * `httpx` (Telegram Bot API Versand)
* **Datenbank:** `sqlite3` (lokale Datei `/opt/price-agent/prices.db`).
* **LLM-Modell:** `gemini-3.5-flash-lite` (Free Tier).

---

## 4. Arbeitsregeln (Laptop -> Raspi)
1. **Einzige Wahrheitsquelle:** Code-Änderungen ausschliesslich hier im lokalen Git-Repo vornehmen – niemals ungetrackt direkt auf dem Raspi editieren.
2. **Vor dem ersten Deploy:** Einmalig per SSH den aktuellen Stand auf dem Raspi mit dem lokalen Repo vergleichen (dry-run), da bisher Dateien manuell übertragen wurden.
3. **Telegram-Befehle:** Bei jedem neuen oder geänderten Telegram-Befehl muss `BOT_COMMANDS` in `bot_listener.py` zwingend mitgepflegt werden, damit `/help` und das Telegram-Befehlsmenü (`setMyCommands`) immer aktuell bleiben.
4. **Sync / Deploy-Befehl:**
   ```bash
   rsync -avz --delete \
     --exclude '.git' \
     --exclude '.venv' --exclude 'venv' \
     --exclude '__pycache__' --exclude '*.pyc' \
     --exclude '*.db' --exclude 'data/' \
     --exclude '.env' --exclude 'logs/' \
     --exclude 'mcp-groceries/' --exclude 'node_modules/' \
     --exclude 'custom_watches.json' \
     --exclude 'backups/' --exclude 'maintenance_status.json' \
     ./ raspi-preisagent:/opt/price-agent/
   ```

---


## 5. Sicherheitsgrenzen:

Vor dem Löschen von Datenbanken, Produktivdaten oder Änderungen an Systemdateien ausserhalb des Projektordners (z. B. /etc/..., systemd-Units) kurz Rücksprache halten.
Keine Passwörter, API-Keys oder Telegram-Tokens ins Git-Repository committen.

---

## 6. Verifikation nach Änderungen
Lokal: Syntax-/Unit-Tests ausführen (falls vorhanden).

Auf dem Raspi:

ssh raspi-preisagent "/opt/price-agent/venv/bin/python -m py_compile /opt/price-agent/<geaenderte_datei>.py"

Bei Service-/Timer-Änderungen: ssh raspi-preisagent "systemctl status <SERVICE_NAME>"

Logs prüfen: ssh raspi-preisagent "journalctl -u <SERVICE_NAME> -n 30 --no-pager"

Bot-Listener prüfen:
ssh raspi-preisagent "systemctl status price-agent-bot.service --no-pager -l"
ssh raspi-preisagent "journalctl -u price-agent-bot.service -n 30 --no-pager"

---

## 6a. Backup & Wartung

- **Skript:** `maintenance.py` (stdlib + `httpx`) erstellt konsistenten SQLite-Snapshot via `sqlite3.Connection.backup()`, packt `prices.db`-Snapshot + `config.json` + optional `custom_watches.json` als ZIP nach `/opt/price-agent/backups/price-agent-backup-YYYY-MM-DD.zip`. **`.env` wird nie ins ZIP gepackt.**
- **Rotation:** lokal nur die neuesten 4 ZIPs behalten.
- **Checks:** `PRAGMA integrity_check` auf Snapshot, DB-Grösse + Anzahl `price_history`/`sent_alerts`, freier Speicher auf `/` (Warnung bei <15% oder <1GB), read-only Update-Check für `swissgroceries-mcp` (npm/git erkannt, kein Auto-Update).
- **Telegram:** ZIP per `sendDocument` an `TELEGRAM_BACKUP_CHAT_ID` (Fallback `TELEGRAM_CHAT_ID`) mit kompakter HTML-Caption (Zeit, DB, Integrity, SD frei, MCP-Status). Einzelne Check-Fehler stoppen das Backup nicht.
- **Status:** letzter Lauf wird in `prices.db` (`maintenance_status`) und `maintenance_status.json` gespeichert; `/status` zeigt Backup-Zeile + MCP-Hinweis. `/backup` startet `maintenance.py` manuell (mit Lock).
- **Timer:** `price-agent-maintenance.timer` (Sonntag 09:00:00, `RandomizedDelaySec=300`, `Persistent=true`) → `price-agent-maintenance.service`.
- **2-Minuten-Restore:** Service stoppen → ZIP entpacken → `prices.db`/`config.json`/`custom_watches.json` nach `/opt/price-agent/` zurückkopieren → Rechte prüfen (`.env` bleibt separat) → Service starten.

## 7. Bereits erledigte Schritte
[x] DietPi (64-Bit) auf Raspberry Pi 3B+ aufgesetzt
[x] Git-Repository lokal auf dem Laptop angelegt
[x] SQLite-Schema definiert
[x] Telegram-Bot für Benachrichtigungen getestet
[x] systemd-Timer einrichten (2× täglich: 08:00 und 16:00) — Units im Repo unter `systemd/`
[x] Datenmodell/Konfiguration für beliebige Produktkategorien und Suchbegriffe festziehen (Schema v2: `sources`-Templates + `watches` mit `enabled/category/min_price/include_keywords/llm_hint/sources/extra_urls`)
[x] Parser/Module für Angebotsprospekte (Quelle A) anbinden — `swissgroceries-mcp` (Node/MCP, stdio) via `grocery_mcp.py`; pro Watch optional `grocery_stores`
[x] Scraper/Abfragen für feste Shops (Quelle B) anbinden

---

## 8. Offene Ideen & nächste Schritte
[x] Preisnormalisierung & Deduplizierung in SQLite umsetzen (normalize_price in Python; robuster alphanumerischer offer_hash; `history_retention_days`-Cleanup)
[x] Benachrichtigungslogik (historischer Tiefstpreis-Hinweis, gebündelte Watch-Nachrichten, 4096-Split, `sent_alerts` erst nach erfolgreichem Versand)
[x] Fehlerbehandlung, Logging und Retry-Logik für Netzwerkfehler (curl_cffi Retry 2s/4s, 403/404 kein Retry; `run_history`/`source_status`; Quellen-Ausfallwarnung mit 24h-Cooldown; `/status` im Bot)
[ ] Alles bisherige funktioniert, als Version 1.0.0 einen Meilenstein erreicht.

---

## 9. Verzeichnisstruktur (`/opt/price-agent/`)

```text
/opt/price-agent/
├── venv/           # Isolierte Python-Umgebung
├── mcp-groceries/  # Node-Installation swissgroceries-mcp (Quelle A, nicht per rsync löschen)
├── backups/        # Lokale Backup-ZIPs (nicht per rsync löschen)
├── systemd/        # systemd-Units (Repo-Vorlagen)
│   ├── price-agent.service
│   ├── price-agent.timer
│   ├── price-agent-bot.service
│   ├── price-agent-maintenance.service
│   └── price-agent-maintenance.timer
├── main.py         # Hauptskript (Fetcher, LLM-Extraktion, SQLite, Telegram)
├── maintenance.py  # Wöchentliches Backup/Wartung (ZIP + Telegram + Checks)
├── models.py       # Pydantic-Schema (Config v2 + Offer-Modelle)
├── grocery_mcp.py  # MCP-Bridge zu swissgroceries-mcp (Quelle A)
├── bot_listener.py # Telegram-Long-Polling für /search und /searchnew
├── config.json     # Konfiguration Schema v2 (sources + categories + watches)
├── custom_watches.json # Optional: per Telegram hinzugefügte Watches (gemerged)
├── prices.db       # SQLite-Datenbank (price_history, sent_alerts, run_history, source_status, watch_overrides)
└── .env            # Zugangsdaten (chmod 600): GEMINI_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID



















