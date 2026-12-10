/* SPDX-License-Identifier: GPL-3.0-only
 * Copyright (C) 2026 Greg Pfountz. Free software under the GNU GPL version 3; see LICENSE. */
"use strict";

const $ = (id) => document.getElementById(id);
const store = {
  get: (k, d) => { try { return localStorage.getItem(k) ?? d; } catch { return d; } },
  set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* private mode */ } },
};
const state = { zone: "America/New_York", station: null, view: "now", range: "24h", from: "", to: "", history: null, stale: 300 };
const RANGES = ["24h", "3d", "5d", "7d", "14d", "30d", "3m", "6m", "1y", "2y", "all", "custom"];
const RANGE_LABEL = { "24h": "24 h", "3d": "3 d", "5d": "5 d", "7d": "7 d", "14d": "14 d", "30d": "1 month", "3m": "3 months", "6m": "6 months", "1y": "1 year", "2y": "2 years", all: "All", custom: "Custom" };
const RES_NAME = { minute: "one reading per minute", "5min": "5 minute averages", hour: "hourly summaries", day: "daily summaries" };

// ---------------------------------------------------------------- formatting
const num = (v, d = 1) => (v === null || v === undefined ? "--" : Number(v).toFixed(d));
const fmtDate = (ts, o) => new Intl.DateTimeFormat("en-US", { timeZone: state.zone, ...o }).format(new Date(ts * 1000));
const fmtFull = (ts, res) => res === "day" ? fmtDate(ts, { weekday: "short", month: "short", day: "numeric", year: "numeric" })
  : fmtDate(ts, { weekday: "short", month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
function ago(seconds) {
  if (seconds < 90) return `${seconds} s ago`;
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 172800) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} d ago`;
}
async function api(path) {
  const r = await fetch(path, { cache: "no-store" });
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch { /* not json */ }
    throw new Error(detail);
  }
  return r.json();
}
const q = (extra = {}) => new URLSearchParams({ station: state.station, ...extra }).toString();

// ---------------------------------------------------------------- views
function setView(view) {
  state.view = view;
  store.set("view", view);
  for (const b of document.querySelectorAll(".tabs button")) b.setAttribute("aria-selected", String(b.dataset.view === view));
  for (const v of document.querySelectorAll(".view")) v.hidden = v.id !== `view-${view}`;
  refresh();
}
document.querySelector(".tabs").addEventListener("click", (e) => {
  const b = e.target.closest("button");
  if (b) setView(b.dataset.view);
});

function showBanner(text) {
  $("banner").hidden = !text;
  $("banner").textContent = text || "";
}

// ---------------------------------------------------------------- loading messages
/* Each view has a "<name>-loading" box and a "<name>-body". While a view's data for the chosen
   station (and range) is on its way, the box takes the body's place. It only appears when the
   load takes longer than LOADING_DELAY ms, so quick loads do not flash. */
const LOADING_DELAY = 250;
const loadingTimers = {};
function loadingStart(name) {
  clearTimeout(loadingTimers[name]);
  const box = $(`${name}-loading`), title = box.querySelector(".loading-title"), note = box.querySelector(".sub");
  box.dataset.title ??= title.textContent;
  box.dataset.note ??= note.textContent;
  loadingTimers[name] = setTimeout(() => {
    box.classList.remove("failed");
    title.textContent = box.dataset.title;
    note.textContent = box.dataset.note;
    box.hidden = false;
    $(`${name}-body`).hidden = true;
  }, LOADING_DELAY);
}
function loadingDone(name, error) {
  clearTimeout(loadingTimers[name]);
  const box = $(`${name}-loading`);
  if (error) {
    box.classList.add("failed");
    box.querySelector(".loading-title").textContent = "Could not load this page";
    const why = error.message.replace(/\.$/, "");
    box.querySelector(".sub").textContent = `${why.charAt(0).toUpperCase()}${why.slice(1)}. It will try again shortly.`;
  }
  box.hidden = !error;
  $(`${name}-body`).hidden = Boolean(error);
}

// ---------------------------------------------------------------- current conditions
let arrowAngle = null;
function drawCompass(deg) {
  const svg = $("compass");
  if (!svg.firstChild) {
    let marks = '<circle class="ring" r="88"/>';
    for (let i = 0; i < 16; i++) {
      const a = (i * 22.5 * Math.PI) / 180, long = i % 4 === 0;
      const r1 = long ? 72 : 80;
      marks += `<line class="tick" x1="${(r1 * Math.sin(a)).toFixed(1)}" y1="${(-r1 * Math.cos(a)).toFixed(1)}" x2="${(88 * Math.sin(a)).toFixed(1)}" y2="${(-88 * Math.cos(a)).toFixed(1)}"/>`;
    }
    marks += '<text y="-103">N</text><text x="103">E</text><text y="103">S</text><text x="-103">W</text>';
    // The wind blows from the rim towards the centre, so the arrow sits on the ring at the side the wind
    // comes from and points inward. It straddles the ring (r=88): tip inside, wing tips just past it, clear of the N/E/S/W letters.
    marks += '<g class="arrow" id="arrow"><path d="M0 -54 L15 -93 L0 -83 L-15 -93 Z"/></g>';
    svg.innerHTML = marks;
  }
  const arrow = $("arrow");
  arrow.style.display = deg === null ? "none" : "";
  if (deg !== null) {
    // Keep a running angle so the slide always takes the short way round (350° to 10° turns 20°, not 340°).
    if (arrowAngle === null) arrowAngle = deg;
    else arrowAngle += ((((deg - arrowAngle) % 360) + 540) % 360) - 180;
    arrow.style.transform = `rotate(${arrowAngle}deg)`;
  }
  svg.setAttribute("aria-label", deg === null ? "Wind direction unknown" : `Wind from ${deg} degrees`);
}

// ---------------------------------------------------------------- gauges
const hex = (h) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16));
function colorAt(stops, v) {
  if (v <= stops[0][0]) return hex(stops[0][1]);
  for (let i = 1; i < stops.length; i++) {
    if (v <= stops[i][0]) {
      const [v0, c0] = [stops[i - 1][0], hex(stops[i - 1][1])], [v1, c1] = [stops[i][0], hex(stops[i][1])];
      const f = (v - v0) / (v1 - v0);
      return c0.map((x, k) => Math.round(x + (c1[k] - x) * f));
    }
  }
  return hex(stops[stops.length - 1][1]);
}
const pct = (v, min, max) => Math.min(100, Math.max(0, ((v - min) / (max - min)) * 100));
function gradient(min, max, stops, hard) {
  if (hard) {  // stops are [start value, colour] bands with sharp edges
    const parts = stops.map(([v, c], i) => {
      const a = pct(v, min, max), b = i + 1 < stops.length ? pct(stops[i + 1][0], min, max) : 100;
      return `${c} ${a.toFixed(2)}% ${b.toFixed(2)}%`;
    });
    return `linear-gradient(to right, ${parts.join(", ")})`;
  }
  const n = 24, parts = [];
  for (let i = 0; i <= n; i++) parts.push(`rgb(${colorAt(stops, min + ((max - min) * i) / n).join(",")}) ${((i / n) * 100).toFixed(1)}%`);
  return `linear-gradient(to right, ${parts.join(", ")})`;
}
/* spec: {min, max, stops, hard, value, labels:[left, middle, right], band:{lo,hi,dashed} or bands:[...], gust, trend, label}
   The bar is a rounded gradient with a triangle above it at the current value. */
function drawGauge(id, spec) {
  const host = $(id);
  if (spec.value === null || spec.value === undefined) { host.hidden = true; return; }
  host.hidden = false;
  const at = pct(spec.value, spec.min, spec.max);
  const band = (spec.bands || (spec.band ? [spec.band] : [])).filter((b) => b.lo !== null && b.lo !== undefined && b.hi !== null && b.hi !== undefined)
    .map((b) => `<i class="g-band${b.dashed ? " dashed" : ""}" style="left:${pct(b.lo, spec.min, spec.max)}%;width:${Math.max(1.5, pct(b.hi, spec.min, spec.max) - pct(b.lo, spec.min, spec.max))}%"></i>`).join("");
  const gust = spec.gust === null || spec.gust === undefined ? "" : `<i class="g-gust" style="left:${pct(spec.gust, spec.min, spec.max)}%"></i>`;
  const trend = spec.trend ? `<b class="g-trend${at > 82 ? " flip" : ""}" style="left:${at}%">${spec.trend}</b>` : "";
  host.setAttribute("role", "img");
  host.setAttribute("aria-label", spec.label);
  const bar = spec.fill
    ? `<div class="g-marks"><i class="g-tri" style="left:${at}%"></i></div><div class="g-bar g-track"><i class="g-fill" style="width:${at}%;background:${gradient(spec.min, spec.max, spec.stops, spec.hard)};background-size:${at ? (10000 / at).toFixed(1) : 100}% 100%"></i></div>`
    : `<div class="g-marks"><i class="g-tri" style="left:${at}%"></i>${trend}</div>`
      + `<div class="g-bar" style="background:${gradient(spec.min, spec.max, spec.stops, spec.hard)}">${band}${gust}</div>`;
  host.innerHTML = bar
    + `<div class="g-labels"><span>${spec.labels[0]}</span><span>${spec.labels[1]}</span><span>${spec.labels[2]}</span></div>`;
}

const TEMP_STOPS = [[32, "#2f6fe4"], [46, "#4fc0a8"], [62, "#f2c94c"], [78, "#f08a3c"], [90, "#e0392f"]];
const WIND_STOPS = [[0, "#4fc0a8"], [12, "#a8d65a"], [20, "#f2c94c"], [30, "#f08a3c"], [45, "#e0392f"]];
const UV_BANDS = [[0, "#4caf50"], [3, "#f2d03b"], [6, "#f28c28"], [8, "#e0392f"], [11, "#8e44ad"]];
const TREND_ARROW = { rising: "\u2191", falling: "\u2193", steady: "\u2192" };

function drawGauges(c) {
  // Temperature: the bar spans the 30 day low to high, but the colours stay tied to real temperatures.
  const r = c.range_30d || {};
  let lo = Math.min(...[r.temp_lo, c.temp_low_today, c.temp].filter((v) => v !== null && v !== undefined)) - 2;
  let hi = Math.max(...[r.temp_hi, c.temp_high_today, c.temp].filter((v) => v !== null && v !== undefined)) + 2;
  lo = Math.floor(lo); hi = Math.ceil(hi);
  if (hi - lo < 20) { const mid = (hi + lo) / 2; lo = Math.floor(mid - 10); hi = Math.ceil(mid + 10); }
  drawGauge("g-temp", { min: lo, max: hi, stops: TEMP_STOPS, value: c.temp, band: { lo: c.temp_low_today, hi: c.temp_high_today },
    labels: [`${lo}\u00b0`, "outline = today", `${hi}\u00b0`], label: `Temperature ${num(c.temp)} degrees on a scale from ${lo} to ${hi}, the 30 day range; the outline is today's low to high` });
  drawGauge("g-hum", { min: 0, max: 100, stops: [[0, "#d8b988"], [45, "#5cb85c"], [100, "#3a86d8"]], value: c.humidity,
    band: { lo: c.humidity_low_today, hi: c.humidity_high_today },
    labels: ["Dry", "outline = today", "Humid"], label: `Humidity ${num(c.humidity, 0)} percent; the outline is today's range` });
  // Dew point: fixed 0 to 80 F, coloured by how the air feels (comfortable at 50-60, oppressive above 70).
  drawGauge("g-dew", { min: 0, max: 80, value: c.dew_point, band: { lo: c.dew_point_low_today, hi: c.dew_point_high_today },
    stops: [[0, "#d8b988"], [40, "#c9c27a"], [50, "#5cb85c"], [60, "#5cb85c"], [65, "#f2c94c"], [70, "#f08a3c"], [80, "#c0392b"]],
    labels: ["Dry", "outline = today", "Oppressive"], label: `Dew point ${num(c.dew_point)} degrees on a scale from 0 to 80; comfortable at 50 to 60, oppressive above 70` });
  const top = Math.max(20, Math.ceil(r.gust_max || 0), Math.ceil(c.gust || 0));
  // Speed and gust get separate bars on the same scale, so they can be compared by eye.
  drawGauge("g-wind", { min: 0, max: top, stops: WIND_STOPS, value: c.wind, band: { lo: c.wind_min_today, hi: c.wind_max_today },
    labels: ["0", "outline = today", `${top} mph`], label: `Wind ${num(c.wind)} miles per hour on a scale from 0 to ${top}` });
  drawGauge("g-gust", { min: 0, max: top, stops: WIND_STOPS, value: c.gust, band: { lo: c.gust_min_today, hi: c.gust_today },
    labels: ["0", "outline = today", `${top} mph`], label: `Gust ${num(c.gust)} miles per hour on a scale from 0 to ${top}` });
  // Rain rate: fixed 0 to 2 in/h, light to dark blue. Daily total: 0 to the wettest day of the last 30 days (at least 0.5 in).
  drawGauge("g-rainrate", { min: 0, max: 2, stops: [[0, "#bfe3f7"], [0.3, "#5aaee6"], [1, "#2f6fe4"], [2, "#14308f"]], value: c.rain_rate,
    labels: ["Light", "Moderate", "Heavy"], label: `Rain rate ${num(c.rain_rate, 2)} inches per hour on a scale from 0 to 2` });
  const wet = Math.max(0.5, Math.ceil((r.rain_day_max || 0) * 10) / 10, Math.ceil((c.rain_daily || 0) * 10) / 10);
  drawGauge("g-rainday", { min: 0, max: wet, stops: [[0, "#bfe3f7"], [wet, "#2f6fe4"]], value: c.rain_daily, fill: true,
    labels: ["0", "today", `${num(wet, 1)} in`], label: `Rain today ${num(c.rain_daily, 2)} inches on a scale from 0 to ${num(wet, 1)}, the wettest day in 30 days` });
  drawGauge("g-baro", { min: 28.5, max: 31, stops: [[28.5, "#7b4fc4"], [29.75, "#9aa3ad"], [31, "#f2c94c"]], value: c.pressure,
    trend: TREND_ARROW[c.pressure_trend], labels: ["Stormy", "Change", "Fair"], label: `Pressure ${num(c.pressure, 2)} inches, ${c.pressure_trend || "no trend"}` });
  drawGauge("g-uv", { min: 0, max: 12, stops: UV_BANDS, hard: true, value: c.uv, labels: ["0", "", "11+"], label: `UV index ${num(c.uv, 0)}` });
  // Solar radiation: 0 to the 30 day peak (at least 300), so winter readings are not squashed against zero.
  const sun = Math.max(300, Math.ceil((r.solar_max || 0) / 50) * 50, Math.ceil((c.solar || 0) / 50) * 50);
  drawGauge("g-solar", { min: 0, max: sun, stops: [[0, "#4a5a7a"], [0.25 * sun, "#8fb4e8"], [0.5 * sun, "#f2c94c"], [sun, "#f08a3c"]], value: c.solar,
    labels: ["0", "30 day peak", `${sun}`], label: `Solar radiation ${num(c.solar, 0)} watts per square metre on a scale from 0 to ${sun}` });
}

