const REFRESH_MS = 5000;
const MACROS_REFRESH_MS = 30000;        // re-fetch macros.json every 30s (hot-reload)
const dashboard = document.getElementById('dashboard');
const macrosPanel = document.getElementById('macros-panel');
const lastCheckEl = document.getElementById('last-check');
const summaryEl = document.getElementById('summary');
const indicatorEl = document.getElementById('indicator');
const intervalEl = document.getElementById('interval');
const refreshBtn = document.getElementById('refresh');
const drawer = document.getElementById('output-drawer');
const drawerBody = document.getElementById('drawer-body');
const drawerSub = document.getElementById('drawer-sub');
const drawerTitle = document.querySelector('#output-drawer .drawer-title');
const drawerClose = document.getElementById('drawer-close');

const PORT_LABELS = {
  22:    { label: 'SSH',    icon: '⌨️' },
  25:    { label: 'SMTP',   icon: '✉️' },
  53:    { label: 'DNS',    icon: '🔤' },
  80:    { label: 'HTTP',   icon: '🌐' },
  111:   { label: 'RPC',    icon: '🔧' },
  139:   { label: 'SMB',    icon: '📂' },
  443:   { label: 'HTTPS',  icon: '🔒' },
  445:   { label: 'SMB',    icon: '📂' },
  1935:  { label: 'RTMP',   icon: '🎬' },
  3306:  { label: 'MariaDB',icon: '🗄️' },
  3389:  { label: 'RDP',    icon: '🖥️' },
  5060:  { label: 'SIP',    icon: '📞' },
  5061:  { label: 'SIP-TLS',icon: '📞' },
  5335:  { label: 'unbound',icon: '🔤' },
  5355:  { label: 'LLMNR',  icon: '🔤' },
  6379:  { label: 'Redis',  icon: '🗄️' },
  6600:  { label: 'MPD',    icon: '🎶' },
  8006:  { label: 'Proxmox',icon: '🖥️' },
  30003: { label: 'SBS-1',  icon: '✈️' },
  30005: { label: 'beast',  icon: '✈️' },
  30105: { label: 'FA-MLAT',icon: '📡' },
  30106: { label: 'FA-MLAT',icon: '📡' },
  30154: { label: 'ADSBx',  icon: '📡' },
  30156: { label: 'ADSBx',  icon: '📡' },
  30157: { label: 'ADSBx-mlat', icon: '📡' },
  30334: { label: 'FR24-beast', icon: '✈️' },
  31003: { label: 'mlat-client', icon: '📡' },
};

function escapeHtml(s) {
  return String(s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;')
    .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function portFromUrl(url) {
  try {
    const u = new URL(url);
    if (u.port) return u.port;
    return u.protocol === 'https:' ? '443' : '80';
  } catch (e) {
    return null;
  }
}

function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d) return `${d}d ${h}h`;
  if (h) return `${h}h ${m}m`;
  if (m) return `${m}m`;
  return `${sec}s`;
}

