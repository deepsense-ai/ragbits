#!/usr/bin/env python3
"""Opt-in placement check on an isolated Sway/XWayland display; never uses the real desktop."""

import argparse
import base64
import io
import json
import os
import queue
import select
import shlex
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

parser = argparse.ArgumentParser(description="Check desktop placement in a private headless Sway compositor")
parser.add_argument("--binary", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
parser.add_argument(
    "--tools",
    action="store_true",
    help="Also approve a command and screenshot in this private display (needs python-xlib and Pillow)",
)
parser.add_argument("--input-helper", type=Path, help="Compiled bin/desktop_test_input.c (needed with --tools)")
args = parser.parse_args()
if args.tools and not args.input_helper:
    parser.error("--tools needs --input-helper; build bin/desktop_test_input.c first")
args.output.mkdir(parents=True, exist_ok=True)
requests = queue.Queue()
results = {}
turn_done = threading.Event()
turn_started = threading.Event()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path == "/api/desktop/sessions/smoke/request":
            data = requests.get(timeout=30)
        elif self.path == "/api/desktop/config":
            data = {"title": "ATSU test", "hotkey": "Ctrl+Shift+Space", "pets": True, "voice": {"enabled": False}}
        elif self.path == "/api/pets":
            data = {"selected": "rabbit", "enabled": True, "pets": []}
        else:
            data = {}
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", "0"))))
        if "/results/" in self.path:
            results[self.path.rsplit("/", 1)[1]] = body["result"]
            self.send_response(200)
            self.end_headers()
            return
        assert self.path == "/api/desktop/agui"
        assert set(body["forwardedProps"]["desktop_capabilities"]) == {"run_command", "screenshot"}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        self.wfile.write(b'data: {"type":"CUSTOM","name":"ragbits.desktop_session","value":{"id":"smoke"}}\n\n')
        self.wfile.flush()
        turn_started.set()
        assert turn_done.wait(45), "Device tool GUI check timed out"
        event = {"type": "RUN_FINISHED", "threadId": body["threadId"], "runId": body["runId"]}
        self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
        self.wfile.flush()


server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=server.serve_forever, daemon=True).start()
with tempfile.TemporaryDirectory(prefix="ragbits-sway-") as path:
    path = Path(path)
    path.chmod(0o700)
    conf = path / "sway.conf"
    conf.write_text("xwayland enable\noutput HEADLESS-1 mode 1280x900\ndefault_border none\nfocus_follows_mouse no\n")
    appconf = path / "app.toml"
    appconf.write_text(
        f'server="http://127.0.0.1:{server.server_port}"\nvoice=false\nlocal_tools={str(args.tools).lower()}\n'
    )
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "SWAYSOCK")}
    env.update(
        XDG_RUNTIME_DIR=str(path),
        WLR_BACKENDS="headless",
        WLR_RENDERER="pixman",
        WLR_LIBINPUT_NO_DEVICES="1",
        LIBGL_ALWAYS_SOFTWARE="true",
    )
    log = (path / "sway.log").open("w")
    sway = subprocess.Popen(["sway", "-c", str(conf), "--unsupported-gpu"], env=env, stdout=log, stderr=log)
    input_helper = None
    try:
        deadline = time.monotonic() + 8
        while not list(path.glob("sway-ipc*.sock")) and time.monotonic() < deadline:
            if sway.poll() is not None:
                raise AssertionError((path / "sway.log").read_text()[-3000:])
            time.sleep(0.05)
        sock = next(path.glob("sway-ipc*.sock"))

        def ipc(kind, command=None):
            args = ["swaymsg", "-s", str(sock), "-t", kind, "-r"]
            if command:
                args.append(command)
            return json.loads(subprocess.check_output(args, env=env, timeout=3))

        binary = args.binary.resolve()
        launch = shlex.join(
            [
                "env",
                "XDG_CONFIG_HOME=" + str(path / "config"),
                "XDG_DATA_HOME=" + str(path / "data"),
                str(binary),
                "--config",
                str(appconf),
            ]
        )
        launch += " > " + shlex.quote(str(args.output.resolve() / "app.log")) + " 2>&1"
        command = "exec --no-startup-id " + launch
        assert ipc("command", command)[0]["success"]
        if args.tools:
            probe = 'printf %s "$DISPLAY" > ' + shlex.quote(str(path / "display"))
            assert ipc("command", "exec --no-startup-id " + shlex.join(["sh", "-c", probe]))[0]["success"]

        def find(node, floating=False):
            if node.get("name") in ("ragbits desktop", "ragbits-desktop"):
                return node, floating
            for child in node.get("nodes", []):
                result = find(child, floating)
                if result:
                    return result
            for child in node.get("floating_nodes", []):
                result = find(child, True)
                if result:
                    return result

        result = None
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            result = find(ipc("get_tree"))
            if (
                result
                and result[0]["rect"]["width"] == 96
                and result[0]["rect"]["x"] >= 1100
                and result[0]["rect"]["y"] >= 700
            ):
                break
            time.sleep(0.1)

        if not result:
            print(json.dumps(ipc("get_tree"))[-3000:])
            print((path / "sway.log").read_text()[-3000:])
        assert result, "No native desktop window under Sway"
        node, floating = result
        result_data = {"floating": floating, "rect": node["rect"], "properties": node.get("window_properties")}
        (args.output / "placement.json").write_text(json.dumps(result_data, indent=2) + "\n")
        print(json.dumps(result_data, indent=2))
        print((args.output / "app.log").read_text()[-3000:])
        assert floating, "Pet was tiled instead of floating"
        assert node["rect"]["width"] == 96 and node["rect"]["height"] == 96
        assert node["rect"]["x"] >= 1100 and node["rect"]["y"] >= 700, "Pet was not placed in the corner"
        if args.tools:
            from PIL import Image
            from Xlib import XK, X, Xatom, display
            from Xlib.ext import xtest

            d = display.Display((path / "display").read_text())
            win = d.create_resource_object("window", node["window"])
            # Never send input to an inherited display or a coincidentally reused
            # X11 window ID. It must belong to this private Sway's app process.
            pid = int(win.get_full_property(d.intern_atom("_NET_WM_PID"), Xatom.CARDINAL).value[0])
            assert pid == node["pid"], "X11 display does not belong to the private app"
            assert (d.screen().width_in_pixels, d.screen().height_in_pixels) == (1280, 900)
            wayland_socket = next(p for p in path.glob("wayland-*") if p.is_socket())
            input_helper = subprocess.Popen(
                [str(args.input_helper.resolve()), str(wayland_socket)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            )
            assert select.select([input_helper.stdout], [], [], 5)[0], "Virtual pointer did not start"
            assert input_helper.stdout.readline().strip() == "ready", "No private virtual pointer"

            def wait_for(check, label):
                deadline = time.monotonic() + 8
                while time.monotonic() < deadline:
                    value = check()
                    if value:
                        return value
                    time.sleep(0.05)
                capture("failure")
                raise AssertionError(label + "; received=" + repr(list(results)))

            def capture(name):
                g = win.get_geometry()
                raw = win.get_image(0, 0, g.width, g.height, X.ZPixmap, 0xFFFFFFFF)
                Image.frombytes("RGB", (g.width, g.height), raw.data, "raw", "BGRX").save(args.output / (name + ".png"))

            def click(x, y):
                rect = find(ipc("get_tree"))[0]["rect"]
                for state in (2, 1, 0):
                    input_helper.stdin.write(f"{rect['x'] + x} {rect['y'] + y} {state}\n")
                    input_helper.stdin.flush()
                    assert select.select([input_helper.stdout], [], [], 3)[0], "Virtual pointer stopped"
                    assert input_helper.stdout.readline().strip() == "ok"
                    time.sleep(0.08)

            time.sleep(0.3)  # Allow XWayland to receive the committed move.
            assert ipc("command", f"[con_id={node['id']}] focus")[0]["success"]
            click(48, 48)
            wait_for(lambda: win.get_geometry().width == 380, "Pet click did not open composer")
            time.sleep(0.3)
            win.set_input_focus(X.RevertToParent, X.CurrentTime)
            d.sync()
            time.sleep(0.2)
            for name in (*"tools", "Return"):
                code = d.keysym_to_keycode(XK.string_to_keysym(name))
                for kind in (X.KeyPress, X.KeyRelease):
                    xtest.fake_input(d, kind, detail=code)
                    d.sync()
                time.sleep(0.04)
            wait_for(turn_started.is_set, "No desktop turn")
            marker = path / "declined-marker"
            for identifier, name, arguments in (
                ("command", "run_command", {"command": "printf ragbits-device-ok", "cwd": str(path)}),
                ("screenshot", "screenshot", {}),
                (
                    "declined",
                    "run_command",
                    {"command": "touch declined-marker\n" + "# command preview\n" * 30, "cwd": str(path)},
                ),
            ):
                requests.put({"id": identifier, "name": name, "arguments": arguments})
                time.sleep(0.5)
                assert identifier not in results, "Device action ran without approval"
                capture(identifier + "-approval")
                # This opt-in GUI check uses the fixed-size decision dialog in
                # the private 1280x900 display. The working-folder row makes
                # the first request taller than the following two requests.
                offset = {"screenshot": 24, "command": 42, "declined": 98}[identifier]
                click(185 if identifier == "declined" else 118, win.get_geometry().height // 2 + offset)
                wait_for(lambda: identifier in results, "Approval did not return a result for " + identifier)
            assert results["command"]["stdout"] == "ragbits-device-ok" and results["command"]["exit_code"] == 0
            shot = results["screenshot"]
            assert shot["media_type"] == "image/png", shot
            image = Image.open(io.BytesIO(base64.b64decode(shot["image_base64"])))
            assert image.size == (1280, 900), image.size
            image.save(args.output / "device-screenshot.png")
            assert "declined" in results["declined"]["error"] and not marker.exists()
            turn_done.set()
            requests.put({})
            print("Device tools passed: approved command, private-screen PNG, declined command did not run")
    finally:
        if input_helper:
            input_helper.stdin.close()
            input_helper.wait(timeout=3)
        sway.terminate()
        sway.wait(timeout=5)
        server.shutdown()