const TREND = { rising: "Rising", falling: "Falling", steady: "Steady" };
function renderCurrent(c) {
  $("t-temp").textContent = num(c.temp);
  $("t-feels").textContent = `${num(c.feels_like)} °F`;
  $("t-hi").textContent = `${num(c.temp_high_today)} °F`;
  $("t-lo").textContent = `${num(c.temp_low_today)} °F`;
  $("t-hum").textContent = num(c.humidity, 0);
  $("t-dew").textContent = `${num(c.dew_point)} °F`;
  $("t-wind").textContent = num(c.wind);
  $("t-dir").textContent = c.wind_dir === null ? "--" : `From the ${c.wind_compass} (${num(c.wind_dir, 0)}°)`;
  $("t-gust").textContent = `${num(c.gust)} mph`;
  $("t-windmax").textContent = `${num(c.wind_max_today)} mph`;
  $("t-gustmax").textContent = `${num(c.gust_today)} mph`;
  drawCompass(c.wind_dir);
  $("t-baro").textContent = num(c.pressure, 2);
  $("t-trend").textContent = TREND[c.pressure_trend] || "--";
  const ch = c.pressure_change_3h;
  $("t-trendv").textContent = ch === null ? "--" : `${ch > 0 ? "+" : ""}${ch.toFixed(2)} inHg`;
  $("t-rainday").textContent = num(c.rain_daily, 2);
  $("t-rainrate").textContent = `${num(c.rain_rate, 2)} in/h`;
  $("t-rainweek").textContent = `${num(c.rain_weekly, 2)} in`;
  $("t-rainmonth").textContent = `${num(c.rain_monthly, 2)} in`;
  $("t-rainyear").textContent = `${num(c.rain_yearly, 2)} in`;
  $("t-uv").textContent = num(c.uv, 0);
  $("t-solar").textContent = `${num(c.solar, 0)} W/m²`;
  $("updated").textContent = `Updated ${fmtFull(c.ts)}`;
  drawGauges(c);
  showBanner(c.stale ? `No reading from this station for ${ago(c.age_seconds).replace(" ago", "")}. The figures below are the last ones received.` : "");
}

