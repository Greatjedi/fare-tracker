/* flight-tracker panels (J5) — threshold sliders, strategy panel, carrier table.
   Reuses app.js globals: api(), esc, fmtSgd, $ — loads before app.js. */
'use strict';

const FT_ROUTES = [
  { route: 'HKG', label: 'Hong Kong (SIN–HKG)', min: 300, max: 3000 },
  { route: 'PVG', label: 'Shanghai (SIN–PVG/SHA)', min: 350, max: 4200 },
  { route: 'TYO', label: 'Tokyo (SIN–NRT/HND)', min: 500, max: 5500 },
];
// Seeded defaults from config.yaml thresholds — "Reset to Recommended".
const FT_RECOMMENDED = {
  ECONOMY: { HKG: 400, PVG: 450, TYO: 750 },
  BUSINESS: { HKG: 2200, PVG: 3200, TYO: 3000 },
};

const tState = { cabin: 'ECONOMY', viewCabin: 'ECONOMY', saved: {}, seriesCabin: null, series: {} };

function tStatus(text, tone) {
  const el = $('ftTStatus');
  el.textContent = text;
  el.className = `text-xs mt-2 ${tone === 'ok' ? 'text-emerald-700 font-semibold' : tone === 'err' ? 'text-rose-600 font-semibold' : 'text-slate-500'}`;
}

function thresholdHTML() {
  const note = tState.viewCabin === 'COMPARE'
    ? '<p class="text-xs text-slate-600 mb-2">COMPARE view — targets apply to the economy cabin.</p>' : '';
  return `
  <div>
    <h2 class="text-base font-bold text-slate-900">Fare Targets to Monitor</h2>
    <p class="text-xs text-slate-500 mt-0.5">${tState.cabin === 'BUSINESS' ? 'Business' : 'Economy'} targets — live match count per sampled departure date</p>
  </div>
  ${note}
  <div class="space-y-4 mt-3">
    ${FT_ROUTES.map((r) => `
    <div>
      <div class="flex justify-between text-xs font-semibold mb-1">
        <span class="text-slate-700">${r.label} target</span>
        <span class="text-teal-700" id="ftTLabel${r.route}">–</span>
      </div>
      <input id="ftTSlider${r.route}" type="range" min="${r.min}" max="${r.max}" step="10" value="${r.min}"
             class="w-full accent-teal-700 cursor-pointer" aria-label="${r.label} target price" />
      <div class="flex justify-between text-xs text-slate-600 mt-0.5">
        <span>S$${r.min} – S$${r.max}</span>
        <span id="ftTMatch${r.route}" class="font-semibold">–</span>
      </div>
    </div>`).join('')}
  </div>
  <div class="pt-3 flex items-center justify-between gap-2">
    <button id="ftTReset" type="button" class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-white border border-slate-300 text-slate-700 hover:bg-slate-100 transition">Reset to Recommended Targets</button>
    <button id="ftTSave" type="button" class="px-3 py-1.5 rounded-lg text-xs font-semibold bg-teal-900 text-white hover:bg-teal-800 transition">Save Targets to Monitor</button>
  </div>
  <p id="ftTStatus" role="status" class="text-xs mt-2"></p>`;
}

function paintSlider(route, val) {
  $('ftTLabel' + route).textContent = fmtSgd(val);
}

function paintMatches() {
  for (const r of FT_ROUTES) {
    const vals = (tState.series[r.route] || []).map(Number).filter((v) => !Number.isNaN(v));
    const target = Number($('ftTSlider' + r.route).value);
    const el = $('ftTMatch' + r.route);
    el.textContent = vals.length ? `${vals.filter((v) => v <= target).length}/${vals.length} sampled dates ≤ target` : 'no sampled dates yet';
    el.className = `font-semibold ${vals.length && vals.some((v) => v <= target) ? 'text-emerald-700' : 'text-slate-500'}`;
  }
}

