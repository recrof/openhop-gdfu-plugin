// GDFU Updater: the plugin page. Plain ES module, no build step.
//
// Styling is the dashboard's own: its built stylesheet is located from the
// repeater's index.html and loaded here, so glass-card, btn-*, cfg-*, modal-*
// and the active theme look exactly as they do in the dashboard.

const PLUGIN_ID = decodeURIComponent(location.pathname.split('/')[2] || 'gdfu.updater');
const TOKEN_KEY = 'pymc_jwt_token';
const $ = (sel, root = document) => root.querySelector(sel);

const state = {
  base: null,
  status: null,
  hardware: null,
  hardwareAt: 0,
  radioId: null,
  pauseAll: false,
  firmware: [],
  selectedTarget: null,
  selectedFirmware: null,
  busy: false,
  apiError: null,
  draft: { profile: null, tx_power: null },
  rendered: {},
};

// ---------------------------------------------------------------- helpers

function esc(v) {
  return String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
}
const fmtBytes = (n) => (n >= 1048576 ? `${(n / 1048576).toFixed(2)} MB` : n >= 1024 ? `${(n / 1024).toFixed(1)} KB` : `${n} B`);
const fmtTime = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' });
function fmtDuration(s) {
  s = Math.max(0, Math.round(s));
  const m = Math.floor(s / 60);
  return m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m}:${String(s % 60).padStart(2, '0')}`;
}
function signalBars(rssi) {
  const lit = rssi == null ? 0 : rssi > -70 ? 4 : rssi > -85 ? 3 : rssi > -100 ? 2 : 1;
  return `<span class="gdfu-signal" aria-hidden="true">${[1, 2, 3, 4].map((i) => `<i class="${i <= lit ? 'on' : ''}"></i>`).join('')}</span>`;
}
// Link quality during a transfer, with a hint when the numbers point at a cause.
function linkHtml(job) {
  if (!job.frames) return '';
  const lossPct = (job.lost_frames * 100) / job.frames;
  const parts = [`${job.lost_frames} of ${job.frames} image frames resent (${lossPct.toFixed(2)}%)`];
  if (job.ack_rssi != null) parts.push(`answers at ${Math.round(job.ack_rssi)} dBm (weakest ${Math.round(job.ack_rssi_min)})`);
  if (job.crc_errors) parts.push(`${job.crc_errors} garbled`);
  let hint = '';
  if (lossPct >= 10) {
    if (job.ack_rssi != null && job.ack_rssi > -40) hint = 'Strong signal but frames are lost: the radios are probably too close and overloading each other. Move them a few metres apart or lower the TX power.';
    else if (job.ack_rssi != null && job.ack_rssi < -95) hint = 'Weak signal: check both antennas, raise the TX power or move the radios closer.';
    else if (job.crc_errors > job.lost_frames / 2) hint = 'Many answers arrive garbled: likely interference or overload rather than range.';
  }
  return `<div class="gdfu-muted gdfu-small">Link: ${esc(parts.join(' · '))}</div>${hint ? `<p class="gdfu-warn-text gdfu-small" style="margin:0">${esc(hint)}</p>` : ''}`;
}
function setHtml(id, html) {
  if (state.rendered[id] === html) return false;
  const el = document.getElementById(id);
  // Keep a focused control (open select, typing) from being replaced under the user.
  if (el.contains(document.activeElement) && document.activeElement.matches('select, input') &&
      !document.activeElement.matches('#f-radio, #f-pause-all')) return false;
  state.rendered[id] = html;
  el.innerHTML = html;
  return true;
}

// ------------------------------------------------------------ dashboard look

async function loadDashboardStyles() {
  try {
    const html = await (await fetch('/', { cache: 'no-store' })).text();
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const links = [...doc.querySelectorAll('link[rel="stylesheet"][href*="/assets/"]')];
    const own = $('link[href$="gdfu.css"]');
    for (const l of links) {
      const link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = l.getAttribute('href');
      document.head.insertBefore(link, own);
    }
  } catch {
    // Fallback colours in gdfu.css keep the page readable.
  }
}

// --------------------------------------------------------------------- API

function token() {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

async function discoverApi() {
  const override = new URLSearchParams(location.search).get('api');
  if (override) return override.replace(/\/$/, '');
  const res = await fetch(`/api/plugins/runtime?id=${encodeURIComponent(PLUGIN_ID)}`, {
    headers: { Authorization: `Bearer ${token()}` },
  });
  if (res.status === 401) throw new Error('signin');
  const body = await res.json().catch(() => ({}));
  const runtime = body.runtime || body.data?.runtime || {};
  if (!runtime.api_port) throw new Error('The GDFU Updater service is not running. Start it under System → Plugins.');
  if (runtime.public_api_url) return runtime.public_api_url.replace(/\/$/, '');
  return `${location.protocol}//${location.hostname}:${runtime.api_port}`;
}

async function api(method, path, body, extraHeaders = {}) {
  const headers = { Authorization: `Bearer ${token()}`, ...extraHeaders };
  if (document.visibilityState === 'visible') headers['X-GDFU-Visible'] = '1';
  let payload = body;
  if (body !== undefined && !(body instanceof ArrayBuffer)) {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }
  const res = await fetch(state.base + path, { method, headers, body: payload });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || data.success === false) {
    const err = new Error(data.error || `HTTP ${res.status}`);
    err.status = res.status;
    throw err;
  }
  return data.data;
}