async function loadCurrent() {
  const sid = state.station, first = state.currentFor !== sid;
  if (first) loadingStart("now");
  try {
    const data = await api(`/api/current?${q()}`);
    if (sid !== state.station) return;
    state.currentFor = sid;
    state.current = data;
    state.currentAt = Date.now();
    loadingDone("now");
    renderCurrent(data);
  } catch (e) {
    if (sid !== state.station) return;
    if (first) loadingDone("now", e);
    $("updated").textContent = e.message;
  }
}

// The newest reading, polled between full loads. It carries everything that changes with each
// upload; the 30-day ranges and rain totals are kept from the last full load.
async function loadLive() {
  const sid = state.station;
  if (state.currentFor !== sid || !state.current) return loadCurrent();
  try {
    const data = await api(`/api/live?${q()}`);
    if (sid !== state.station || state.currentFor !== sid) return;
    state.current = { ...state.current, ...data };
    renderCurrent(state.current);
  } catch (e) {
    if (sid === state.station) $("updated").textContent = e.message;
  }
}

// ---------------------------------------------------------------- charts
const SVG = "http://www.w3.org/2000/svg";
function niceTicks(lo, hi, count = 5) {
  if (lo === hi) { lo -= 1; hi += 1; }
  const raw = (hi - lo) / count, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  const start = Math.floor(lo / step) * step, ticks = [];
  for (let v = start; v <= hi + step * 0.999; v += step) ticks.push(+v.toPrecision(12));
  return ticks;
}
function timeTicks(t0, t1, res) {
  const span = t1 - t0, out = [];
  const stepHours = span <= 2 * 86400 ? (span <= 86400 ? 3 : 6) : 0;
  if (stepHours) {
    const first = Math.ceil(t0 / (stepHours * 3600)) * stepHours * 3600;
    for (let t = first; t <= t1; t += stepHours * 3600) out.push(t);
    return out.map((t) => ({ t, label: fmtDate(t, { hour: "numeric" }) }));
  }
  const days = span / 86400, every = days <= 8 ? 1 : days <= 20 ? 2 : days <= 45 ? 5 : days <= 200 ? 30 : days <= 800 ? 91 : 365;
  const first = Math.ceil(t0 / 86400) * 86400;
  let last = -1e9;
  for (let t = first; t <= t1; t += 86400) {
    const d = new Date(t * 1000);
    const keep = every <= 5 ? Math.round((t - first) / 86400) % every === 0
      : every === 30 ? fmtDate(t, { day: "numeric" }) === "1"
      : every === 91 ? fmtDate(t, { day: "numeric" }) === "1" && ["1", "4", "7", "10"].includes(fmtDate(t, { month: "numeric" }))
      : fmtDate(t, { day: "numeric", month: "numeric" }) === "1/1";
    if (keep && t - last > span / 12) {
      out.push({ t, label: every >= 91 ? fmtDate(t, { month: "short", year: "2-digit" }) : fmtDate(t, { month: "short", day: "numeric" }) });
      last = t;
    }
  }
  return out;
}

