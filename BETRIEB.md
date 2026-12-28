# Betrieb der Listening Session

Seit 20.12.2026 gibt es die Auswahl **Original / Automatisch**. [Musikregie, YouTube-Suche, lokale Profile und Diagnose](MUSIKREGIE.md) beschreibt den Betrieb. Die folgenden Abschnitte erklären den gemeinsamen Live-Renderer.

Ein Hörmodus für Pop und Dance, bei dem das Licht durchgehend mit der Musik tanzt. Alle Zonen hängen an derselben Takt-Uhr: Sie findet Tempo und Schlag des Stücks und zählt dann wie ein Metronom mit. Die Farben stammen vom Cover und werden zu einem Rad aus vier Tönen erweitert. Ohne Cover gelten Elektroblau und Pink.

## Aufbau und Ablauf

| Bereich | Steuerung |
|---|---|
| Rack-Mitte, LED 0–29 | Jede Bassdrum schickt eine Stoßwelle durch die Zone, so stark wie der Schlag. Hi-Hats lassen einzelne LEDs funkeln, die Stimme zieht einen weichen Lichtfleck. |
| Diffuses Rack-Oberlicht, LED 30–59 | Hauptlicht. Die ganze Wand pumpt auf jeden Schlag und tritt dazwischen zurück. Das Spektrum breitet sich von der Mitte aus, und die Farben rücken pro Schlag ein Stück weiter. |
| Plattenfach, LED 60–89 | Glüht mit der Basslinie und schlägt mit jeder Bassdrum aus, bleibt bei höchstens 85 % der Zonenhelligkeit. |
| Sieben Dreiecke am Nanoleaf-Rumpf | Vier Muster wechseln alle vier Takte: Lauflicht, Spektrum von Bass bis Höhen, Ausbruch aus der Mitte und zwei Lichtpunkte, die sich auf dem dritten Schlag in der Mitte treffen und wieder nach außen gleiten. Jedes Muster atmet im Takt, und jede Bassdrum lässt das ganze Boot aufleuchten. |
| Zwei obere Dreiecke | Die Segel tanzen in Achteln: links auf dem Schlag, rechts dazwischen, so hell wie die Höhen im Stück. Einzelne Hi-Hats blitzen dazu, der erste Schlag jedes Takts hebt beide an. |

Ein deutlicher musikalischer Wiedereinstieg kann eine Welle vom Rack bis zu den Segeln auslösen. Hat das Muster gerade gewechselt, bleibt es während des ersten Beats erhalten. In Passagen ohne Kick folgen Lauflicht und Pumpen den Akzenten in Stimme und Melodie; fehlen auch die, gleitet die Bewegung mit einer Geschwindigkeit weiter, die der Lautstärke folgt. Jedes Frequenzband und die Gesamtlautstärke werden an ihrem eigenen Höchstwert der letzten Sekunden gemessen, damit auch leise gemasterte Stücke den ganzen Helligkeitsbereich nutzen. Der Schalter **Strobes** steuert die Blitzfolge separat. Bei längerer Stille klingt die Ausgabe aus. Nach etwa fünf Sekunden erhält Nanoleaf seine vorherige Beleuchtung zurück, sofern eine native Einstellung bekannt war. Wenn zuvor nur die alte externe Steuerung aktiv war, gehen die Shapes aus. Die normale Nanoleaf-Bedienung übernimmt danach wieder.

