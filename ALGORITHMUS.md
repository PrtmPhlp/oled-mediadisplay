# Lichtshow für Pop und Dance

## Umgesetzt am 19.12.2026

- **Raumhelligkeit** gilt für alle fünf Zonen. Bei laufender Musik wurde die MQTT-Stellung auf dem Pi zurückgelesen. Bei 1 % erreichten WLED und Nanoleaf im Messfenster jeweils maximal 1 von 255, bei 0 % durchgehend 0. Anschließend wurde die vorherige Stellung 100 % wiederhergestellt. Das sind gesendete RGB-Werte, keine Messung der Beleuchtungsstärke.
- **Musterwechsel** innerhalb eines Beats werden zusammengefasst. Der isolierte Fix beseitigte die vier Doppelwechsel bei unveränderten Wellen. Anschließend wurden die Auslöser separat angepasst.
- **Wellen** benötigen jetzt mehr Kontrast. Die Bassrückkehr setzt positive Pegelentwicklung voraus. Bei tanzbetonter Musik mit Höhenaktivität beträgt die Sperre vier Sekunden, sonst 14. Bei den zwei alten Mitschnitten blieben drei bzw. sechs Wellen. Ihre musikalische Qualität lässt sich ohne Referenzton nicht abschließend bewerten.
- **Musikbeispiel** – Bei „traitor“ entstanden Wellen nach 58,15 s, 95,03 s, 113,03 s, 129,82 s und 158,60 s. Der erste Refrain und der Einsatz nach der Pause sind erfasst. Das leise Outro bleibt ohne große Welle. Der letzte Refrain um 177 s hebt sich im Pegel zu wenig ab und bekommt keine eigene Welle. Die Regeln verwenden keine Songnamen oder festen Zeitmarken.
- **Tempo** – Bei mehr als 12 % Periodenänderung verlangt die Uhr acht aufeinanderfolgende Messungen, sonst weiterhin vier bei mehr als 4 %. In den zwei Mitschnitten sanken die großen Sprünge von insgesamt neun auf drei. Bei 90, 120, 128 und 150 BPM mit Offbeats lag jeder Testschlag nach dem Einrasten höchstens ein Bild daneben. Halbtempo, Wechsel und längere Pausen sind durch Tests abgedeckt. Bei der Ballade bleibt die Tempobestimmung in Passagen ohne klare Drums unsicher.
- **Audio** – Vor der Unterabtastung werden benachbarte Werte gemittelt. Beim 11,9-kHz-Sinustest sank die scheinbare 100-Hz-Amplitude von 0,07235 auf 0,00074. Für Monoumwandlung und 80 Frequenzmessungen lag das 95. Perzentil auf dem Pi bei höchstens 8,22 ms je Testton über 100 Blöcke. Das ist nur ein Teil der 25 ms pro Bild. Beide Rhythmusanalysen bleiben erhalten, da sie unterschiedliche Signale liefern.
- **Offen** – Für die Kalibrierung wurden alle 24 Impulse der Testdatei im richtigen Analysebild erkannt. Eine gemeinsame Aufnahme von Ton und beiden Leuchten fehlt. Die Gerätekorrekturen bleiben deshalb bei jeweils 30 ms.

## Ursprüngliche Analyse und Plan vor der Umsetzung

Ziel ist ein einziger Hörmodus. Das diffuse Oberlicht trägt den Puls, die Panels zeigen die musikalische Struktur. Ein großer Effekt soll einen hörbaren Wechsel hervorheben.

## Wichtigster Befund

Der Renderer entscheidet zweimal über das nächste Rumpfmuster. Alle 16 Schläge schaltet er regulär weiter. Ein starker Akzent schaltet ebenfalls weiter und setzt den Taktanfang neu. Die Sperrzeit von vier beziehungsweise zehn Sekunden greift nur zwischen zwei starken Akzenten. Ein regulärer Wechsel direkt davor bleibt möglich.