function renderHost(h) {
  const cls = h.alive ? '' : 'dead';
  const status = h.alive
    ? '<span class="status up">● UP</span>'
    : '<span class="status down">● DOWN</span>';
  // Sub-line under the IP: how long in the current state + best ping RTT.
  const subBits = [];
  if (h.since_epoch) subBits.push((h.alive ? 'up ' : 'down ') + fmtDur(Date.now() / 1000 - h.since_epoch));
  if (h.alive && Number.isFinite(h.rtt_ms)) subBits.push(`${h.rtt_ms} ms`);
  const subLine = subBits.length
    ? `<span class="host-sub ${h.alive ? '' : 'bad'}">· ${subBits.join(' · ')}</span>`
    : '';
  // Reboot button only on hosts with SSH (port 22) declared στο hosts.json
  const hasSsh = h.ports && Object.prototype.hasOwnProperty.call(h.ports, '22');
  const rebootBtn = hasSsh
    ? `<button class="host-reboot" data-ip="${escapeHtml(h.ip)}" data-name="${escapeHtml(h.name)}" title="SSH reboot ${escapeHtml(h.name)}">⟲</button>`
    : '';

  const linkPorts = new Set();
  const serviceRows = (h.links || []).map(l => {
    const port = portFromUrl(l.url);
    if (port) linkPorts.add(String(port));
    const portOk = port && h.ports && h.ports[String(port)];
    const portCls = portOk === true ? 'open' : portOk === false ? 'closed' : 'unknown';
    const dot = portOk === true ? '●' : portOk === false ? '●' : '○';
    return `
      <a class="service" href="${escapeHtml(l.url)}" target="_blank" rel="noopener noreferrer">
        <span class="svc-icon">${escapeHtml(l.icon || '↗')}</span>
        <span class="svc-body">
          <span class="svc-name">${escapeHtml(l.label)}</span>
          <span class="svc-port ${portCls}">${dot} :${escapeHtml(port || '?')}</span>
        </span>
      </a>`;
  }).join('');

  const otherPorts = Object.entries(h.ports || {})
    .filter(([p]) => !linkPorts.has(String(p)))
    .map(([p, ok]) => {
      const meta = PORT_LABELS[p] || PORT_LABELS[Number(p)] || null;
      const inner = meta
        ? `${meta.icon} <span class="p-name">${escapeHtml(meta.label)}</span> <span class="p-num">:${escapeHtml(p)}</span>`
        : `<span class="p-num">:${escapeHtml(p)}</span>`;
      return `<span class="port ${ok ? 'open' : 'closed'}" title="${escapeHtml(meta ? meta.label + ' on port ' + p : 'port ' + p)}">${inner}</span>`;
    }).join('');

  return `
    <div class="host ${cls}">
      <div class="host-head">
        <div>
          <div class="host-name">${escapeHtml(h.name)}</div>
          <div class="host-ip">${escapeHtml(h.ip)} ${subLine}</div>
        </div>
        <div class="host-actions">
          ${rebootBtn}
          ${status}
        </div>
      </div>
      ${serviceRows ? '<div class="services">' + serviceRows + '</div>' : ''}
      ${otherPorts ? '<div class="other-ports"><span class="other-label">other</span>' + otherPorts + '</div>' : ''}
    </div>`;
}

async function rebootHost(ip, name) {
  if (!confirm(`Reboot host "${name}" (${ip})?\n\nThis sends 'reboot' over SSH (root). Connection drops immediately.`)) return;
  try {
    const r = await fetch('/api/host/reboot', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ip }),
    });
    const data = await r.json();
    if (data.error) {
      alert(`Reboot failed: ${data.error}`);
    } else {
      alert(`✓ Reboot sent to ${name} (${ip})`);
    }
  } catch (e) {
    alert('Network error: ' + e.message);
  }
}

dashboard.addEventListener('click', e => {
  if (e.target.classList.contains('host-reboot')) {
    e.preventDefault();
    rebootHost(e.target.dataset.ip, e.target.dataset.name);
  }
});

function renderGroup(g) {
  return `
    <section class="group">
      <h2>${escapeHtml(g.icon || '')} ${escapeHtml(g.name)}</h2>
      <div class="hosts">${g.hosts.map(renderHost).join('')}</div>
    </section>`;
}

async function loadStatus() {
  try {
    const r = await fetch('/api/status', { cache: 'no-store' });
    const data = await r.json();
    if (!data.groups || !data.groups.length) {
      dashboard.innerHTML = '<div class="loading">Περιμένω πρώτο check…</div>';
      return;
    }
    dashboard.innerHTML = data.groups.map(renderGroup).join('');
    let up = 0, total = 0;
    for (const g of data.groups) for (const h of (g.hosts || [])) { total++; if (h.alive) up++; }
    summaryEl.textContent = `${up}/${total} up`;
    summaryEl.className = 'summary ' + (up === total ? 'all-up' : 'some-down');
    lastCheckEl.textContent = data.last_check ? `Last check: ${data.last_check}` : '—';
    indicatorEl.className = 'dot ' + (data.checking ? 'checking' : 'idle');
    indicatorEl.title = data.checking ? 'checking…' : 'idle';
    intervalEl.textContent = data.interval;
  } catch (e) {
    dashboard.innerHTML = `<div class="loading">Σφάλμα: ${escapeHtml(e.message)}</div>`;
  }
}

refreshBtn.addEventListener('click', async () => {
  await fetch('/api/refresh', { method: 'POST' });
  setTimeout(loadStatus, 600);
});

// ─── Macros ───────────────────────────────────────────────────────────────
let activeTaskId = null;
const lastTaskByMacro = {};   // macro_id → { task_id, started_at, summary }