function el(name, attrs = {}, text) {
  const n = document.createElementNS(SVG, name);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text !== undefined) n.textContent = text;
  return n;
}

/* spec: {title, unit, digits, series:[{key,label,color,kind:'line'|'dots'|'bars'|'cum'}], band:[loKey,hiKey]|null, min, max} */
function drawChart(host, data, spec) {
  const W = Math.max(280, Math.round(host.clientWidth || 520)), H = W < 420 ? 220 : 250;
  const m = { l: 46, r: 12, t: 8, b: 24 };
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": spec.title });
  host.querySelector("svg")?.remove();
  host.appendChild(svg);
  const t = data.t, s = data.series;
  const series = spec.series.map((d) => ({ ...d, vals: d.kind === "cum" ? cumulative(s[d.key]) : s[d.key] }));
  const keys = series.map((d) => d.vals);
  if (spec.band && s[spec.band[0]].some((v) => v !== null)) keys.push(s[spec.band[0]], s[spec.band[1]]);
  let lo = Infinity, hi = -Infinity;
  for (const arr of keys) for (const v of arr) if (v !== null) { if (v < lo) lo = v; if (v > hi) hi = v; }
  if (!isFinite(lo)) {
    svg.appendChild(el("text", { x: W / 2, y: H / 2, class: "empty" }, "No data in this range"));
    return;
  }
  if (spec.min !== undefined) lo = spec.fixedMax ? spec.min : Math.min(lo, spec.min);
  if (spec.max !== undefined && spec.fixedMax) hi = spec.max; else if (spec.max !== undefined) hi = Math.max(hi, spec.max);
  if (spec.zero) lo = Math.min(0, lo);
  const pad = spec.zero || spec.fixedMax ? 0 : (hi - lo) * 0.06 || 1;
  const ticks = spec.ticks || niceTicks(lo - pad, hi + pad, 4);
  const y0 = ticks[0], y1 = ticks[ticks.length - 1];
  const t0 = data.start, t1 = Math.max(t[t.length - 1] + data.step, t0 + 1);
  const x = (v) => m.l + ((v - t0) / (t1 - t0)) * (W - m.l - m.r);
  const y = (v) => m.t + (1 - (v - y0) / (y1 - y0)) * (H - m.t - m.b);
  const axis = el("g", { class: "axis" });
  for (const v of ticks) {
    axis.appendChild(el("line", { class: "grid", x1: m.l, x2: W - m.r, y1: y(v), y2: y(v) }));
    axis.appendChild(el("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end" }, spec.tickFormat ? spec.tickFormat(v) : String(+v.toFixed(2))));
  }
  for (const tk of timeTicks(t0, t1, data.resolution)) {
    if (tk.t < t0 || tk.t > t1) continue;
    axis.appendChild(el("line", { class: "grid", x1: x(tk.t), x2: x(tk.t), y1: m.t, y2: H - m.b }));
    axis.appendChild(el("text", { x: x(tk.t), y: H - 6, "text-anchor": "middle" }, tk.label));
  }
  svg.appendChild(axis);

  const gap = data.step * 2.5, plotW = W - m.l - m.r;
  const segs = (vals) => {
    const out = [];
    let cur = [];
    for (let i = 0; i < t.length; i++) {
      if (vals[i] === null || (cur.length && t[i] - t[i - 1] > gap)) { if (cur.length) out.push(cur); cur = []; }
      if (vals[i] !== null) cur.push([x(t[i]), y(vals[i])]);
    }
    if (cur.length) out.push(cur);
    return out;
  };
  if (spec.band && s[spec.band[0]].some((v) => v !== null)) {
    const lo_ = s[spec.band[0]], hi_ = s[spec.band[1]];
    let d = "";
    let run = [];
    const flush = () => {
      if (run.length) {
        d += "M" + run.map((i) => `${x(t[i]).toFixed(1)} ${y(hi_[i]).toFixed(1)}`).join("L")
          + "L" + run.slice().reverse().map((i) => `${x(t[i]).toFixed(1)} ${y(lo_[i]).toFixed(1)}`).join("L") + "Z";
      }
      run = [];
    };
    for (let i = 0; i < t.length; i++) {
      if (lo_[i] === null || hi_[i] === null || (run.length && t[i] - t[i - 1] > gap)) flush();
      if (lo_[i] !== null && hi_[i] !== null) run.push(i);
    }
    flush();
    svg.appendChild(el("path", { d, fill: "var(--band)", stroke: "none" }));
  }
  const barW = Math.max(1, Math.min(8, (data.step / (t1 - t0)) * plotW * 0.9));
  for (const d of series) {
    if (d.kind === "bars") {
      let path = "";
      for (let i = 0; i < t.length; i++) {
        const v = d.vals[i];
        if (v === null || v <= 0) continue;
        path += `M${(x(t[i]) - barW / 2).toFixed(1)} ${y(0).toFixed(1)}V${y(v).toFixed(1)}h${barW.toFixed(1)}V${y(0).toFixed(1)}Z`;
      }
      svg.appendChild(el("path", { d: path, fill: `var(${d.color})` }));
    } else if (d.kind === "dots") {
      const g = el("g", { fill: `var(${d.color})` });
      const stride = Math.max(1, Math.floor(t.length / 700));
      for (let i = 0; i < t.length; i += stride) if (d.vals[i] !== null) g.appendChild(el("circle", { cx: x(t[i]), cy: y(d.vals[i]), r: 1.8 }));
      svg.appendChild(g);
    } else {
      const path = segs(d.vals).map((sg) => (sg.length === 1 ? `M${sg[0][0].toFixed(1)} ${sg[0][1].toFixed(1)}h0.01` : "M" + sg.map((p) => `${p[0].toFixed(1)} ${p[1].toFixed(1)}`).join("L"))).join("");
      svg.appendChild(el("path", { d: path, fill: "none", stroke: `var(${d.color})`, "stroke-width": d.kind === "cum" ? 1.6 : 1.5, "stroke-linejoin": "round", "stroke-linecap": "round", "stroke-dasharray": d.dash || "none" }));
    }
  }
  // hover and touch readout
  const cross = el("line", { y1: m.t, y2: H - m.b, stroke: "var(--muted)", "stroke-width": 1, visibility: "hidden" });
  svg.appendChild(cross);
  const tip = $("tip");
  const show = (evt) => {
    const box = svg.getBoundingClientRect();
    const px = ((evt.clientX - box.left) / box.width) * W;
    const target = t0 + ((px - m.l) / plotW) * (t1 - t0);
    let lo_i = 0, hi_i = t.length - 1;
    while (lo_i < hi_i) { const mid = (lo_i + hi_i) >> 1; if (t[mid] < target) lo_i = mid + 1; else hi_i = mid; }
    let i = lo_i;
    if (i > 0 && Math.abs(t[i - 1] - target) < Math.abs(t[i] - target)) i -= 1;
    if (px < m.l || px > W - m.r || Math.abs(t[i] - target) > data.step * 3) return hide();
    cross.setAttribute("x1", x(t[i])); cross.setAttribute("x2", x(t[i])); cross.setAttribute("visibility", "visible");
    let html = `<b>${fmtFull(t[i], data.resolution)}</b>`;
    for (const d of series) {
      const v = d.vals[i];
      html += `<span><span style="color:var(${d.color})">${d.label}</span><span>${v === null ? "--" : v.toFixed(d.digits ?? spec.digits ?? 1)} ${spec.unit}</span></span>`;
    }
    if (spec.band && s[spec.band[0]][i] !== null) html += `<span><span>Range</span><span>${s[spec.band[0]][i].toFixed(1)} to ${s[spec.band[1]][i].toFixed(1)}</span></span>`;
    tip.innerHTML = html;
    tip.hidden = false;
    const w = tip.offsetWidth;
    tip.style.left = `${Math.min(window.innerWidth - w - 8, Math.max(8, evt.clientX + 14))}px`;
    tip.style.top = `${Math.max(8, evt.clientY - tip.offsetHeight - 10)}px`;
  };
  const hide = () => { cross.setAttribute("visibility", "hidden"); tip.hidden = true; };
  svg.addEventListener("pointermove", show);
  svg.addEventListener("pointerdown", show);
  svg.addEventListener("pointerleave", hide);
}
function cumulative(vals) {
  let sum = 0;
  return vals.map((v) => { if (v !== null) sum += v; return v === null && sum === 0 ? null : +sum.toFixed(4); });
}

