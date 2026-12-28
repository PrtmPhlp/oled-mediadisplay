# OLED display

![The display on the amplifier](display.jpg)

Arduino firmware for an ESP32-C3 with a 128x64 SSD1309 OLED. Shows title, artist and cover, or moves to the music. All data comes from the light show via MQTT.

## Setup

1. Copy `credentials.example.h` to `credentials.h` and fill in WiFi and MQTT details
2. Install the libraries U8g2, PubSubClient and ElegantOTA
3. Open `display.ino` in the Arduino IDE and flash it. Later updates work over WiFi at `http://<display>/update` (no password, so keep it in your home network)

| Pin (ESP32-C3 super mini) | Function |
|-----|----------|
| GPIO 8 | I2C SDA |
| GPIO 9 | I2C SCL |

An MPU-6050 on the same pins is optional and reports knocks to Home Assistant.

## Modes

| Mode | Screen |
|------|--------|
| `MEDIA` | Cover, artist, title, progress |
| `VISUALIZER` | Spectrum |
| `AUTO` | `MEDIA` for 8 seconds on every new track and while paused, otherwise `VISUALIZER` |
| `METER` | Peak meter needle |
| `ART` | Flight through stars |
| `SWARM` | Three swarms of dots |
| `RIBBONS` | Three ribbons for bass, mids and treble |
| `ORB` | A turning ball of dots |

The display turns off 2 minutes after the music stops.

## MQTT

`MQTT_TOPIC_BASE` is `iotstack/shairport-extension` and has to match `VISUALIZER_DISPLAY_TOPIC` of the light show. Mode and progress bar also show up in Home Assistant through MQTT discovery.

| Topic | Payload |
|-------|---------|
| `<MQTT_TOPIC_BASE>/view/set` | One of the modes above |
| `<MQTT_TOPIC_BASE>/progress_style/set` | `Linie` (line) / `Zeit` (time) |
| `<MQTT_TOPIC_BASE>/status` | `online` / `offline` |
| `<MQTT_TOPIC_BASE>/info` | JSON with firmware, IP, signal and uptime |
| `<MQTT_TOPIC_BASE>/title`, `artist`, `playing`, ... | Track data from the light show |
| `<MQTT_TOPIC_BASE>/cover_mono` | Cover as 48x48 dots, 288 bytes, `--` for none |
| `iotstack/shairport/visualizer` | JSON with `bins[16]`, `rms`, `peak` and more, 20 per second |

## Latency test

Stop the light show first. The display should flash once per second, without trailing behind:

```bash
python3 latency_test.py --host <MQTT_BROKER_IP> --username <USER> --password <PASS> --switch-view
```
