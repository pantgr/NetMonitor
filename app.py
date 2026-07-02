"""NetMonitor — Pantelis home network dashboard.

Single-file Flask app: reads hosts.json, ping/TCP checks σε background thread,
serves dashboard στο http://127.0.0.1:5005, auto-opens browser on launch.

Macros: reads macros.json, exposes /api/macros, /api/macro/run, /api/macro/output/<id>
for one-click SSH commands across one or many targets.
"""
import base64
import copy
import ctypes
import json
import os
import queue
import random
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request, send_from_directory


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
MACROS_FILE_ENC = writable_path("macros.enc")           # DPAPI-encrypted (current format)
MACROS_FILE_PLAIN = writable_path("macros.json")        # legacy plaintext (auto-migrated)
BUNDLED_MACROS = resource_path("macros.example.json")


class _DataBlob(ctypes.Structure):
    """Windows DPAPI DATA_BLOB struct (used by Crypt(Un)ProtectData)."""
    _fields_ = [("cbData", wintypes.DWORD),
                ("pbData", ctypes.POINTER(ctypes.c_byte))]
CHECK_INTERVAL = 60          # seconds between full sweeps
MAX_PARALLEL_CHECKS = 4      # cap concurrent host checks (was unlimited)
HOST_JITTER_MS = (50, 300)   # random delay per host before its check starts
PORT = 5005

MACRO_SSH_TIMEOUT_S = 24 * 3600    # hard cap per-target — μετά την command, το shell μένει
                                   # interactive, οπότε ο user μπορεί να το αφήσει ανοιχτό.
                                   # Στις 24h auto-prune το σκοτώνει.
MACRO_TASK_RETENTION_S = 24 * 3600 # how long to keep task records in memory
MACRO_OUTPUT_CAP_BYTES = 1_000_000 # cap stdout/stderr per target — bumped από 200K
                                   # γιατί interactive shells μπορεί να συσσωρεύουν πολύ output

# PuTTY plink locations to probe if "plink" is not on PATH
PLINK_CANDIDATES = [
    "plink",
    "plink.exe",
    r"C:\Program Files\PuTTY\plink.exe",
    r"C:\Program Files (x86)\PuTTY\plink.exe",
]

# Block obvious destructive patterns at /api/macro/run. Mirrors the MCP infra_ssh_async
# guard but trimmed: macros are user-edited config so we mainly catch accidental damage.
DANGEROUS_PATTERNS = [
    r"\brm\s+-rf\s+(/\s|/$|/[a-z]+)",
    r"\bdd\s+if=.+\s+of=/dev/",
    r"\bmkfs\.",
    r"\bshutdown\b",
    r"\breboot\b",
    r"\bhalt\b",
    r"\bpoweroff\b",
    r":\(\)\s*\{\s*:\|:&\s*\}",     # fork bomb
    r">\s*/etc/passwd\b",
    r">\s*/etc/shadow\b",
    r">\s*/etc/fstab\b",
    r"\bchmod\s+-R\s+777\s+/\s",
    r"\bdrop\s+database\b",
    r"\bpct\s+destroy\b",
    r"\bqm\s+destroy\b",
]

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

# UP/DOWN transition tracking: ip -> {"alive": bool, "since": epoch}. In-memory only —
# resets on restart, which is fine ("since" then means "since NetMonitor started").
host_history_lock = threading.Lock()
host_history: dict[str, dict] = {}

tray_icon = None   # set by run_tray(); used for DOWN/UP toast notifications


def _notify_transition(name: str, ip: str, alive: bool) -> None:
    """Windows toast via the tray icon when a host flips UP↔DOWN. Best-effort."""
    icon = tray_icon
    if icon is None:
        return
    try:
        if alive:
            icon.notify(f"🟢 {name} ({ip}) is back UP", "NetMonitor")
        else:
            icon.notify(f"🔴 {name} ({ip}) is DOWN", "NetMonitor")
    except Exception as e:
        print(f"[netmon] toast failed: {e}", flush=True)

# Macro task state — task_id -> { macro_id, macro_name, command, started_at, per_target: {ip: {state, stdout, stderr, returncode, started_at, finished_at}} }
macro_tasks_lock = threading.Lock()
macro_tasks: dict[str, dict] = {}

# Live Popen handles per (task_id, ip) for stdin writes. Separate από macro_tasks
# γιατί τα Popen δεν είναι JSON-serializable και ο /api/macro/output κάνει deepcopy.
macro_procs_lock = threading.Lock()
macro_procs: dict[str, dict[str, subprocess.Popen]] = {}

# Track which (task, ip) pairs were force-killed by the user via the × button — so the
# final state μπορεί να γίνει "killed" αντί "failed" (που είναι κόκκινο και παραπλανεί).
killed_lock = threading.Lock()
killed_by_user: dict[str, set[str]] = {}

# Per-task event queues for SSE consumers (xterm.js stream). Multiple subscribers
# per task supported (e.g., dashboard + dev tools open). Each queue has a cap; ένα
# γεμάτο queue σημαίνει αργός consumer — drop πιο παλιά events αντί να blockάρουμε
# τα drain threads.
SSE_QUEUE_MAX = 4096
sse_subscribers_lock = threading.Lock()
sse_subscribers: dict[str, list[queue.Queue]] = {}


