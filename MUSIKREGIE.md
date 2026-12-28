# Musikregie auf dem DietPi

`$SHOW_HOST` steht in den Befehlen für den Pi, etwa `dietpi@raspberrypi`. `deploy.sh` und `test_pi.sh` lesen ihn aus `.env`.

Im Dashboard **Hörsession** wählt **Version** zwischen **Original**, **Live** und **Automatisch**. Der Regler wird über MQTT bestätigt und die Auswahl im Home-Verzeichnis des Dienstbenutzers gespeichert. Original reicht die Bilder des Renderers vom 19.12.2026 durch. Der Analyseprozess lernt bei allen drei Einstellungen im Hintergrund. Der getrennte Lichtregie-Schalter schaltet die Lichtausgabe aus. Raumhelligkeit und Strobes bleiben übergeordnet.

**Aktive Lichtregie** zeigt an, was die Geräte tatsächlich zugespielt bekommen. Im Automatikbetrieb startet die Ausgabe live. Das Cover bestimmt Grundfarbe, Übergangsfarbe, Akzent und Spitzlicht. Auch graue Motive sind möglich. Eine erkannte Aufnahme moduliert über den ganzen Titel die Lichtstärke, Bewegungsenergie und Farbausdehnung. Die Hinweise Aufbau, Bewegung, Höhepunkt, Rücknahme und Ruhig beruhen auf relativer Energie und Vorschau auf die nächsten Sekunden. Strophen werden nicht benannt.

## Vergleich im Raum

* **Original** reicht die vorhandene Darstellung unverändert durch, auch ohne die Farbkorrektur der Streifen.
* **Live** nutzt Albumfarben und die letzten 45 Sekunden des AirPlay-Signals. Alle 0,5 Sekunden vergleicht die Regie die Energie der letzten 1,5 Sekunden mit dem vorherigen Verlauf. Ruhige Stellen senken Licht und Bewegung, Aufbau verstärkt das Schimmern, Höhepunkte betonen vorhandene Beats. Die Helligkeitsgrenze und der Strobe-Schalter bleiben maßgeblich.
* **Automatisch** nutzt dieselbe Live-Regie. Ein bestätigtes Profil ergänzt die Vorschau und ersetzt schrittweise den Live-Helligkeitsfaktor. Die letzten zwölf Profilsekunden werden auf Ähnlichkeit mit mindestens 18 Sekunden früher beginnenden Passagen geprüft. Ein wiederkehrendes Motiv hebt die Akzente hervor. Das gilt nur für Songs, deren Refrains nicht bekannt sind.
* **Luft anhalten** (nur **Automatisch**) – Beginnt laut Profil gleich eine deutlich größere Passage, zieht sich das Licht vier Schläge vorher, also einen Takt lang, zur Rack-Mitte zusammen und geht ganz aus, die Rack-Mitte zuletzt. Wird die Stelle erst später erkannt, fällt der Atemzug kürzer aus. Der echte Schlag in der Musik öffnet den Raum, spätestens 0,15 Sekunden nach dem erwarteten Zeitpunkt. Ohne bestätigte Position oder bei Bestätigung erst 1,2 Schläge vorher passiert nichts.
* **Große Einsätze finden** (`entries` in `music_profile.py`) – Gemessen wird der Sprung zwischen den drei Sekunden davor und den drei und acht Sekunden danach, im Verhältnis zum Lautstärkeumfang des Songs. Einsetzende Drums zählen dazu. Je näher die neue Passage an der lautesten Stelle des Songs liegt, desto mehr zählt der Sprung; Intros und kurze Ausreißer fallen heraus. Höchstens fünf je Song mit mindestens 15 Sekunden Abstand.
* **Höhepunkt** (`climax`) – Stellen, an denen acht Sekunden im Mittel fast so laut sind wie die lautesten des ganzen Songs. Mit bestätigter Position ersetzt das die Schätzung aus den letzten 45 Sekunden.
* **Refrain** (nur **Automatisch**) – `choruses` sucht die laute Passage, die sich über den Song verteilt am treuesten wiederholt. Verglichen wird das Bild des Songs im Bereich der Stimme (260 Hz bis 4 kHz), weil sich nur im Refrain auch Text und Melodie wiederholen. In der Strophe hat jede Zone ihre eigene Aufgabe, im Refrain machen alle dasselbe: Jeden halben Takt öffnet sich die andere Coverfarbe aus der Mitte. Beim ersten Mal reicht das Bild nur ein Stück weit, beim letzten bis in alle Ecken. Die Lichtmenge bleibt gleich. Die Lichtphase zeigt „Refrain 2 von 3“.
* **Partitur** (nur **Automatisch**) – Für einzelne Songs steht die Show von Hand in `scores.py`, bisher „Chemical Light“ und „good girls“ von Josie Edwards. Dort stehen Tempo, erster Schlag und je Abschnitt Takt, Licht, Muster, Refrain-Reichweite und Beginn: `Welle` (zwei Schläge gedimmt, dann geht das Licht von der Rack-Mitte nach außen auf), `Luft` (vier Schläge, ganz dunkel, dann alles auf einmal) oder `Blitz` (Luft und ein Schlag Strobe). Licht 0 lässt nur ein Glimmen in der Rack-Mitte. Takt und Eins kommen dann aus der Partitur statt aus dem Gehör, eigene Wellen und Strobes entfallen. Kicks, Stimme und Lautstärke steuern das Bild weiter live. Die Lichtphase zeigt den Namen des Abschnitts. Die Zeiten gelten für die im Vorrat gespeicherte Aufnahme. Wird deren Profil ersetzt, `first` prüfen.
* **Songwechsel** (**Live** und **Automatisch**) – In den letzten 2,5 Sekunden geht das Licht in den alten Farben aus. Sind neues Cover und Musik da, geht der Raum in den neuen Farben wieder auf. Die Rack-Mitte macht dasselbe wie das übrige Rack, ohne eigenes Glimmen (Wunsch vom 28.12.2026). Beim Überspringen dauert das Ausgehen eine halbe Sekunde. Ohne Cover öffnet er nach 2,5 Sekunden.
* **Schneller Abgleich** – AirPlay meldet, wann ein Song begonnen hat. Vier Sekunden Musik müssen diese Stelle bestätigen, zweimal hintereinander. Nach acht Sekunden wird im ganzen Song gegengeprüft. Stille bis zehn Sekunden zwischen zwei Songs ändert daran nichts. Fehlt die Meldung oder passt sie nicht, sucht die Regie wie bisher.

