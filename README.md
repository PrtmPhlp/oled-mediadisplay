# AirPlay light show

![The light show in a drawn room](show.webp)

*Simulation: the lights are computed by the real show code, the room is drawn.*

Lights up a room to AirPlay music: an LED rack, two speakers, nine Nanoleaf triangles and a small OLED display. Runs on a Raspberry Pi 4 next to Shairport Sync.

![Title and cover on the amplifier](display/display.jpg)

## Features

- Follows the beat, with separate kick, snare and hi-hat
- Hears the music about 0.2 seconds before the speakers play it, so light and sound match
- Takes two colors from the album cover
- Remembers songs and knows where the chorus is
- Hand-written shows for favorite songs ([`scores.py`](scores.py))
- Shows title, cover and visualizer on an OLED display ([`display/`](display/))
- Brightness, strobes and modes in Home Assistant
- Listening diary with a small statistics page

## How it works

```mermaid
flowchart LR
    phone[iPhone / Mac] -->|AirPlay| sync[Shairport Sync]
    sync -->|sound| tap[ALSA tap] --> dac[DAC, amplifier]
    tap -->|copy, 0.2 s early| show[Light show]
    sync -->|"MQTT: title, cover"| show
    db[(Song profiles)] <--> show
    show -->|DDP| wled[WLED: rack, speakers]
    show -->|UDP| leaf[Nanoleaf]
    show -->|"MQTT: title, cover, spectrum"| oled[OLED display]
    ha[Home Assistant] <-->|MQTT| show
```

| File | Job |
|---|---|
| [`shairport-visualizer.py`](shairport-visualizer.py) | The service: audio in, analysis, outputs |
| [`room_show.py`](room_show.py) | Beat clock, room picture, colors, MQTT |
| [`music_director.py`](music_director.py) | Follows the song and decides what happens |
| [`music_profile.py`](music_profile.py) | Song profiles and choruses |
| [`stats.py`](stats.py), [`show_journal.py`](show_journal.py) | Listening diary |
| [`pcm_tap.c`](pcm_tap.c), [`asound.conf`](asound.conf) | Hearing the music early |
| [`display/`](display/) | Firmware for the OLED display (ESP32-C3) |

## Setup

The LED layout is made for my room and lives in `room_show.py`. For another room you have to change it there.

You need a Raspberry Pi 4 with a sound card, [Shairport Sync](https://github.com/mikebrady/shairport-sync) with MQTT and metadata support, an MQTT broker, and WLED or Nanoleaf Shapes.

1. In `/etc/shairport-sync.conf`, set `output_device = "shairportviz"`. In the `mqtt` block, enter your broker, set `topic` to `"iotstack/shairport"` and set `enabled`, `publish_raw`, `publish_parsed`, `publish_cover` and `publish_retain` to `"yes"`.
2. Install libraries and ALSA tap on the Pi. Change the sound card in `asound.conf` (`sndrpihifiberry`) to yours. paho-mqtt has to be version 2.

   ```bash
   sudo apt install gcc libasound2-dev python3-numpy python3-pil python3-paho-mqtt
   echo snd-aloop | sudo tee /etc/modules-load.d/snd-aloop.conf && sudo modprobe snd-aloop
   gcc -O2 -fPIC -DPIC -shared -o libasound_module_pcm_tap.so pcm_tap.c -lasound
   sudo install -m 0644 libasound_module_pcm_tap.so /usr/local/lib/
   sudo install -m 0644 asound.conf /etc/asound.conf
   ```

3. Copy `shairport-visualizer.default.example` to `/etc/default/shairport-visualizer` and enter your lights.
4. Copy `shairport-visualizer.service` to `/etc/systemd/system/` and run `sudo systemctl enable shairport-visualizer`. The services run as user `dietpi`, change `User=` if needed.
5. On your computer, copy `.env.example` to `.env`, enter the Pi and run `bash deploy.sh`.

The display is optional, see [`display/README.md`](display/README.md).

**Strobes:** Drops can trigger one beat of flashes, ten per second. This can cause seizures in people with photosensitive epilepsy. Turn it off in Home Assistant or with `ROOM_STROBES=0`.

**YouTube:** With `ROOM_YOUTUBE=1` the show looks up unknown songs with yt-dlp, analyzes them once and deletes the audio. Off by default, because it may violate YouTube's terms.

## Tests

Needs Mosquitto, but no lights:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python run_tests.py
.venv/bin/python render_preview.py    # simulated room for the browser: vorschau.html
```

## More (in German)

[Operation and settings](BETRIEB.md) · [Song profiles and diary](MUSIKREGIE.md) · [How the light follows the music](ALGORITHMUS.md)

## License

[MIT](LICENSE)
