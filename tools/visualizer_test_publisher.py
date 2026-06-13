#!/usr/bin/env python3
"""Publish deterministic visualizer frames for ESP live-latency tests."""

import argparse
import json
import os
import time

import paho.mqtt.client as mqtt


def make_client(args):
    try:
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id=args.client_id)
    except AttributeError:
        client = mqtt.Client(client_id=args.client_id)

    if args.username:
        client.username_pw_set(args.username, args.password or None)

    client.connect(args.host, args.port, keepalive=30)
    client.loop_start()
    return client


def full_bins(count):
    return [63] * count


def zero_bins(count):
    return [0] * count


def pulse_bins(args, frame_index):
    cycle_frames = max(1, int(round(args.period * args.fps)))
    on_frames = max(1, args.pulse_frames)
    return full_bins(args.bands) if frame_index % cycle_frames < on_frames else zero_bins(args.bands)


def square_bins(args, frame_index):
    cycle_frames = max(1, int(round(args.period * args.fps)))
    return full_bins(args.bands) if (frame_index // cycle_frames) % 2 else zero_bins(args.bands)


def chase_bins(args, frame_index):
    bins = zero_bins(args.bands)
    index = frame_index % args.bands
    bins[index] = 63
    if index > 0:
        bins[index - 1] = 28
    if index + 1 < args.bands:
        bins[index + 1] = 42
    return bins


def pattern_bins(args, frame_index):
    if args.mode == "pulse":
        return pulse_bins(args, frame_index)
    if args.mode == "square":
        return square_bins(args, frame_index)
    if args.mode == "chase":
        return chase_bins(args, frame_index)
    raise ValueError(f"unknown mode: {args.mode}")


def publish(client, topic, payload, qos):
    result = client.publish(topic, json.dumps(payload, separators=(",", ":")), qos=qos, retain=False)
    if qos > 0:
        result.wait_for_publish(timeout=2)


def run(args):
    client = make_client(args)

    if args.switch_view:
        client.publish(args.view_topic, args.view_payload, retain=False)
        time.sleep(0.2)

    frame_period = 1.0 / args.fps
    started = time.monotonic()
    next_frame = started
    seq = 0
    previous_active = None

    print(f"Publishing {args.mode} test to {args.topic} at {args.fps} FPS")
    print("Watch the ESP OLED and the ESP debug log at the same time. Ctrl+C stops the test.")

    try:
        while args.duration <= 0 or (time.monotonic() - started) < args.duration:
            now = time.monotonic()
            if now < next_frame:
                time.sleep(next_frame - now)
                continue

            bins = pattern_bins(args, seq)
            peak = max(bins)
            payload = {
                "rms": 42 if peak else 0,
                "peak": peak,
                "bins": bins,
                "rate": args.fps,
                "seq": seq,
                "ts": time.time(),
            }
            publish(client, args.topic, payload, args.qos)

            active = peak > 0
            if active != previous_active:
                label = "ON " if active else "OFF"
                print(f"{label} seq={seq} t={time.monotonic() - started:.3f}s")
                previous_active = active

            seq += 1
            next_frame += frame_period
    except KeyboardInterrupt:
        pass
    finally:
        seq += 1
        publish(
            client,
            args.topic,
            {
                "rms": 0,
                "peak": 0,
                "bins": zero_bins(args.bands),
                "rate": args.fps,
                "seq": seq,
                "ts": time.time(),
            },
            args.qos,
        )
        client.loop_stop()
        client.disconnect()


def main():
    parser = argparse.ArgumentParser(description="Publish deterministic MQTT visualizer test frames.")
    parser.add_argument("--host", default=os.getenv("MQTT_BROKER", os.getenv("MQTT_HOST", "localhost")))
    parser.add_argument("--port", type=int, default=int(os.getenv("MQTT_PORT", "1883")))
    parser.add_argument("--username", default=os.getenv("MQTT_USER", ""))
    parser.add_argument("--password", default=os.getenv("MQTT_PASS", ""))
    parser.add_argument("--topic", default=os.getenv("MQTT_VISUALIZER_TOPIC", "iotstack/shairport/visualizer"))
    parser.add_argument("--mode", choices=("pulse", "square", "chase"), default="pulse")
    parser.add_argument("--fps", type=int, default=25)
    parser.add_argument("--bands", type=int, default=16)
    parser.add_argument("--duration", type=float, default=30.0, help="seconds; 0 means run until Ctrl+C")
    parser.add_argument("--period", type=float, default=1.0, help="pulse/square period in seconds")
    parser.add_argument("--pulse-frames", type=int, default=2, help="number of full-height frames per pulse")
    parser.add_argument("--qos", type=int, choices=(0, 1), default=0)
    parser.add_argument("--client-id", default="visualizer-live-test")
    parser.add_argument("--switch-view", action="store_true")
    parser.add_argument("--view-topic", default=os.getenv("MQTT_VIEW_TOPIC", "iotstack/shairport-extension/view/set"))
    parser.add_argument("--view-payload", default="VISUALIZER")
    args = parser.parse_args()
    run(args)


if __name__ == "__main__":
    main()