Zum Vergleichen zunächst bei **Automatisch** auf „Profilregie“ warten, dann zwischen **Live** und **Automatisch** wechseln. Der Abgleich läuft im Hintergrund weiter, die aktive Ausgabe steht unter **Aktive Lichtregie**. Nur so sind die Albumfarben gleich. An fünf bekannten Stellen möglichst ohne Blick auf die gewählte Variante prüfen, welche besser passt.

**Profilnutzung** (`sensor.shairport_room_usage`) fasst die letzten 50 Songs mit aktiver Automatik zusammen: zeitgewichtete Profilnutzung, mittlere Zeit bis zur ersten Profilübernahme, neue YouTube-Analysen je Abruf und Zeitanteil synchronisierter YouTube-Profile. **Heute gehört** (`sensor.shairport_room_today`) nennt Hörzeit, Songs und häufigstes Genre des Tages. Beide lesen das Hörtagebuch.

## Hörtagebuch und Statistik

`show_journal.py` schreibt in `~/.local/share/shairport-director/listening.sqlite` auf dem Pi, höchstens zweimal pro Minute und nur bei Musik. Fehler beim Schreiben erreichen die Lichter nicht. `stats.py` zeigt die Daten im Heimnetz unter `http://raspberrypi.local:8095` (Dienst `shairport-stats`, ohne Anmeldung, liest nur).