Die Nanoleaf-Ausgabe nutzt jetzt den vollen Wertebereich bis 255. `NANOLEAF_CLUB_MAX_BRIGHTNESS` wirkt in der Hörsession nicht mehr; wer die Shapes begrenzen will, setzt `NANOLEAF_ROOM_MAX_BRIGHTNESS` in `/etc/default/shairport-visualizer`. WLED bleibt bei seiner bisherigen Obergrenze `WLED_CLUB_MAX_BRIGHTNESS`. WLED gibt Live-Farben ohne Gammakorrektur aus, blasse Töne wirken dort deshalb fast weiß. Die Hörsession vertieft sie nur für die Streifen; `ROOM_STRIP_GAMMA` (2.2) regelt die Stärke, 1 schaltet die Korrektur ab. Der Regler **Raumhelligkeit** begrenzt WLED und Nanoleaf gemeinsam, einschließlich aller Blitze. Beim Absenken gilt der neue Höchstwert ab dem nächsten berechneten Bild. Beim Aufdrehen blendet das Licht weich ein. Bei 0 % senden beide Ausgänge während der Wiedergabe schwarze Bilder. Die eigene Helligkeit des Nanoleaf steht während der Show immer auf 100 %, auch wenn eine Szene sie verstellt (Prüfung alle 10 s), damit nur der Regler zählt; danach kommt der alte Wert zurück. Beim Start der Show wird in WLED eine vergessene Live-Übersteuerung (`lor`) gelöscht. **Lichtregie aus** beendet dagegen die Show und gibt die Panels frei.

## Takt-Uhr

Die Uhr sucht alle 250 ms in den letzten sechs Sekunden nach dem Tempo (80 bis 160 BPM; schnellere oder langsamere Stücke laufen im halben oder doppelten Tempo) und legt den Schlag auf die Bassdrums. Nach etwa drei Sekunden steht das Raster. Bis dahin, und bei Musik ohne erkennbaren Puls, gilt jede Bassdrum als Schlag. In Passagen ohne Drums zählt die Uhr weiter, das Licht wiegt dann nur leicht mit und folgt den Einsätzen von Stimme und Melodie; kommt der Bass zurück, sitzt der erste Schlag sofort. Nach mehr als 1,2 Sekunden Stille sucht sie neu. Bassdrum, Snare und Hi-Hat werden jeweils an der eigenen jüngsten Bewegung ihres Frequenzbands gemessen und deshalb bei jeder Lautstärke gefunden. Die Erkennung arbeitet auf dem laufenden Signal und kann bei ungewöhnlichen Rhythmen daneben liegen.

Das Licht startet jeden Schlag 45 ms früher, um Analyse und Funkstrecke auszugleichen. Mit dem Vorlauf (siehe unten) entfällt das. Wirkt es im Raum zu früh oder zu spät, `ROOM_BEAT_LEAD_MS` in `/etc/default/shairport-visualizer` setzen und den Dienst neu starten. Nanoleaf bekommt Schläge und Bassdrums sofort und ohne Überblendung, alle anderen Bilder weiter mit `NANOLEAF_FPS`.

`shairport-visualizer-runner` startet `arecord` jetzt mit 10-ms-Blöcken (`VISUALIZER_ARECORD_PERIOD_US`). Mit der Voreinstellung von 125 ms sah die Analyse nur achtmal pro Sekunde frischen Ton.

## Strobes

Bei Clubmusik flackern Rack und Boxen gemeinsam an einem echten Drop einen Schlag lang weiß und schwarz, zehn Blitze pro Sekunde; Nanoleaf leuchtet dabei 0,15 s weiß auf. Clubmusik heißt: Die Bassdrum liegt auf fast jedem Schlag. Ein echter Drop heißt: Sie kommt zurück, nachdem Bass oder Schlagzeug mindestens vier Schläge (und 1,6 s) weg waren. Balladen und Pop mit lockerem Schlagzeug bleiben ohne Strobes, und die Drop-Welle kommt dort höchstens alle 10 s.

Der Schalter „Strobes" in Home Assistant schaltet sie ganz ab; die Wahl übersteht Neustarts. `ROOM_STROBES=0` in `/etc/default/shairport-visualizer` tut dasselbe fest.

## Vorlauf