function renderMacroCard(m) {
  const targetCount = m.target_count ?? (m.targets || []).length;
  const targetWord = targetCount === 1 ? 'target' : 'targets';
  const last = lastTaskByMacro[m.id];
  const lastBtn = last
    ? `<button class="macro-last"
                data-task="${escapeHtml(last.task_id)}"
                data-name="${escapeHtml(m.name || m.id)}"
                title="Re-open output of last run (${escapeHtml(last.started_at || '')})">🕘 last</button>`
    : '';
  return `
    <div class="macro" data-id="${escapeHtml(m.id)}">
      <div class="macro-head">
        <span class="macro-icon">${escapeHtml(m.icon || '▶')}</span>
        <div class="macro-titles">
          <div class="macro-name">${escapeHtml(m.name || m.id)}</div>
          ${m.description ? `<div class="macro-desc">${escapeHtml(m.description)}</div>` : ''}
        </div>
        ${lastBtn}
        <button class="macro-run"
                data-id="${escapeHtml(m.id)}"
                data-confirm="${m.confirm_required ? '1' : '0'}"
                data-name="${escapeHtml(m.name || m.id)}"
                title="Run on ${targetCount} ${targetWord}">▶ Run</button>
      </div>
      <div class="macro-cmd"><code>${escapeHtml(m.command || '')}</code></div>
      <div class="macro-foot">
        <span class="macro-targets">${targetCount} ${targetWord}</span>
        ${last ? `<span class="macro-last-time">last ${escapeHtml(last.started_at || '').slice(11) || '—'}</span>` : ''}
      </div>
    </div>`;
}

async function refreshLastTaskMap() {
  try {
    const r = await fetch('/api/macro/tasks', { cache: 'no-store' });
    const data = await r.json();
    // /api/macro/tasks returns tasks sorted newest-first; first match per macro_id wins.
    const seen = new Set();
    for (const t of (data.tasks || [])) {
      if (!t.macro_id || seen.has(t.macro_id)) continue;
      seen.add(t.macro_id);
      lastTaskByMacro[t.macro_id] = {
        task_id: t.task_id,
        started_at: t.started_at,
      };
    }
  } catch (e) {
    /* tolerate failures — history is optional */
  }
}

async function loadMacros() {
  try {
    await refreshLastTaskMap();
    const r = await fetch('/api/macros', { cache: 'no-store' });
    const data = await r.json();
    const list = data.macros || [];
    if (list.length === 0) {
      macrosPanel.innerHTML = '';
      return;
    }
    macrosPanel.innerHTML = `
      <section class="group macros-group">
        <h2>⚡ Macros</h2>
        <div class="macros">${list.map(renderMacroCard).join('')}</div>
      </section>`;
    macrosPanel.querySelectorAll('.macro-run').forEach(btn => {
      btn.addEventListener('click', () => {
        const id = btn.dataset.id;
        const needsConfirm = btn.dataset.confirm === '1';
        const name = btn.dataset.name;
        runMacro(id, name, needsConfirm);
      });
    });
    macrosPanel.querySelectorAll('.macro-last').forEach(btn => {
      btn.addEventListener('click', () => {
        openDrawer(btn.dataset.task, btn.dataset.name);
      });
    });
  } catch (e) {
    console.error('loadMacros failed:', e);
  }
}

async function runMacro(macroId, macroName, needsConfirm) {
  if (needsConfirm && !confirm(`Run macro "${macroName}"?\n\nThis will execute the SSH command on all targets.`)) {
    return;
  }
  try {
    const r = await fetch('/api/macro/run', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ macro_id: macroId }),
    });
    const data = await r.json();
    if (data.error) {
      alert('Error: ' + data.error);
      return;
    }
    // Remember this as the "last run" for this macro so the 🕘 button surfaces it.
    lastTaskByMacro[macroId] = { task_id: data.task_id, started_at: new Date().toISOString().replace('T', ' ').slice(0, 19) };
    openDrawer(data.task_id, macroName);
  } catch (e) {
    alert('Network error: ' + e.message);
  }
}

function openDrawer(taskId, macroName) {
  activeTaskId = taskId;
  drawer.classList.add('open');
  drawer.setAttribute('aria-hidden', 'false');
  drawerTitle.textContent = macroName || 'Macro output';
  drawerSub.textContent = `task ${taskId}`;
  drawerBody.innerHTML = '';
  disposeAllTerminals();
  startStreaming(taskId);
  // After terminals are appended by SSE events, refit on next tick
  setTimeout(() => {
    for (const ip of Object.keys(targetTerms)) {
      try { targetTerms[ip].fitAddon.fit(); } catch (_) {}
    }
  }, 50);
}

