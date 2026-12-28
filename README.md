# OLED Media Display

![OLED Media Display](images/cover.jpeg)

Display media player metadata (artist, title, cover art) from Shairport Sync via MQTT on 128x64px OLED displays.

This project is part of a vintage Technics HiFi rack setup with an AirPlay streaming chain — see [docs/hifi-setup.md](docs/hifi-setup.md) for the full hardware setup, wiring, and repair log.

## Features

- Shows artist and title
- Displays cover art in 48x48px monochrome
- Auto-scrolling for long titles (Python version)
- Starfield animation when idle (Python version)
- Auto-sleep when nothing is playing
- OTA updates (ESP32)
- Full-screen MQTT audio visualizer view (ESP32)
- Works with Raspberry Pi and ESP32-C3 (SSD1306, SSD1309, SH1106)

## Components

### 1. Raspberry Pi / SH1106 Display (`main.py`)

Python script for SH1106 OLED (128x64) connected via I2C.

**Environment Variables:**
| Variable | Default | Description |
|----------|---------|-------------|
| `MQTT_BROKER` | `localhost` | MQTT broker hostname |
| `MQTT_PORT` | `1883` | MQTT broker port |
| `MQTT_USER` | | MQTT username |
| `MQTT_PASS` | | MQTT password |
| `MQTT_TOPIC_BASE` | `iotstack/shairport` | Base topic for metadata |

**Run as service:**
```bash
sudo cp oled-mediaplayer.service /etc/systemd/system/
sudo systemctl enable --now oled-mediaplayer
```

---

### 2. ESP32-C3 / SSD1309 Display (`esp32-c3/`)

Arduino firmware for ESP32-C3 with SSD1309 OLED (128x64) supporting OTA updates, MQTT control, cover view, and a dedicated visualizer view.

**Setup:**
1. Copy `credentials.example.h` → `credentials.h` and fill in WiFi and MQTT details
2. Flash via Arduino IDE or PlatformIO

**Pins (for ESP32-C3 super mini):**
| Pin | Function |
|-----|----------|
| GPIO 8 | I2C SDA |
| GPIO 9 | I2C SCL |

**MQTT View Control:**
| Topic | Payload | Description |
|-------|---------|-------------|
| `<MQTT_TOPIC_BASE>/view/set` | `MEDIA` / `VISUALIZER` / `AUTO` / `METER` / `ART` / `SWARM` / `RIBBONS` / `ORB` | Select the display mode (stored on the device) |
| `iotstack/shairport/view/set` | same | Alternative view control topic |
| `<MQTT_TOPIC_BASE>/view/state` | same | Retained current mode |
| `<MQTT_TOPIC_BASE>/progress_style/set` | `Linie` / `Zeit` | Progress bar of the title view: dotted line, or elapsed/total time with a line (stored on the device, state on `progress_style/state`) |
| `<MQTT_TOPIC_BASE>/status` | `online` / `offline` | Retained availability (MQTT last will) |
| `<MQTT_TOPIC_BASE>/info` | JSON with `fw`, `ip`, `rssi`, `uptime_s`, `view` | Retained, refreshed every minute |
| `iotstack/shairport/visualizer` | JSON with `bins[16]`, `rms`, `peak`, `rate` | Visualizer input stream |