async function act(fn) {
  if (state.busy) return;
  state.busy = true;
  render();
  try {
    await fn();
    await refresh();
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    state.busy = false;
    render();
  }
}

// ------------------------------------------------------------------- modal

function confirmDialog({ title, body, confirm = 'Continue', danger = false }) {
  return new Promise((resolve) => {
    const root = $('#modal-root');
    root.innerHTML = `
      <div class="${danger ? 'modal-backdrop-heavy' : 'modal-backdrop'}" data-close>
        <div class="modal-card max-w-lg" role="dialog" aria-modal="true" aria-labelledby="gdfu-dlg-title" style="max-width:32rem">
          <h3 id="gdfu-dlg-title" class="cfg-section-title" style="margin-bottom:.75rem">${esc(title)}</h3>
          <div class="gdfu-stack" style="font-size:.875rem">${body}</div>
          <div class="modal-actions" style="justify-content:flex-end;margin-top:1rem">
            <button type="button" class="btn-secondary" data-no>Cancel</button>
            <button type="button" class="${danger ? 'btn-danger' : 'btn-primary'}" data-yes>${esc(confirm)}</button>
          </div>
        </div>
      </div>`;
    const done = (v) => {
      root.innerHTML = '';
      resolve(v);
    };
    $('[data-yes]', root).onclick = () => done(true);
    $('[data-no]', root).onclick = () => done(false);
    $('[data-close]', root).onclick = (ev) => ev.target === ev.currentTarget && done(false);
    root.onkeydown = (ev) => ev.key === 'Escape' && done(false);
    $('[data-yes]', root).focus();
  });
}

let toastTimer;
function toast(msg, tone = 'warn') {
  state.apiError = { msg, tone };
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    state.apiError = null;
    render();
  }, 8000);
  render();
}

// ------------------------------------------------------------------ render

const MODE_TEXT = {
  off: ['GDFU mode off', ''],
  entering: ['Taking the radio…', 'busy'],
  ready: ['GDFU mode · listening', 'warn'],
  flashing: ['GDFU mode · flashing', 'busy'],
  leaving: ['Returning the radio…', 'busy'],
};

function modeText(s) {
  if (s.takeover.phase === 'revoking') return ['Cleaning up API token…', 'busy'];
  if (s.takeover.phase === 'fencing') return ['Checking radio recovery…', 'busy'];
  return MODE_TEXT[s.mode] || [s.mode, ''];
}

function render() {
  const s = state.status;
  if (!s) return;
  const [text, tone] = modeText(s);
  const pill = $('#mode-pill');
  pill.textContent = s.simulate ? `${text} (simulation)` : text;
  pill.dataset.tone = tone;
  renderActions(s);
  renderBanner(s);
  renderRadio(s);
  renderTargets(s);
  renderFirmware(s);
  renderFlash(s);
  renderLog(s);
}

function selectedRadio() {
  return state.hardware?.radios?.find((row) => row.radio_id === state.radioId);
}

function radioSummary(s) {
  // When attached (also after a page reload), trust the verified lease, not the picker.
  if (s.mode !== 'off' && s.radio_id) {
    return { radio_type: s.radio_type, mesh_frequency_hz: s.mesh_frequency_hz, supported: true };
  }
  const row = selectedRadio();
  return row ? { ...row, mesh_frequency_hz: row.frequency_hz } : state.hardware?.summary;
}

function radioPicker() {
  const rows = state.hardware.radios;
  const one = rows.length === 1;
  const options = rows.map((row) => {
    const freq = row.frequency_hz == null ? 'frequency unknown' : `${row.frequency_hz / 1e6} MHz`;
    const label = [row.radio_id, row.radio_type, freq];
    if (row.is_default) label.push('default');
    if (!row.supported) label.push(row.reason.replaceAll('_', ' '));
    return `<option value="${esc(row.radio_id)}" ${row.radio_id === state.radioId ? 'selected' : ''} ${row.supported ? '' : 'disabled'}>${esc(label.join(' · '))}</option>`;
  });
  return `<div class="gdfu-field gdfu-picker">
      <label for="f-radio">Radio to use for GDFU</label>
      <select id="f-radio" name="radio_id" class="cfg-select" ${state.busy ? 'disabled' : ''}>
        <option value="" disabled ${state.radioId ? '' : 'selected'}>Select a radio…</option>
        ${options.join('')}
      </select>
    </div>
    <label class="gdfu-row gdfu-pause">
      <input id="f-pause-all" name="pause_all" type="checkbox" ${state.pauseAll ? 'checked' : ''} ${one || state.busy ? 'disabled' : ''}>
      Pause entire mesh
    </label>
    <p class="gdfu-small gdfu-muted">${one ? 'Only one radio is loaded. Repeater will pause the entire mesh.' :
      state.pauseAll ? 'All mesh reception and transmission on this repeater will pause.' :
      'Only the selected radio pauses. Its traffic is not rerouted or queued.'}</p>`;
}

