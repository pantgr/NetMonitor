"""NetMonitor — Pantelis home network dashboard.

Single-file Flask app: reads hosts.json, ping/TCP checks σε background thread,
serves dashboard στο http://127.0.0.1:5005, auto-opens browser on launch.
"""
import json
import os
import random
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from flask import Flask, jsonify, render_template, send_from_directory


def resource_path(rel: str) -> Path:
    """Resolve resource path both in dev and PyInstaller bundle."""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / rel
    return Path(__file__).parent / rel


def writable_path(rel: str) -> Path:
    """Resolve hosts.json next to the .exe (or script), so the user can edit it."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent / rel
    return Path(__file__).parent / rel


HOSTS_FILE = writable_path("hosts.json")
BUNDLED_HOSTS = resource_path("hosts.example.json")
CHECK_INTERVAL = 60          # seconds between full sweeps
MAX_PARALLEL_CHECKS = 4      # cap concurrent host checks (was unlimited)
HOST_JITTER_MS = (50, 300)   # random delay per host before its check starts
PORT = 5005

app = Flask(
    __name__,
    template_folder=str(resource_path("templates")),
    static_folder=str(resource_path("static")),
)

state_lock = threading.Lock()
state = {
    "groups": [],
    "last_check": None,
    "checking": False,
}


def load_hosts() -> dict:
    """Load hosts.json — fall back to bundled copy on first run."""
    if not HOSTS_FILE.exists() and BUNDLED_HOSTS.exists():
        HOSTS_FILE.write_text(BUNDLED_HOSTS.read_text(encoding="utf-8"), encoding="utf-8")
    with open(HOSTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def ping_host(ip: str, timeout_ms: int = 1500) -> bool:
    """Windows ping wrapper. 2 packets — succeeds if ANY reply arrives.
    Lower-power devices (ESP, WLED) often drop the first ARP-resolution ping;
    a second packet usually gets through.
    """
    try:
        result = subprocess.run(
            ["ping", "-n", "2", "-w", str(timeout_ms), ip],
            capture_output=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def check_port(ip: str, port: int, timeout: float = 1.5) -> bool:
    try:
        with socket.create_connection((ip, port), timeout=timeout):
            return True
    except (OSError, socket.timeout):
        return False


def check_one_host(host: dict) -> dict:
    """Liveness = ping OR any open port. Embedded devices often rate-limit
    or drop ICMP while still serving HTTP — never mark DOWN if a TCP port answers.
    A small random delay at the start spreads probes out so we don't burst
    the network with simultaneous ICMP + TCP from every host at once.
    """
    time.sleep(random.uniform(HOST_JITTER_MS[0] / 1000.0, HOST_JITTER_MS[1] / 1000.0))

    ip = host["ip"]
    alive = ping_host(ip)
    ports_state = {}

    for port in host.get("ports", []):
        ports_state[str(port)] = check_port(ip, port)

    if not alive and any(ports_state.values()):
        alive = True

    return {
        "name": host["name"],
        "ip": ip,
        "alive": alive,
        "ports": ports_state,
        "links": host.get("links", []),
    }


def run_checks():
    """One pass over all hosts, throttled to MAX_PARALLEL_CHECKS workers."""
    inventory = load_hosts()
    flat = [(gi, hi, host)
            for gi, group in enumerate(inventory["groups"])
            for hi, host in enumerate(group["hosts"])]

    results: dict[tuple[int, int], dict] = {}
    with ThreadPoolExecutor(max_workers=MAX_PARALLEL_CHECKS) as ex:
        future_map = {ex.submit(check_one_host, host): (gi, hi) for gi, hi, host in flat}
        for fut, key in future_map.items():
            try:
                results[key] = fut.result(timeout=20)
            except Exception:
                pass

    groups_out = []
    for gi, group in enumerate(inventory["groups"]):
        out_hosts = []
        for hi, _ in enumerate(group["hosts"]):
            res = results.get((gi, hi))
            if res:
                out_hosts.append(res)
        groups_out.append({
            "name": group["name"],
            "icon": group.get("icon", ""),
            "hosts": out_hosts,
        })

    with state_lock:
        state["groups"] = groups_out
        state["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        state["checking"] = False


def background_loop():
    while True:
        with state_lock:
            state["checking"] = True
        try:
            run_checks()
        except Exception as e:
            print(f"[netmon] check error: {e}", flush=True)
            with state_lock:
                state["checking"] = False
        time.sleep(CHECK_INTERVAL)


@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/status")
def api_status():
    with state_lock:
        return jsonify({
            "groups": state["groups"],
            "last_check": state["last_check"],
            "checking": state["checking"],
            "interval": CHECK_INTERVAL,
        })


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    threading.Thread(target=run_checks, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/favicon.ico")
def favicon():
    return send_from_directory(app.static_folder, "favicon.svg", mimetype="image/svg+xml")


def open_browser():
    time.sleep(1.2)
    webbrowser.open(f"http://127.0.0.1:{PORT}")


def is_already_running() -> bool:
    """If port already bound, another instance is up."""
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=0.4):
            return True
    except OSError:
        return False


def make_tray_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (13, 17, 23, 255))
    d = ImageDraw.Draw(img)
    # 4 outer nodes (blue)
    for cx, cy in [(14, 14), (50, 14), (14, 50), (50, 50)]:
        d.ellipse([cx - 5, cy - 5, cx + 5, cy + 5], fill=(88, 166, 255, 255))
        d.line([cx, cy, 32, 32], fill=(48, 54, 61, 255), width=2)
    # central hub (green)
    d.ellipse([24, 24, 40, 40], fill=(63, 185, 80, 255))
    return img


def run_tray():
    """Block main thread with system tray icon + menu."""
    import pystray

    def on_open(icon, item):
        webbrowser.open(f"http://127.0.0.1:{PORT}")

    def on_refresh(icon, item):
        threading.Thread(target=run_checks, daemon=True).start()

    def on_quit(icon, item):
        icon.stop()
        os._exit(0)

    menu = pystray.Menu(
        pystray.MenuItem("Open Dashboard", on_open, default=True),
        pystray.MenuItem("Refresh now", on_refresh),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Quit", on_quit),
    )
    icon = pystray.Icon("NetMonitor", make_tray_image(), "NetMonitor", menu)
    icon.run()


def run_flask():
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False)


def main():
    if is_already_running():
        webbrowser.open(f"http://127.0.0.1:{PORT}")
        return
    threading.Thread(target=background_loop, daemon=True).start()
    threading.Thread(target=run_flask, daemon=True).start()
    threading.Thread(target=open_browser, daemon=True).start()
    run_tray()


if __name__ == "__main__":
    main()