Im ersten Mitschnitt wechselte das Muster bei 105,95 s und gleich wieder bei 106,07 s. In den rund 120 ms dazwischen kann Nanoleaf bei nominell 12 Bildern pro Sekunde kaum ein Muster zeigen. Der zweite Wechsel war eine Akzentwelle. Diese Welle sollte erhalten bleiben. Das zusätzliche Weiterschalten ist der erste Kandidat für eine Änderung.

## Vom Ton zum Licht

1. **Audio und Zeitbasis** – Der ALSA-Abgriff liefert 48-kHz-Stereo im Format S32_LE vor der Wiedergabe. Bei 40 Bildern/s umfasst ein Block 1.200 Stereopaare. [next_pcm_block](shairport-visualizer.py) wartet beim Anlauf auf drei Blöcke. Bei mehr als fünf verwirft er ältere Daten bis auf drei. Das begrenzt den Rückstand, kann aber einzelne Einsätze auslassen.
2. **Spektrum** – [pcm_to_mono_s32le](shairport-visualizer.py) mittelt beide Kanäle und nimmt jedes vierte Sample. Bei 12 kHz Analyserate bleiben 300 Werte pro Bild. [visualizer_payload](shairport-visualizer.py) misst 16 logarithmische Bänder mit je fünf Goertzel-Frequenzen, komprimiert die Pegel und mischt Nachbarbänder. Das Raster reicht von 60 bis 5.900 Hz. Die direkte Unterabtastung kann höhere Frequenzen in tiefere Bänder spiegeln. Wie stark das die Show beeinflusst, ist offen.
3. **Zwei Rhythmusanalysen** – [ClubAudioAnalyzer](shairport-visualizer.py) liefert unter anderem Energie, Mitten, Akzente, ein Beat-Intervall und Drop-Kandidaten. [RoomRenderer](room_show.py) gruppiert die Bänder zusätzlich in sieben Bereiche und erkennt Kick, Snare und Hi-Hat über Pegelanstiege. Das sind Näherungen, keine getrennten Instrumentenspuren. Jedes Band hat einen eigenen, über acht Sekunden abklingenden Referenzpegel. Das hält leise Stellen lebendig, kann aber Hintergrundgeräusche hervorheben.
4. **Takt** – [BeatClock](room_show.py) sammelt bis zu sechs Sekunden. Ab 100 Bildern prüft sie alle 250 ms per Autokorrelation 80 bis 159,5 BPM. Wiederholungen nach einem, zwei und vier Schlägen zählen, soweit das Fenster reicht. Bassimpulse bestimmen bevorzugt die Schlagposition. Ein Tempowechsel über vier Prozent braucht vier übereinstimmende Messungen. Bei schwacher Evidenz läuft die Uhr zunächst weiter. Ohne feste Bindung helfen Kick und das Intervall der ersten Analyse. Eine feste Bindung allein belegt keinen korrekten Beat.
5. **Musikalische Dynamik** – [RoomRenderer.frame](room_show.py) trennt schnelle Energie, langsamere Präsenz und die Stärke regelmäßiger Kicks. Zwischen den Schlägen nimmt die Helligkeit ab. Bei fehlenden Drums übernehmen Mitten und Höhen einen Teil der Bewegung. Die geschätzte Kick-Dichte klingt über 20 Sekunden ab. Ab 0,6 gilt die Passage als tanzbetont. Das ist eine interne Entscheidung innerhalb desselben Modus.
6. **Akzente** – [Die Ereignislogik](room_show.py) kombiniert Drop-Kandidaten der ersten Analyse, Kick mit Energieanstieg und Bassrückkehr nach mindestens 1,6 Sekunden. Eine Welle dauert abhängig vom Tempo etwa 0,78 bis 1,35 Sekunden bis zum nominellen Ziel. Sie setzt zusätzlich Muster und Taktanker neu. Strobes haben einen eigenen Auslöser und blieben bei den Messungen aus.
7. **Räumliche Gestaltung** – [LightFrame.color](room_show.py) kombiniert Coverfarben, Puls, lokale Bewegung und Weißanteil. Die Rack-Mitte zeigt Kickwellen, das Oberlicht den breiten Puls, das Plattenfach den Bass. Sieben untere Panels wechseln zwischen Lauflicht, Spektrum, Ring und zwei spiegelbildlich wandernden Lichtpunkten. Die beiden oberen Panels betonen Achtel und Höhen. Die Potenz 0,72 hebt schwache Panelwerte an. Erst danach greift der Nanoleaf-Regler. Ein Wert von 50 % halbiert die RGB-Werte gegenüber 100 % bei gleichem Bild, die wahrgenommene Helligkeit kann davon abweichen.
8. **Ausgabe** – [Die Verzögerungen](shairport-visualizer.py) verwenden auf dem Pi 140 ms Vorlauf und jeweils 30 ms Gerätekorrektur. Aus 110 ms werden durch Rundung vier Bilder, also nominell 100 ms. Die tatsächliche Lichtlatenz ist ungemessen. WLED erhält 90 Pixel über DDP. [NanoleafWorker](room_show.py) hält nur das jüngste wartende Bild. Akzente dürfen nach mindestens 40 ms vorgezogen werden. Das entkoppelt die Netzwerkwege. Bei 0 % bleiben die Panels im Stream schwarz. Nach fünf Sekunden Stille oder bei ausgeschalteter Lichtregie wird die externe Panelsteuerung freigegeben.

