#!/usr/bin/env python3
"""Opt-in GUI smoke test. Needs Xvfb, python-xlib and Pillow; never uses the real display."""

import argparse
import io
import json
import os
import select
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from PIL import Image, ImageDraw
from Xlib import XK, X, display
from Xlib.ext import xtest

parser = argparse.ArgumentParser(description="Check the native desktop pet/card/sidebar in an isolated virtual display")
parser.add_argument("--binary", type=Path, required=True)
parser.add_argument("--xvfb", default="Xvfb")
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
binary = args.binary.resolve()
out = args.output.resolve()
out.mkdir(parents=True, exist_ok=True)
picture = Image.new("RGB", (320, 160), "#dbeafe")
draw = ImageDraw.Draw(picture)
draw.rectangle((20, 40, 95, 140), fill="#2563eb")
draw.rectangle((120, 70, 195, 140), fill="#10b981")
draw.rectangle((220, 15, 295, 140), fill="#f59e0b")
encoded = io.BytesIO()
picture.save(encoded, format="PNG")
image = encoded.getvalue()
preview_requests = []
turns = []


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path.endswith("/api/desktop/config"):
            data = {"title": "ATSU test", "hotkey": "Ctrl+Shift+Space", "pets": True, "voice": {"enabled": False}}
        elif self.path.endswith("/api/config"):
            data = {"features": {"web": {}}}
        elif self.path.endswith("/api/pets"):
            data = {
                "selected": "rabbit",
                "enabled": True,
                "pets": [{"id": "rabbit", "name": "Rabbit", "unlocked": True}],
            }
        elif "/api/desktop/blobs/" in self.path:
            preview_requests.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.end_headers()
            self.wfile.write(image)
            return
        else:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))))
        text = body["messages"][-1]["content"]
        turns.append(text)
        reply = (
            "The lights are off."
            if text == "short"
            else "# Your trip\n\n| Day | Plan |\n| --- | --- |\n| 1 | Explore Kyoto |\n"
            "| 2 | Train to Nara |\n\nHere is the chart you asked for."
        )
        events = [
            {"type": "TEXT_MESSAGE_START", "messageId": "reply", "role": "assistant"},
            {"type": "TEXT_MESSAGE_CONTENT", "messageId": "reply", "delta": reply},
        ]
        if text != "short":
            events.append(
                {
                    "type": "CUSTOM",
                    "name": "ragbits.artifact",
                    "value": {
                        "id": "artifact",
                        "name": "travel-chart.png",
                        "mimeType": "image/png",
                        "url": "/blobs/" + "a" * 64,
                    },
                }
            )
        events.append({"type": "RUN_FINISHED", "threadId": body["threadId"], "runId": body["runId"]})
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
            self.wfile.flush()


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory(prefix="ragbits-gui-") as temp:
    temp = Path(temp)
    config = temp / "config.toml"
    config.write_text(f'server = "http://127.0.0.1:{server.server_port}"\nvoice = false\nhotkey = "Ctrl+Shift+Space"\n')
    xvfb = subprocess.Popen(
        [args.xvfb, "-displayfd", "1", "-screen", "0", "1280x900x24", "-nolisten", "tcp", "-ac"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    app = None
    try:
        assert select.select([xvfb.stdout], [], [], 5)[0], "Xvfb did not start"
        number = xvfb.stdout.readline().strip()
        assert number, xvfb.stderr.read()
        d = display.Display(":" + number)
        root = d.screen().root
        base_env = {key: value for key, value in os.environ.items() if key not in ("SWAYSOCK", "WAYLAND_DISPLAY")}
        env = dict(
            base_env,
            DISPLAY=":" + number,
            XDG_CONFIG_HOME=str(temp / "config"),
            XDG_DATA_HOME=str(temp / "data"),
            LIBGL_ALWAYS_SOFTWARE="true",
        )
        log = (out / "app.log").open("w")
        app = subprocess.Popen([str(binary), "--config", str(config)], env=env, stdout=log, stderr=log)

        def window():
            for child in root.query_tree().children:
                try:
                    if child.get_wm_name() in ("ragbits desktop", "ragbits-desktop"):
                        return child
                except Exception:
                    pass
            return None

        def wait_for(check, label):
            end = time.monotonic() + 8
            while time.monotonic() < end:
                if app.poll() is not None:
                    raise AssertionError(f"app exited {app.returncode}: " + (out / "app.log").read_text())
                value = check()
                if value:
                    return value
                time.sleep(0.05)
            if window():
                capture("failure")
            raise AssertionError(
                label
                + "; focus="
                + repr(d.get_input_focus())
                + "; sent turns="
                + repr(turns)
                + "; "
                + (out / "app.log").read_text()
            )

        win = wait_for(window, "No app window")

        def geometry():
            g = win.get_geometry()
            return g.width, g.height

        def capture(name):
            g = win.get_geometry()
            raw = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
            Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX").save(out / (name + ".png"))

        def key(name):
            return d.keysym_to_keycode(XK.string_to_keysym(name))

        def press(name, down=True):
            xtest.fake_input(d, X.KeyPress if down else X.KeyRelease, detail=key(name))
            d.sync()

        def tap(name):
            press(name)
            press(name, False)
            time.sleep(0.04)

        wait_for(lambda: geometry() == (96, 96), "Pet did not settle in its compact window")
        capture("pet")
        for name in ("Control_L", "Shift_L", "space"):
            press(name)
        time.sleep(0.08)  # A real tap, rather than a zero-duration synthetic key pulse.
        for name in ("space", "Shift_L", "Control_L"):
            press(name, False)
        wait_for(lambda: geometry()[0] == 380 and 170 <= geometry()[1] <= 300, "Hotkey did not open card")
        time.sleep(0.2)
        # Xvfb has no window manager to honor _NET_ACTIVE_WINDOW. Supply OS focus
        # only if needed; taking focus away from an already active app would clear
        # its text selection and would not simulate the user's hotkey action.
        if d.get_input_focus().focus != win:
            win.set_input_focus(X.RevertToParent, X.CurrentTime)
            d.sync()
        time.sleep(0.15)
        for char in "short":
            tap(char)
        tap("Return")
        wait_for(lambda: turns == ["short"], "First message was not sent")
        time.sleep(0.6)
        assert geometry()[0] == 380 and 170 <= geometry()[1] <= 300
        capture("short-reply")
        for char in "chart":
            tap(char)
        tap("Return")
        wait_for(lambda: turns == ["short", "chart"], "Input lost focus after the first reply")
        wait_for(lambda: geometry()[1] > 600, "Rich reply did not open the sidebar")
        wait_for(lambda: preview_requests, "Image did not load from authenticated artifact endpoint")
        time.sleep(0.5)
        capture("rich-sidebar")
        tap("Escape")
        wait_for(lambda: geometry() == (96, 96), "Escape did not collapse to pet")
        print("GUI smoke passed: pet -> short reply card -> sidebar with image -> pet")
        print(out)
    finally:
        if app:
            app.terminate()
            app.wait(timeout=5)
        xvfb.terminate()
        xvfb.wait(timeout=5)
        server.shutdown()