async function loadThresholds(view) {
  tState.viewCabin = view.cabin;
  tState.cabin = view.cabin === 'BUSINESS' ? 'BUSINESS' : 'ECONOMY';
  let saved = {};
  try {
    const d = await api('/api/thresholds');
    saved = {};
    for (const t of d.thresholds || []) if (t.cabin === tState.cabin) saved[t.route] = { targetPrice: t.targetPrice, minDrop: t.minDrop };
  } catch { /* server unreachable — sliders keep recommended values */ }
  tState.saved = saved;
  for (const r of FT_ROUTES) {
    const row = saved[r.route];
    const val = row ? row.targetPrice : FT_RECOMMENDED[tState.cabin][r.route];
    $('ftTSlider' + r.route).value = val;
    paintSlider(r.route, val);
  }
  paintMatches();
}

async function loadTrendMatches(view) {
  const key = view.cabin === 'BUSINESS' ? 'BUSINESS' : 'ECONOMY';
  if (tState.seriesCabin === key) { paintMatches(); return; }
  const cabinKey = key.toLowerCase();
  let d = {};
  try { d = await api(`/api/trends?dest=ALL&cabin=${key}&month=${view.month}`); } catch { d = {}; }
  tState.series = {};
  for (const r of FT_ROUTES) {
    const dest = (d.destinations || {})[r.route] || {};
    tState.series[r.route] = (dest[cabinKey] || {}).marketLowBare || [];
  }
  tState.seriesCabin = key;
  paintMatches();
}

async function saveTargets() {
  const rows = [];
  for (const r of FT_ROUTES) {
    const cur = Number($('ftTSlider' + r.route).value);
    const saved = tState.saved[r.route];
    if (saved && cur !== saved.targetPrice) rows.push({ route: r.route, cabin: tState.cabin, targetPrice: cur, minDrop: saved.minDrop });
  }
  if (!rows.length) { tStatus('No changes — targets already match what is saved.', 'muted'); return; }
  tStatus('Saving…', 'muted');
  const res = await fetch('/api/thresholds', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ thresholds: rows }),
  });
  if (!res.ok) {
    let reason = res.statusText;
    try {
      const b = await res.json();
      reason = Array.isArray(b.detail) ? b.detail.map((x) => x.msg || JSON.stringify(x)).join('; ') : (b.detail || res.statusText);
    } catch { /* keep statusText */ }
    tStatus(`Not saved — ${reason}`, 'err');
    return;
  }
  const d = await res.json();
  for (const r of rows) {
    const row = (d.thresholds || []).find((t) => t.route === r.route && t.cabin === tState.cabin);
    if (row) tState.saved[r.route] = { targetPrice: row.targetPrice, minDrop: row.minDrop };
  }
  tStatus(`Saved ${rows.map((r) => r.route).join(', ')} ${tState.cabin.toLowerCase()} target${rows.length > 1 ? 's' : ''}.`, 'ok');
}

function resetTargets() {
  for (const r of FT_ROUTES) {
    const sl = $('ftTSlider' + r.route);
    sl.value = FT_RECOMMENDED[tState.cabin][r.route];
    paintSlider(r.route, sl.value);
  }
  paintMatches();
  tStatus('Reset to recommended — press Save Targets to Monitor to keep these values.', 'muted');
}

function wireThresholds() {
  for (const r of FT_ROUTES) $('ftTSlider' + r.route).addEventListener('input', () => { paintSlider(r.route, $('ftTSlider' + r.route).value); paintMatches(); });
  $('ftTSave').addEventListener('click', saveTargets);
  $('ftTReset').addEventListener('click', resetTargets);
}

/* ---- Strategy & fare-brand panel (GET /api/dashboard.strategy, verbatim) ---- */
const sState = { cached: null };