Shairport schreibt die Musik rund 0,19 s, bevor sie zu hören ist, in den Tonpuffer. Das ALSA-Plugin `pcm_tap.c` reicht sie unverändert an DAC und Loopback weiter und kopiert sie im selben Moment nach `/run/shairport-visualizer/early.pcm`. Fehlt dort ein Leser oder ist er zu langsam, verwirft das Plugin die Kopie; die Wiedergabe wartet nie darauf.

Mit `VISUALIZER_EARLY=1` in `/etc/default/shairport-visualizer` liest die Lichtshow diese Kopie statt der Loopback-Aufnahme. Jedes Bild wartet dann, bis sein Ton zu hören ist: `ROOM_AHEAD_MS` (140: gemessene 194 ms abzüglich der Reserve, aus der die stoßweise ankommende Musik gleichmäßig entnommen wird) abzüglich der Zeit, die der Ausgang bis zum Licht braucht, `ROOM_STRIP_LATENCY_MS` (45) für das Rack und `ROOM_WALL_LATENCY_MS` (95) für Nanoleaf. Kommt ein Ausgang zu spät, seinen Wert erhöhen, kommt er zu früh, senken. Der Schlag-Vorsprung `ROOM_BEAT_LEAD_MS` steht in diesem Modus auf 0. Ohne den Schalter läuft alles wie bisher über die Loopback-Aufnahme.

Einrichtung auf dem Pi, einmalig:

```bash
gcc -O2 -fPIC -DPIC -shared -o libasound_module_pcm_tap.so pcm_tap.c -lasound
sudo install -m 0644 libasound_module_pcm_tap.so /usr/local/lib/
sudo install -m 0644 asound.conf /etc/asound.conf
```

Shairport übernimmt `/etc/asound.conf` erst nach `sudo systemctl restart shairport-sync`; danach das AirPlay-Ziel neu wählen.

## Mitschnitt zum Abstimmen

`ssh "$SHOW_HOST" touch /run/shairport-visualizer/record` speichert zwei Minuten der laufenden Analyse nach `/tmp/room-trace-<Zeit>.jsonl`, ohne die Show zu unterbrechen. `python3 render_preview.py <Datei>` spielt den Mitschnitt in `vorschau.html` ab. So lässt sich ein Stück, bei dem das Licht nicht passt, später am Schreibtisch nachstellen.

## Home Assistant

Das Dashboard (Vorlage: `home_assistant_card.yaml`) enthält den Schalter **Lichtregie**, den Regler **Raumhelligkeit** und die normale **Nanoleaf**-Entität. Beim Dienststart ist die Lichtregie aktiviert und der gemeinsame Regler startet bei 55 %. Das bisherige Spektrum läuft parallel unter `iotstack/shairport/visualizer`.

Die Nanoleaf-Integration von Home Assistant ist von der Nanoleaf-UDP-Ausgabe des Visualizers unabhängig. Innerhalb der Hörsession gibt ein manueller Eingriff in die Shapes den Nanoleaf-Ausgang bis zum nächsten Wiedereinstieg frei, sobald der Hintergrundcheck ihn erkennt. Am schnellsten geht das über den Dashboard-Schalter **Lichtregie**.

## OLED-Display

Firmware, Ansichten und Einrichtung stehen in [`display/`](display/README.md). Das Display (ESP32-C3) liest unter `iotstack/shairport-extension/`. Die Show legt dort Titel, Interpret, Wiedergabestand und das Cover als 48x48 Bildpunkte (`cover_mono`, 288 Bytes, niedrigstes Bit zuerst) ab. Das Spektrum holt es direkt unter `iotstack/shairport/visualizer`. Ein anderer Ort lässt sich mit `VISUALIZER_DISPLAY_TOPIC` einstellen. Früher tat das ein eigener Dienst, `mediaplayer-mqtt-translator`.

## Vorschau und Prüfungen

Mit FFmpeg, Pillow, NumPy und paho-mqtt lässt sich ein lokaler Song offline prüfen. Die MP3 bleibt unter `example/` außerhalb von Git.

