# NetMonitor

A lightweight Windows dashboard for your home LAN. Single-file `.exe`, system-tray icon, one-click access to all your network web UIs (Proxmox, Home Assistant, NAS, ESPHome, WLED, routers, etc.) — no Docker, no YAML, no server.

![dashboard](docs/screenshot.png)

## Why

You manage 10–20 services on your home LAN. You don't want to bookmark each one. You don't want to spin up a Docker container with Homepage/Heimdall just to have a dashboard. You want a `.exe` that lives in your tray, polls your hosts, and gives you one-click links.

That's NetMonitor.

## Features

- **Single executable** (~19MB) — no Python install required for end users
- **System tray icon** — left-click to open the dashboard, right-click for menu, quit cleanly
- **Live host status** — ping + TCP fallback (handles ESP / WLED / embedded devices that rate-limit ICMP)
- **Per-service rows** — each web UI gets its own row with icon, label, port, status dot
- **Labelled "OTHER" ports** — ports without a link still show with a friendly name (`⌨️ SSH :22`, `🖥️ RDP :3389`, `🎶 MPD :6600`, etc.)
- **Hot-reload inventory** — edit `hosts.json` and the dashboard picks up changes within 60s. No rebuild needed.
- **Network-friendly** — capped concurrency + per-host jitter, so 30 hosts don't get pinged in the same millisecond.
- **Single-instance** — running it twice just opens the browser to the existing instance.
- **Cross-origin safe links** — sends `rel="noopener noreferrer"` and `<meta name="referrer">` so links to apps like qBittorrent that have CSRF/Host-header checks don't return 401.

## Install (end user)