function hardwareReason() {
  const hw = state.hardware?.summary;
  if (!hw) return 'Reading the repeater’s radio configuration…';
  if (!hw.supported) return `GDFU unavailable: ${hw.reason}.`;
  if (state.hardware.requires_radio_id && !selectedRadio()?.supported) return 'Select an available radio first.';
  const s = state.status;
  if (s?.mode === 'off' && modemLink(s) && !modemProfiles(s).some((p) => p.id === selectedProfile(s))) {
    return 'The selected modem profile is unavailable. Choose an available profile.';
  }
  return null;
}

function renderActions(s) {
  let html;
  const reason = hardwareReason();
  if (s.mode === 'off' && s.takeover.phase === 'off') {
    html = `<button class="btn-primary" data-act="enter" ${reason || state.busy ? 'disabled' : ''} title="${esc(reason || '')}">Enter GDFU mode</button>`;
  } else if (s.mode === 'ready') {
    html = `<button class="btn-danger" data-act="exit" ${state.busy ? 'disabled' : ''}>Exit GDFU mode</button>`;
  } else if (s.mode === 'flashing') {
    html = `<button class="btn-danger" disabled title="A transfer is running: cancel it first">Exit GDFU mode</button>`;
  } else {
    html = `<button class="btn-secondary" disabled>${esc(modeText(s)[0])}</button>`;
  }
  if (setHtml('mode-actions', html)) {
    $('[data-act="enter"]')?.addEventListener('click', onEnter);
    $('[data-act="exit"]')?.addEventListener('click', onExit);
  }
}

function renderBanner(s) {
  const parts = [];
  if (state.apiError) {
    parts.push(`<div class="gdfu-banner" data-tone="${state.apiError.tone === 'err' ? 'err' : 'warn'}"><span>${esc(state.apiError.msg)}</span></div>`);
  }
  if (s.error && s.mode === 'off') {
    parts.push(`<div class="gdfu-banner" data-tone="err"><span><strong>GDFU mode stopped.</strong> ${esc(s.error)}</span></div>`);
  }
  if (s.mode === 'ready' || s.mode === 'flashing') {
    const hard = s.hard_deadline ? Math.max(0, s.hard_deadline - s.now) : null;
    const idle = Math.min(s.idle_timeout_s, hard ?? Infinity);
    const auto =
      s.mode === 'flashing'
        ? 'GDFU mode stays on until the transfer ends.'
        : `If this page is closed, the repeater gets its radio back after ${fmtDuration(idle)}.` +
          (hard != null && hard > idle ? ` It gets it back in ${fmtDuration(hard)} at the latest.` : '');
    const selected = s.radio_id ? `<strong>${esc(s.radio_id)}</strong> is in GDFU mode. ` : '';
    const impact = s.simulate ? 'Simulation only. Mesh traffic is unchanged.' :
      s.radio_id && s.pause_all === false ? 'Other radios keep their routes. Traffic for this radio is not rerouted.' :
      'The entire mesh on this repeater is paused.';
    parts.push(`<div class="gdfu-banner"><span>${selected}${impact} ${auto}</span></div>`);
  }
  if (s.takeover.phase === 'revoking') {
    parts.push('<div class="gdfu-banner" data-tone="warn"><span>Temporary API token cleanup is pending. GDFU will retry before allowing another session.</span></div>');
  } else if (s.takeover.phase === 'fencing') {
    parts.push('<div class="gdfu-banner" data-tone="warn"><span>Waiting for Repeater to confirm the radio is back after the previous session.</span></div>');
  } else if (s.mode === 'entering' || s.mode === 'leaving' || s.takeover.phase === 'restoring') {
    const note = s.takeover.note || (s.mode === 'entering' ? 'Requesting the radio lease…' : 'Returning the radio…');
    parts.push(`<div class="gdfu-banner" data-tone="info"><span>${esc(note)}</span></div>`);
  }
  setHtml('banner', parts.join(''));
  $('#banner').style.display = parts.length ? '' : 'none';
}

function profileLabel(p) {
  return `${p.label}${p.validated ? '' : ' (not yet validated upstream)'}`;
}

function modemLink(s) {
  return s.modem || ['modem_usb', 'modem_tcp'].includes(radioSummary(s)?.radio_type);
}

function selectedProfile(s) {
  if (s.modem) return s.profile;
  return Number(state.draft.profile ?? (modemLink(s) ? 3 : s.profile));
}

function modemProfiles(s) {
  const presets = radioSummary(s)?.gfsk_presets;
  return s.profiles.filter((p) => presets
    ? presets.some((item) => item.preset === p.id && item.frequency_hz === p.freq_hz)
    : p.id === 3);
}

function bandWarning(s) {
  const mesh = radioSummary(s)?.mesh_frequency_hz;
  const prof = s.profiles.find((p) => p.id === selectedProfile(s));
  if (!mesh || !prof) return '';
  if (Math.abs(mesh - prof.freq_hz) < 60e6) return '';
  return `<p class="gdfu-small gdfu-warn-text">This repeater’s mesh runs at ${(mesh / 1e6).toFixed(3)} MHz; its antenna and front end may be poor at ${prof.label}.</p>`;
}

