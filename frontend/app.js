/* flight-tracker dashboard shell (J3) — fetch layer, controls, KPI row, alert strip */
'use strict';

const state = { cabin: 'ECONOMY', dest: 'ALL', month: 'ALL' };
window.ftState = state; // J4/J5 read this; state changes fire 'ft:state'

const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const fmtSgd = (v) => (v === null || v === undefined || Number.isNaN(Number(v))) ? '–' : `S$${Number(v).toLocaleString('en-SG')}`;
const fmtDate = (d) => (d && !Number.isNaN(Date.parse(d))) ? new Date(d).toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric' }) : '–';
const fmtTime = (t) => (t && !Number.isNaN(Date.parse(t))) ? new Date(t).toLocaleString('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' }) : '–';

async function api(path, opts = {}) {
  const res = await fetch(path, opts);
  if (res.status === 503) return { noData: true };
  if (res.status === 429) {
    let body = {};
    try { body = await res.json(); } catch { /* not json */ }
    return { rateLimited: true, ...body };
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  return res.json();
}

const PILL_TONES = {
  ok: 'bg-emerald-500/20 text-emerald-100 border-emerald-400/30',
  warn: 'bg-amber-500/25 text-amber-100 border-amber-400/40',
  bad: 'bg-rose-500/25 text-rose-100 border-rose-400/40',
};
function setPill(text, tone = 'ok') {
  const pill = $('syncPill');
  pill.className = `px-2.5 py-0.5 text-xs font-semibold rounded-full border flex items-center gap-1.5 ${PILL_TONES[tone]}`;
  const dot = pill.querySelector('span');
  if (dot) dot.className = `w-2 h-2 rounded-full ${tone === 'ok' ? 'bg-emerald-400' : tone === 'warn' ? 'bg-amber-400' : 'bg-rose-400'}`;
  pill.textContent = text;
  if (dot) pill.prepend(dot);
}

function showBanner(status) {
  const b = $('pollBanner');
  if (!status || status === 'SUCCESS') { b.classList.add('hidden'); return; }
  b.classList.remove('hidden');
  b.textContent = status === 'PARTIAL'
    ? 'PARTIAL — the last poll finished with partial data; some routes may be missing.'
    : 'FAILED — the last poll failed; the data shown may be stale.';
}

async function loadHealth() {
  try {
    const h = await api('/api/health');
    if (h.noData) { setPill('No data yet — run a poll', 'warn'); return; }
    const lp = h.last_poll;
    const label = lp && lp.completed_at ? `Synced ${fmtTime(lp.completed_at)}` : 'Synced —';
    if (lp && lp.status === 'PARTIAL') setPill(`${label} • PARTIAL`, 'warn');
    else if (lp && lp.status === 'FAILED') setPill(`${label} • FAILED`, 'bad');
    else setPill(label, 'ok');
  } catch { setPill('API unreachable', 'bad'); }
}

async function refresh() {
  const btn = $('refreshBtn');
  btn.disabled = true;
  $('refreshLabel').textContent = 'Polling…';
  const r = await api('/api/poll/trigger', { method: 'POST' });
  if (r.rateLimited) {
    const s = Number(r.retryAfterSeconds) || 300;
    setPill(`Rate limited — retry in ${s}s`, 'warn');
    $('refreshLabel').textContent = `Retry in ${s}s`;
    setTimeout(() => { $('refreshLabel').textContent = 'Refresh Now'; btn.disabled = false; }, s * 1000);
  } else {
    setPill('Poll started — refreshing shortly', 'ok');
    $('refreshLabel').textContent = 'Refresh Now';
    btn.disabled = false;
    setTimeout(() => { loadHealth(); loadDashboard(); }, 6000);
  }
}

const KPI_COLORS = {
  teal: 'bg-teal-50 text-teal-800 border-teal-200/60',
  emerald: 'bg-emerald-50 text-emerald-800 border-emerald-200/60',
  amber: 'bg-amber-50 text-amber-800 border-amber-200/60',
  indigo: 'bg-indigo-50 text-indigo-800 border-indigo-200/60',
};
function kpiCard(badge, title, subtitle, highlight, color) {
  return `<div class="bg-white rounded-2xl border border-slate-200/80 p-4 card-shadow flex flex-col justify-between">
    <div class="flex items-center justify-between gap-2">
      <span class="text-xs font-semibold text-slate-500">${badge}</span>
      <span class="text-[11px] font-semibold px-2 py-0.5 rounded-full border ${KPI_COLORS[color]}">${highlight}</span>
    </div>
    <div class="text-2xl font-extrabold text-slate-900 mt-2 tracking-tight">${title}</div>
    <p class="text-xs text-slate-600 mt-2 leading-snug">${subtitle}</p>
  </div>`;
}

function renderKpis(kpis) {
  const cabin = state.cabin;
  const card = (badge, k, color, highlight) => {
    const title = cabin === 'BUSINESS' ? fmtSgd(k?.business)
      : cabin === 'COMPARE' ? (k?.multiplier ? `${k.multiplier}×` : '–')
      : fmtSgd(k?.economy);
    const sub = cabin === 'BUSINESS' ? `Cathay Business low (vs. economy ${fmtSgd(k?.economy)})`
      : cabin === 'COMPARE' ? `Business ${fmtSgd(k?.business)} ÷ economy ${fmtSgd(k?.economy)}`
      : `Cathay economy low (business ${fmtSgd(k?.business)})`;
    return kpiCard(badge, title, k ? sub : 'No data yet', highlight, color);
  };
  const bw = kpis?.bestWindow;
  $('kpiGrid').innerHTML = [
    card('Hong Kong (SIN ↔ HKG)', kpis?.HKG, 'teal', 'Primary route'),
    card('Shanghai (SIN ↔ PVG/SHA)', kpis?.PVG, 'emerald', '1-stop via HKG'),
    card('Tokyo (SIN ↔ NRT/HND)', kpis?.TYO, 'amber', 'Longest leg'),
    kpiCard('Best Booking Window', bw ? bw.route : '–',
      bw ? `${fmtDate(bw.date)} • ${fmtSgd(bw.price)} economy` : 'No data yet', 'Lowest economy fare', 'indigo'),
  ].join('');
}

const REASON_TONES = {
  PROMO_DROP: 'bg-emerald-50/70 border-emerald-200/70',
  TARGET_BEATEN: 'bg-teal-50/70 border-teal-200/70',
  COMPETITOR: 'bg-sky-50/70 border-sky-200/70',
};
function alertCard(a) {
  const tone = REASON_TONES[a.reason] || 'bg-sky-50/70 border-sky-200/70';
  const delta = a.delta === null || a.delta === undefined ? '–' : `${a.delta > 0 ? '+' : '−'}S$${Math.abs(a.delta)}`;
  const lines = [
    `${esc(a.carrierName)} ${esc(a.cabin)} on ${fmtDate(a.departureDate)} → ${fmtDate(a.returnDate)}`,
    `${fmtSgd(a.prevPrice)} → ${fmtSgd(a.newPrice)} <strong>(${delta})</strong>`,
  ];
  if (a.routing) lines.push(esc(a.routing));
  if (a.competitorSummary) lines.push(esc(a.competitorSummary));
  return `<div class="p-3 ${tone}">
    <div class="flex items-center justify-between font-bold text-slate-900">
      <span>SIN → ${esc(a.route)} (${esc(a.cabin === 'BUSINESS' ? 'Biz' : 'Eco')})</span>
      <span class="px-1.5 py-0.5 rounded bg-white/70 text-slate-800 text-xs">${esc(a.reason || 'ALERT')}</span>
    </div>
    <p class="text-slate-700 mt-1 leading-snug">${lines.join('<br/>')}</p>
  </div>`;
}

function renderAlerts(alerts) {
  const strip = $('alertStrip');
  if (!alerts || !alerts.length) {
    strip.innerHTML = '<p class="text-slate-500 col-span-full">No alerts yet — the monitor will log fare drops here.</p>';
    return;
  }
  strip.innerHTML = alerts.map(alertCard).join('');
}

async function loadDashboard() {
  try {
    const d = await api('/api/dashboard');
    if (d.noData) { renderKpis(null); renderAlerts(null); return; }
    showBanner(d.lastPoll?.status);
    renderKpis(d.kpis);
    renderAlerts(d.alerts);
    const meta = $('alertStripMeta');
    if (d.lastPoll?.completedAt) meta.textContent = `Synced ${fmtTime(d.lastPoll.completedAt)}`;
  } catch { renderKpis(null); renderAlerts(null); }
}

async function loadMonths() {
  const sel = $('monthSelect');
  try {
    const t = await api('/api/trends?dest=ALL&cabin=COMPARE');
    const months = new Set();
    for (const d of Object.values(t.destinations || {})) for (const dt of d.dates || []) months.add(dt.slice(0, 7));
    sel.innerHTML = '<option value="ALL">Full Horizon</option>' +
      [...months].sort().map((m) => `<option value="${m}">${new Date(Number(m.slice(0, 4)), Number(m.slice(5, 7)) - 1, 1).toLocaleString('en', { month: 'long', year: 'numeric' })}</option>`).join('');
  } catch { /* keep Full Horizon only */ }
}

function setControlState(next) {
  Object.assign(state, next);
  document.dispatchEvent(new CustomEvent('ft:state', { detail: state }));
}

function loadCharts() {
  // charts.js is loaded by a plain <script> tag in index.html, so this is a
  // render call, not a load. Injecting it here would double-load the file.
  if (window.ftCharts) window.ftCharts.render(state);
}

function init() {
  for (const [id, cabin] of [['cabinBtnEconomy', 'ECONOMY'], ['cabinBtnBusiness', 'BUSINESS'], ['cabinBtnCompare', 'COMPARE']]) {
    $(id).addEventListener('click', () => setControlState({ cabin }));
  }
  for (const btn of document.querySelectorAll('.dest-tab')) {
    btn.addEventListener('click', () => setControlState({ dest: btn.dataset.dest }));
  }
  $('monthSelect').addEventListener('change', (e) => setControlState({ month: e.target.value }));
  $('refreshBtn').addEventListener('click', refresh);
  paintControls();
  loadHealth();
  loadDashboard();
  loadMonths();
  loadCharts();
  // panels.js (J5) owns #thresholdPanel, #strategyPanel, #carrierTable
  if (window.ftPanels) window.ftPanels.render(state);
}

function paintControls() {
  const cabinBtns = { ECONOMY: 'cabinBtnEconomy', BUSINESS: 'cabinBtnBusiness', COMPARE: 'cabinBtnCompare' };
  for (const [cabin, id] of Object.entries(cabinBtns)) {
    const active = cabin === state.cabin;
    $(id).classList.toggle('cabin-active', active);
    $(id).classList.toggle('text-teal-100', !active);
    $(id).classList.toggle('hover:bg-white/10', !active);
  }
  const destTabs = { ALL: 'destTabAll', HKG: 'destTabHKG', PVG: 'destTabPVG', TYO: 'destTabTYO' };
  for (const [dest, id] of Object.entries(destTabs)) {
    const active = dest === state.dest;
    $(id).classList.toggle('bg-white', active);
    $(id).classList.toggle('text-teal-950', active);
    $(id).classList.toggle('shadow-sm', active);
    $(id).classList.toggle('text-teal-100', !active);
    $(id).classList.toggle('hover:bg-white/10', !active);
  }
  document.dispatchEvent(new CustomEvent('ft:state', { detail: state }));
}

init();