**Modes:**
| Mode | Screen |
|------|--------|
| `MEDIA` | Cover, artist, title, track progress along the bottom, play/pause icon bottom right |
| `VISUALIZER` | Full-screen spectrum |
| `AUTO` | `MEDIA` for 8 s on every track change and while paused, otherwise `VISUALIZER` |
| `METER` | Peak-meter needle driven by `rms`, title below |
| `ART` | Flight through stars, no text; the music only acts on the stars. Energy: speed and number of stars. Kick: push into streaks. Beat: a ripple through the stars, stronger every fourth beat. Spectrum: every star follows one band. Hats: twinkle. Voice: a wave through the field. Build-up: stars pulled to the middle; drop: burst. New track: hyperspace jump. Pause: stars sink. Uses the fields the light show adds to the visualizer stream (`bc` beat, `kc` `ks` kicks, `ic` drops, `ht` `en` `dv` `nt` `vo` `bu` `bs` `tr` levels); without a listening session only kicks (from the bass bands), spectrum and hats remain |
| `SWARM` | Three swarms of dots circle around invisible centres that wander across the screen; kicks make them breathe, snares spin them, every eighth beat dots change swarm |
| `RIBBONS` | Three dotted ribbons (bass, mids, treble) flow along curves that keep changing; each flows and ripples with its band, kicks make the curves swell |
| `ORB` | A turning ball of dots with a ring; kicks pump it, the spectrum bulges it from bottom (bass) to top (treble), a drop bursts it |

Play/pause follows the audio in the visualizer stream (2 s of silence = paused) and falls back to `<MQTT_TOPIC_BASE>/playing` when no stream arrives; track progress comes from `ssnc/prgr` and `core/astm`. The display stays on while something is playing and turns off 2 minutes after playback stops.

The firmware publishes Home Assistant MQTT discovery for an `OLED Ansicht` select (Titel / Spektrum / Automatik / Meter / Kunst / Schwarm / Bänder / Kugel) plus an `OLED Fortschritt` select, and keeps the older `Visualizer View` switch. The spectrum screens draw only live audio levels and stay blank when playback stops or no visualizer payload is received.

---

### 3. Where the data comes from

The [shairport-visualizer](https://github.com/PrtmPhlp/shairport-visualizer) light show on the Raspberry Pi feeds the display. It publishes the spectrum and, since 2026-12-28, also the title data and the converted cover. The separate `mediaplayer-mqtt-translator` service is gone, and so is the old analyzer script that lived in this repository.

| Topic | Payload |
|-------|---------|
| `iotstack/shairport/visualizer` | JSON with `bins[16]`, `rms`, `peak`, `rate`, `seq`, `ts`, plus the light show's fields used by the art modes; 20 per second |
| `<MQTT_TOPIC_BASE>/cover_mono` | 48x48 dots, 288 bytes, lowest bit first; `--` for no cover (retained) |
| `<MQTT_TOPIC_BASE>/title`, `artist`, `playing`, `core/astm`, `ssnc/prgr` | As sent by Shairport Sync (retained) |
| `<MQTT_TOPIC_BASE>/play_start`, `play_resume`, `play_end` | Events; the firmware ignores retained ones |

`MQTT_TOPIC_BASE` is `iotstack/shairport-extension` and has to match `VISUALIZER_DISPLAY_TOPIC` of the light show. The `seq` and `ts` fields help to spot dropped or delayed frames.

**Live latency test:**
```bash
python3 tools/visualizer_test_publisher.py \
  --host <MQTT_BROKER_IP> \
  --username <MQTT_USER> \
  --password <MQTT_PASS> \
  --switch-view \
  --mode pulse
```

The ESP debug log reports visualizer health every 5 seconds:

| Log | Meaning |
|-----|---------|
| `Viz diag: pkts=... drops=0 slow=0 maxgap=... rssi=...` | Frames are arriving regularly |
| `Viz gap: ...ms` | The ESP did not receive a visualizer frame for longer than 150ms |
| `Viz seq jump: ... lost=...` | MQTT frames were skipped before reaching the ESP |

In `pulse` mode the OLED should flash immediately for two frames and then go black again. If this test visibly trails for seconds, the delay is on the ESP/WiFi/MQTT/display side, not in the Shairport audio analyzer.

---

## Architecture

```mermaid
flowchart LR
    SP[Shairport Sync] -->|MQTT| LS[Light show<br/>shairport-visualizer]
    LS -->|"MQTT: title, cover, spectrum"| ESP[ESP32-C3<br/>OLED]
    HA[Home Assistant] <-->|"MQTT: view, on/off"| ESP
    SP -->|MQTT| RPI[Raspberry Pi<br/>SH1106 OLED]
```
