"""Drive the actual service against a private MQTT broker and loopback UDP sinks."""

import array
import io
import json
import math
import os
import socket
import subprocess
import threading
import time
import sys
import tempfile
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paho.mqtt.client as mqtt
from PIL import Image


class Panels(BaseHTTPRequestHandler):
    delayed = True
    failed = threading.Event()

    def reply(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    state = {"on": {"value": True}, "brightness": {"value": 55}, "colorMode": "effect"}
    effect = "Before playback"

    def do_GET(self):
        if self.delayed:
            self.failed.set()
            time.sleep(5.5)
            return
        if self.path.endswith("/panelLayout/layout"):
            hull = [{"panelId": index + 10, "x": index, "y": index % 2} for index in range(7)]
            sails = [{"panelId": 49, "x": 2, "y": 2}, {"panelId": 83, "x": 4, "y": 2}]
            controller = {"panelId": 0, "x": 5, "y": 0, "shapeType": 12}
            self.reply({"positionData": hull + sails + [controller]})
        else:
            self.reply({"state": self.state, "effects": {"select": self.effect}})

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path.endswith("/effects"):
            Panels.effect = body.get("select", "*ExtControl*")
        elif self.path.endswith("/state"):
            Panels.state.update(body)
        self.reply({})

    def log_message(self, fmt, *args):
        pass


def wait_for(predicate, timeout=10):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError("timed out waiting for expected state")


def receive_udp(sock):
    packets = []
    while True:
        try:
            packets.append(sock.recv(4096))
        except BlockingIOError:
            return packets


def signal(path, stop):
    while not path.exists():
        time.sleep(0.05)
    samples = array.array("i")
    for frame in range(1200):
        sample = int((math.sin(frame / 48000 * math.tau * 80) +
                      math.sin(frame / 48000 * math.tau * 200)) * 100_000_000)
        samples.extend((sample, sample))
    with path.open("wb", buffering=0) as fifo:
        while not stop.is_set():
            fifo.write(samples.tobytes())
            stop.wait(0.025)


def main():
    port = os.environ.get("TEST_MQTT_PORT", "18884")
    fifo = Path("test-audio.pcm")
    stop = threading.Event()
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.setblocking(False)
    speakers = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    speakers.bind(("127.0.0.1", 0))
    speakers.setblocking(False)
    wall = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    wall.bind(("127.0.0.1", 0))
    wall.setblocking(False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Panels)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
    seen = {}
    frames = []
    def on_message(client, userdata, message):
        if message.topic == "test-show/visualizer":
            frames.append(json.loads(message.payload))
        else:
            seen[message.topic] = message.payload

    client.on_message = on_message
    client.connect("127.0.0.1", int(port))
    client.subscribe("test-show/#")
    client.subscribe("test-show-extension/#")
    client.subscribe("homeassistant/#")
    client.loop_start()
    with ExitStack() as cleanup:
        cleanup.callback(client.loop_stop)
        cleanup.callback(client.disconnect)
        cleanup.callback(server.shutdown)
        cleanup.callback(server.server_close)
        cleanup.callback(udp.close)
        cleanup.callback(wall.close)
        cleanup.callback(speakers.close)
        cleanup.callback(lambda: fifo.unlink(missing_ok=True))
        profile_dir = cleanup.enter_context(tempfile.TemporaryDirectory())
        with open("test-visualizer.log", "w") as log:
            process = subprocess.Popen(
                [sys.executable, "-B", str(Path(__file__).with_name("shairport-visualizer.py")), "--config", "nonexistent.cfg",
                 "--fifo", str(fifo.resolve()), "--mqtt-host", "127.0.0.1", "--mqtt-port", port,
                 "--mqtt-topic", "test-show", "--fps", "40", "--mqtt-fps", "20",
                 "--wled-ip", "127.0.0.1", "--wled-port", str(udp.getsockname()[1]),
                 "--wled-led-count", "90", "--nanoleaf-ip", "127.0.0.1",
                 "--nanoleaf-token", "test-token", "--nanoleaf-fps", "12",
                 "--nanoleaf-rest-port", str(server.server_port),
                 "--nanoleaf-udp-port", str(wall.getsockname()[1])],
                stdout=log, stderr=subprocess.STDOUT, env=dict(os.environ, ROOM_PROFILE_DIR=profile_dir, ROOM_YOUTUBE="0",
                    ROOM_SPEAKER_IP="127.0.0.1", ROOM_SPEAKER_PORT=str(speakers.getsockname()[1])),
            )
        def stop_process():
            process.terminate()
            process.wait(timeout=5)
        cleanup.callback(stop_process)
        writer = threading.Thread(target=signal, args=(fifo, stop), daemon=True)
        writer.start()
        cleanup.callback(writer.join, 1)
        cleanup.callback(stop.set)
        assert Panels.failed.wait(3)
        wait_for(lambda: len(frames) >= 20)
        assert any(frame["rms"] > 2 and len(frame["bins"]) == 16 for frame in frames)
        assert any(len(packet) == 280 for packet in receive_udp(udp))
        packet = receive_udp(speakers)[-1]
        assert len(packet) == 607 and packet[-3:] == bytes(3)
        assert int.from_bytes(packet[8:10], "big") == 597
        assert not receive_udp(wall)
        assert seen.get("test-show/room/listen/state") == b"ON"
        assert "homeassistant/switch/shairport_room_listen/config" in seen
        assert "homeassistant/select/shairport_room_version/config" in seen
        config = json.loads(seen["homeassistant/select/shairport_room_version/config"])
        assert config["options"] == ["Original", "Live", "Automatisch"]
        assert "homeassistant/sensor/shairport_room_usage/config" in seen
        assert "homeassistant/sensor/shairport_room_today/config" in seen
        for mode in config["options"]:
            client.publish("test-show/room/version/set", mode)
            wait_for(lambda: seen.get("test-show/room/version/state") == mode.encode())
        print("All three director versions acknowledged")
        before = len(frames)

        image = io.BytesIO()
        Image.new("RGB", (48, 48), "red").save(image, "PNG")
        client.publish("test-show/cover", image.getvalue())
        time.sleep(2)
        packets = receive_udp(udp)
        assert packets
        # The cover's red should dominate the rendered frame.
        last = packets[-1][10:]
        assert sum(last[0::3]) > sum(last[2::3])
        assert len(frames) - before >= 30
        assert len(seen["test-show-extension/cover_mono"]) == 48*48//8
        client.publish("test-show/title", "Song", retain=True)
        wait_for(lambda: seen.get("test-show-extension/title") == b"Song")
        print("Title and cover reached the OLED display")
        print("MQTT and WLED kept running while Nanoleaf timed out")

        Panels.delayed = False
        wall_packets = wait_for(lambda: receive_udp(wall), timeout=12)
        assert wall_packets[-1][:2] == b"\0\x09"
        assert Panels.effect == "*ExtControl*"
        assert Panels.state["brightness"]["value"] == 100
        Panels.state["brightness"] = {"value": 40}      # a scene dims the panels during the show
        for value, ceiling in (("1", 3), ("0", 0), ("100", 255)):
            client.publish("test-show/room/brightness/set", value)
            wait_for(lambda: seen.get("test-show/room/brightness/state") == value.encode())
            time.sleep(0.3)
            receive_udp(wall)
            receive_udp(udp)
            receive_udp(speakers)
            time.sleep(0.4)
            panels = [max(packet[i:i+3]) for packet in receive_udp(wall) for i in range(4, len(packet), 8)]
            rack = [max(packet[10:]) for packet in receive_udp(udp)]
            boxes = [max(packet[10:]) for packet in receive_udp(speakers)]
            for levels in (panels, rack, boxes):
                assert levels and max(levels) <= ceiling
                if value == "100":
                    assert max(levels) > 3
        print("Room slider verified on all three UDP outputs at 1%, 0% and 100%")
        wait_for(lambda: Panels.state["brightness"]["value"] == 100, timeout=14)
        print("Nanoleaf follows the room slider only, even after a scene dimmed it")
        client.publish("test-show/room/listen/set", "OFF")
        wait_for(lambda: seen.get("test-show/room/listen/state") == b"OFF")
        wait_for(lambda: Panels.effect == "Before playback")
        wait_for(lambda: Panels.state["brightness"]["value"] == 55)
        time.sleep(0.2)
        receive_udp(udp)
        receive_udp(speakers)
        time.sleep(0.2)
        assert not receive_udp(udp)
        assert not receive_udp(speakers)
        assert frames[-1]["rms"] > 2
        print("Nanoleaf recovered and the native effect was restored when Listening Session stopped")


if __name__ == "__main__":
    main()