function renderRadio(s) {
  const hw = radioSummary(s);
  const picking = s.mode === 'off' && state.hardware?.requires_radio_id;
  const method = state.hardware?.method;
  const modem = modemLink(s);
  const profile = selectedProfile(s);
  const power = state.draft.tx_power ?? s.tx_power;
  const changed = Number(profile) !== s.profile || Number(power) !== s.tx_power;
  const locked = s.mode === 'flashing' || s.mode === 'entering' || s.mode === 'leaving';
  const methodText = {
    lease: 'Repeater radio lease (protocol 2).',
    simulation: 'Simulation: the radio is never touched.',
  }[method] || '';
  const html = `
    <div class="gdfu-card-head">
      <div><h2 class="cfg-section-title">Radio</h2>
      <p class="cfg-section-description">The GDFU link: GFSK 80 kbit/s. The profile must be the one the target’s bootloader was built for.</p></div>
    </div>
    <div class="gdfu-stack">
      ${picking ? radioPicker() : ''}
      <dl class="gdfu-kv">
        ${picking && selectedRadio() ? `<dt>Selected radio</dt><dd>${esc(state.radioId)}${hw.is_default ? ' · default' : ''}</dd>` : ''}
        ${s.radio_id ? `<dt>Leased radio</dt><dd>${esc(s.radio_id)}</dd>` : ''}
        <dt>Radio type</dt><dd>${hw ? esc(hw.radio_type || 'none') : '…'}${hw?.mesh_frequency_hz ? ` · mesh at ${(hw.mesh_frequency_hz / 1e6).toFixed(3)} MHz` : ''}</dd>
        <dt>Hand-off</dt><dd>${esc(methodText) || '…'}</dd>
        ${hw && !hw.supported ? `<dt>Status</dt><dd class="gdfu-err-text">${esc(hw.reason)}</dd>` : ''}
      </dl>
      ${picking && !selectedRadio() ? '' : modem ? `
        ${s.mode === 'off' ? `
          <div class="gdfu-field"><label for="f-profile">Modem GFSK profile</label>
            <select id="f-profile" class="cfg-select">
              ${!modemProfiles(s).some((p) => p.id === profile) ? '<option disabled selected>Unavailable — choose a profile</option>' : ''}
              ${modemProfiles(s).map((p) => `<option value="${p.id}" ${p.id === profile ? 'selected' : ''}>${p.id} · ${esc(p.label)} — ${p.id === 3 ? 'Tested' : 'Untested'}</option>`).join('')}
            </select>
          </div>
          <p class="gdfu-muted gdfu-small">Repeater offers these profiles. Modem firmware may reject a selection. No automatic fallback.</p>` : ''}
        <dl class="gdfu-kv">
          ${s.modem ? `<dt>GFSK profile</dt><dd>${esc(profile)} · ${esc(s.profiles.find((p) => p.id === profile)?.label)}</dd>` : ''}
          <dt>Local TX power</dt><dd>Controlled by modem firmware</dd>
          <dt>Target TX request</dt><dd>${esc(s.default_tx_power)} dBm · plugin settings</dd>
          ${s.rearm_us != null ? `<dt>Last TX to RX</dt><dd>${esc(s.rearm_us)} µs (local only)</dd>` : ''}
        </dl>
        ${bandWarning(s)}
        <p class="gdfu-muted gdfu-small">Repeater keeps the ${hw?.radio_type === 'modem_usb' ? 'USB' : 'TCP'} modem connection. Check the antenna, band and power before flashing. Cancelling returns the radio to the mesh.</p>` : `
      <div class="gdfu-fields">
        <div class="gdfu-field"><label for="f-profile">Profile</label>
          <select id="f-profile" class="cfg-select" ${locked ? 'disabled' : ''}>
            ${s.profiles.map((p) => `<option value="${p.id}" ${p.id === Number(profile) ? 'selected' : ''}>${p.id} · ${esc(profileLabel(p))}</option>`).join('')}
          </select></div>
        <div class="gdfu-field"><label for="f-power">TX power (dBm, both ends)</label>
          <input id="f-power" class="cfg-input" type="number" min="${s.tx_power_range[0]}" max="${s.tx_power_range[1]}" step="1" value="${esc(power)}" ${locked ? 'disabled' : ''}></div>
      </div>
      ${bandWarning(s)}
      ${s.mode === 'ready' ? `<div class="gdfu-row"><button class="btn-secondary-xs" data-act="apply" ${changed && !state.busy ? '' : 'disabled'}>Apply now</button><span class="gdfu-muted gdfu-small">Changing the profile clears the target list.</span></div>` : '<p class="gdfu-muted gdfu-small">Used when GDFU mode starts.</p>'}
      <p class="gdfu-muted gdfu-small">Check that the frequency and power are lawful where the repeater is. GDFU’s own minimum is 10 dBm.</p>`}
    </div>`;
  if (setHtml('card-radio', html)) {
    $('#f-radio')?.addEventListener('change', (e) => {
      state.radioId = e.target.value;
      state.pauseAll = false;
      state.draft = { profile: null, tx_power: null };
      render();
      $('#f-radio')?.focus();
    });
    $('#f-pause-all')?.addEventListener('change', (e) => {
      state.pauseAll = e.target.checked;
      render();
      $('#f-pause-all')?.focus();
    });
    $('#f-profile')?.addEventListener('change', (e) => {
      state.draft.profile = Number(e.target.value);
      state.rendered['card-radio'] = null;
      render();
    });
    $('#f-power')?.addEventListener('change', (e) => {
      state.draft.tx_power = Number(e.target.value);
      state.rendered['card-radio'] = null;
      render();
    });
    $('[data-act="apply"]')?.addEventListener('click', () =>
      act(async () => {
        await api('POST', '/api/settings', { profile: Number(profile), tx_power: Number(power) });
        state.draft = { profile: null, tx_power: null };
      }),
    );
  }
}

