const REFRESH_MS = 5000;
const dashboard = document.getElementById('dashboard');
const lastCheckEl = document.getElementById('last-check');
const indicatorEl = document.getElementById('indicator');
const intervalEl = document.getElementById('interval');
const refreshBtn = document.getElementById('refresh');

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

function renderHost(h) {
  const cls = h.alive ? '' : 'dead';
  const status = h.alive
    ? '<span class="status up">● UP</span>'
    : '<span class="status down">● DOWN</span>';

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
          <div class="host-ip">${escapeHtml(h.ip)}</div>
        </div>
        ${status}
      </div>
      ${serviceRows ? '<div class="services">' + serviceRows + '</div>' : ''}
      ${otherPorts ? '<div class="other-ports"><span class="other-label">other</span>' + otherPorts + '</div>' : ''}
    </div>`;
}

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

loadStatus();
setInterval(loadStatus, REFRESH_MS);