function strategyHTML(s) {
  const routes = (s.routes || []).filter((r) => r && r.route);
  const brands = (s.fareBrands || []).filter((b) => b);
  const cards = routes.length ? `
  <div class="grid grid-cols-1 md:grid-cols-3 gap-3 mt-3">
    ${routes.map((r) => `
    <div class="p-3.5 border-l-2 border-teal-700/40">
      <div class="text-xs font-bold uppercase tracking-wider text-teal-800">SIN ↔ ${esc(r.route)}</div>
      ${r.strategy ? `<p class="text-xs text-slate-600 mt-2 leading-relaxed">${esc(r.strategy)}</p>` : ''}
    </div>`).join('')}
  </div>` : '';
  const brandBlock = brands.length ? `
  <div class="mt-4 pt-3 border-t border-slate-100">
    <div class="text-xs font-bold uppercase tracking-wider text-slate-500">Fare brands</div>
    <ul class="mt-2 space-y-1.5">
      ${brands.map((b) => `<li class="text-xs text-slate-600 leading-relaxed">${typeof b === 'string' ? esc(b) : `${esc(b.name || '')}${b.description ? ` — ${esc(b.description)}` : ''}`}</li>`).join('')}
    </ul>
  </div>` : ''; // omit when absent — no placeholder copy
  return `
  <div>
    <h2 class="text-base font-bold text-slate-900">Route Strategy &amp; Fare Brands</h2>
    <p class="text-xs text-slate-500 mt-0.5">Per-route notes from the tracker configuration</p>
  </div>
  ${cards}${brandBlock}`;
}

async function renderStrategy() {
  const box = $('strategyPanel');
  if (sState.cached) { box.innerHTML = strategyHTML(sState.cached); return; }
  box.innerHTML = '<p class="text-xs text-slate-500">Loading strategy…</p>';
  let d = {};
  try { d = await api('/api/dashboard'); } catch { d = {}; }
  const s = d.strategy || {};
  if (!s.routes?.length && !s.fareBrands?.length) {
    box.innerHTML = '<div><h2 class="text-base font-bold text-slate-900">Route Strategy &amp; Fare Brands</h2><p class="text-xs text-slate-500 mt-2">No data yet — the strategy panel appears once a poll has run.</p></div>';
    return;
  }
  sState.cached = s;
  box.innerHTML = strategyHTML(s);
}

/* ---- Carrier benchmark table (GET /api/carriers) ---- */
const cState = { rows: [], dest: null, view: null, filter: 'ALL', q: '', sortKey: 'effective', sortDir: 'asc' };
const C_CABINS = { ECONOMY: { bare: 'ecoLow', eff: 'effectiveEco', label: 'Economy' }, BUSINESS: { bare: 'bizPrice', eff: 'effectiveBiz', label: 'Business' } };
const cCab = (view) => C_CABINS[view.cabin === 'BUSINESS' ? 'BUSINESS' : 'ECONOMY'];

function carrierHTML() {
  return `
  <div class="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
    <div>
      <h2 class="text-base font-bold text-slate-900">Carrier Benchmark Table</h2>
      <p class="text-xs text-slate-500 mt-0.5">Bare fare, bag add-on and effective price per carrier • click a column to sort</p>
    </div>
    <div class="flex flex-wrap items-center gap-2">
      <select id="ftCFilter" aria-label="Filter by carrier type" class="bg-slate-50 border border-slate-300 text-slate-700 rounded-lg px-2.5 py-1.5 text-xs font-medium">
        <option value="ALL">All carriers</option>
        <option value="CX">Primary carrier only</option>
        <option value="FSC">Full-service only</option>
        <option value="NONSTOP">Nonstop only</option>
      </select>
      <input id="ftCSearch" type="text" placeholder="Search airline, route, city…" aria-label="Search carriers" class="bg-slate-50 border border-slate-300 text-slate-800 placeholder:text-slate-500 rounded-lg px-3 py-1.5 text-xs focus:outline-none focus:ring-2 focus:ring-teal-600" />
    </div>
  </div>
  <div class="overflow-x-auto mt-3">
    <table class="w-full text-left border-collapse text-xs sm:text-sm" aria-label="Carrier benchmark table">
      <thead>
        <tr class="border-b border-slate-200 text-slate-500 font-semibold bg-slate-50/80">
          ${[['route', 'Route'], ['airline', 'Airline'], ['bare', 'Bare fare'], ['bag', 'Bag add-on'], ['effective', 'Effective']].map(([k, label]) =>
            `<th class="py-2.5 px-3 cursor-pointer select-none hover:text-slate-900" data-sort="${k}"><span class="inline-flex items-center gap-1">${label}<span class="ftCSort ${k === 'effective' ? '' : 'hidden'}">${cState.sortDir === 'asc' ? '▲' : '▼'}</span></span></th>`).join('')}
          <th class="py-2.5 px-3">Stops</th><th class="py-2.5 px-3">Routing</th><th class="py-2.5 px-3">Book</th>
        </tr>
      </thead>
      <tbody id="ftCBody" class="divide-y divide-slate-200/70"></tbody>
    </table>
  </div>
  <p id="ftCCount" class="text-xs text-slate-600 mt-2"></p>`;
}