function renderTargets(s) {
  const rows = s.targets;
  if (state.selectedTarget && !rows.some((t) => t.id === state.selectedTarget) && s.mode !== 'flashing') state.selectedTarget = null;
  let body;
  if (s.mode === 'off' || s.mode === 'entering' || s.mode === 'leaving') {
    body = `<div class="gdfu-empty"><p>The repeater listens for targets only in GDFU mode.</p>
      <p>To enter the bootloader remotely, the target’s firmware must support GDFU OTA. Bluetooth OTA alone won’t work.</p></div>`;
  } else if (!rows.length) {
    body = `<div class="gdfu-empty"><p>Listening on ${esc(s.profiles.find((p) => p.id === s.profile)?.label)}…</p>
      <p>On a MeshCore target with GDFU OTA support, run <code class="gdfu-mono">start ota</code>. The bootloader sends a beacon about every 5 seconds.</p>
      <p>If the command starts Bluetooth instead, the target won’t appear here.</p></div>`;
  } else {
    body = `<div class="gdfu-scroll"><table class="gdfu-table">
      <thead><tr><th></th><th>Target</th><th>Board</th><th>Signal</th><th>Heard</th></tr></thead>
      <tbody>${rows
        .map(
          (t) => `<tr class="gdfu-clickable" data-target="${esc(t.id)}" data-selected="${t.id === state.selectedTarget}" data-stale="${t.stale}">
          <td><input type="radio" name="target" value="${esc(t.id)}" ${t.id === state.selectedTarget ? 'checked' : ''} aria-label="Select ${esc(t.id)}"></td>
          <td class="gdfu-mono">${esc(t.id)}</td>
          <td>${esc(t.board)}</td>
          <td>${signalBars(t.rssi)}${t.rssi != null ? `${t.rssi.toFixed(0)} dBm` : '–'}<div class="gdfu-muted gdfu-small">best ${t.best_rssi != null ? t.best_rssi.toFixed(0) : '–'}</div></td>
          <td>${t.age_s < 2 ? 'now' : `${Math.round(t.age_s)} s ago`}<div class="gdfu-muted gdfu-small">${t.count}×${t.stale ? ' · gone quiet' : ''}</div></td>
        </tr>`,
        )
        .join('')}</tbody></table></div>`;
  }
  const html = `
    <div class="gdfu-card-head">
      <div><h2 class="cfg-section-title">Targets</h2>
      <p class="cfg-section-description">GDFU bootloaders heard on the current profile.</p></div>
      ${rows.length ? `<button class="btn-secondary-xs" data-act="clear-targets" ${s.mode === 'flashing' ? 'disabled' : ''}>Clear</button>` : ''}
    </div>${body}`;
  if (setHtml('card-targets', html)) {
    document.querySelectorAll('#card-targets tr[data-target]').forEach((tr) =>
      tr.addEventListener('click', () => {
        if (state.status?.mode === 'flashing') return;
        state.selectedTarget = tr.dataset.target;
        state.rendered['card-targets'] = null;
        render();
      }),
    );
    $('[data-act="clear-targets"]')?.addEventListener('click', () => act(() => api('POST', '/api/targets/clear')));
  }
}

function kindLabel(k) {
  return { application: 'Application', softdevice_bootloader: 'SoftDevice + bootloader', softdevice: 'SoftDevice', bootloader: 'Bootloader' }[k] || k;
}

