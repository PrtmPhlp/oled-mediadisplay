# OLED Media Display

![OLED Media Display](images/cover.jpeg)

Display media player metadata (artist, title, cover art) from Shairport Sync via MQTT on 128x64px OLED displays.

## Features

- Shows artist and title
- Displays cover art in 48x48px monochrome
- Auto-scrolling for long titles (Python version)
- Starfield animation when idle (Python version)
- Auto-sleep after 5 minutes inactivity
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
| `<MQTT_TOPIC_BASE>/view/set` | `VISUALIZER` / `MEDIA` | Switch between visualizer and media cover view |
| `iotstack/shairport/view/set` | `VISUALIZER` / `MEDIA` | Alternative view control topic |
| `<MQTT_TOPIC_BASE>/view/state` | `VISUALIZER` / `MEDIA` | Retained current view state |
| `iotstack/shairport/visualizer` | JSON with `bins[16]`, `rms`, `peak`, `rate` | Visualizer input stream |

The firmware publishes Home Assistant MQTT discovery for a `Visualizer View` switch. The visualizer view draws only live audio levels and stays blank when playback stops or no visualizer payload is received.

---

### 3. Shairport Audio Visualizer (`shairport-visualizer`)

Publishes 16 absolute audio bands from the Shairport ALSA FIFO to MQTT. The visualizer uses a silence gate and publishes a zero frame when the FIFO closes, so the ESP can blank the OLED immediately instead of animating stale values.

**Install on the Raspberry Pi:**
```bash
sudo install -m 755 shairport-visualizer /usr/local/bin/shairport-visualizer
sudo systemctl restart shairport-visualizer
```

**Output topic:**
| Topic | Payload |
|-------|---------|
| `iotstack/shairport/visualizer` | JSON with `bins[16]`, `rms`, `peak`, `rate`, `seq`, `ts` |

The `seq` and `ts` fields are diagnostic fields for spotting dropped or delayed MQTT frames.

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

### 4. MQTT Cover Translator (`esp32-c3/mqtt_cover_translator.py`)

Converts Shairport cover images to 48x48 monochrome bitmaps for the ESP32 display and repeats all incoming traffic with retain=True flag.

**Run as service:**
```bash
sudo cp esp32-c3/mediaplayer-mqtt-translator.service /etc/systemd/system/
sudo systemctl enable --now mediaplayer-mqtt-translator
```

**Environment Variables:**
| Variable | Default | Description |
|----------|---------|-------------|
| `MQTT_TOPIC_IN` | `iotstack/shairport/#` | Source topic (Shairport) |
| `MQTT_TOPIC_OUT` | `iotstack/shairport-extension` | Output topic for ESP32 |

## Architecture

```mermaid
flowchart LR
    SP[Shairport Sync] -->|MQTT| CT[Cover Translator<br/>Python]
    CT -->|MQTT| ESP[ESP32-C3<br/>OLED]
    SP -->|MQTT| RPI[Raspberry Pi<br/>OLED]
```