```bash
ROOM_BEAT_LEAD_MS=0 python3 render_preview.py "example/Olivia Rodrigo - traitor (Official Video).mp3"
```

Der Befehl erzeugt eine stumme Lichtvorschau, gibt Zeitpunkt und Auslöser jeder Welle aus und greift auf keine Geräte zu. Ohne Argument gilt das folgende Demo-Szenario. Für die optische Zeitmessung enthält `example/Timing-120-BPM.wav` 24 Bassimpulse im Abstand von 500 ms ab Sekunde 1.

`vorschau.html` läuft offline im Browser und spielt 30 Sekunden eines simulierten Stücks: Intro ohne Drums, Strophe, Aufbau, Drop mit Refrain und ruhiger Teil. Farbwahrnehmung, Diffusion und die Verzögerung zwischen Ton und Licht hängen vom Raum und der Hardware ab.

Die Python-Tests prüfen unter anderem, dass sich jede Zone in jedem Sekundenfenster des Teststücks sichtbar bewegt, dass die Takt-Uhr das Tempo findet und durch eine Passage ohne Drums weiterzählt, dass Oberlicht, Rack-Mitte, Plattenfach und Rumpf auf dem Schlag deutlich heller sind als kurz davor, dass Schläge auch bei sehr leisem Signal erkannt werden, dass ein Drop das Muster wechselt, dass Nanoleaf Schläge sofort sendet und den vollen Wertebereich nutzt, während WLED unter seiner Obergrenze bleibt. Am 04.12. lief zusätzlich ein stummer Gerätetest: ein Teststück über den zweiten Loopback-Kanal, mit WLED und Nanoleaf am Netz. `check_integration.py` benötigt einen separaten lokalen Mosquitto auf Port 18884 oder dem Port aus `TEST_MQTT_PORT`. Der Test prüft auch 1 %, 0 % und 100 % auf beiden Ausgängen an simulierten Geräten. Der ESP32 ist außen vor.

Die [Analyse und der Verbesserungsplan](ALGORITHMUS.md) beschreiben die Signalverarbeitung und die Messungen vom 19.12.2026.

## Lautsprecher und Regal

Auf dem DietPi aktiviert `ROOM_SPEAKER_IP=<Adresse>` in `/etc/default/shairport-visualizer` den zweiten WLED-Ausgang. DDP läuft über UDP 4048 (`ROOM_SPEAKER_PORT`). Zum Abschalten des zweiten Ausgangs die IP-Zeile entfernen und `shairport-visualizer` neu starten. Die separate Demo während der Musikshow geschlossen lassen.

Die acht Abschnitte verwenden dieselbe verzögerte Musikregie, Coverpalette und Raumhelligkeit wie das Rack. Die Seiten steigen in lokalen Koordinaten von unten nach oben, die Oberkanten laufen von außen nach innen. Die beiden Boxen spiegeln musikalische Muster aus derselben Audioanalyse. Sie zeigen keine getrennten Stereokanäle. Der waagerechte Streifen zwischen den Boxen tanzt wie die Rack-Mitte: Jede Bassdrum schickt eine Welle hindurch.

| Pixel inklusive | Verlauf in Kabelrichtung |
|---|---|
| 0–14 | Links außen hoch |
| 15–53 | Links oben nach rechts |
| 54–68 | Links innen runter |
| 69–101 | Zwischenraum nach rechts |
| 102–117 | Rechts innen hoch |
| 118–155 | Rechts oben nach rechts |
| 156–167 | Rechts außen runter |
| 168–197 | Regalseite runter |

WLED ist für 199 Pixel konfiguriert. Index 198 bleibt im Stream dunkel. Nach dem Ende der Hörsession gibt der Dienst beide WLED-Geräte frei. Nach Ablauf des DDP-Timeouts erscheint der jeweilige lokale WLED-Zustand.