function renderFirmware(s) {
  const list = state.firmware;
  if (state.selectedFirmware && !list.some((f) => f.id === state.selectedFirmware)) state.selectedFirmware = null;
  const rows = list.length
    ? `<div class="gdfu-scroll"><table class="gdfu-table">
      <thead><tr><th></th><th>Package</th><th>Image</th><th></th></tr></thead>
      <tbody>${list
        .map(
          (f) => `<tr class="gdfu-clickable" data-fw="${esc(f.id)}" data-selected="${f.id === state.selectedFirmware}">
          <td><input type="radio" name="fw" value="${esc(f.id)}" ${f.id === state.selectedFirmware ? 'checked' : ''} aria-label="Select ${esc(f.name)}"></td>
          <td><div style="overflow-wrap:anywhere">${esc(f.name)}</div><div class="gdfu-muted gdfu-small">${esc(kindLabel(f.kind))} · app version ${esc(f.init?.application_version ?? '–')}${f.warnings?.length ? ` · <span class="gdfu-warn-text">${esc(f.warnings[0])}</span>` : ''}</div></td>
          <td>${fmtBytes(f.image_bytes)}<div class="gdfu-muted gdfu-small gdfu-mono">CRC ${esc(f.crc16)}</div></td>
          <td><button class="btn-danger-xs" data-del="${esc(f.id)}" ${s.mode === 'flashing' && s.job?.firmware_id === f.id ? 'disabled' : ''} aria-label="Delete ${esc(f.name)}">Delete</button></td>
        </tr>`,
        )
        .join('')}</tbody></table></div>`
    : `<div class="gdfu-empty"><p>No packages yet.</p></div>`;
  const html = `
    <div class="gdfu-card-head">
      <div><h2 class="cfg-section-title">Firmware</h2>
      <p class="cfg-section-description">Upload a Nordic DFU .zip for the target board and its GDFU bootloader. Choose firmware with GDFU OTA support to keep remote updates working.</p></div>
    </div>
    <div class="gdfu-stack">
      ${rows}
      <label class="gdfu-drop" id="fw-drop">
        <input type="file" id="fw-file" accept=".zip,application/zip" class="gdfu-hidden" multiple>
        Drop a .zip here or <span style="color:var(--color-primary)">choose a file</span>
      </label>
    </div>`;
  if (setHtml('card-firmware', html)) {
    document.querySelectorAll('#card-firmware tr[data-fw]').forEach((tr) =>
      tr.addEventListener('click', (ev) => {
        if (ev.target.closest('[data-del]')) return;
        state.selectedFirmware = tr.dataset.fw;
        state.rendered['card-firmware'] = null;
        render();
      }),
    );
    document.querySelectorAll('#card-firmware [data-del]').forEach((b) =>
      b.addEventListener('click', async () => {
        const f = state.firmware.find((x) => x.id === b.dataset.del);
        if (await confirmDialog({ title: 'Delete package?', body: `<p>${esc(f?.name)} is removed from the repeater.</p>`, confirm: 'Delete', danger: true }))
          act(async () => {
            await api('DELETE', `/api/firmware/${b.dataset.del}`);
            await loadFirmware();
          });
      }),
    );
    const input = $('#fw-file');
    input.addEventListener('change', () => upload([...input.files]));
    const drop = $('#fw-drop');
    drop.addEventListener('dragover', (e) => {
      e.preventDefault();
      drop.dataset.over = 'true';
    });
    drop.addEventListener('dragleave', () => (drop.dataset.over = 'false'));
    drop.addEventListener('drop', (e) => {
      e.preventDefault();
      drop.dataset.over = 'false';
      upload([...e.dataTransfer.files]);
    });
  }
}

async function upload(files) {
  for (const file of files) {
    await act(async () => {
      const entry = await api('POST', '/api/firmware', await file.arrayBuffer(), {
        'Content-Type': 'application/zip',
        'X-Filename': encodeURIComponent(file.name),
      });
      await loadFirmware();
      state.selectedFirmware = entry.id;
      state.rendered['card-firmware'] = null;
    });
  }
}

