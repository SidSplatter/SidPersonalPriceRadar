# AGENTS.md — Price-Agent (Raspberry Pi 3 B+, Laptop-Git-Repo -> Raspi via SSH/rsync) 

Dieses Dokument beschreibt Architektur, aktuellen Stand, Tech-Stack und strikte Rahmenbedingungen für KI-Coding-Agenten (z. B. OpenCode), die an diesem Projekt arbeiten.

---

## 1. Projektziel

Ein leichtgewichtiger, generischer Preis- und Angebots-Agent für die Schweiz (CHF), der beliebige Produktkategorien (Filament, Werkzeug, Elektronik, Lebensmittel, Tierbedarf etc.) 1–2× täglich überwacht und bei Unterschreitung definierter Zielpreise Benachrichtigungen in eine Telegram-Gruppe sendet.

**Harte Rahmenbedingungen:**
* **Hardware:** Raspberry Pi 3 B+ (1 GB RAM, ARMv8 64-bit).
* **Kosten:** 100 % kostenloser Betrieb (ausschliesslich Gemini Free Tier, keine kostenpflichtigen Search-APIs).
* **Kein Dauer-Loop:** Ausführung erfolgt über `systemd`-Timer (`Type=oneshot`), damit zwischen den Läufen 0 MB RAM belegt werden.
* **Kein Headless-Browser & kein lokales LLM:** Tools wie Playwright, Selenium oder Puppeteer sowie lokale LLMs sind wegen des 1-GB-RAM-Limits strikt ausgeschlossen.

---

## 2. Architektur (Hybrid-Ansatz)

Der Agent trennt die lokale Datenbeschaffung/Logik auf dem Raspberry Pi von der unstrukturierten Text-Extraktion in der Cloud:

1. **Fetcher (Pi):** Lädt Ziel-URLs (Shop-Suchseiten, Preisvergleiche, Deal-Portale) per `curl_cffi` mit Chrome-TLS-Imitation (`impersonate="chrome"`), um WAF-/Bot-Sperren ohne Browser-Overhead (< 30 MB RAM) zu umgehen.
2. **Pre-Filter (Pi):** Extrahiert `<script type="application/ld+json">` und entfernt via `BeautifulSoup4` Skripte, Styles, Navigation, Footer und SVGs. Reduziert HTML auf max. 25'000 Zeichen Reintext.
3. **Extraktion (Cloud-LLM):** `gemini-3.5-flash-lite` (über `google-genai`) extrahiert Angebote strikt typisiert in ein Pydantic-Schema (`OfferList` → `ExtractedOffer`: `shop`, `product_name`, `price_chf`, `quantity_value`, `quantity_unit`, `url`).
4. **Normierung & Filter (Pi):** Preisberechnungen (`CHF/kg`, `CHF/l`, `CHF/Stück`) erfolgen **ausschliesslich in Python** (`normalize_price`), niemals durch das LLM. `exclude_keywords` filtern Fehltreffer aus.
5. **Persistenz & Anti-Spam (Pi):** Alle gefundenen Preise landen in SQLite (`price_history`). Vor einem Telegram-Versand wird ein SHA-256-Hash (`shop|product_name|price_chf`) gegen `sent_alerts` und `alert_cooldown_days` geprüft.
6. **Benachrichtigung (Pi):** Versand als HTML-formatierte Nachricht per `httpx` an die Telegram Bot API.

---

## 3. Tech-Stack & Systemumgebung

* **OS:** DietPi 64-bit (ARMv8 / `aarch64`), `DietPi-RAMlog` aktiv, Swapfile (512–1024 MB).
* **Runtime:** Python 3.13 nativ in `/opt/price-agent/venv` (kein Docker zur RAM-Einsparung).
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
3. **Sync / Deploy-Befehl:**
   ```bash
   rsync -avz --delete \
     --exclude '.git' \
     --exclude '.venv' --exclude 'venv' \
     --exclude '__pycache__' --exclude '*.pyc' \
     --exclude '*.db' --exclude 'data/' \
     --exclude '.env' --exclude 'logs/' \
     ./ raspi-preisagent:/opt/price-agent /s

---


## 5. Sicherheitsgrenzen:

Vor dem Löschen von Datenbanken, Produktivdaten oder Änderungen an Systemdateien ausserhalb des Projektordners (z. B. /etc/..., systemd-Units) kurz Rücksprache halten.
Keine Passwörter, API-Keys oder Telegram-Tokens ins Git-Repository committen.

---

## 6. Verifikation nach Änderungen
Lokal: Syntax-/Unit-Tests ausführen (falls vorhanden).

Auf dem Raspi:

ssh raspi-preisagent "<VENV_PYTHON> -m py_compile <geaenderte_datei>.py"

Bei Service-/Timer-Änderungen: ssh raspi-preisagent "systemctl status <SERVICE_NAME>"

Logs prüfen: ssh raspi-preisagent "journalctl -u <SERVICE_NAME> -n 30 --no-pager"

---

## 7. Bereits erledigte Schritte
[x] DietPi (64-Bit) auf Raspberry Pi 3B+ aufgesetzt
[x] Git-Repository lokal auf dem Laptop angelegt
[x] SQLite-Schema definiert
[x] Telegram-Bot für Benachrichtigungen getestet
[x] systemd-Timer einrichten (2× täglich: 08:00 und 16:00) — Units im Repo unter `systemd/`

---

## 8. Offene Ideen & nächste Schritte
[ ] Datenmodell/Konfiguration für beliebige Produktkategorien und Suchbegriffe festziehen
[ ] Parser/Module für Angebotsprospekte (Quelle A) anbinden
[ ] Scraper/Abfragen für feste Shops (Quelle B) anbinden
[ ] Preisnormalisierung & Deduplizierung in SQLite umsetzen
[ ] Benachrichtigungslogik (z. B. Telegram bei neuem Tiefpreis / Schwellenwert)
[ ] Fehlerbehandlung, Logging und Retry-Logik für Netzwerkfehler
[ ] Alles bisherige funktioniert, als Version 1.0.0 einen Meilenstein erreicht.

---

## 9. Verzeichnisstruktur (`/opt/price-agent/`)

```text
/opt/price-agent/
├── venv/           # Isolierte Python-Umgebung
├── systemd/        # systemd-Units (Repo-Vorlagen)
│   ├── price-agent.service
│   └── price-agent.timer
├── main.py         # Hauptskript (Fetcher, LLM-Extraktion, SQLite, Telegram)
├── config.json     # Generische Watchlist (Suchbegriffe, Zielpreise, Einheiten, URLs)
├── prices.db       # SQLite-Datenbank (Tabellen: price_history, sent_alerts)
└── .env            # Zugangsdaten (chmod 600): GEMINI_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID



