## Messgrundlage und Grenzen

Zwei vorhandene Dateien auf dem DietPi unter `/tmp/room-trace-20261205-130248.jsonl` und `/tmp/room-trace-20261205-132302.jsonl` wurden mit den gespeicherten Zeitstempeln durch je einen frischen Renderer gespielt. Je 4.800 Analysebilder, Vorgriff der Beat-Uhr 0 ms, Regler 47 %, Strobes aus. Keine Rohmusik, Coverdaten oder Referenzmarken für echte Drops. Die Dateien liegen außerhalb von Git und können beim Neustart verschwinden.

- In beiden Durchläufen meldete die Uhr nach etwa 2,47 s erstmals eine Bindung und blieb gebunden. Im ersten lag die häufigste gerundete Schätzung bei 130 BPM, im zweiten bei 136 BPM. Trotzdem sprang die Schätzung vier beziehungsweise fünf Mal zwischen aufeinanderfolgenden gebundenen Signalbildern um mehr als 10 BPM. Ob das zur Musik passt, lässt sich aus den Daten allein nicht entscheiden.
- Im ersten Durchlauf gab es 17 Wellen. Neun gingen allein auf den Drop-Detektor zurück, vier allein auf den Energieanstieg mit Kick und vier auf beide. Im zweiten gab es 23 Wellen, davon 20 allein durch den Drop-Detektor und drei durch Energieanstieg mit Kick. Die Bassrückkehr löste in beiden keinen Fall aus. Diese Zahlen beschreiben die Logik und sind keine Zählung echter musikalischer Drops.
- Im ersten Durchlauf folgte viermal innerhalb einer Sekunde auf einen regulären Musterwechsel eine Welle mit erneutem Wechsel. Die Paare lagen bei 32,80/33,25 s, 84,50/84,92 s, 91,88/92,32 s und 105,95/106,07 s. Im zweiten gab es kein solches Paar.
- Für den Helligkeitsfix wurden bei jedem zehnten Bild alle 90 Rack-Pixel mit dem vorherigen Renderer bei 47 % verglichen. Alle 86.400 RGB-Vergleiche stimmten exakt überein. Das prüft die Berechnung vor der Übertragung.

## Umsetzungsplan

### 1. Doppelte Musterwechsel verhindern

Zuerst einen Test mit regulärem Wechsel und anschließendem Akzent nach fünf Bildern ergänzen. Innerhalb eines Beats nach einem Wechsel darf die Welle weiterhin sofort starten, das gerade gewählte Muster bleibt erhalten. Bei einem isolierten Drop soll es wie bisher wechseln. Taktanker und Musterindex getrennt prüfen, damit das Zurücksetzen des Takts keinen indirekten Wechsel erzeugt.