function closeDrawer() {
  drawer.classList.remove('open');
  drawer.setAttribute('aria-hidden', 'true');
  activeTaskId = null;
  stopStreaming();
  disposeAllTerminals();
}
drawerClose.addEventListener('click', closeDrawer);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && drawer.classList.contains('open')) closeDrawer();
});

document.getElementById('drawer-close-all').addEventListener('click', async () => {
  if (!activeTaskId) return;
  try {
    const r = await fetch(`/api/macro/kill_all/${encodeURIComponent(activeTaskId)}`, { method: 'POST' });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      alert(`Close all failed (${r.status}): ${data.error || ''}`);
    }
  } catch (e) {
    alert('Network error: ' + e.message);
  }
});

// ─── xterm.js terminals per target ────────────────────────────────────────
// One Terminal + FitAddon per ip. Bytes arrive via SSE, decode base64 → Uint8Array → term.write().
// User keystrokes via term.onData → POST /api/macro/stdin (raw, no auto-newline).

const STATE_LABEL = {
  queued:  'queued',
  running: 'running',
  done:    'done',
  killed:  'killed',
  failed:  'failed',
  timeout: 'timeout',
  error:   'error',
};
const STATE_CLASS = {
  queued:  'queued',
  running: 'running',
  done:    'ok',
  killed:  'killed',
  failed:  'fail',
  timeout: 'fail',
  error:   'fail',
};

const targetTerms = {};   // ip → { term, fitAddon, wrapper, stateEl }