const CHARTS = [
  { id: "temp", title: "Temperature", unit: "°F", series: [{ key: "temp", label: "Temperature", color: "--c1" }, { key: "dewpt", label: "Dew point", color: "--c2" }], band: ["temp_lo", "temp_hi"] },
  { id: "humidity", title: "Humidity", unit: "%", digits: 0, series: [{ key: "humidity", label: "Humidity", color: "--c3" }], min: 0, max: 100, fixedMax: true },
  { id: "wind", title: "Wind speed and gust", unit: "mph", zero: true, series: [{ key: "gust", label: "Gust", color: "--c4" }, { key: "wind", label: "Average", color: "--c2" }] },
  { id: "dir", title: "Wind direction", unit: "°", digits: 0, series: [{ key: "dir", label: "From", color: "--c3", kind: "dots" }], min: 0, max: 360, fixedMax: true, ticks: [0, 90, 180, 270, 360], tickFormat: (v) => ({ 0: "N", 90: "E", 180: "S", 270: "W", 360: "N" })[v] ?? String(v) },
  { id: "baro", title: "Pressure", unit: "inHg", digits: 2, series: [{ key: "baro", label: "Pressure", color: "--c5" }] },
  { id: "rain", title: "Rain", unit: "in", digits: 3, zero: true, series: [{ key: "rain", label: "Per interval", color: "--c2", kind: "bars" }, { key: "rain", label: "Cumulative", color: "--c1", kind: "cum", digits: 2 }] },
  { id: "solar", title: "Solar radiation", unit: "W/m²", digits: 0, zero: true, series: [{ key: "solar", label: "Solar", color: "--c5" }] },
  { id: "uv", title: "UV index", unit: "", digits: 1, zero: true, series: [{ key: "uv", label: "UV", color: "--c4" }] },
];
function legend(spec) {
  const seen = new Set();
  return spec.series.filter((d) => !seen.has(d.label) && seen.add(d.label)).map((d) => `<span><i style="background:var(${d.color})"></i>${d.label}</span>`).join("");
}
function buildCharts() {
  const host = $("charts");
  host.innerHTML = "";
  for (const spec of CHARTS) {
    const box = document.createElement("section");
    box.className = "chart";
    box.id = `chart-${spec.id}`;
    box.innerHTML = `<h3>${spec.title}<span class="legend">${legend(spec)}</span></h3>`;
    host.appendChild(box);
  }
}
function renderCharts() {
  const data = state.history;
  if (!data) return;
  for (const spec of CHARTS) drawChart($(`chart-${spec.id}`), data, spec);
}

