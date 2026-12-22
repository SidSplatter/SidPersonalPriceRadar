# SidPersonalPriceRadar
a price radar for things i like to buy cheap

## Now this project is continued with AI

## TODO / Geplante Erweiterungen

### Paket 2: Schlauere Auswertungen (SQLite besser nutzen)
- [ ] **Wöchentlicher „Knapp daneben“-Digest (z. B. Sonntagabend):**
  - Wertet `price_history` der letzten 7 Tage aus und bündelt Artikel in **einer** kompakten Telegram-Nachricht, die knapp über ihrem Zielpreis lagen (z. B. *„Produkt X: bestes Angebot CHF 134.90 – Ziel: CHF 130.00“*).
  - Hilft zu erkennen, welche Zielpreise im Alltag etwas zu sportlich gesetzt sind.
  - Optional: konfigurierbarer Toleranzbereich in `config.json` (z. B. bis +10 % oder +15 % über `target_price`).
  - Umsetzung als leichtgewichtiger `systemd`-Oneshot-Timer (ohne dauerhaften RAM-Verbrauch).
- [ ] **Aktions-Radar für Vorratskäufe (Prozent-Drop):**
  - Löst optional einen Alarm aus, sobald ein Angebot deutlich günstiger als der eigene 90-Tage-Durchschnitt in `price_history` ist (z. B. mind. −20 %).
  - Praktisch für Produkte ohne festen Zielpreis oder als zusätzlicher Hinweis für echte Vorrats-Schnäppchen.
  - Voraussetzung: ausreichend gesammelte Messpunkte/Laufzeit in `prices.db` (z. B. Mindestanzahl Tage/Einträge konfigurieren, um Fehlalarme zu vermeiden).

### Home Assistant Integration
- [ ] **Ergebnisse & Status übergeben:**
  - Am Ende eines `main.py`-Laufs kompakte JSON-Daten (Top-Treffer, aktive Schnäppchen, letzter Lauf- und Quellen-Status) per leichtgewichtigem **MQTT-Publish** oder **Webhook** an Home Assistant senden.
- [ ] **Dashboard-Anzeige:**
  - Aktuelle Wochenaktionen und Preis-Alarme übersichtlich auf einem Dashboard (z. B. in der Küche) darstellen.
- [ ] **Optional – Zentrale Weiterverarbeitung:**
  - Home Assistant als Drehscheibe für weitere Automationen nutzen (z. B. Push-Benachrichtigungen oder Weiterleitung an Drittdienste wie Bring!).

### Bring! App – Einkaufslisten-Integration
- [ ] **Inline-Button unter jedem Preis-Alarm:**
  - Neben `[ 🛒 Gekauft / Pausieren ]` und `[ 🔕 14 Tage stumm ]` einen Button `[ 📝 Auf Bring!-Liste ]` ergänzen, damit einzelne Treffer mit einem Tipp in die Einkaufsliste wandern.
  - Nach Klick den Button bzw. die Nachricht aktualisieren (z. B. `✅ Auf Bring!-Liste gesetzt`), damit kein Produkt doppelt eingetragen wird.
- [ ] **Eintrag mit hilfreichem Kontext:**
  - Produktname als Listen-Eintrag übergeben, Shop, Preis und Packungsgrösse als Zusatznotiz/Spezifikation (z. B. `Rivella Rot` – `Denner · CHF 9.95 / 6×1.5 L`).
- [ ] **Anbindung wählen:**
  - *Variante A (direkt über den Pi):* Über eine inoffizielle Python-Community-Bibliothek für Bring! mit Zugangsdaten in `.env` (da Bring! üblicherweise keine offizielle öffentliche Endkunden-API bereitstellt, etwas wartungsanfälliger bei API-Änderungen).
  - *Variante B (über Home Assistant – voraussichtlich wartungsärmer):* `bot_listener.py` schickt nur einen Webhook an Home Assistant, das den Eintrag über seine Bring!-Integration übernimmt (keine Bring!-Zugangsdaten auf dem Pi nötig).
- [ ] **Listen-Zuordnung in der Konfiguration:**
  - Standard-Einkaufsliste in `config.json` oder `.env` festlegen; optional verschiedene Ziel-Listen pro Kategorie (z. B. `nahrung` → Lebensmittel, `werkzeug` → Baumarkt).
  - *Hinweis:* Falls zusätzlich ein eigener Chat-Befehl ergänzt wird, diesen gemäss Projektregel direkt in `BOT_COMMANDS` (`bot_listener.py`) eintragen.

## Telegram
der Telegram Bot hat die Möglichkeit Kommandos entegeen zu nehmen:
/add - Produkt schnell hinzufügen (z. B. /add Rivella Rot unter 1.20 pro Liter)
/addguide - Produkt Schritt für Schritt mit Buttons hinzufügen
/list - Alle überwachten Produkte anzeigen
/remove - Selbst hinzugefügte Produkte entfernen
/search - Sofortige Preissuche starten (nur neue Treffer)
/searchnew - Sofortige Preissuche inkl. bereits gemeldeter Treffer
/status - Status des letzten Laufs und Zustand der Quellen anzeigen
/edit: aktive Watches als Inline-Buttons (mit aktuellem Zielpreis) → neuer Zielpreis
/price - Aktuellen Preis für ein Produkt spontan suchen (z. B. /price Rivella Rot)
/hilfe - Hilfe
/? - Auch Hilfe