| Tabelle | Inhalt |
|---|---|
| `plays` | eine Zeile je Song: Beginn, Ende, Künstler, Titel, Album, Genre, Länge, gehörte Sekunden (`heard`), davon im Modus Automatisch (`automatic`) und mit Profil (`synced`), Automatikzeit bis zum ersten Abgleich, Profilquelle, Modus, Abspielgerät, die Farben des Raums, Programmversion |
| `minutes` | eine Zeile je Minute Musik: Bilder, Rechenzeit (Median, 95 %, längste, Zahl über 25 ms), Lautstärke, Raumhelligkeit, Temperatur des Pi |
| `events` | `Gefunden` (Sekunden bis dahin, Abweichung der AirPlay-Position), `Verloren` (Position, Grund), `Einsatz` (Sekunden neben der Vorhersage, Stärke, ob ein Schlag geöffnet hat), `Abruf` (Dauer, Ergebnis), `Refrain` (Reichweite, verbleibende Sekunden), `Modus`, `Start` (Version), `Störung` |
| `covers` | ein kleines Vorschaubild je Album |

Ein Song zählt ab 30 Sekunden. Von vorne begonnen zählt er neu, eine kurze Pause nicht. Zeilen mit `version = 'Home Assistant'` sind bis 25.12.2026 aus dessen Verlauf nachgetragen und kennen weder Länge noch Lichtdaten.

```bash
ssh "$SHOW_HOST" "python3 -m sqlite3 ~/.local/share/shairport-director/listening.sqlite 'SELECT version, count(*), avg(first_sync), sum(synced)/sum(automatic) FROM plays WHERE automatic>0 GROUP BY version'"
```

Nach 40 bis 50 Songs die Nutzung und den Hörvergleich zusammen bewerten. Die 40-%-Marke ist eine Entscheidungshilfe. Es gibt keine automatische Abschaltung.

## Quellen und Daten

Der Pi verarbeitet Metadaten unter `iotstack/shairport` und benutzt die vorhandenen 40 Analysebilder pro Sekunde. Alle zehn Sekunden Musik entstehen rund 1,6 kB Profildaten. Gespeichert werden drei Gruppen von Pegelanstiegen und die mittlere spektrale Energie mit 10 Hz. Dazu kommt bei vollständigen Aufnahmen ein Bild des Songs: die Lautstärke von 88 Halbtönen fünfmal pro Sekunde, rund 90 kB je Song (Tabelle `pictures`). Fehlt es bei einem bekannten Song, wird er beim nächsten Hören einmal neu geladen. Das gilt auch für live mitgeschnittene Songs (`Stream`). Auf Vorrat lädt `precache.py`, auf dem Pi oder mit `precache.py SONGS.json dietpi@raspberrypi` auf einem anderen Rechner. Der Rechner analysiert selbst und schickt jeden fertigen Song an den Pi. Das geht nur, solange er nicht über ein VPN ins Netz geht, sonst sperrt YouTube. SQLite liegt in `~/.local/share/shairport-director/profiles.sqlite`. Der Schlüssel umfasst Track-ID, Interpret, Titel und gerundete Dauer. Die Bibliotheksanzeige zählt auch Teilprofile.