// ---------------------------------------------------------------- history
function buildRanges() {
  const host = $("ranges");
  host.innerHTML = "";
  for (const r of RANGES) {
    const b = document.createElement("button");
    b.type = "button";
    b.dataset.range = r;
    b.textContent = RANGE_LABEL[r];
    host.appendChild(b);
  }
  host.addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    state.range = b.dataset.range;
    store.set("range", state.range);
    syncRange();
    if (state.range !== "custom") loadHistory(); else if (state.from) loadHistory();
  });
}
function rangeParams() {
  const p = { range: state.range };
  if (state.range === "custom") { p.start = state.from; if (state.to) p.end = state.to; }
  return p;
}
function syncRange() {
  for (const b of document.querySelectorAll("#ranges button")) b.setAttribute("aria-pressed", String(b.dataset.range === state.range));
  $("custom").hidden = state.range !== "custom";
  $("csv").href = `/api/export.csv?${q(state.range === "custom" && !state.from ? { range: "24h" } : rangeParams())}`;
}
$("custom").addEventListener("submit", (e) => {
  e.preventDefault();
  state.from = $("from").value;
  state.to = $("to").value;
  store.set("from", state.from);
  store.set("to", state.to);
  syncRange();
  loadHistory();
});
async function loadHistory() {
  if (state.range === "custom" && !state.from) return;
  const key = q(rangeParams()), first = state.historyKey !== key;
  if (first) loadingStart("history");
  try {
    const data = await api(`/api/history?${key}`);
    if (key !== q(rangeParams())) return;  // the station or range changed while this was loading
    state.history = data;
    state.historyKey = key;
    state.historyAt = Date.now();
    state.historyFailed = false;
    loadingDone("history");
    $("res-note").textContent = `${fmtFull(data.start, "minute")} to ${fmtFull(data.end - 1, "minute")}, ${RES_NAME[data.resolution]}, ${data.t.length.toLocaleString()} points${data.coarsened ? " (coarsened to fit the size limit)" : ""}.`;
    renderCharts();
  } catch (e) {
    if (key !== q(rangeParams())) return;
    state.historyFailed = true;
    if (first) loadingDone("history", e);
    else $("res-note").textContent = e.message;
  }
}