async function sendStdin(taskId, ip, text) {
  try {
    await fetch(`/api/macro/stdin/${encodeURIComponent(taskId)}/${encodeURIComponent(ip)}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ text }),
    });
  } catch (e) {
    // Per-keystroke alerts would be noisy — log silently. The terminal will look frozen
    // if the proc died, which is signal enough.
    console.warn('stdin send failed:', e);
  }
}

function getOrCreateTerminal(ip, taskId) {
  if (targetTerms[ip]) return targetTerms[ip];

  const wrapper = document.createElement('div');
  wrapper.className = 'target-term-wrap queued';
  wrapper.dataset.ip = ip;
  wrapper.innerHTML = `
    <div class="target-head">
      <span class="target-ip">${escapeHtml(ip)}</span>
      <span class="target-state">queued</span>
      <button class="target-kill" title="Kill SSH (force-disconnect)">✕</button>
    </div>
    <div class="target-term"></div>
  `;
  drawerBody.appendChild(wrapper);
  const stateEl = wrapper.querySelector('.target-state');
  const termEl = wrapper.querySelector('.target-term');
  const killBtn = wrapper.querySelector('.target-kill');
  killBtn.addEventListener('click', () => killTarget(taskId, ip));

  const term = new Terminal({
    convertEol: true,        // remote sends \n; PTY also adds \r — convertEol normalizes
    cursorBlink: true,
    fontFamily: 'Cascadia Mono, Consolas, Menlo, monospace',
    fontSize: 12,
    scrollback: 5000,
    theme: {
      background: '#0d1117',
      foreground: '#e6edf3',
      cursor: '#58a6ff',
      selectionBackground: '#264f78',
    },
  });
  const fitAddon = new FitAddon.FitAddon();
  term.loadAddon(fitAddon);
  term.open(termEl);
  try { fitAddon.fit(); } catch (_) {}

  term.onData(data => sendStdin(taskId, ip, data));

  targetTerms[ip] = { term, fitAddon, wrapper, stateEl };
  return targetTerms[ip];
}

function setTargetState(ip, state, returncode) {
  const t = targetTerms[ip];
  if (!t) return;
  const cls = STATE_CLASS[state] || 'queued';
  t.wrapper.className = `target-term-wrap ${cls}`;
  const rc = (returncode !== null && returncode !== undefined) ? ` · exit ${returncode}` : '';
  t.stateEl.textContent = (STATE_LABEL[state] || state) + rc;
  // Kill button only meaningful while alive (queued/running)
  const killBtn = t.wrapper.querySelector('.target-kill');
  if (killBtn) {
    killBtn.style.display = (state === 'queued' || state === 'running') ? '' : 'none';
  }
}

async function killTarget(taskId, ip) {
  try {
    const r = await fetch(`/api/macro/kill/${encodeURIComponent(taskId)}/${encodeURIComponent(ip)}`, {
      method: 'POST',
    });
    if (!r.ok) {
      const data = await r.json().catch(() => ({}));
      alert(`Kill failed (${r.status}): ${data.error || ''}`);
    }
  } catch (e) {
    alert('Network error killing target: ' + e.message);
  }
}

function disposeAllTerminals() {
  for (const ip of Object.keys(targetTerms)) {
    try { targetTerms[ip].term.dispose(); } catch (_) {}
    delete targetTerms[ip];
  }
}

function b64ToBytes(b64) {
  const bin = atob(b64);
  const u8 = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
  return u8;
}

let activeSSE = null;

function startStreaming(taskId) {
  if (activeSSE) { try { activeSSE.close(); } catch (_) {} activeSSE = null; }
  const es = new EventSource(`/api/macro/stream/${encodeURIComponent(taskId)}`);
  activeSSE = es;
  es.onmessage = ev => {
    if (activeTaskId !== taskId) return;
    let event;
    try { event = JSON.parse(ev.data); } catch (_) { return; }
    const ip = event.ip;
    if (!ip) return;
    const t = getOrCreateTerminal(ip, taskId);
    if (event.kind === 'stdout' || event.kind === 'stderr') {
      t.term.write(b64ToBytes(event.b64));
    } else if (event.kind === 'state') {
      setTargetState(ip, event.state, event.returncode);
    }
  };
  es.onerror = () => {
    // EventSource auto-reconnects; if connection is permanently gone, we just stop.
  };
}

function stopStreaming() {
  if (activeSSE) { try { activeSSE.close(); } catch (_) {} activeSSE = null; }
}

window.addEventListener('resize', () => {
  for (const ip of Object.keys(targetTerms)) {
    try { targetTerms[ip].fitAddon.fit(); } catch (_) {}
  }
});

// ─── Config modal (CRUD over /api/macros/admin) ───────────────────────────
const configModal = document.getElementById('config-modal');
const configList = document.getElementById('cfg-list');
const hostsList = document.getElementById('cfg-hosts');
const cfgStatus = document.getElementById('cfg-status');
const macroRowTpl = document.getElementById('macro-row-tpl');
const hostCredRowTpl = document.getElementById('host-cred-row-tpl');

function openConfig() {
  configModal.classList.add('open');
  configModal.setAttribute('aria-hidden', 'false');
  loadConfig();
}

function closeConfig() {
  configModal.classList.remove('open');
  configModal.setAttribute('aria-hidden', 'true');
  cfgStatus.textContent = '';
}

document.getElementById('open-config').addEventListener('click', openConfig);
document.getElementById('config-close').addEventListener('click', closeConfig);
document.getElementById('cfg-cancel').addEventListener('click', closeConfig);
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && configModal.classList.contains('open')) closeConfig();
});

function makeRow(m) {
  const node = macroRowTpl.content.firstElementChild.cloneNode(true);
  const set = (f, v) => { const el = node.querySelector(`[data-f="${f}"]`); if (el) {
    if (el.type === 'checkbox') el.checked = !!v;
    else el.value = (v === undefined || v === null) ? '' : v;
  }};
  set('icon', m.icon);
  set('id', m.id);
  set('name', m.name);
  set('confirm_required', m.confirm_required);
  set('description', m.description);
  set('command', m.command);
  set('targets', Array.isArray(m.targets) ? m.targets.join('\n') : (m.targets || ''));
  node.querySelector('.row-del').addEventListener('click', () => {
    if (confirm(`Delete macro "${node.querySelector('[data-f="id"]').value}"?`)) node.remove();
  });
  return node;
}

function rowToMacro(node) {
  const get = f => node.querySelector(`[data-f="${f}"]`);
  const targetsRaw = get('targets').value || '';
  const targets = targetsRaw.split(/[\n,]+/).map(s => s.trim()).filter(Boolean);
  return {
    id: get('id').value.trim(),
    name: get('name').value.trim(),
    icon: get('icon').value.trim(),
    description: get('description').value.trim(),
    command: get('command').value,
    confirm_required: get('confirm_required').checked,
    targets,
  };
}

function makeHostRow(ip, user, password, hasPassword) {
  const node = hostCredRowTpl.content.firstElementChild.cloneNode(true);
  node.querySelector('[data-f="ip"]').value = ip || '';
  node.querySelector('[data-f="user"]').value = user || 'root';
  const passEl = node.querySelector('[data-f="password"]');
  passEl.value = password || '';
  // If the row arrived from /admin without the actual password (which shouldn't
  // happen — admin endpoint returns full creds — but defensively), surface a hint
  // so the user knows the password is set even though the field looks blank.
  if (!password && hasPassword) {
    passEl.placeholder = '(password set — re-enter to change)';
  }
  node.querySelector('.host-del').addEventListener('click', () => {
    if (confirm(`Delete credentials for "${node.querySelector('[data-f="ip"]').value}"?`)) node.remove();
  });
  return node;
}

function rowToHostCred(node) {
  const ip = node.querySelector('[data-f="ip"]').value.trim();
  const user = node.querySelector('[data-f="user"]').value.trim() || 'root';
  const password = node.querySelector('[data-f="password"]').value;
  return { ip, user, password };
}

async function loadConfig() {
  cfgStatus.textContent = 'Loading…';
  try {
    const r = await fetch('/api/macros/admin', { cache: 'no-store' });
    const data = await r.json();
    if (data.error) throw new Error(data.error);

    configList.innerHTML = '';
    for (const m of (data.macros || [])) configList.appendChild(makeRow(m));

    hostsList.innerHTML = '';
    const hc = data.host_credentials || {};
    const ips = Object.keys(hc).sort();
    for (const ip of ips) {
      const entry = hc[ip] || {};
      hostsList.appendChild(makeHostRow(ip, entry.user, entry.password, !!entry.has_password));
    }

    cfgStatus.textContent = `${(data.macros || []).length} macros · ${ips.length} host creds loaded`;
  } catch (e) {
    cfgStatus.textContent = 'Load error: ' + e.message;
  }
}

document.getElementById('cfg-add').addEventListener('click', () => {
  const node = makeRow({ id: '', name: '', icon: '▶', command: '', targets: [], confirm_required: false });
  configList.appendChild(node);
  node.querySelector('[data-f="id"]').focus();
});

document.getElementById('cfg-host-add').addEventListener('click', () => {
  const node = makeHostRow('', 'root', '', false);
  hostsList.appendChild(node);
  node.querySelector('[data-f="ip"]').focus();
});

document.getElementById('cfg-save').addEventListener('click', async () => {
  const macros = Array.from(configList.querySelectorAll('.cfg-row')).map(rowToMacro);
  const ids = macros.map(m => m.id);
  const dupes = ids.filter((id, i) => id && ids.indexOf(id) !== i);
  if (dupes.length) { cfgStatus.textContent = 'Duplicate macro ids: ' + dupes.join(', '); return; }
  const blank = macros.findIndex(m => !m.id);
  if (blank >= 0) { cfgStatus.textContent = `Macro row ${blank + 1}: id is required`; return; }

  const hostRows = Array.from(hostsList.querySelectorAll('.cfg-host-row')).map(rowToHostCred);
  const host_credentials = {};
  const seenIps = new Set();
  for (let i = 0; i < hostRows.length; i++) {
    const { ip, user, password } = hostRows[i];
    if (!ip) { cfgStatus.textContent = `Host row ${i + 1}: IP is required`; return; }
    if (seenIps.has(ip)) { cfgStatus.textContent = `Duplicate host credential IP: ${ip}`; return; }
    seenIps.add(ip);
    host_credentials[ip] = { user, password };
  }

  const payload = { host_credentials, macros };
  cfgStatus.textContent = 'Saving…';
  try {
    const r = await fetch('/api/macros/admin', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    const data = await r.json();
    if (data.error) { cfgStatus.textContent = 'Save error: ' + data.error; return; }
    cfgStatus.textContent = `Saved ${data.count} macros + ${Object.keys(host_credentials).length} host creds (encrypted)`;
    loadMacros();   // refresh the dashboard panel
    setTimeout(closeConfig, 700);
  } catch (e) {
    cfgStatus.textContent = 'Network error: ' + e.message;
  }
});

loadStatus();
loadMacros();
setInterval(loadStatus, REFRESH_MS);
setInterval(loadMacros, MACROS_REFRESH_MS);