1. Vorhandenes Profil laden. Ein passendes lokales MP3 unter `music/<Schlüssel>.mp3` im Datenverzeichnis hat Vorrang vor der Online-Suche bei einem fehlenden Vollprofil.
2. Mit `ROOM_YOUTUBE=1` in `/etc/default/shairport-visualizer` sucht yt-dlp bei einem unbekannten Titel nach Interpret und Titel auf YouTube. Diese beiden Angaben und die öffentliche IP werden dabei gegenüber YouTube offengelegt. Neue Online-Suchen starten ausschließlich mit eingeschalteter Lichtregie in Automatisch. Bereits laufende Abrufe dürfen beim Wechsel fertig werden. Nur für zulässige Abrufe verwenden. Ohne den Eintrag bleibt die externe Suche aus; die Show lernt dann nur beim Hören und aus lokalen MP3s. Keine Browser-Cookies oder Kontodaten. Geladen wird die Audiospur. Verlangt YouTube dafür den Nachweis, kein Bot zu sein, liefert meist noch der eingebettete Player (`web_embedded`), allerdings nur Video mit Ton in kleinster Auflösung. Temporäres Verzeichnis, automatische Entfernung nach der Analyse. Keine dauerhafte Musikablage.
3. Die Suche prüft zuerst zwölf Ergebnisse für Originaltitel und Interpret mit dem Zusatz „official audio“. Fehlt ein Kandidat, folgt eine zweite Suche mit bereinigtem Titel und „topic“. Die dritte sucht nur Interpret und Titel. Bei gemeinsamen Songs zählt der Kanal jedes Beteiligten; fehlen die anderen im Titel, müssen Titel und Länge (1,5 s) genau passen. Akzente und Zusätze wie „From the Motion Picture“ oder „Remastered“ spielen keine Rolle. Gastkünstler dürfen neben dem Interpreten oder im Titel stehen. Remix, Live und weitere Versionszusätze werden getrennt geprüft. Titel, Kanal und verfügbare Dauer dienen der Vorauswahl. Künstlerkanäle haben Vorrang. Bei anderen Kanälen müssen Interpret und Titel gemeinsam im Videotitel stehen und die Dauer darf höchstens 1,5 s abweichen. Ein Worker prüft die Position anhand der letzten acht Sekunden über drei Frequenzgruppen und den Lautstärkeverlauf mit vier um 25 ms versetzten Fenstern. Widersprechen sich ähnlich starke Treffer, bleibt die Show live. Zwei zeitlich passende Treffer sind zur Übernahme erforderlich. Bei wiederholten Abschnitten darf der erwartete Zeitpunkt nur mit ausreichender Übereinstimmung weiterlaufen. Geht die Übereinstimmung verloren, fällt die Regie sofort auf Live zurück. Die Lichtstärke blendet weich über. Bereits laufende Abrufe dürfen nach einem Skip fertig werden, ihre Ergebnisse werden für den nächsten Titel verworfen.
4. Bei fehlendem Treffer lernt die Show aus dem Stream. Nach 20 s wird erstmals gespeichert, danach alle fünf Sekunden. Pro Aufnahme bleibt das längste zusammenhängende Fragment erhalten. Lücken werden noch nicht aus mehreren Durchläufen zusammengesetzt. Der erste Durchlauf ohne vollständige Quelle bleibt live. Bei einem Cache-Treffer entfällt die Onlinesuche für Vollprofile, der Positionsabgleich bleibt erforderlich.

## Automatische Partitur

`outline()` in `music_profile.py` teilt jeden bekannten Song in Teile von meist 8 bis 35 Sekunden: an den Refrains und dort, wo sich Pegel und Schlagzeug am stärksten ändern. Refrains bekommen das Muster `BURST`, die übrigen je nach Lautstärke `MEET`, `SPECTRUM` oder `CHASE`. Die Show wechselt das Muster dann mit dem Song statt alle 16 Schläge, auf dem nächsten Schlag. Bei „good girls“ trifft sie die meisten Wechsel der Handpartitur auf weniger als eine Sekunde. Handgeschriebene Partituren (`scores.py`) haben Vorrang. Ohne Profil, bei Teilprofilen und in Live und Original bleibt es bei 16 Schlägen.

## Sicherung

`backup.py` kopiert jede Nacht um 5:15 Uhr (`shairport-backup.timer`) beide Datenbanken mit rclone auf das NAS, an den Ort aus `ROOM_BACKUP_TARGET` in `/etc/default/shairport-visualizer`: das Hörtagebuch je Wochentag (`listening-1.sqlite` ist Montag), die Profile in einer Datei. Beschädigte Dateien werden nicht übertragen. Die Statistikseite nennt unten die letzte Sicherung. Die Anmeldung steht nur auf dem Pi in `/etc/shairport-backup.conf` (rclone, nur für root lesbar). Zum Zurückspielen den Dienst `shairport-visualizer` anhalten, `listening.sqlite-wal` und `-shm` entfernen, die Kopie nach `~/.local/share/shairport-director/` legen und wieder starten.

```bash
ssh "$SHOW_HOST" 'sudo systemctl start shairport-backup; journalctl -u shairport-backup -n 5'
```