// ---------------------------------------------------------------- records and daily table
const RECORD_ROWS = [
  ["hottest", "Hottest", (v) => `${num(v)} °F`, true], ["coldest", "Coldest", (v) => `${num(v)} °F`, true],
  ["wettest_day", "Wettest day", (v) => `${num(v, 2)} in`, false], ["strongest_gust", "Strongest gust", (v) => `${num(v)} mph`, true],
  ["highest_pressure", "Highest pressure", (v) => `${num(v, 2)} inHg`, false], ["lowest_pressure", "Lowest pressure", (v) => `${num(v, 2)} inHg`, false],
  ["highest_uv", "Highest UV", (v) => num(v, 0), false],
];
const SCOPES = [["month", "This month"], ["year", "This year"], ["all", "All time"]];
const dayLabel = (iso) => fmtDate(Date.parse(`${iso}T12:00:00Z`) / 1000, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
async function loadRecords() {
  const sid = state.station, first = state.recordsFor !== sid;
  if (first) loadingStart("records");
  state.recordsBusy = true;
  try {
    await showRecords(sid);
    if (sid !== state.station) return;
    state.recordsFor = sid;
    loadingDone("records");
  } catch (e) {
    if (sid !== state.station) return;
    if (first) loadingDone("records", e);
  } finally {
    state.recordsBusy = false;
  }
}
async function showRecords(sid) {
  const rec = await api(`/api/records?${q()}`);
  if (sid !== state.station) return;
  $("records").className = "records";
  $("records").innerHTML = SCOPES.map(([scope, label]) => {
    const r = rec[scope];
    const rows = RECORD_ROWS.map(([key, name, f, withTime]) => {
      const e = r[key];
      const when = !e ? "--" : withTime && e.at ? fmtDate(e.at, { month: "short", day: "numeric", year: "numeric", hour: "numeric" }) : dayLabel(e.day);
      return `<tr><td>${name}</td><td>${e ? f(e.value) : "--"}</td><td>${when}</td></tr>`;
    }).join("");
    return `<div class="scroll"><table class="table"><caption class="sr">${label}</caption><thead><tr><th>${label}</th><th>Value</th><th>When</th></tr></thead><tbody>${rows}<tr><td>Rain total</td><td>${num(r.rain_total, 2)} in</td><td>${r.days} days</td></tr></tbody></table></div>`;
  }).join("");
  await loadDaily($("month").value || undefined);
}
async function loadDaily(month) {
  const d = await api(`/api/daily?${q(month ? { month } : {})}`);
  const sel = $("month");
  sel.innerHTML = d.months.map((m) => `<option value="${m}"${m === d.month ? " selected" : ""}>${m}</option>`).join("");
  const rows = d.days.slice().reverse().map((r) =>
    `<tr><td>${dayLabel(r.day)}</td><td>${num(r.high)}</td><td>${num(r.low)}</td><td>${num(r.avg)}</td><td>${num(r.rain, 2)}</td><td>${num(r.gust)}</td><td>${num(r.wind_avg)}</td><td>${num(r.baro_lo, 2)}</td><td>${num(r.baro_hi, 2)}</td></tr>`).join("");
  $("daily").innerHTML = `<thead><tr><th>Day</th><th>High &deg;F</th><th>Low &deg;F</th><th>Avg &deg;F</th><th>Rain in</th><th>Gust mph</th><th>Wind mph</th><th>Baro low</th><th>Baro high</th></tr></thead><tbody>${rows}</tbody>`;
}
$("month").addEventListener("change", () => loadDaily($("month").value));

// ---------------------------------------------------------------- stations and refresh
async function loadStations() {
  const list = await api("/api/stations");
  const sel = $("station");
  sel.innerHTML = list.map((s) => `<option value="${s.id}">${s.name === s.id ? s.id : `${s.name} (${s.id})`}</option>`).join("");
  $("picker-wrap").hidden = list.length < 2;
  const saved = store.get("station", "");
  state.station = list.some((s) => s.id === saved) ? saved : list[0]?.id ?? null;
  if (state.station) sel.value = state.station;
  return list;
}
$("station").addEventListener("change", () => {
  state.station = $("station").value;
  store.set("station", state.station);
  state.history = null;
  syncRange();
  refresh();
});

async function refresh() {
  if (!state.station) return;
  if (state.view === "now") await loadCurrent();
  else if (state.view === "history") await Promise.all([loadCurrent(), loadHistory()]);
  else await Promise.all([loadCurrent(), loadRecords()]);
}

let resizeTimer;
window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(renderCharts, 150); });