def _broadcast(task_id: str, event: dict) -> None:
    """Push an event dict to every SSE subscriber of this task. Non-blocking."""
    with sse_subscribers_lock:
        subs = list(sse_subscribers.get(task_id, []))
    for q in subs:
        try:
            q.put_nowait(event)
        except queue.Full:
            # Drop oldest, retry once — better to lose old output than block drains
            try:
                q.get_nowait()
                q.put_nowait(event)
            except (queue.Empty, queue.Full):
                pass


def load_hosts() -> dict:
    """Load hosts.json — fall back to bundled copy on first run."""
    if not HOSTS_FILE.exists() and BUNDLED_HOSTS.exists():
        HOSTS_FILE.write_text(BUNDLED_HOSTS.read_text(encoding="utf-8"), encoding="utf-8")
    with open(HOSTS_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


_PING_MS_RE = re.compile(r"[=<](\d+)\s*ms", re.IGNORECASE)


def ping_host(ip: str, timeout_ms: int = 1500) -> tuple[bool, int | None]:
    """Windows ping wrapper. 2 packets — succeeds if ANY reply arrives.
    Lower-power devices (ESP, WLED) often drop the first ARP-resolution ping;
    a second packet usually gets through.
    Returns (alive, rtt_ms). RTT parsed from the "=Nms"/"<Nms" tokens (locale-tolerant:
    only the digits+ms part is matched, so Greek/English ping output both work); min of
    all matches ≈ best packet. None if unparseable.
    """
    try:
        result = subprocess.run(
            ["ping", "-n", "2", "-w", str(timeout_ms), ip],
            capture_output=True,
            timeout=5,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        out = (result.stdout or b"").decode("utf-8", errors="replace")
        times = [int(t) for t in _PING_MS_RE.findall(out)]
        return result.returncode == 0, (min(times) if times else None)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False, None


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
    alive, rtt_ms = ping_host(ip)
    ports_state = {}

    for port in host.get("ports", []):
        ports_state[str(port)] = check_port(ip, port)

    if not alive and any(ports_state.values()):
        alive = True

    return {
        "name": host["name"],
        "ip": ip,
        "alive": alive,
        "rtt_ms": rtt_ms,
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
        future_map = {ex.submit(check_one_host, host): (gi, hi, host) for gi, hi, host in flat}
        for fut, (gi, hi, host) in future_map.items():
            try:
                results[(gi, hi)] = fut.result(timeout=20)
            except Exception:
                # A crashed/hung check must surface as DOWN, not silently vanish
                # from the dashboard (a missing card reads as "host was removed").
                results[(gi, hi)] = {
                    "name": host["name"],
                    "ip": host["ip"],
                    "alive": False,
                    "rtt_ms": None,
                    "ports": {str(p): False for p in host.get("ports", [])},
                    "links": host.get("links", []),
                }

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

    # UP/DOWN transition tracking: stamp each host with since_epoch (when it entered
    # its current state) and fire a tray toast on transitions. First-ever sighting
    # of a host sets the baseline silently (no toast storm on app start).
    now_epoch = time.time()
    transitions: list[tuple[str, str, bool]] = []
    with host_history_lock:
        for group in groups_out:
            for h in group["hosts"]:
                prev = host_history.get(h["ip"])
                if prev is None:
                    host_history[h["ip"]] = {"alive": h["alive"], "since": now_epoch}
                elif prev["alive"] != h["alive"]:
                    prev["alive"] = h["alive"]
                    prev["since"] = now_epoch
                    transitions.append((h["name"], h["ip"], h["alive"]))
                h["since_epoch"] = host_history[h["ip"]]["since"]
    for name, ip, alive in transitions:
        _notify_transition(name, ip, alive)

    with state_lock:
        state["groups"] = groups_out
        state["last_check"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        state["checking"] = False


def run_checks_async():
    """Manual refresh (API button / tray menu): flip the header indicator to
    "checking" immediately and run one sweep on a worker thread."""
    def _go():
        try:
            run_checks()
        except Exception as e:
            print(f"[netmon] check error: {e}", flush=True)
            with state_lock:
                state["checking"] = False
    with state_lock:
        state["checking"] = True
    threading.Thread(target=_go, daemon=True).start()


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


def _dpapi_encrypt(plaintext: bytes) -> bytes:
    """Encrypt bytes with Windows DPAPI (current user scope, no entropy).
    Decryption requires the same Windows user account on the same machine."""
    blob_in = _DataBlob(len(plaintext),
                        ctypes.cast(ctypes.c_char_p(plaintext), ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DataBlob()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError(f"CryptProtectData failed (err {ctypes.windll.kernel32.GetLastError()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_decrypt(ciphertext: bytes) -> bytes:
    blob_in = _DataBlob(len(ciphertext),
                        ctypes.cast(ctypes.c_char_p(ciphertext), ctypes.POINTER(ctypes.c_byte)))
    blob_out = _DataBlob()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError(f"CryptUnprotectData failed (err {ctypes.windll.kernel32.GetLastError()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _migrate_legacy_creds(data: dict) -> tuple[dict, bool]:
    """One-shot migration: convert old (default_ssh_*, per-macro ssh_*) into the
    new host_credentials map (ip -> {user, password}). Returns (data, changed).

    Resolution kept identical to the old order:
      per-host  ←  per-macro override  ←  top-level default

    After migration:
      - data["host_credentials"] exists (created if absent)
      - default_ssh_user / default_ssh_password are deleted
      - per-macro ssh_user / ssh_password are deleted
      - Also seeds entries for every IP appearing in hosts.json (with the
        legacy default creds) so the user can edit them in the UI without
        having to type the full list.
    """
    changed = False

    host_creds = data.get("host_credentials")
    if not isinstance(host_creds, dict):
        host_creds = {}
        changed = True

    default_user = (data.get("default_ssh_user") or "root").strip() or "root"
    default_pw = data.get("default_ssh_password") or ""

    # Seed from existing macros (per-macro overrides win for their targets)
    for m in data.get("macros", []):
        if not isinstance(m, dict):
            continue
        m_user = (m.get("ssh_user") or "").strip() or default_user
        m_pw = m.get("ssh_password") or default_pw
        for ip in (m.get("targets") or []):
            ip = (ip or "").strip()
            if not ip or ip in host_creds:
                continue
            host_creds[ip] = {"user": m_user, "password": m_pw}
            changed = True

    # Seed from hosts.json too, so the user has a row per host to edit.
    try:
        if HOSTS_FILE.exists():
            inv = json.loads(HOSTS_FILE.read_text(encoding="utf-8"))
            for group in inv.get("groups", []):
                for host in group.get("hosts", []):
                    ip = (host.get("ip") or "").strip()
                    if not ip or ip in host_creds:
                        continue
                    host_creds[ip] = {"user": default_user, "password": default_pw}
                    changed = True
    except Exception as e:
        print(f"[netmon] migrate: hosts.json seed skipped: {e}", flush=True)

    # Drop legacy fields
    if "default_ssh_user" in data:
        data.pop("default_ssh_user", None)
        changed = True
    if "default_ssh_password" in data:
        data.pop("default_ssh_password", None)
        changed = True
    for m in data.get("macros", []):
        if not isinstance(m, dict):
            continue
        if "ssh_user" in m:
            m.pop("ssh_user", None)
            changed = True
        if "ssh_password" in m:
            m.pop("ssh_password", None)
            changed = True

    data["host_credentials"] = host_creds
    return data, changed


def load_macros() -> dict:
    """Load macros from encrypted store, migrating any legacy plaintext file in.
    Order of precedence:
      1. macros.enc            → DPAPI-decrypt
      2. macros.json (legacy)  → load, save encrypted, delete plaintext
      3. bundled example       → load, save encrypted
      4. empty config
    """
    data: dict | None = None

    # 1: encrypted file present
    if MACROS_FILE_ENC.exists():
        try:
            plaintext = _dpapi_decrypt(MACROS_FILE_ENC.read_bytes())
            data = json.loads(plaintext.decode("utf-8"))
        except Exception as e:
            print(f"[netmon] macros.enc decrypt failed: {e}", flush=True)
            return {"host_credentials": {}, "macros": []}

    # 2: legacy plaintext → migrate
    if data is None and MACROS_FILE_PLAIN.exists():
        try:
            with open(MACROS_FILE_PLAIN, "r", encoding="utf-8") as f:
                data = json.load(f)
            try:
                MACROS_FILE_PLAIN.unlink()
            except OSError:
                pass
        except Exception as e:
            print(f"[netmon] legacy macros.json migrate failed: {e}", flush=True)

    # 3: bundled example
    if data is None and BUNDLED_MACROS.exists():
        try:
            data = json.loads(BUNDLED_MACROS.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"[netmon] bundled macros.example.json read failed: {e}", flush=True)

    # 4: empty
    if data is None:
        data = {"host_credentials": {}, "macros": []}

    # Run schema migration every load (idempotent if already migrated)
    data, changed = _migrate_legacy_creds(data)
    if changed:
        try:
            save_macros(data)
            print("[netmon] migrated config to per-host credentials schema", flush=True)
        except Exception as e:
            print(f"[netmon] post-migration save failed: {e}", flush=True)
    return data


def save_macros(data: dict) -> None:
    """Write encrypted macros.enc atomically. Caller passes the full dict."""
    plaintext = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
    ciphertext = _dpapi_encrypt(plaintext)
    tmp = MACROS_FILE_ENC.with_suffix(".enc.tmp")
    tmp.write_bytes(ciphertext)
    tmp.replace(MACROS_FILE_ENC)


def is_dangerous(cmd: str) -> tuple[bool, str]:
    """Return (blocked, matched_pattern). Conservative: caller should refuse on block."""
    for pat in DANGEROUS_PATTERNS:
        if re.search(pat, cmd, re.IGNORECASE):
            return True, pat
    return False, ""


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _truncate(s: str, cap: int = MACRO_OUTPUT_CAP_BYTES) -> str:
    if s is None:
        return ""
    if len(s) <= cap:
        return s
    return s[:cap] + f"\n... [truncated, total {len(s)} bytes]"


def _build_wrapped_command(command: str) -> str:
    """Wrap macro command so the SSH shell stays interactive after it finishes.
    Banner: Unicode box, πράσινο για success / κόκκινο για non-zero rc.
    Σχεδιάζεται deterministically ώστε top/bottom/content να ευθυγραμμίζονται ακριβώς.
    """
    INNER = 67                       # cols inside ╭...╮ (and │...│)
    TITLE = "─ macro finished "      # exactly 17 chars
    top = "╭" + TITLE + ("─" * (INNER - len(TITLE))) + "╮"
    bot = "╰" + ("─" * INNER) + "╯"
    # Content lines: │ + INNER chars + │. We render content with printf '%-Ns'.
    # Line A: "  " + ICON (1) + " " + STAT padded → 2+1+1+(INNER-4) = INNER chars
    # Line B: "  " + literal text padded → 2 + (INNER-2) = INNER chars
    stat_w = INNER - 4               # printf '%-Ns' width for $_STAT
    line_b = "  Shell is yours — type 'exit' or click ✕ to close"
    line_b_padded = line_b + " " * (INNER - len(line_b))
    # NOTE: shell-escape single quotes inside line_b_padded by closing/reopening quoting
    line_b_shell = line_b_padded.replace("'", "'\"'\"'")
    return (
        command
        + "; rc=$?; echo; "
        + "_R=$(printf '\\033[0m'); "
        + "if [ \"$rc\" -eq 0 ]; then _C=$(printf '\\033[32m'); _ICON='✔'; _STAT='exit 0 (success)'; "
        + "else _C=$(printf '\\033[31m'); _ICON='✖'; _STAT=\"exit $rc\"; fi; "
        + f"printf '%s{top}%s\\n' \"$_C\" \"$_R\"; "
        + f"printf '%s│%s  %s %-{stat_w}s%s│%s\\n' \"$_C\" \"$_R\" \"$_ICON\" \"$_STAT\" \"$_C\" \"$_R\"; "
        + f"printf '%s│%s{line_b_shell}%s│%s\\n' \"$_C\" \"$_R\" \"$_C\" \"$_R\"; "
        + f"printf '%s{bot}%s\\n' \"$_C\" \"$_R\"; "
        + "exec ${SHELL:-bash} -i"
    )


_plink_resolved: str | None = None


def find_plink() -> str:
    """Locate plink.exe — checks PATH then PuTTY install dirs. Cached after first call."""
    global _plink_resolved
    if _plink_resolved:
        return _plink_resolved
    import shutil
    for c in PLINK_CANDIDATES:
        if c.endswith(".exe") and Path(c).exists():
            _plink_resolved = c
            return c
        found = shutil.which(c)
        if found:
            _plink_resolved = found
            return found
    _plink_resolved = "plink"  # let subprocess fail with a clear error
    return _plink_resolved


HOSTKEYS_FILE = writable_path("hostkeys.json")   # learned/pinned SSH fingerprints {ip: "SHA256:..."}
_hostkeys_lock = threading.Lock()
_SHA256_FP_RE = re.compile(r"SHA256:[A-Za-z0-9+/=]+")


def _load_hostkeys() -> dict:
    try:
        return json.loads(HOSTKEYS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _save_hostkeys(d: dict) -> None:
    try:
        HOSTKEYS_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def hostkey_args(ip: str, user: str, password: str) -> list:
    """Return ['-hostkey', '<SHA256:fp>'] so plink verifies the host key NON-interactively
    (works under -batch, no PuTTY cache, no prompt — the prompt is exactly what wedges).

    Trust-on-first-use, fully automatic: the fingerprint is learned from a quick `-batch`
    probe (which fails fast and prints the offered key to stderr: "ssh-ed25519 255 SHA256:..."),
    then pinned to hostkeys.json so later connects skip the probe. Returns [] if the key is
    already accepted by plink (probe connects clean) or can't be learned — caller proceeds
    plain. This replaced the old pipe-'y' cache hack, which never persisted because plink
    reads the host-key confirmation from the console, not stdin.
    """
    if os.name != "nt":
        return []
    with _hostkeys_lock:
        fp = _load_hostkeys().get(ip)
    if fp:
        return ["-hostkey", fp]
    cmd = [find_plink(), "-batch", "-ssh", "-l", user]
    if password:
        cmd += ["-pw", password]
    cmd += [ip, "exit"]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=15,
                           creationflags=subprocess.CREATE_NO_WINDOW)
        blob = (r.stderr or b"").decode("utf-8", errors="replace") + \
               (r.stdout or b"").decode("utf-8", errors="replace")
    except Exception:
        return []
    m = _SHA256_FP_RE.search(blob)
    if not m:
        return []  # connected fine (already trusted) or unparseable — nothing to pin
    fp = m.group(0)
    with _hostkeys_lock:
        store = _load_hostkeys()
        store[ip] = fp
        _save_hostkeys(store)
    return ["-hostkey", fp]


def _append_target_buf(task_id: str, ip: str, key: str, chunk: str) -> bool:
    """Append `chunk` to per_target[ip][key] under lock, capping at MACRO_OUTPUT_CAP_BYTES.
    Returns False if the task or target slot has gone away (caller should stop)."""
    with macro_tasks_lock:
        ts = macro_tasks.get(task_id, {}).get("per_target", {}).get(ip)
        if ts is None:
            return False
        existing = ts.get(key, "")
        if len(existing) >= MACRO_OUTPUT_CAP_BYTES:
            return True  # silently drop further chunks
        ts[key] = _truncate(existing + chunk)
        return True


def _drain_stream(task_id: str, ip: str, stream, key: str) -> None:
    """Read `stream` in raw chunks, broadcast bytes to SSE subscribers AND
    append decoded text to the snapshot buffer (legacy /api/macro/output).
    Χρησιμοποιούμε read1() ώστε prompts τύπου "Continue [Y/n] " (χωρίς trailing \n)
    να φτάνουν αμέσως στο xterm.
    """
    try:
        while True:
            chunk = stream.read1(4096)
            if not chunk:
                break
            # Snapshot buffer: text form for the legacy polling endpoint
            text = chunk.decode("utf-8", errors="replace") if isinstance(chunk, (bytes, bytearray)) else chunk
            if not _append_target_buf(task_id, ip, key, text):
                return
            # SSE: raw bytes (base64) — xterm decodes UTF-8 + handles ANSI/CR itself
            _broadcast(task_id, {
                "ip": ip,
                "kind": key,
                "b64": base64.b64encode(chunk if isinstance(chunk, (bytes, bytearray)) else chunk.encode("utf-8")).decode("ascii"),
            })
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_ssh_one(task_id: str, ip: str, user: str, password: str, command: str) -> None:
    """Run cmd on one target via plink (PuTTY), streaming stdout/stderr to task state
    line by line so the dashboard drawer reflects progress live.
    """
    with macro_tasks_lock:
        if task_id not in macro_tasks:
            return
        macro_tasks[task_id]["per_target"][ip] = {
            "state": "running",
            "started_at": _now_str(),
            "finished_at": None,
            "stdout": "",
            "stderr": "",
            "returncode": None,
        }
    _broadcast(task_id, {"ip": ip, "kind": "state", "state": "running"})

    # PuTTY plink: -batch suppresses PuTTY's OWN interactive prompts (host key, password)
    # but does NOT block the remote command from prompting the user — that goes through
    # the PTY allocated by `-t` and is fed via /api/macro/stdin/<task_id>/<ip>.
    # hostkey_args injects `-hostkey <fp>` so -batch verifies the key non-interactively
    # instead of refusing on first contact (TOFU pin, learned automatically).
    ssh_cmd = [find_plink(), "-batch", "-t", "-ssh", "-l", user]
    if password:
        ssh_cmd += ["-pw", password]
    ssh_cmd += hostkey_args(ip, user, password)
    ssh_cmd += [ip, _build_wrapped_command(command)]

    try:
        proc = subprocess.Popen(
            ssh_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            # Raw bytes mode (no text=True): we use BufferedReader.read1() που γυρνάει
            # μόλις φτάσει ΟΤΙΔΗΠΟΤΕ στο buffer (χωρίς να περιμένει \n), για να εμφανίζονται
            # prompts τύπου "Continue [Y/n] " αμέσως. _drain_stream κάνει decode μετά.
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except FileNotFoundError:
        with macro_tasks_lock:
            ts = macro_tasks.get(task_id, {}).get("per_target", {}).get(ip)
            if ts is None:
                return
            ts["stderr"] = "plink.exe not found — install PuTTY or add plink to PATH"
            ts["state"] = "error"
            ts["finished_at"] = _now_str()
        _broadcast(task_id, {"ip": ip, "kind": "state", "state": "error",
                             "message": "plink.exe not found"})
        return
    except Exception as e:
        with macro_tasks_lock:
            ts = macro_tasks.get(task_id, {}).get("per_target", {}).get(ip)
            if ts is None:
                return
            ts["stderr"] = f"{type(e).__name__}: {e}"
            ts["state"] = "error"
            ts["finished_at"] = _now_str()
        _broadcast(task_id, {"ip": ip, "kind": "state", "state": "error",
                             "message": f"{type(e).__name__}: {e}"})
        return

    # Make the proc reachable for /api/macro/stdin/<task_id>/<ip>.
    with macro_procs_lock:
        macro_procs.setdefault(task_id, {})[ip] = proc

    # Spawn drain threads — they append each line to the task state under lock so
    # /api/macro/output/<id> sees output growing in real time.
    out_thread = threading.Thread(target=_drain_stream,
                                  args=(task_id, ip, proc.stdout, "stdout"),
                                  daemon=True)
    err_thread = threading.Thread(target=_drain_stream,
                                  args=(task_id, ip, proc.stderr, "stderr"),
                                  daemon=True)
    out_thread.start()
    err_thread.start()

    try:
        rc = proc.wait(timeout=MACRO_SSH_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
        except Exception:
            pass
        rc = proc.wait(timeout=5) if proc.poll() is None else -1
        out_thread.join(timeout=2)
        err_thread.join(timeout=2)
        _append_target_buf(task_id, ip, "stderr",
                           f"\n[timeout after {MACRO_SSH_TIMEOUT_S}s — killed]")
        with macro_tasks_lock:
            ts = macro_tasks.get(task_id, {}).get("per_target", {}).get(ip)
            if ts is not None:
                ts["returncode"] = rc
                ts["state"] = "timeout"
                ts["finished_at"] = _now_str()
        with macro_procs_lock:
            macro_procs.get(task_id, {}).pop(ip, None)
        _broadcast(task_id, {"ip": ip, "kind": "state", "state": "timeout", "returncode": rc})
        return

    # Make sure both drain threads finish reading after the proc exits.
    out_thread.join(timeout=2)
    err_thread.join(timeout=2)

    # Distinguish how the session ended:
    #  - killed → user πάτησε × (api_macro_kill marked it)
    #  - done   → η σύνδεση τερμάτισε φυσιολογικά (banner εμφανίστηκε ή rc=0)
    #  - failed → πραγματικό fail (plink connect/auth error, banner ποτέ δεν εμφανίστηκε)
    with killed_lock:
        was_killed = ip in killed_by_user.get(task_id, set())
        killed_by_user.get(task_id, set()).discard(ip)
    with macro_tasks_lock:
        ts = macro_tasks.get(task_id, {}).get("per_target", {}).get(ip)
        if ts is None:
            with macro_procs_lock:
                macro_procs.get(task_id, {}).pop(ip, None)
            return
        banner_reached = "macro finished" in ts.get("stdout", "")
        if was_killed:
            final_state = "killed"
        elif banner_reached:
            final_state = "done"
        else:
            final_state = "done" if rc == 0 else "failed"
        ts["returncode"] = rc
        ts["state"] = final_state
        ts["finished_at"] = _now_str()
    with macro_procs_lock:
        macro_procs.get(task_id, {}).pop(ip, None)
    _broadcast(task_id, {"ip": ip, "kind": "state", "state": final_state, "returncode": rc})


def _prune_old_tasks() -> None:
    """Drop task records older than retention. Called opportunistically on each run."""
    cutoff = time.time() - MACRO_TASK_RETENTION_S
    with macro_tasks_lock:
        stale = [tid for tid, t in macro_tasks.items()
                 if t.get("started_epoch", 0) < cutoff]
        for tid in stale:
            macro_tasks.pop(tid, None)
    with macro_procs_lock:
        for tid in stale:
            for proc in macro_procs.pop(tid, {}).values():
                try:
                    proc.kill()
                except Exception:
                    pass
    with sse_subscribers_lock:
        for tid in stale:
            sse_subscribers.pop(tid, None)
    with killed_lock:
        for tid in stale:
            killed_by_user.pop(tid, None)


def start_macro(macro: dict, host_creds: dict) -> str:
    """Spawn one plink thread per target. Returns task_id.
    Each target's SSH user+password come from `host_creds[ip]`. Targets without
    creds get state=error immediately (no fallback to a global default — per
    schema 2026-05-23, each host owns its own credentials).
    """
    _prune_old_tasks()
    task_id = uuid.uuid4().hex[:8]
    targets = macro.get("targets", [])

    with macro_tasks_lock:
        macro_tasks[task_id] = {
            "macro_id": macro.get("id", ""),
            "macro_name": macro.get("name", ""),
            "command": macro.get("command", ""),
            "started_at": _now_str(),
            "started_epoch": time.time(),
            "per_target": {ip: {"state": "queued", "stdout": "", "stderr": "",
                                "returncode": None, "started_at": None, "finished_at": None}
                           for ip in targets},
        }

    for ip in targets:
        creds = host_creds.get(ip)
        if not creds or not creds.get("password"):
            # No creds for this target — emit an immediate error state.
            with macro_tasks_lock:
                ts = macro_tasks[task_id]["per_target"].get(ip)
                if ts is not None:
                    ts["state"] = "error"
                    ts["stderr"] = (
                        f"No credentials configured for {ip} — open ⚙️ Macros "
                        f"and add a row in Host Credentials."
                    )
                    ts["finished_at"] = _now_str()
            _broadcast(task_id, {"ip": ip, "kind": "stderr",
                                 "b64": base64.b64encode(
                                     f"No credentials configured for {ip}.\n".encode("utf-8")
                                 ).decode("ascii")})
            _broadcast(task_id, {"ip": ip, "kind": "state", "state": "error"})
            continue
        threading.Thread(target=run_ssh_one,
                         args=(task_id, ip,
                               (creds.get("user") or "root"),
                               creds.get("password") or "",
                               macro["command"]),
                         daemon=True).start()
    return task_id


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
    run_checks_async()
    return jsonify({"ok": True})


@app.route("/api/macros")
def api_macros():
    try:
        data = load_macros()
        # Public endpoint → strip every password. host_credentials becomes
        # ip → {"user": ..., "has_password": bool}. compute target_count for UI.
        hc = data.get("host_credentials", {}) or {}
        data["host_credentials"] = {
            ip: {"user": (c.get("user") or "root"),
                 "has_password": bool(c.get("password"))}
            for ip, c in hc.items() if isinstance(c, dict)
        }
        for m in data.get("macros", []):
            m["target_count"] = len(m.get("targets", []))
        return jsonify(data)
    except Exception as e:
        return jsonify({"error": str(e), "macros": []}), 500


@app.route("/api/macro/run", methods=["POST"])
def api_macro_run():
    body = request.get_json(silent=True) or {}
    macro_id = body.get("macro_id")
    if not macro_id:
        return jsonify({"error": "macro_id required"}), 400

    data = load_macros()
    macro = next((m for m in data.get("macros", []) if m.get("id") == macro_id), None)
    if not macro:
        return jsonify({"error": f"macro '{macro_id}' not found"}), 404
    if not macro.get("targets"):
        return jsonify({"error": "macro has no targets"}), 400

    blocked, pattern = is_dangerous(macro.get("command", ""))
    if blocked:
        return jsonify({"error": f"command blocked by safety guard (pattern: {pattern})"}), 403

    host_creds = data.get("host_credentials", {}) or {}
    task_id = start_macro(macro, host_creds)
    return jsonify({"task_id": task_id, "targets": macro.get("targets", [])})


@app.route("/api/macro/output/<task_id>")
def api_macro_output(task_id):
    with macro_tasks_lock:
        task = macro_tasks.get(task_id)
        if not task:
            return jsonify({"error": "task not found"}), 404
        snap = copy.deepcopy(task)
    snap.pop("started_epoch", None)
    return jsonify(snap)


@app.route("/api/macro/stdin/<task_id>/<ip>", methods=["POST"])
def api_macro_stdin(task_id, ip):
    """Write user keystrokes (raw) to the live plink stdin.
    xterm.js στέλνει ένα-ένα τα keystrokes (Enter = "\\r"), δεν προσθέτουμε newline εμείς.
    """
    body = request.get_json(silent=True) or {}
    text = body.get("text", "")
    if not isinstance(text, str):
        return jsonify({"error": "text must be string"}), 400
    with macro_procs_lock:
        proc = macro_procs.get(task_id, {}).get(ip)
    if proc is None:
        return jsonify({"error": "no running process for this target"}), 404
    try:
        proc.stdin.write(text.encode("utf-8"))
        proc.stdin.flush()
    except (BrokenPipeError, OSError, ValueError) as e:
        return jsonify({"error": f"write failed: {type(e).__name__}: {e}"}), 500
    return jsonify({"ok": True, "bytes": len(text.encode("utf-8"))})


@app.route("/api/macro/kill/<task_id>/<ip>", methods=["POST"])
def api_macro_kill(task_id, ip):
    """Force-terminate the live plink proc for one target.
    Σημειώνουμε ότι ήταν user-initiated ώστε το final state να γίνει "killed" (όχι "failed").
    """
    with macro_procs_lock:
        proc = macro_procs.get(task_id, {}).get(ip)
    if proc is None:
        return jsonify({"error": "no running process for this target"}), 404
    with killed_lock:
        killed_by_user.setdefault(task_id, set()).add(ip)
    try:
        proc.kill()
    except Exception as e:
        return jsonify({"error": f"kill failed: {type(e).__name__}: {e}"}), 500
    return jsonify({"ok": True})


@app.route("/api/macro/kill_all/<task_id>", methods=["POST"])
def api_macro_kill_all(task_id):
    """Force-terminate ALL live plink procs of a task at once (drawer "Close all" btn)."""
    with macro_procs_lock:
        procs = list(macro_procs.get(task_id, {}).items())
    if not procs:
        return jsonify({"ok": True, "killed": 0})
    with killed_lock:
        s = killed_by_user.setdefault(task_id, set())
        for ip, _ in procs:
            s.add(ip)
    killed = 0
    for ip, proc in procs:
        try:
            proc.kill()
            killed += 1
        except Exception:
            pass
    return jsonify({"ok": True, "killed": killed})


@app.route("/api/host/reboot", methods=["POST"])
def api_host_reboot():
    """Send `reboot` via SSH (plink, root) σε host που είναι στο hosts.json + port 22.
    Fire-and-forget: ο host πέφτει, η σύνδεση χάνεται, δεν περιμένουμε αποτέλεσμα.
    """
    body = request.get_json(silent=True) or {}
    ip = (body.get("ip") or "").strip()
    if not ip:
        return jsonify({"error": "ip required"}), 400

    # Validate: ip ανήκει στο inventory ΚΑΙ έχει port 22 declared (gate κατά λάθος clicks)
    try:
        inventory = load_hosts()
    except Exception as e:
        return jsonify({"error": f"hosts.json read failed: {e}"}), 500
    host_match = None
    for group in inventory.get("groups", []):
        for host in group.get("hosts", []):
            if host.get("ip") == ip and 22 in host.get("ports", []):
                host_match = host
                break
        if host_match:
            break
    if not host_match:
        return jsonify({"error": "host not in inventory or no SSH port (22) configured"}), 404

    # Per-host credentials from the encrypted store. No global default fallback.
    try:
        macros = load_macros()
    except Exception:
        macros = {}
    creds = (macros.get("host_credentials") or {}).get(ip) or {}
    user = (creds.get("user") or "root").strip() or "root"
    password = creds.get("password") or ""
    if not password:
        return jsonify({
            "error": f"no SSH password configured for {ip} — open ⚙️ Macros → Host Credentials and add one"
        }), 400

    ssh_cmd = [find_plink(), "-batch", "-ssh", "-l", user]
    if password:
        ssh_cmd += ["-pw", password]
    ssh_cmd += hostkey_args(ip, user, password)
    ssh_cmd += [ip, "reboot"]

    try:
        subprocess.Popen(
            ssh_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except Exception as e:
        return jsonify({"error": f"spawn failed: {type(e).__name__}: {e}"}), 500
    return jsonify({"ok": True, "host": host_match.get("name", ip), "ip": ip})


@app.route("/api/macro/stream/<task_id>")
def api_macro_stream(task_id):
    """SSE stream: replays any existing buffered output ως initial events, μετά
    pushάρει live bytes & state changes από το _broadcast().
    Format: data: {"ip":"X","kind":"stdout|stderr|state","b64":"...","state":"..."}\\n\\n
    """
    with macro_tasks_lock:
        if task_id not in macro_tasks:
            return jsonify({"error": "task not found"}), 404

    def gen():
        # Subscribe FIRST so we don't miss events while replaying snapshot
        q: queue.Queue = queue.Queue(maxsize=SSE_QUEUE_MAX)
        with sse_subscribers_lock:
            sse_subscribers.setdefault(task_id, []).append(q)
        try:
            # Replay current snapshot — useful για re-open (🕘 last) και fresh tabs
            with macro_tasks_lock:
                task = macro_tasks.get(task_id)
                snap_targets = copy.deepcopy(task.get("per_target", {})) if task else {}
            for ip, ts in snap_targets.items():
                if ts.get("stdout"):
                    yield "data: " + json.dumps({
                        "ip": ip, "kind": "stdout",
                        "b64": base64.b64encode(ts["stdout"].encode("utf-8")).decode("ascii"),
                    }) + "\n\n"
                if ts.get("stderr"):
                    yield "data: " + json.dumps({
                        "ip": ip, "kind": "stderr",
                        "b64": base64.b64encode(ts["stderr"].encode("utf-8")).decode("ascii"),
                    }) + "\n\n"
                yield "data: " + json.dumps({
                    "ip": ip, "kind": "state",
                    "state": ts.get("state", "queued"),
                    "returncode": ts.get("returncode"),
                }) + "\n\n"

            # Live events — keepalive every 15s so proxies/browsers don't drop us
            while True:
                try:
                    event = q.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                yield "data: " + json.dumps(event) + "\n\n"
        finally:
            with sse_subscribers_lock:
                lst = sse_subscribers.get(task_id, [])
                if q in lst:
                    lst.remove(q)
                if not lst:
                    sse_subscribers.pop(task_id, None)

    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/api/macro/tasks")
def api_macro_tasks():
    """List recent task IDs (for debugging / history)."""
    with macro_tasks_lock:
        items = []
        for tid, t in macro_tasks.items():
            states = [pt.get("state") for pt in t.get("per_target", {}).values()]
            items.append({
                "task_id": tid,
                "macro_id": t.get("macro_id"),
                "macro_name": t.get("macro_name"),
                "started_at": t.get("started_at"),
                "target_count": len(states),
                "running": sum(1 for s in states if s in ("running", "queued")),
                "done": sum(1 for s in states if s == "done"),
                "failed": sum(1 for s in states if s in ("failed", "timeout", "error")),
            })
    items.sort(key=lambda x: x.get("started_at") or "", reverse=True)
    return jsonify({"tasks": items[:50]})


# ─── Admin (config) endpoints ────────────────────────────────────────────
# These return the FULL macros object incl. passwords. Bind only to 127.0.0.1
# (Flask already does) so they're not reachable off-box.

ALLOWED_MACRO_KEYS = {
    "id", "name", "icon", "description", "command",
    "targets", "confirm_required",
}
ALLOWED_TOPLEVEL_KEYS = {
    "host_credentials", "macros",
}


def _sanitize_macros_payload(payload: dict) -> dict:
    """Clean an incoming admin PUT: drop unknown keys, coerce types, validate ids unique.

    Per-host credentials are the only credential source (no global default,
    no per-macro override). Schema:
      host_credentials = { "<ip>": {"user": "<str>", "password": "<str>"} }
    """
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    out: dict = {}
    for k, v in payload.items():
        if k in ALLOWED_TOPLEVEL_KEYS:
            out[k] = v
    out.setdefault("macros", [])
    if not isinstance(out["macros"], list):
        raise ValueError("'macros' must be an array")

    # host_credentials
    raw_hc = out.get("host_credentials") or {}
    if not isinstance(raw_hc, dict):
        raise ValueError("'host_credentials' must be an object {ip: {user, password}}")
    clean_hc: dict = {}
    for ip, entry in raw_hc.items():
        if not isinstance(ip, str) or not ip.strip():
            continue
        ip_key = ip.strip()
        if not isinstance(entry, dict):
            raise ValueError(f"host_credentials[{ip_key}] must be an object")
        user = str(entry.get("user") or "root").strip() or "root"
        password = entry.get("password")
        if password is None:
            password = ""
        clean_hc[ip_key] = {"user": user, "password": str(password)}
    out["host_credentials"] = clean_hc

    # macros
    seen_ids: set[str] = set()
    cleaned: list[dict] = []
    for raw in out["macros"]:
        if not isinstance(raw, dict):
            raise ValueError("each macro must be an object")
        m: dict = {}
        for k, v in raw.items():
            if k in ALLOWED_MACRO_KEYS:
                m[k] = v
        mid = (m.get("id") or "").strip()
        if not mid:
            raise ValueError("macro 'id' is required and non-empty")
        if mid in seen_ids:
            raise ValueError(f"duplicate macro id: {mid}")
        seen_ids.add(mid)
        m["id"] = mid
        m.setdefault("name", mid)
        m.setdefault("command", "")
        m["confirm_required"] = bool(m.get("confirm_required"))
        # Targets: list of non-empty strings
        targets = m.get("targets") or []
        if isinstance(targets, str):
            targets = [t.strip() for t in targets.replace(",", "\n").split("\n")]
        if not isinstance(targets, list):
            raise ValueError(f"macro '{mid}': targets must be list or string")
        m["targets"] = [t.strip() for t in targets if isinstance(t, str) and t.strip()]
        cleaned.append(m)
    out["macros"] = cleaned

    return out


@app.route("/api/macros/admin", methods=["GET"])
def api_macros_admin_get():
    """Full config including passwords. For the in-UI config panel."""
    try:
        return jsonify(load_macros())
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/macros/admin", methods=["PUT"])
def api_macros_admin_put():
    """Replace the entire macros config (encrypted on disk)."""
    body = request.get_json(silent=True)
    if body is None:
        return jsonify({"error": "JSON body required"}), 400
    try:
        clean = _sanitize_macros_payload(body)
        save_macros(clean)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": f"save failed: {e}"}), 500
    return jsonify({"ok": True, "count": len(clean.get("macros", []))})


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
    global tray_icon
    import pystray

    def on_open(icon, item):
        webbrowser.open(f"http://127.0.0.1:{PORT}")

    def on_refresh(icon, item):
        run_checks_async()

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
    tray_icon = icon
    icon.run()


def run_flask():
    # threaded=True is required: SSE keeps a long-running HTTP connection per drawer,
    # χωρίς αυτό θα blockάρει όλα τα άλλα requests μέχρι να κλείσει ο stream.
    app.run(host="127.0.0.1", port=PORT, debug=False, use_reloader=False, threaded=True)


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
