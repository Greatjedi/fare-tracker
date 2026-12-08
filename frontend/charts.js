/* flight-tracker charts (J4) — trend chart (primary markers + market-lowest line)
   and carrier bar chart. Consumes window.ftState and 'ft:state' from app.js. */
'use strict';

const FT_TEAL = '#006564';
const FT_SLATE = '#64748b';
const DEST_COLORS = { HKG: '#006564', PVG: '#0e7490', TYO: '#b45309' };

let trendChart = null;
let carrierChart = null;
let marketMode = 'marketLowBare'; // 'marketLowBare' | 'marketLow20kg'

const num = (v) => (v === null || v === undefined || Number.isNaN(Number(v))) ? null : Number(v);
const ratio = (a, b) => { a = num(a); b = num(b); return (a === null || b === null || b === 0) ? null : a / b; };
const yFmt = (compare) => (v) => (v === null || v === undefined) ? '' : (compare ? `${v}×` : `S$${Number(v).toLocaleString('en-SG')}`);

function trendCardHTML() {
  return `
  <div class="flex flex-wrap items-start justify-between gap-2">
    <div>
      <h2 class="text-base font-bold text-slate-900">Fare Trend by Destination</h2>
      <p class="text-xs text-slate-500 mt-0.5">Sampled departure dates across the booking horizon</p>
    </div>
    <div class="flex items-center gap-1" role="group" aria-label="Market overlay">
      <button type="button" data-market="marketLowBare" class="market-btn px-2.5 py-1 rounded-md text-xs font-semibold">Market lowest (no bag)</button>
      <button type="button" data-market="marketLow20kg" class="market-btn px-2.5 py-1 rounded-md text-xs font-semibold">Market lowest (incl. 20kg)</button>
    </div>
  </div>
  <div class="relative h-64 mt-3"><canvas id="trendCanvas" role="img" aria-label="Fare trend chart"></canvas></div>
  <p id="trendCaption" class="text-xs text-slate-500 mt-2">Loading…</p>`;
}

function carrierCardHTML() {
  return `
  <div>
    <h2 class="text-base font-bold text-slate-900">Carrier Price Comparison</h2>
    <p class="text-xs text-slate-500 mt-0.5">Cathay Pacific vs. full-service and connecting competitors</p>
  </div>
  <div class="relative h-64 mt-3"><canvas id="carrierCanvas" role="img" aria-label="Carrier comparison chart"></canvas></div>`;
}

function wireMarketToggle(card) {
  card.querySelectorAll('.market-btn').forEach((b) => b.addEventListener('click', () => {
    marketMode = b.dataset.market;
    renderTrend(window.ftState);
  }));
}