async function start() {
  try {
    const cfg = await api("/api/config");
    state.zone = cfg.timezone;
    state.stale = cfg.stale_after_seconds;
  } catch { /* defaults */ }
  buildRanges();
  buildCharts();
  state.range = RANGES.includes(store.get("range", "24h")) ? store.get("range", "24h") : "24h";
  state.from = store.get("from", "");
  state.to = store.get("to", "");
  $("from").value = state.from;
  $("to").value = state.to;
  try {
    await loadStations();
  } catch (e) {
    $("updated").textContent = e.message;
  }
  if (!state.station) {
    $("updated").textContent = "No stations yet. Waiting for the first upload.";
  }
  syncRange();
  const view = store.get("view", "now");
  setView(["now", "history", "records"].includes(view) ? view : "now");
  // The live reading every 5 s; the full current load (30-day ranges, rain totals) every 60 s.
  const updateCurrent = () => (Date.now() - (state.currentAt || 0) > 60000 ? loadCurrent() : loadLive());
  setInterval(() => {
    if (document.hidden) return;
    if (state.view === "now") updateCurrent();
    else if (state.view === "history") {
      updateCurrent();
      if (state.historyFailed || (state.range !== "custom" && Date.now() - state.historyAt > 60000)) loadHistory();
    }
    else {
      updateCurrent();
      if (state.recordsFor !== state.station && !state.recordsBusy) loadRecords();  // retry after a failed load
    }
  }, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}
start();