## Betrieb

Auf dem Pi sind NumPy, Pillow und paho-mqtt für das System-Python vorhanden. Node ist im Suchpfad erforderlich. Die Hilfsprogramme liegen separat im Home von dietpi. Für eine Neuinstallation auf diesem Pi gelten folgende Schritte.

```bash
root="$HOME/.local/share/shairport-director"
python3 -m venv "$root/venv"
"$root/venv/bin/pip" install 'yt-dlp[default]==2026.12.12' 'imageio-ffmpeg==0.8.2'
```

Die YouTube-Schnittstelle kann Änderungen an yt-dlp nötig machen. Aus dem Projektverzeichnis lokal mit `bash deploy.sh` einspielen. Der Neustart setzt die Raumhelligkeit zunächst auf die Startvorgabe des Visualizers. Die Auswahl der Version bleibt gespeichert. Die Dashboard-Vorlage ist in `home_assistant_card.yaml`. Home Assistant behält den Verlauf der Lichtshow- und AirPlay-Werte nur 1 Tag (`automation.lichtshow_verlauf_nur_1_tag_behalten`, täglich 04:45). Dauerhaft ist nur das Hörtagebuch auf dem Pi. Die Live-Ansicht nutzt drei Abschnitte: Musik mit Musikregie, Licht und Protokoll.

```bash
.venv/bin/python -m unittest -q
ssh "$SHOW_HOST" 'sudo journalctl -u shairport-visualizer -o cat --grep="^Regie(:|profil )" -n 25'
```

Für den Integrationstest einen **privaten** Mosquitto starten. Der Test veröffentlicht Discovery-Einträge und darf nicht gegen den produktiven Broker laufen. Mit `TEST_MQTT_PORT=28884 .venv/bin/python check_integration.py` ausführen, wenn die virtuelle Umgebung auch im PATH aktiv ist.

Für den schnellen Vergleich im Dashboard **Original** wählen. 

## Automatische Tests

Aus dem Projektverzeichnis startet `.venv/bin/python run_tests.py` die Tests und einen kurzlebigen, separaten Mosquitto auf einem freien lokalen Port. Erforderlich sind Python mit NumPy, Pillow und paho-mqtt 2 sowie Mosquitto im PATH. Die Tests verwenden temporäre Profile, einen eigenen Aufnahmetrigger und simulierte Geräte. Die produktive Datenbank bleibt unberührt. Für Systeme ohne lokalen Broker gibt es `--no-broker`.

```bash
# Lokaler Test einschließlich Lichtausgabe über simulierte Geräte
.venv/bin/python run_tests.py

# Zusätzlich den vollständigen Song durch beide Analysewege schicken
.venv/bin/python run_tests.py --replay "example/Olivia Rodrigo - traitor (Official Video).mp3"

# Alle lokalen Songbeispiele nacheinander prüfen
.venv/bin/python run_tests.py --replay example/*.mp3 example/*.webm

# Aktuellen Code vom Mac aus per SSH auf dem DietPi testen (benötigt yt-dlp und FFmpeg für --online)
./test_pi.sh
./test_pi.sh --online Rihanna Rehab 294.8
```

Der Standardsatz prüft unter anderem die Fehlerbehandlung von yt-dlp, den SQLite-Cache, verworfene Ergebnisse nach einem Titelwechsel, den Abgleich bei abweichenden Aufnahmen und die Rückkehr zur Live-Ausgabe. Meldungen wie „HTTP 503“ innerhalb der Unit-Tests stammen aus absichtlich erzeugten Fehlerfällen. Der Prozess endet bei einem fehlgeschlagenen Test mit Fehlerstatus.

Der Replay-Test benötigt FFmpeg im PATH. Er vergleicht die aus dem Audiosignal berechneten Live-Merkmale für vier Fensterpositionen mit der Offline-Analyse. Ziel sind mindestens 95 % bestätigte Positionen pro Durchlauf und kein bestätigter Fehler über 100 ms. Die Ergebnisse beziehen sich auf dieselbe Datei. Das ist kein Test der optischen Latenz.