function cSortVal(r, key, p) {
  if (key === 'airline') return r.airline || '';
  if (key === 'route') return r.routeLabel || r.dest || '';
  if (key === 'bare') return r[p.bare];
  if (key === 'bag') return r.bagAddonSgd;
  return r[p.eff];
}

function cVisible() {
  let rows = cState.rows;
  if (cState.filter === 'CX') rows = rows.filter((r) => r.isPrimary);
  else if (cState.filter === 'FSC') rows = rows.filter((r) => r.isFSC);
  else if (cState.filter === 'NONSTOP') rows = rows.filter((r) => r.isNonstop);
  const q = cState.q.trim().toLowerCase();
  if (q) rows = rows.filter((r) => [r.airline, r.code, r.routing, r.routeLabel, r.dest].join(' ').toLowerCase().includes(q));
  const p = cCab(cState.view);
  const key = cState.sortKey;
  const dir = cState.sortDir === 'asc' ? 1 : -1;
  return rows.slice().sort((a, b) => {
    const va = cSortVal(a, key, p), vb = cSortVal(b, key, p);
    if (typeof va === 'string' && typeof vb === 'string') return va.localeCompare(vb) * dir;
    const na = (va === null || va === undefined || Number.isNaN(Number(va))) ? null : Number(va);
    const nb = (vb === null || vb === undefined || Number.isNaN(Number(vb))) ? null : Number(vb);
    if (na === null && nb === null) return 0;
    if (na === null) return 1; // nulls always last
    if (nb === null) return -1;
    return (na - nb) * dir;
  });
}

function cRow(r, p, cheapest) {
  const bagTag = r.bagFeeVerified ? '' :
    ' <span class="inline-block ml-1 px-1.5 py-0.5 rounded text-[11px] font-semibold bg-amber-100 text-amber-800 border border-amber-300/60" title="Bag fee is a configured estimate, not verified on the airline\'s site">unverified bag fee</span>';
  const eff = r[p.eff];
  const effCell = eff === null || eff === undefined ? '–'
    : `<span class="font-bold text-slate-900">${fmtSgd(eff)}</span>${r.id === cheapest ? ' <span class="inline-block ml-1 px-1.5 py-0.5 rounded text-[11px] font-semibold bg-teal-100 text-teal-800">cheapest</span>' : ''}`;
  return `<tr class="hover:bg-slate-50/60">
    <td class="py-2.5 px-3 font-semibold text-slate-800">${esc(r.routeLabel || r.dest || '–')}</td>
    <td class="py-2.5 px-3">${esc(r.airline || r.code || '–')}${r.isPrimary ? ' <span class="inline-block px-1.5 py-0.5 rounded text-[11px] font-semibold bg-teal-900 text-white">primary</span>' : ''}</td>
    <td class="py-2.5 px-3 tabular-nums">${fmtSgd(r[p.bare])}</td>
    <td class="py-2.5 px-3 tabular-nums">${fmtSgd(r.bagAddonSgd)}${bagTag}</td>
    <td class="py-2.5 px-3 tabular-nums">${effCell}</td>
    <td class="py-2.5 px-3">${r.isNonstop ? 'Nonstop' : 'Stops'}</td>
    <td class="py-2.5 px-3 text-slate-600">${esc(r.routing || '–')}</td>
    <td class="py-2.5 px-3">${r.url ? `<a href="${esc(r.url)}" target="_blank" rel="noopener noreferrer" class="font-semibold text-teal-700 hover:text-teal-900 hover:underline">Book ↗</a>` : '–'}</td>
  </tr>`;
}

