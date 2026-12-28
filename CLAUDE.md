# Lichtshow zu AirPlay-Musik

Läuft live auf einem Raspberry Pi 4 (Dienst `shairport-visualizer`, Adresse als `SHOW_HOST` in `.env`). Überblick in `README.md`, Aufbau und Einstellungen in `BETRIEB.md`, Profile, YouTube und das Hörtagebuch mit allen Messwerten in `MUSIKREGIE.md`, Lichtlogik in `ALGORITHMUS.md`. Auf Deutsch antworten, kurz und einfach. KISS und YAGNI. Geräte und Abläufe vor Ort stehen in `CLAUDE.local.md` (nicht im Repository).

## Geräte
- Rack: WLED, 90 LEDs. Boxen: zweites WLED, 198 LEDs, Pixel 198 bleibt schwarz. Dazu 9 Nanoleaf-Panels als Boot.
- Die Boxen prägen die Stimmung im Raum am stärksten.
- OLED-Display (ESP32-C3): Firmware in `display/`, die Show liefert ihm Titel und Cover über MQTT.

## Regeln
- Musikalisch und lebendig, starke Akzente auf den Beats, ruhige Stellen dürfen atmen. Zwei Farben aus dem Cover, kein Regenbogen. Weiß nur bei echten Schwarz-Weiß-Covern.
- Rack und Nanoleaf gefallen so, wie sie sind. Neues soll dazu passen.
- Nicht erwünscht: stärkere Strobes, bloß mehr Helligkeit, abwechselnd gerade/ungerade Panels, pauschale Welle vom Rack zum Boot.
- Die Raumhelligkeit 0 bis 100 begrenzt alles, auch Blitze. MQTT-Felder fürs OLED und die Modi Original/Live/Automatisch bleiben erhalten.
- Höchstens 25 ms Rechenzeit pro Bild auf dem Pi, Audioanalyse eingeschlossen.
- YouTube ist ab Werk aus und läuft ohne Cookies, Konten, Tokens oder Proxys.
- Keine Geheimnisse, Adressen oder Namen ins Repository.

## Arbeiten
```bash
.venv/bin/python run_tests.py    # Tests mit eigenem Mosquitto
bash test_pi.sh </dev/null       # dieselben Tests auf dem Pi, ohne die Show zu stören
bash deploy.sh </dev/null        # live schalten, das Licht setzt kurz aus
```
Ein Neustart setzt die Raumhelligkeit auf 55. Vor dem Deploy den Wert lesen und danach wieder setzen (Home Assistant: `number.shairport_visualizer_raumhelligkeit`).