Nur `--online` sendet eine echte Suchanfrage und lädt Audio temporär zur Analyse. Es wird kein Profil in die laufende Show übernommen. Die Quelle kann ausfallen. Bei Netzwerkabbrüchen und HTTP 500, 502, 503 oder 504 wiederholt die Regie den betroffenen Schritt höchstens einmal innerhalb des Zeitbudgets. Bei Zugriffsfehlern oder Ratenbegrenzung gibt es keinen zusätzlichen Versuch. „YouTube-Bot-Prüfung“ heißt, dass YouTube anonyme Abrufe gerade abweist; das betrifft auch die aktuelle yt-dlp-Version und vergeht meist von selbst. Das Journal und der Analysesensor zeigen den betroffenen Schritt und eine bereinigte Fehlerklasse. Das vollständige externe Fehlerprotokoll wird nicht gespeichert.

## Praxistest mit AirPlay

Bei einer laufenden, synchronisierten YouTube-Aufnahme auf dem Pi mit `touch /run/shairport-visualizer/record` den bestehenden Merkmalsrekorder starten. Er schreibt zwei Minuten Frequenz- und Ereignisdaten ohne Ton in `/tmp/room-trace-*.jsonl`. Die zehnstellige Profil-ID steht im Journal hinter „Regieprofil“. Vom Mac mit `./test_pi.sh --airplay /tmp/room-trace-YYYYMMDD-HHMMSS.jsonl PROFIL_ID` die fertige Datei gegen das gespeicherte YouTube-Profil testen. Nur Ausschnitte desselben Titels ohne Spulen verwenden. Der Test sucht unabhängig in nicht überlappenden Fenstern und verlangt mindestens zwei Treffer und eine Mehrheit mit höchstens 300 ms Abweichung vom mittleren Versatz (Median). Zusätzlich wird der laufende Abgleich mit überlappenden Fenstern und vorher bestätigter Position separat ausgegeben. Damit wird die zeitliche Konsistenz geprüft. Eine absolute optische Latenzmessung erfordert eine Aufnahme von Musik und Lampen.

## Titelübergänge

Die Automatik wertet das hörbare Signal aus. Sie erhält kein direktes Signal über den Apple-Music-DJ-Modus. Bei einem gekürzten Intro kann der Abgleich mitten im Profil einsteigen. Die ersten und letzten zwölf Sekunden des Profils sowie die ersten zwölf Sekunden nach einem Wechsel gewichten das Live-Signal stärker. In der Lichtphase steht während eines bestätigten Abgleichs in diesem Bereich „Übergang“. Die letzten zwei Sekunden steuert das Live-Signal vollständig. Bei Teilprofilen gilt die Grenze des gespeicherten Ausschnitts.

Ein schwacher erster Treffer erfordert eine deutlich passende Lautstärkekurve. Zusätzlich müssen die letzten zwei Sekunden der Pegelanstiege oder die letzten drei Sekunden des Lautstärkeverlaufs passen. Nach einem Aussetzer verwirft die Regie für bis zu zehn Sekunden Treffer, die mehr als 400 ms vom erwarteten Verlauf abweichen. Ein gemeldeter Sprung oder Titelwechsel löscht diese Erwartung sofort. AirPlay meldet aber nicht jedes Spulen: Wird dreimal nacheinander dieselbe andere Stelle erkannt, gilt sie. Im Versuch mit 36 Songprofilen dauerte es so nach dem Spulen im Mittel 7,5 statt 13,5 s, bei 150 Songs ohne Spulen gab es keinen falschen Sprung (28.12.2026). Ohne Bestätigung läuft die Show live. Bei stark verändertem Tempo kann der erneute Abgleich deshalb länger dauern. Ein verspätetes Cover wird weich eingeblendet. Original bleibt unverändert.

Die Tests mischen künstliche Frequenzdaten zweier Titel, kürzen den Anfang und simulieren einen frühen Ausstieg, wiederholte Passagen und ein verspätetes Cover. Der separate MP3-Test prüft die Position gegen dieselbe ungemischte Aufnahme.