function paintTable() {
  const p = cCab(cState.view);
  const rows = cVisible();
  const priced = rows.filter((r) => r[p.eff] !== null && r[p.eff] !== undefined);
  let cheapest = null;
  for (const r of priced) if (cheapest === null || Number(r[p.eff]) < Number(cheapest[p.eff])) cheapest = r;
  $('ftCBody').innerHTML = rows.length ? rows.map((r) => cRow(r, p, cheapest ? cheapest.id : null)).join('')
    : '<tr><td colspan="8" class="py-4 text-slate-500">No carriers match the current filter.</td></tr>';
  $('ftCCount').textContent = `${rows.length} of ${cState.rows.length} carriers • ${p.label} fares • effective = bare + bag add-on`;
  const table = $('carrierTable');
  table.querySelectorAll('th[data-sort]').forEach((th) => {
    const active = th.dataset.sort === cState.sortKey;
    th.querySelector('.ftCSort').classList.toggle('hidden', !active);
    th.querySelector('.ftCSort').textContent = cState.sortDir === 'asc' ? '▲' : '▼';
  });
}

async function renderCarriers(view) {
  const box = $('carrierTable');
  if (!box.dataset.built) { box.innerHTML = carrierHTML(); box.dataset.built = '1'; wireCarrierTable(); }
  cState.view = view;
  cState.filter = $('ftCFilter').value;
  cState.q = $('ftCSearch').value;
  if (cState.dest !== view.dest) {
    cState.dest = view.dest;
    cState.rows = [];
    $('ftCBody').innerHTML = '<tr><td colspan="8" class="py-4 text-slate-500">Loading carriers…</td></tr>';
    let d = {};
    try { d = await api(`/api/carriers?dest=${view.dest}&type=ALL`); } catch { d = {}; }
    cState.rows = d.rows || [];
  }
  paintTable();
}

function wireCarrierTable() {
  $('ftCFilter').addEventListener('change', (e) => { cState.filter = e.target.value; paintTable(); });
  $('ftCSearch').addEventListener('input', (e) => { cState.q = e.target.value; paintTable(); });
  $('carrierTable').querySelectorAll('th[data-sort]').forEach((th) => th.addEventListener('click', () => {
    const key = th.dataset.sort;
    if (cState.sortKey === key) cState.sortDir = cState.sortDir === 'asc' ? 'desc' : 'asc';
    else { cState.sortKey = key; cState.sortDir = 'asc'; }
    paintTable();
  }));
}

/* ---- render entry point: app.js init() + ft:state dispatches ---- */
let renderSeq = 0;
async function render(view) {
  const my = ++renderSeq;
  const box = $('thresholdPanel');
  if (!box.dataset.built) { box.innerHTML = thresholdHTML(); box.dataset.built = '1'; wireThresholds(); }
  await Promise.allSettled([loadThresholds(view), loadTrendMatches(view)]);
  if (my !== renderSeq) return; // a newer state landed; that render owns the UI
  paintMatches();
  renderStrategy();
  renderCarriers(view);
}

window.ftPanels = { render };
document.addEventListener('ft:state', (e) => render(e.detail || window.ftState));