function renderFlash(s) {
  const job = s.job;
  const target = s.targets.find((t) => t.id === state.selectedTarget);
  const fw = state.firmware.find((f) => f.id === state.selectedFirmware);
  let reason = null;
  if (s.mode === 'off') reason = 'Enter GDFU mode first.';
  else if (s.mode !== 'ready' && s.mode !== 'flashing') reason = 'Waiting for the radio.';
  else if (!target) reason = 'Pick a target.';
  else if (!fw) reason = 'Pick a firmware package.';
  const running = s.mode === 'flashing' && job && !job.finished_at;
  const stateText = {
    starting: 'Starting',
    erasing: 'Target is erasing its application',
    uploading: 'Uploading',
    validating: 'Target is checking the image',
    checking: 'No answer to FINISH; listening for the target',
    done: 'Done: the target is booting its new firmware',
    unconfirmed: 'Probably done: the target went quiet after FINISH',
    failed: 'Failed',
    cancelled: 'Cancelled',
  };
  const jobHtml = job
    ? `<div class="gdfu-stack">
        <div class="gdfu-row" style="justify-content:space-between"><strong>${esc(stateText[job.state] || job.state)}</strong>
          <span class="gdfu-muted gdfu-small">${esc(job.firmware)} → <span class="gdfu-mono">${esc(job.target_id)}</span></span></div>
        <div class="gdfu-progress" data-state="${esc(job.state)}" role="progressbar" aria-valuenow="${job.percent}" aria-valuemin="0" aria-valuemax="100"><div style="width:${job.percent}%"></div></div>
        <div class="gdfu-row gdfu-muted gdfu-small" style="justify-content:space-between">
          <span>${fmtBytes(job.sent)} of ${fmtBytes(job.total)} · ${job.percent}%</span>
          <span>${job.bytes_per_s ? `${fmtBytes(job.bytes_per_s)}/s` : ''}${running && job.bytes_per_s && job.total > job.sent ? ` · ${fmtDuration((job.total - job.sent) / job.bytes_per_s)} left` : ''}</span>
        </div>
        ${job.modem_busy_retries != null || job.resends ? `
          <div class="gdfu-row gdfu-muted gdfu-small">
            <span>RF resends: ${esc(job.resends ?? 0)}</span>
            ${job.modem_busy_retries != null ? `<span>Modem busy retries: ${esc(job.modem_busy_retries)}</span>` : ''}
          </div>` : ''}
        ${job.target_tx_power != null ? `<span class="gdfu-muted gdfu-small">Target TX request: ${esc(job.target_tx_power)} dBm</span>` : ''}
        ${linkHtml(job)}
        ${job.error ? `<p class="${job.state === 'unconfirmed' ? 'gdfu-warn-text' : 'gdfu-err-text'} gdfu-small" style="margin:0">${esc(job.error)}</p>` : ''}
        ${job.state === 'failed' || job.state === 'cancelled' ? '<p class="gdfu-muted gdfu-small" style="margin:0">START may have erased the application. Check the target and bootloader before attempting another transfer.</p>' : ''}
      </div>`
    : '';
  const html = `
    <div class="gdfu-card-head">
      <div><h2 class="cfg-section-title">Flash</h2>
      <p class="cfg-section-description">One frame in flight, stop-and-wait. The transfer runs on the repeater; closing this page does not stop it.</p></div>
    </div>
    <div class="gdfu-stack">
      <dl class="gdfu-kv">
        <dt>Target</dt><dd>${target ? `<span class="gdfu-mono">${esc(target.id)}</span> · ${esc(target.board)}` : '<span class="gdfu-muted">none selected</span>'}</dd>
        <dt>Package</dt><dd>${fw ? `${esc(fw.name)} · ${fmtBytes(fw.image_bytes)}` : '<span class="gdfu-muted">none selected</span>'}</dd>
      </dl>
      <div class="gdfu-row">
        ${running
          ? '<button class="btn-danger" data-act="cancel">Cancel transfer</button>'
          : `<button class="btn-success" data-act="flash" ${reason || state.busy ? 'disabled' : ''} title="${esc(reason || '')}">Flash</button>`}
        ${reason && !running ? `<span class="gdfu-muted gdfu-small">${esc(reason)}</span>` : ''}
      </div>
      ${jobHtml}
    </div>`;
  if (setHtml('card-flash', html)) {
    $('[data-act="flash"]')?.addEventListener('click', () => onFlash(target, fw));
    $('[data-act="cancel"]')?.addEventListener('click', async () => {
      if (await confirmDialog({ title: 'Cancel the transfer?', body: '<p>The target is left in its bootloader without an application until a transfer completes.</p>', confirm: 'Cancel transfer', danger: true }))
        act(() => api('POST', '/api/flash/cancel'));
    });
  }
}

function renderLog(s) {
  const lines = s.log
    .slice()
    .reverse()
    .map((l) => `<span class="${l.level === 'warning' ? 'w' : l.level === 'error' ? 'e' : ''}">${fmtTime(l.t)}  ${esc(l.msg)}</span>`)
    .join('\n');
  setHtml(
    'card-log',
    `<div class="gdfu-card-head"><div><h2 class="cfg-section-title">Activity</h2></div>
     <span class="gdfu-muted gdfu-small">v${esc(s.version)}</span></div>
     <pre class="code-block gdfu-log">${lines || '<span class="gdfu-muted">Nothing yet.</span>'}</pre>`,
  );
}

// ---------------------------------------------------------------- actions

async function onEnter() {
  const s = state.status;
  if (hardwareReason() || s.mode !== 'off') return;
  const row = selectedRadio();
  const modem = modemLink(s);
  const profile = selectedProfile(s);
  const tx_power = Number(state.draft.tx_power ?? s.tx_power);
  const prof = s.profiles.find((p) => p.id === profile);
  const body = modem ? { profile } : { profile, tx_power };
  const all = !row || state.pauseAll || state.hardware.radios.length === 1;
  if (row) Object.assign(body, { radio_id: row.radio_id, pause_all: state.pauseAll });
  const radio = row ? `<strong>${esc(row.radio_id)}</strong> (${esc(row.radio_type)})` : 'This radio';
  const impact = all ? 'This pauses the entire mesh on this repeater: no mesh RX delivery or TX.' :
    'Other radios keep their routes. Traffic for this radio is not redirected or queued.';
  const ok = await confirmDialog({
    title: s.simulate ? 'Start simulation?' : all ? 'Pause the entire mesh?' : 'Borrow the selected radio?',
    danger: !s.simulate,
    confirm: 'Enter GDFU mode',
    body: `
      <p>${radio} will listen for GDFU targets on ${esc(prof?.label)}. ${s.simulate ? 'No hardware will be used.' : impact}</p>
      ${row ? `<p>${row.is_default ? 'This is the default radio. ' : ''}If it is a bridge link, traffic across that link will stop.</p>` : ''}
      ${modem ? '<p>Discovery only listens. Flashing uses the modem’s firmware-controlled transmit power.</p>' : ''}
      <p>Exit to return the radio. An idle session ends after ${Math.round(s.idle_timeout_s / 60)} minutes without this page open.</p>`,
  });
  if (!ok) return;
  if (row && (row !== selectedRadio() || body.pause_all !== state.pauseAll)) {
    toast('Radio list changed. Review the selection and try again.');
    return;
  }
  act(async () => {
    await api('POST', '/api/mode/enter', body);
    state.pauseAll = false;
    state.draft = { profile: null, tx_power: null };
  });
}