async function renderTrend(state) {
  const card = document.getElementById('trendCard');
  if (!card.dataset.built) { card.innerHTML = trendCardHTML(); card.dataset.built = '1'; wireMarketToggle(card); }
  for (const b of card.querySelectorAll('.market-btn')) {
    const active = b.dataset.market === marketMode;
    b.className = `market-btn px-2.5 py-1 rounded-md text-xs font-semibold ${active ? 'bg-teal-900 text-white' : 'text-slate-600 hover:bg-slate-100'}`;
  }
  let d = {};
  try { d = await api(`/api/trends?dest=${state.dest}&cabin=${state.cabin}&month=${state.month}`); } catch { /* keep card, no chart */ }
  const dests = d.destinations || {};
  const keys = state.dest === 'ALL' ? Object.keys(dests) : (dests[state.dest] ? [state.dest] : []);
  const caption = document.getElementById('trendCaption');
  if (!keys.length) {
    if (trendChart) { trendChart.destroy(); trendChart = null; }
    caption.textContent = 'No data yet — run a poll to populate the trend chart.';
    return;
  }
  const compare = state.cabin === 'COMPARE';
  const cabinKey = state.cabin === 'BUSINESS' ? 'business' : 'economy';
  const labels = (dests[keys[0]] || {}).dates || [];
  const datasets = [];
  let nPrimary = 0;
  let nDates = 0;
  const mkLabel = `${marketMode === 'marketLowBare' ? 'no bag' : 'incl. 20kg'}`;
  for (const k of keys) {
    const t = dests[k] || {};
    const eco = t.economy || {};
    const biz = t.business || {};
    nDates += (t.dates || []).length;
    const color = DEST_COLORS[k] || FT_TEAL;
    const market = compare
      ? (t.dates || []).map((_, i) => ratio((biz[marketMode] || [])[i], (eco[marketMode] || [])[i]))
      : ((eco[marketMode] || biz[marketMode]) || []).map(num);
    const primary = compare
      ? (t.dates || []).map((_, i) => ratio((biz.primary || [])[i], ((t[cabinKey] || {}).primary || [])[i]))
      : ((t[cabinKey] || {}).primary || []).map(num);
    primary.forEach((v) => { if (v !== null) nPrimary++; });
    datasets.push({
      label: compare ? `${k} — market business ÷ economy (${mkLabel})` : `${k} — market lowest (${mkLabel})`,
      data: market, borderColor: color, backgroundColor: color,
      borderWidth: 2, pointRadius: 0, tension: 0.15, spanGaps: false,
    });
    datasets.push({
      label: `${k} — Cathay (primary)`,
      data: primary, showLine: false,
      pointRadius: 5, pointHoverRadius: 6, pointBackgroundColor: color,
      pointBorderColor: '#ffffff', pointBorderWidth: 1.5, spanGaps: false,
    });
  }
  const multi = keys.length > 1;
  caption.textContent = nPrimary === 0
    ? 'No primary-carrier sample yet — markers appear once a poll samples the primary carrier.'
    : multi
      ? `Primary carrier sampled on ${nPrimary} of ${nDates} date-slots across ${keys.length} destinations (markers, no line)`
      : `Primary carrier sampled on ${nPrimary} of ${nDates} dates (markers, no line)`;
  const fmt = yFmt(compare);
  if (trendChart) trendChart.destroy();
  trendChart = new Chart(document.getElementById('trendCanvas'), {
    type: 'line',
    data: { labels, datasets },
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'nearest', intersect: false },
      plugins: {
        legend: { position: 'bottom', labels: { boxWidth: 12, boxHeight: 12, font: { size: 11 } } },
        tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${fmt(c.parsed.y)}` } },
      },
      scales: {
        x: { grid: { display: false }, ticks: { font: { size: 11 }, maxRotation: 0, autoSkip: true, maxTicksLimit: 8 } },
        y: { grid: { color: 'rgba(100,116,139,.15)' }, ticks: { font: { size: 11 }, callback: (v) => fmt(v) } },
      },
    },
  });
}

async function renderCarrier(state) {
  const card = document.getElementById('carrierChartCard');
  if (!card.dataset.built) { card.innerHTML = carrierCardHTML(); card.dataset.built = '1'; }
  let d = {};
  try { d = await api(`/api/carriers?dest=${state.dest}&type=ALL`); } catch { /* keep card, no chart */ }
  const rows = (d.rows || []).filter((r) => state.dest === 'ALL' || r.dest === state.dest);
  const compare = state.cabin === 'COMPARE';
  const value = (r) => num(compare ? r.bizEcoMultiplier : (state.cabin === 'BUSINESS' ? r.bizPrice : r.ecoLow));
  const fmt = yFmt(compare);
  const label = compare ? 'Business ÷ economy (×)' : (state.cabin === 'BUSINESS' ? 'Business low (S$)' : 'Economy low (S$)');
  if (carrierChart) carrierChart.destroy();
  carrierChart = new Chart(document.getElementById('carrierCanvas'), {
    type: 'bar',
    data: {
      labels: rows.map((r) => (state.dest === 'ALL' ? `${r.code} → ${r.dest}` : r.airline)),
      datasets: [{ label, data: rows.map(value), backgroundColor: rows.map((r) => (r.isPrimary ? FT_TEAL : FT_SLATE)), borderRadius: 6, maxBarThickness: 42 }],
    },
    options: {
      indexAxis: 'y', responsive: true, maintainAspectRatio: false,
      plugins: { legend: { display: false }, tooltip: { callbacks: { label: (c) => `${c.dataset.label}: ${fmt(c.parsed.x)}` } } },
      scales: {
        x: { grid: { color: 'rgba(100,116,139,.15)' }, ticks: { font: { size: 11 }, callback: (v) => fmt(v) } },
        y: { grid: { display: false }, ticks: { font: { size: 12 } } },
      },
    },
  });
}

function status() {
  const pts = (ch) => (ch ? ch.data.datasets.map((ds) => ds.data.filter((v) => v !== null && v !== undefined).length) : null);
  return { trend: pts(trendChart), carrier: pts(carrierChart) };
}

window.ftCharts = {
  render: (s) => Promise.allSettled([renderTrend(s), renderCarrier(s)]),
  status,
};
document.addEventListener('ft:state', (e) => window.ftCharts.render(e.detail || window.ftState));
window.ftCharts.render(window.ftState);