1. Download `NetMonitor.exe` from the [releases page](../../releases) (or build it yourself — see below).
2. Drop it anywhere (e.g. `C:\Tools\NetMonitor\`).
3. Double-click. The first run creates `hosts.json` next to the `.exe` from the bundled example.
4. Edit `hosts.json` — add your real IPs, services, and links. Save.
5. Click ↻ Refresh in the dashboard, or wait up to 60s.

That's it. To make it auto-start at login, drop a shortcut into `shell:startup`.

## Configure: `hosts.json`

The dashboard reads this file every check cycle. Edit it freely; no rebuild needed.

```jsonc
{
  "groups": [
    {
      "name": "Servers",
      "icon": "💻",
      "hosts": [
        {
          "name": "Home Assistant",
          "ip": "192.168.1.20",
          "ports": [8123, 22],
          "links": [
            { "label": "Home Assistant", "url": "http://192.168.1.20:8123", "icon": "🏠" }
          ]
        }
      ]
    }
  ]
}
```

### Field reference

- `name` — group label or host display name (any text, supports emoji)
- `icon` — emoji shown next to the label (purely decorative)
- `ip` — the IP address to ping. Hostnames work too if your machine resolves them.
- `ports` — TCP ports to probe. They show in the "OTHER" row with friendly labels (see [`PORT_LABELS`](static/app.js) for the built-in map). Add common ports here so the user sees `⌨️ SSH :22` instead of `:22`.
- `links` — clickable rows. Each one opens its `url` in a new tab. The `port` from the URL is automatically extracted and shown under the row, color-coded by reachability.

### What NOT to put in `ports`

- **Localhost-only services** — anything bound to `127.0.0.1` will always show as closed because the check happens from the machine running NetMonitor, not from inside the host.
- **UDP-only services** — port checks are TCP. SIP-UDP `5060` will always show closed; use SIP-TLS `5061` instead.
- **Credentials / secrets** — `hosts.json` is plaintext and gets committed if you're not careful.

## Build from source

Requires Python 3.10+. Tested on Windows 11 with Python 3.13.

```cmd
git clone https://github.com/<your-handle>/NetMonitor.git
cd NetMonitor
build.bat
```

The first run of `build.bat` creates a venv, installs Flask + pystray + Pillow + PyInstaller, then bundles everything into `dist\NetMonitor.exe`. Subsequent rebuilds reuse the venv.

For development (no rebuild needed when editing `app.py` / templates / static):

```cmd
run.bat
```

This starts the Flask dev server with auto-reload off; edit and Ctrl+C to restart.

## Tunables (`app.py`)

| Setting | Default | What it does |
|---|---|---|
| `CHECK_INTERVAL` | `60` | Seconds between full host sweeps |
| `MAX_PARALLEL_CHECKS` | `4` | Cap on concurrent ping/TCP probes — keep low to avoid bursting your AP |
| `HOST_JITTER_MS` | `(50, 300)` | Random delay range (ms) before each host's probe starts |
| `PORT` | `5005` | Local Flask server port |

In `static/app.js`:

| Setting | Default | What it does |
|---|---|---|
| `REFRESH_MS` | `5000` | UI poll interval — re-renders cached state, doesn't trigger new probes |
| `PORT_LABELS` | dict | Maps common port numbers to `{label, icon}` for the "OTHER" row badges |

## Architecture

```
┌─────────────┐     poll /api/status (5s)
│   Browser   │ ◄──────────────────────────┐
└─────────────┘                            │
                                           │
                           ┌──────────────────────────┐
                           │  Flask app (port 5005)   │
                           │  - serves dashboard      │
                           │  - serves /api/status    │
                           └──────────────────────────┘
                                           │
                           ┌──────────────────────────┐
                           │  Background worker       │   every 60s
                           │  - ThreadPoolExecutor(4) │
                           │  - ping + TCP probe      │
                           │  - per-host jitter       │
                           └──────────────────────────┘
                                           │
                           ┌──────────────────────────┐
                           │  hosts.json (live)       │
                           └──────────────────────────┘

  System tray (pystray) ─── menu: Open / Refresh / Quit
```

- `app.py` — the whole backend (~250 lines): Flask routes, host probing, tray icon, single-instance check.
- `templates/index.html` — minimal shell.
- `static/app.js` — dashboard rendering, port labels, refresh logic.
- `static/style.css` — dark theme, CSS columns (masonry) layout so cards pack tightly without ragged gaps.
- `hosts.example.json` — sample inventory; bundled into the exe and copied to `hosts.json` on first run.

## Liveness logic (the important bit)

A host is **UP** if:

```
ping replies  OR  any TCP port in its `ports[]` answers
```

Pure ICMP-based liveness gives constant false-DOWN for ESPs and WLEDs because they rate-limit ICMP under load. The TCP-fallback fixes this. Keep it.

`ping_host()` uses `-n 2` (two packets, success on any reply) with a 1500ms wait per packet — gives ARP cache time to resolve on the first probe to a previously-quiet host.

## Cross-origin links to qBittorrent / similar apps

Some apps (qBittorrent, certain admin panels) reject GET requests with cross-origin `Referer` headers — even from whitelisted subnets — and return 401. The dashboard mitigates this two ways:

1. **`<meta name="referrer" content="no-referrer">`** in `index.html`
2. **`rel="noopener noreferrer"`** on every link

If you still get 401, it's the target app's server-side check. For qBittorrent specifically, set in `qBittorrent.conf`:

```ini
WebUI\AuthSubnetWhitelistEnabled=true
WebUI\AuthSubnetWhitelist=192.168.1.0/24
WebUI\LocalHostAuth=false
WebUI\CSRFProtection=false
WebUI\HostHeaderValidation=false
WebUI\ClickjackingProtection=false
```

These checks are paranoia for internet-exposed deployments; on a LAN-only setup they just break legitimate cross-origin links.

## License

MIT — see [LICENSE](LICENSE).

## Acknowledgements

Built with [Flask](https://flask.palletsprojects.com/), [pystray](https://github.com/moses-palmer/pystray), [Pillow](https://python-pillow.org/), and [PyInstaller](https://pyinstaller.org/).