async function onExit() {
  act(() => api('POST', '/api/mode/exit', {}));
}

async function onFlash(target, fw) {
  const ok = await confirmDialog({
    title: `Flash ${fw.name}?`,
    danger: true,
    confirm: 'Flash',
    body: `
      <dl class="gdfu-kv"><dt>Target</dt><dd class="gdfu-mono">${esc(target.id)} · ${esc(target.board)}</dd>
      <dt>Package</dt><dd>${esc(kindLabel(fw.kind))}, ${fmtBytes(fw.image_bytes)}</dd></dl>
      <p>The target <strong>erases its application first</strong>. If the transfer does not finish, the node stays in its GDFU bootloader with no application until a transfer completes.</p>
      <p>Check that the package matches the target board. A valid CRC does not confirm compatibility.</p>
      ${fw.kind === 'application' ? '<p>The firmware must be compatible with the GDFU bootloader. Without GDFU OTA support, the next update may require physical access.</p>' : ''}`,
  });
  if (!ok) return;
  act(() => api('POST', '/api/flash', { target_id: target.id, firmware_id: fw.id }));
}

// ------------------------------------------------------------------ polling

async function loadFirmware() {
  state.firmware = await api('GET', '/api/firmware');
}

async function refresh() {
  const previous = state.status?.mode;
  state.status = await api('GET', '/api/status');
  if (previous && previous !== 'off' && state.status.mode === 'off') {
    state.radioId = null;
    state.pauseAll = false;
    state.hardware = null;
    await loadHardware();
  }
}

async function loadHardware() {
  state.hardwareAt = Date.now();
  try {
    const old = selectedRadio();
    state.hardware = await api('GET', '/api/hardware');
    const rows = state.hardware.radios || [];
    const current = selectedRadio();
    if (!current?.supported || current.radio_type !== old?.radio_type) {
      state.radioId = rows.length === 1 && rows[0].supported ? rows[0].radio_id : null;
      state.pauseAll = false;
    }
    if (rows.length <= 1) state.pauseAll = false;
  } catch (e) {
    state.hardware = { summary: { supported: false, reason: e.message } };
    state.radioId = null;
    state.pauseAll = false;
  }
}

function fatal(html) {
  $('.gdfu-grid').innerHTML = `<section class="glass-card ui-card-padding gdfu-span"><div class="gdfu-empty">${html}</div></section>`;
  $('#mode-pill').textContent = 'unavailable';
  $('#mode-pill').dataset.tone = 'err';
}

async function poll() {
  let delay = 1000;
  try {
    await refresh();
    if (!state.hardware || (state.status.mode === 'off' && Date.now() - state.hardwareAt > 30000 && !$('#modal-root').firstElementChild)) await loadHardware();
    render();
    if (state.status.mode === 'off') delay = 2500;
  } catch (e) {
    if (e.status === 401) {
      fatal('<p>Your dashboard session has expired.</p><p><a href="/" class="btn-primary" style="display:inline-block;margin-top:.5rem">Sign in again</a></p>');
      return;
    }
    toast(`Lost contact with the GDFU service (${e.message}); retrying…`);
    delay = 3000;
  }
  setTimeout(poll, document.visibilityState === 'visible' ? delay : Math.max(delay, 10000));
}

async function main() {
  await loadDashboardStyles();
  if (!token()) {
    fatal('<p>Sign in to the openHop dashboard first.</p><p><a href="/" class="btn-primary" style="display:inline-block;margin-top:.5rem">Open the dashboard</a></p>');
    return;
  }
  try {
    state.base = await discoverApi();
  } catch (e) {
    if (e.message === 'signin') {
      fatal('<p>Your dashboard session has expired.</p><p><a href="/" class="btn-primary" style="display:inline-block;margin-top:.5rem">Sign in again</a></p>');
    } else fatal(`<p>${esc(e.message)}</p>`);
    return;
  }
  if (location.protocol === 'https:' && state.base.startsWith('http:')) {
    fatal(
      '<p>This page is served over HTTPS but the GDFU service speaks plain HTTP on its own port, which the browser blocks.</p><p class="gdfu-small">Proxy the service through your HTTPS front end and set <span class="gdfu-mono">public_api_url</span> in the plugin settings.</p>',
    );
    return;
  }
  try {
    await Promise.all([refresh(), loadFirmware(), loadHardware()]);
  } catch (e) {
    if (e.status === 401) {
      fatal('<p>Your dashboard session has expired.</p><p><a href="/" class="btn-primary" style="display:inline-block;margin-top:.5rem">Sign in again</a></p>');
      return;
    }
    fatal(`<p>Cannot reach the GDFU service at <span class="gdfu-mono">${esc(state.base)}</span>.</p><p class="gdfu-small">${esc(e.message)}. Is port ${esc(new URL(state.base).port)} open to this browser?</p>`);
    return;
  }
  render();
  setTimeout(poll, 1000);
  document.addEventListener('visibilitychange', () => document.visibilityState === 'visible' && refresh().then(render).catch(() => {}));
}

main();