**Abnahme** – Die vier beobachteten Paare ergeben jeweils nur einen Musterwechsel. Die Zeitpunkte sämtlicher Wellen bleiben gleich. Der zweite Mitschnitt bekommt keine zusätzlichen Wechsel. Der Test deckt auch einen Drop genau auf der 16er-Grenze ab.

### 2. Die Wellen nach Gehör bewerten

Bei je einem Popstück mit ruhiger Strophe und einem Dance-Stück mit Aufbau und Break die gewünschten großen Einsätze markieren. In der Vorschau die Auslöser getrennt anzeigen. Prüfen, ob ein normaler Kick im laufenden Refrain regelmäßig die ganze Szene neu startet. Falls ja, zunächst nur den alleinigen Drop-Kandidaten an eine vorangehende Entlastung oder einen deutlichen Kontrast binden. Die kleine Kickreaktion bleibt immer aktiv.

**Abnahme** – Für dieselben Ausschnitte vor und nach der Änderung die verpassten, zusätzlichen und zeitlich passenden Wellen auflisten. Keine pauschale Reduktion anhand der Anzahl. Ein musikalisch passender Wiedereinstieg bleibt sichtbar.

### 3. Taktstabilität und Pausen testen

Synthetische Folgen mit 90, 120, 128 und 150 BPM, Offbeats, halbem Tempo, kurzen Breaks und einem echten Tempowechsel prüfen. Die neun großen Sprünge aus den Mitschnitten mit Kick-Evidenz und dem Intervall der ersten Analyse abgleichen. Nach einer Pause über 1,2 Sekunden setzt der Code die Takterkennung zurück, einige Zustände wie Taktzähler und Club-Gewichtung bleiben erhalten. Einen ruhigen Titel direkt nach einem schnellen Stück gesondert testen.

**Abnahme** – Bei gleichmäßigen Testfolgen nach dem Einrasten keine Halbtakt- oder Doppelschritte. Als erstes Ziel bei 40 Hz mindestens 95 % der erkannten Schläge innerhalb von zwei Bildern um den Sollzeitpunkt. Bei echten Wechseln die Zeit bis zur stabilen neuen Schätzung separat messen. Nur bei reproduzierbaren Fehlern die Gewichtung ändern.

### 4. Licht und Ton im Raum abgleichen

Kurze Klickfolge bei deaktivierten Strobes abspielen und Ton, Rack-Oberlicht sowie Panels gemeinsam aufnehmen. Über mehrere Schläge die mittlere Abweichung und Streuung je Ausgang bestimmen. Erst dann die beiden vorhandenen Latenzwerte einzeln anpassen. Ein zu später Ausgang benötigt eine größere Gerätekorrektur. Bei 40 Hz in Schritten von 25 ms prüfen.

**Abnahme** – Die typische Abweichung soll kleiner werden, ohne dass einzelne Schläge stärker schwanken. Keine weitere Zeitkorrektur einbauen, solange die bestehenden Werte reichen.

### 5. Nur belegte Ursachen im Audiopfad ändern

Mit einzelnen Sinustönen oberhalb von 6 kHz prüfen, ob bei der Unterabtastung falsche Bass- oder Mittenimpulse entstehen. Bei hörbar relevanten Fehlreaktionen einen Tiefpass vor der Reduktion testen und die Rechenzeit auf dem Pi gegen das 25-ms-Budget messen. Die beiden Rhythmusanalysen erst zusammenlegen, wenn klar ist, welche Signale für OLED, Fallback und Licht noch gebraucht werden.

**Für jeden Schritt** – Eigener Commit, Python-Tests und isolierter MQTT-Test, danach dieselben Mitschnitte vergleichen. Erst nach diesem Vergleich auf dem Pi testen. Die gemeinsame Raumhelligkeit, der globale Ausschalter und die manuelle Nanoleaf-Übernahme bleiben erhalten.
