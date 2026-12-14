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
const RANGE_TITLE = { "24h": "Last 24 hours", "3d": "Last 3 days", "5d": "Last 5 days", "7d": "Last 7 days", "14d": "Last 14 days", "30d": "Last month", "3m": "Last 3 months", "6m": "Last 6 months", "1y": "Last year", "2y": "Last 2 years", all: "All history", custom: "Custom range" };
const RES_NAME = { minute: "one reading per minute", "5min": "5 minute averages", hour: "hourly summaries", day: "daily summaries" };

// ---------------------------------------------------------------- formatting
const num = (v, d = 1) => (v === null || v === undefined ? "--" : Number(v).toFixed(d));
// Date formatters are slow to build, so each set of options is built once (per time zone).
const formatters = new Map();
function formatter(o) {
  const key = JSON.stringify([state.zone, o]);
  if (!formatters.has(key)) formatters.set(key, new Intl.DateTimeFormat("en-US", { timeZone: state.zone, ...o }));
  return formatters.get(key);
}
const fmtDate = (ts, o) => formatter(o).format(new Date(ts * 1000));
// The station's local midnight after the moment `ts` (epoch seconds), found from the zone's UTC offset.
function zoneOffset(ts) {
  const p = Object.fromEntries(formatter({ year: "numeric", month: "numeric", day: "numeric", hour: "numeric", minute: "numeric", second: "numeric", hourCycle: "h23" })
    .formatToParts(new Date(ts * 1000)).map((x) => [x.type, Number(x.value)]));
  return Date.UTC(p.year, p.month - 1, p.day, p.hour, p.minute, p.second) / 1000 - ts;
}
function nextLocalMidnight(ts) {
  const local = new Date((ts + zoneOffset(ts)) * 1000);  // the local wall clock, read in UTC
  const wall = Date.UTC(local.getUTCFullYear(), local.getUTCMonth(), local.getUTCDate() + 1) / 1000;
  const guess = wall - zoneOffset(ts);
  return wall - zoneOffset(guess);  // the offset at midnight itself, in case daylight saving changed that day
}
const esc = (text) => String(text).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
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
  if (!b) return;
  setView(b.dataset.view);
  closeMenu();
});

// ---------------------------------------------------------------- swipe between views
/* On touch screens a sideways swipe moves to the next view (swipe left) or the previous one (swipe
   right), with a short slide. The view changes as soon as the finger has moved far enough sideways,
   so it does not depend on the browser sending the end of the touch (iOS may cancel it instead).
   A swipe is ignored when it starts within EDGE px of either side, where Safari uses the swipe for
   back and forward; on a History chart, where a drag moves the cursor (the labels beside the charts
   do take swipes); on a table that scrolls sideways; on a control; with more than one finger; or
   while the page is pinch-zoomed. A swipe that is mostly vertical scrolls the page.
   Add ?debug=swipe to the address to show what each touch did. */
const VIEWS = ["now", "history", "records"];
const SWIPE = { EDGE: 24, MIN: 80, SLOPE: 0.6 };
let swipe = null;
const swipeLog = new URLSearchParams(location.search).get("debug") === "swipe" ? (() => {
  const box = document.createElement("pre");
  box.style.cssText = "position:fixed;left:0;right:0;bottom:0;z-index:99;margin:0;padding:6px;max-height:30vh;overflow:auto;"
    + "font:11px/1.3 ui-monospace,monospace;background:rgba(0,0,0,.8);color:#fff;pointer-events:none";
  document.body.append(box);
  return (msg) => { box.textContent = `${msg}\n${box.textContent}`.slice(0, 2000); };
})() : () => {};
function slideIn(view, dir) {
  const v = $(`view-${view}`);
  v.classList.remove("slide-next", "slide-prev");
  void v.offsetWidth; // restart the animation if one is still running
  v.classList.add(dir > 0 ? "slide-next" : "slide-prev");
}
document.addEventListener("animationend", (e) => e.target.classList?.remove("slide-next", "slide-prev"));
document.addEventListener("touchstart", (e) => {
  swipe = null;
  if (e.touches.length !== 1) return swipeLog("start: more than one finger");
  // Pinch zoom makes the visible area narrower than the page; Safari's page zoom (aA menu) also raises
  // visualViewport.scale but keeps the two the same width, and swipes should work there.
  const t = e.touches[0], vv = window.visualViewport;
  const zoomed = !!vv && vv.width < window.innerWidth - 2, scale = vv ? vv.scale : 1;
  const target = e.target.nodeType === 1 ? e.target : e.target.parentElement;
  const skip = target && target.closest(".stack .plot, .scroll, input, select, textarea, button, a, .tabs");
  swipeLog(`start x=${Math.round(t.clientX)} y=${Math.round(t.clientY)} w=${window.innerWidth} zoom=${scale.toFixed(2)}${zoomed ? " (pinch-zoomed, ignored)" : ""}`
    + ` on ${target ? target.tagName.toLowerCase() + (target.id ? "#" + target.id : "") : "?"}${skip ? " (ignored)" : ""}`);
  if (skip || zoomed) return;
  if (t.clientX < SWIPE.EDGE || t.clientX > window.innerWidth - SWIPE.EDGE) return;
  swipe = { x: t.clientX, y: t.clientY };
}, { passive: true });
document.addEventListener("touchmove", (e) => {
  const s = swipe;
  if (!s) return;
  if (e.touches.length !== 1) { swipe = null; return; }
  const t = e.touches[0], dx = t.clientX - s.x, dy = t.clientY - s.y;
  if (Math.abs(dy) > 30 && Math.abs(dy) > Math.abs(dx)) { swipe = null; return swipeLog(`move: vertical, dx=${Math.round(dx)} dy=${Math.round(dy)}`); }
  if (Math.abs(dx) < SWIPE.MIN || Math.abs(dy) > Math.abs(dx) * SWIPE.SLOPE) return;
  swipe = null;
  const dir = dx < 0 ? 1 : -1, next = VIEWS[VIEWS.indexOf(state.view) + dir];
  swipeLog(`move: swipe ${dir > 0 ? "left" : "right"} dx=${Math.round(dx)} dy=${Math.round(dy)} -> ${next || "no more views"}`);
  if (!next) return;
  closeMenu();
  setView(next);
  slideIn(next, dir);
}, { passive: true });
document.addEventListener("touchend", () => { if (swipe) swipeLog("end: not far enough sideways"); swipe = null; }, { passive: true });
document.addEventListener("touchcancel", () => { if (swipe) swipeLog("cancel: the browser took the touch"); swipe = null; }, { passive: true });

// ---------------------------------------------------------------- header fit
/* The station name and the update time stay on one line. If that line and the Now / History /
   Records switch do not fit side by side, the switch folds into a menu button. The check runs
   on resize and whenever the header text changes, starting from the full layout each time. */
const header = document.querySelector("header.top");
function fitHeader() {
  const wasOpen = header.classList.contains("open");
  header.classList.remove("compact", "open");
  const brand = header.querySelector(".brand");
  const upd = $("updated");
  const tooTight = upd.scrollWidth > upd.clientWidth + 1 || brand.scrollWidth > brand.clientWidth + 1;
  header.classList.toggle("compact", tooTight);
  if (tooTight && wasOpen) header.classList.add("open");
  if (!tooTight) $("menu-btn").setAttribute("aria-expanded", "false");
}
function closeMenu(focusButton = false) {
  if (!header.classList.contains("open")) return;
  header.classList.remove("open");
  $("menu-btn").setAttribute("aria-expanded", "false");
  if (focusButton) $("menu-btn").focus();
}
$("menu-btn").addEventListener("click", () => {
  const open = !header.classList.contains("open");
  header.classList.toggle("open", open);
  $("menu-btn").setAttribute("aria-expanded", String(open));
  if (open) header.querySelector('.tabs button[aria-selected="true"]')?.focus();
});
document.addEventListener("click", (e) => { if (!header.contains(e.target)) closeMenu(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeMenu(true); });
window.addEventListener("resize", fitHeader);
new MutationObserver(fitHeader).observe(header.querySelector(".brand"),
  { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ["hidden", "class"] });
if (document.fonts) document.fonts.ready.then(fitHeader);
fitHeader();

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
function loadingStart(name, delay = LOADING_DELAY) {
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
  }, delay);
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
/* spec: {min, max, stops, hard, value, fill, band:{lo,hi,dashed} or bands:[...], label}
   A thin gradient bar with a marker at the current value and an outline for today's range. The scale is
   in the label, which is also the hover text. */
function drawGauge(id, spec) {
  const host = $(id);
  if (spec.value === null || spec.value === undefined) { host.hidden = true; return; }
  host.hidden = false;
  const at = pct(spec.value, spec.min, spec.max);
  const band = (spec.bands || (spec.band ? [spec.band] : [])).filter((b) => b.lo !== null && b.lo !== undefined && b.hi !== null && b.hi !== undefined)
    .map((b) => `<i class="g-band${b.dashed ? " dashed" : ""}" style="left:${pct(b.lo, spec.min, spec.max)}%;width:${Math.max(1.5, pct(b.hi, spec.min, spec.max) - pct(b.lo, spec.min, spec.max))}%"></i>`).join("");
  host.setAttribute("role", "img");
  host.setAttribute("aria-label", spec.label);
  host.title = spec.label;
  host.innerHTML = spec.fill
    ? `<div class="g-bar g-track"><i class="g-fill" style="width:${at}%;background:${gradient(spec.min, spec.max, spec.stops, spec.hard)};background-size:${at ? (10000 / at).toFixed(1) : 100}% 100%"></i><i class="g-mk" style="left:${at}%"></i></div>`
    : `<div class="g-bar" style="background:${gradient(spec.min, spec.max, spec.stops, spec.hard)}">${band}<i class="g-mk" style="left:${at}%"></i></div>`;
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
    label: `Temperature ${num(c.temp)} degrees on a scale from ${lo} to ${hi}, the 30 day range; the outline is today's low to high` });
  drawGauge("g-hum", { min: 0, max: 100, stops: [[0, "#d8b988"], [45, "#5cb85c"], [100, "#3a86d8"]], value: c.humidity,
    band: { lo: c.humidity_low_today, hi: c.humidity_high_today },
    label: `Humidity ${num(c.humidity, 0)} percent on a scale from 0 (dry) to 100 (humid); the outline is today's range` });
  // Dew point: fixed 0 to 80 F, coloured by how the air feels (comfortable at 50-60, oppressive above 70).
  drawGauge("g-dew", { min: 0, max: 80, value: c.dew_point, band: { lo: c.dew_point_low_today, hi: c.dew_point_high_today },
    stops: [[0, "#d8b988"], [40, "#c9c27a"], [50, "#5cb85c"], [60, "#5cb85c"], [65, "#f2c94c"], [70, "#f08a3c"], [80, "#c0392b"]],
    label: `Dew point ${num(c.dew_point)} degrees on a scale from 0 to 80; comfortable at 50 to 60, oppressive above 70` });
  const top = Math.max(20, Math.ceil(r.gust_max || 0), Math.ceil(c.gust || 0));
  // Speed and gust get separate bars on the same scale, so they can be compared by eye.
  drawGauge("g-wind", { min: 0, max: top, stops: WIND_STOPS, value: c.wind, band: { lo: c.wind_min_today, hi: c.wind_max_today },
    label: `Wind ${num(c.wind)} miles per hour on a scale from 0 to ${top}, the 30 day top gust; the outline is today's range` });
  drawGauge("g-gust", { min: 0, max: top, stops: WIND_STOPS, value: c.gust, band: { lo: c.gust_min_today, hi: c.gust_today },
    label: `Gust ${num(c.gust)} miles per hour on a scale from 0 to ${top}, the 30 day top gust; the outline is today's range` });
  // Rain rate: fixed 0 to 2 in/h, light to dark blue. Daily total: 0 to the wettest day of the last 30 days (at least 0.5 in).
  drawGauge("g-rainrate", { min: 0, max: 2, stops: [[0, "#bfe3f7"], [0.3, "#5aaee6"], [1, "#2f6fe4"], [2, "#14308f"]], value: c.rain_rate,
    label: `Rain rate ${num(c.rain_rate, 2)} inches per hour on a scale from 0 to 2 (light, moderate, heavy)` });
  const wet = Math.max(0.5, Math.ceil((r.rain_day_max || 0) * 10) / 10, Math.ceil((c.rain_daily || 0) * 10) / 10);
  drawGauge("g-rainday", { min: 0, max: wet, stops: [[0, "#bfe3f7"], [wet, "#2f6fe4"]], value: c.rain_daily, fill: true,
    label: `Rain today ${num(c.rain_daily, 2)} inches on a scale from 0 to ${num(wet, 1)}, the wettest day in 30 days` });
  drawGauge("g-baro", { min: 28.5, max: 31, stops: [[28.5, "#7b4fc4"], [29.75, "#9aa3ad"], [31, "#f2c94c"]], value: c.pressure,
    label: `Pressure ${num(c.pressure, 2)} inches on a scale from 28.5 (stormy) to 31 (fair)` });
  drawGauge("g-uv", { min: 0, max: 12, stops: UV_BANDS, hard: true, value: c.uv, label: `UV index ${num(c.uv, 0)} on a scale from 0 to 11 and above` });
  // Solar radiation: 0 to the 30 day peak (at least 300), so winter readings are not squashed against zero.
  const sun = Math.max(300, Math.ceil((r.solar_max || 0) / 50) * 50, Math.ceil((c.solar || 0) / 50) * 50);
  drawGauge("g-solar", { min: 0, max: sun, stops: [[0, "#4a5a7a"], [0.25 * sun, "#8fb4e8"], [0.5 * sun, "#f2c94c"], [sun, "#f08a3c"]], value: c.solar,
    label: `Solar radiation ${num(c.solar, 0)} watts per square metre on a scale from 0 to ${sun}` });
}

const TREND = { rising: "Rising", falling: "Falling", steady: "Steady" };
const uvLevel = (v) => (v === null || v === undefined ? "--" : v < 3 ? "Low" : v < 6 ? "Moderate" : v < 8 ? "High" : v < 11 ? "Very high" : "Extreme");
const span = (lo, hi, d = 1, unit = "") => (lo === null || lo === undefined || hi === null || hi === undefined ? "--" : `${num(lo, d)}–${num(hi, d)}${unit}`);
// "Updated 4:13 PM" for a reading from today, with the date for anything older.
function updatedText(ts) {
  const day = (t) => fmtDate(t, { year: "numeric", month: "numeric", day: "numeric" });
  return `Updated ${day(ts) === day(Date.now() / 1000) ? fmtDate(ts, { hour: "numeric", minute: "2-digit" }) : fmtFull(ts)}`;
}
// When a top value happened: "2:14 PM" for today, "Dec 13 2:14 PM" for an older reading.
function topAt(ts) {
  if (ts === null || ts === undefined) return "\u00a0";
  const day = (t) => fmtDate(t, { year: "numeric", month: "numeric", day: "numeric" });
  const time = fmtDate(ts, { hour: "numeric", minute: "2-digit" });
  return day(ts) === day(Date.now() / 1000) ? time : `${fmtDate(ts, { month: "short", day: "numeric" })} ${time}`;
}
function renderCurrent(c) {
  $("t-temp").textContent = num(c.temp);
  $("t-feels").textContent = `${num(c.feels_like)}°`;
  $("t-hi").textContent = `${num(c.temp_high_today)}°`;
  $("t-lo").textContent = `${num(c.temp_low_today)}°`;
  $("t-hum").textContent = num(c.humidity, 0);
  $("t-humday").textContent = span(c.humidity_low_today, c.humidity_high_today, 0, "%");
  $("t-dew").textContent = num(c.dew_point);
  $("t-dewday").textContent = span(c.dew_point_low_today, c.dew_point_high_today, 1, "°");
  $("t-wind").textContent = num(c.wind);
  $("t-dir").textContent = c.wind_dir === null ? "--" : `From the ${c.wind_compass} (${num(c.wind_dir, 0)}°)`;
  $("t-gust").textContent = `${num(c.gust)} mph`;
  $("t-windmax").textContent = `${num(c.wind_max_today)} mph`;
  $("t-gustmax").textContent = `${num(c.gust_today)} mph`;
  $("t-windmax-at").textContent = topAt(c.wind_max_today_ts);
  $("t-gustmax-at").textContent = topAt(c.gust_today_ts);
  drawCompass(c.wind_dir);
  $("t-baro").textContent = num(c.pressure, 2);
  $("t-arrow").textContent = TREND_ARROW[c.pressure_trend] || "";
  $("t-trend").textContent = TREND[c.pressure_trend] || "--";
  const ch = c.pressure_change_3h;
  $("t-trendv").textContent = ch === null || ch === undefined ? "--" : `${ch > 0 ? "+" : ""}${ch.toFixed(2)} inHg`;
  $("t-rainday").textContent = num(c.rain_daily, 2);
  $("t-rainrate").textContent = `${num(c.rain_rate, 2)} in/h`;
  $("t-rain3day").textContent = `${num(c.rain_3day, 2)} in`;
  $("t-rainweek").textContent = `${num(c.rain_weekly, 2)} in`;
  $("t-rainmonth").textContent = `${num(c.rain_monthly, 2)} in`;
  $("t-uv").textContent = num(c.uv, 0);
  $("t-uvlevel").textContent = uvLevel(c.uv);
  $("t-solar").textContent = num(c.solar, 0);
  const peak = (c.range_30d || {}).solar_max;
  $("t-solar30").textContent = peak === null || peak === undefined ? "--" : `${num(peak, 0)} W/m²`;
  $("updated").textContent = updatedText(c.ts);
  drawGauges(c);
  showBanner(c.stale ? `No reading from this station for ${ago(c.age_seconds).replace(" ago", "")}. The figures below are the last ones received.` : "");
}

async function loadCurrent() {
  const sid = state.station, first = state.currentFor !== sid;
  if (first) loadingStart("now");
  try {
    const data = await (takePrefetch(sid) || api(`/api/current?${q()}`));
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
/* History is one stack of narrow charts on a shared time axis. Moving the pointer over any of them moves
   one cursor across all of them, and each row's label shows its values at that time (the newest values
   when the pointer is away). */
const SVG = "http://www.w3.org/2000/svg";
const POINTS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE", "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"];
const compassPoint = (deg) => POINTS[Math.round(deg / 22.5) % 16];
function timeTicks(t0, t1) {
  const span = t1 - t0, out = [];
  const stepHours = span <= 2 * 86400 ? (span <= 86400 ? 4 : 8) : 0;
  if (stepHours) {
    // Whole local hours: step through UTC hours and keep the ones whose local hour is a multiple of the step.
    for (let t = Math.ceil(t0 / 3600) * 3600; t <= t1; t += 3600) {
      if (Number(fmtDate(t, { hour: "numeric", hourCycle: "h23" })) % stepHours === 0) out.push({ t, label: fmtDate(t, { hour: "numeric" }) });
    }
    return out;
  }
  const days = span / 86400, every = days <= 8 ? 1 : days <= 20 ? 3 : days <= 45 ? 7 : days <= 200 ? 30 : days <= 800 ? 91 : 365;
  // Ticks sit on the station's local midnights, not UTC ones (7 PM in New York in winter).
  let last = -1e9;
  for (let t = nextLocalMidnight(t0 - 1), i = 0; t <= t1; t = nextLocalMidnight(t), i++) {
    const keep = every <= 7 ? i % every === 0
      : every === 30 ? fmtDate(t, { day: "numeric" }) === "1"
      : every === 91 ? fmtDate(t, { day: "numeric" }) === "1" && ["1", "4", "7", "10"].includes(fmtDate(t, { month: "numeric" }))
      : fmtDate(t, { day: "numeric", month: "numeric" }) === "1/1";
    if (keep && t - last > span / 9) {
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
function cumulative(vals) {
  let sum = 0;
  return vals.map((v) => { if (v !== null) sum += v; return v === null && sum === 0 ? null : +sum.toFixed(4); });
}

/* Each row: {id, name, unit, digits, series:[{key, label, color, kind:'line'|'dots'|'bars'|'cum', digits, own}], band, min, max, fixed, zero, fmt}.
   A series with own: {span} gets its own scale from 0, labelled at the right edge in its colour (rain rate, which
   would be flat beside a running total). A series' own unit replaces the row's. */
const CHARTS = [
  { id: "temp", name: "Temperature", unit: "°", span: 5, series: [{ key: "temp", label: "Temp", color: "--c1" }, { key: "dewpt", label: "Dew", color: "--c2" }], band: ["temp_lo", "temp_hi"] },
  { id: "humidity", name: "Humidity", unit: "%", digits: 0, series: [{ key: "humidity", label: "Humidity", color: "--c3" }], min: 0, max: 100, fixed: true },
  { id: "wind", name: "Wind", unit: " mph", zero: true, span: 5, series: [{ key: "wind", label: "Average", color: "--c2" }, { key: "gust", label: "Gust", color: "--c4" }] },
  { id: "dir", name: "Direction", unit: "°", digits: 0, series: [{ key: "dir", label: "From", color: "--c3", kind: "dots" }], min: 0, max: 360, fixed: true,
    fmt: (v) => `${compassPoint(v)} ${Math.round(v)}°`, yfmt: (v) => ({ 0: "N", 360: "N" })[v] ?? "" },
  { id: "rain", name: "Rain", unit: " in", digits: 2, zero: true, span: 0.1, series: [{ key: "rain", label: "Running total", color: "--c1", kind: "cum" }, { key: "rain_rate", label: "Rate", unit: " in/h", color: "--c2", own: { span: 0.1 } }] },
  { id: "baro", name: "Pressure", unit: " inHg", digits: 2, span: 0.1, series: [{ key: "baro", label: "Pressure", color: "--c5" }] },
  { id: "solar", name: "Solar", unit: " W/m²", digits: 0, zero: true, span: 100, series: [{ key: "solar", label: "Solar", color: "--c5" }] },
  { id: "uv", name: "UV index", unit: "", digits: 0, zero: true, span: 2, series: [{ key: "uv", label: "UV", color: "--c4" }] },
];
const chartState = { rows: [], index: null };

function buildCharts() {
  const host = $("charts");
  host.innerHTML = CHARTS.map((spec) => `<div class="row" id="row-${spec.id}"><div class="lb" id="lb-${spec.id}"></div><div class="plot"></div></div>`).join("")
    + '<div class="axis-row" aria-hidden="true"><div></div><div class="plot" id="time-axis"></div></div>';
  const pick = (evt) => {
    const plot = host.querySelector(".row .plot"), data = state.history;
    if (!plot || !data || !data.t.length) return;
    const box = plot.getBoundingClientRect(), f = (evt.clientX - box.left) / box.width;
    if (f < 0 || f > 1) return setCursor(null);
    const { t0, t1 } = chartState, target = t0 + f * (t1 - t0), t = data.t;
    let lo = 0, hi = t.length - 1;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (t[mid] < target) lo = mid + 1; else hi = mid; }
    if (lo > 0 && Math.abs(t[lo - 1] - target) < Math.abs(t[lo] - target)) lo -= 1;
    setCursor(Math.abs(t[lo] - target) > data.step * 3 ? null : lo);
  };
  host.addEventListener("pointermove", pick);
  host.addEventListener("pointerdown", pick);
  host.addEventListener("pointerleave", () => setCursor(null));
}

function seriesValues(spec, data) {
  return spec.series.map((d) => ({ ...d, vals: d.kind === "cum" ? cumulative(data.series[d.key]) : data.series[d.key] }));
}
function latestIndex(vals) {
  for (let i = vals.length - 1; i >= 0; i--) if (vals[i] !== null) return i;
  return -1;
}
// The row labels: the main value in bold, the others below it, at the cursor or else the newest reading.
function labelRows() {
  const data = state.history;
  for (const row of chartState.rows) {
    const { spec, series } = row;
    const fmt = (d, v) => (v === null || v === undefined ? "--" : spec.fmt ? spec.fmt(v) : `${v.toFixed(d.digits ?? spec.digits ?? 1)}${d.unit ?? spec.unit}`);
    const at = (d) => (chartState.index === null ? d.vals[latestIndex(d.vals)] : d.vals[chartState.index]);
    const [main, ...rest] = series;
    let html = `<span>${spec.name}</span><b>${fmt(main, at(main))}</b>`;
    html += rest.map((d) => `<span><i style="background:var(${d.color})"></i>${d.label} ${fmt(d, at(d))}</span>`).join("");
    if (spec.band && chartState.index !== null && data.series[spec.band[0]]?.[chartState.index] !== null && data.series[spec.band[0]]?.[chartState.index] !== undefined) {
      html += `<span>Range ${data.series[spec.band[0]][chartState.index].toFixed(1)}–${data.series[spec.band[1]][chartState.index].toFixed(1)}</span>`;
    }
    $(`lb-${spec.id}`).innerHTML = html;
  }
  const t = data && chartState.index !== null ? data.t[chartState.index] : null;
  $("cursor-note").textContent = t === null ? "Point at the charts to read any time." : `Cursor: ${fmtFull(t, data.resolution)}.`;
}
function setCursor(index) {
  if (index === chartState.index) return;
  chartState.index = index;
  for (const row of chartState.rows) {
    if (!row.cross) continue;
    if (index === null) row.cross.setAttribute("visibility", "hidden");
    else { const x = row.x(state.history.t[index]); row.cross.setAttribute("x1", x); row.cross.setAttribute("x2", x); row.cross.setAttribute("visibility", "visible"); }
  }
  labelRows();
}

function drawRow(host, data, spec, t0, t1) {
  const plot = host.querySelector(".plot");
  const W = Math.max(120, Math.round(plot.clientWidth || 400)), H = Math.max(30, Math.round(plot.clientHeight || 60));
  const pad = { t: 5, b: 4 };
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": spec.name });
  plot.querySelector("svg")?.remove();
  plot.appendChild(svg);
  const t = data.t, s = data.series, series = seriesValues(spec, data);
  const row = { spec, series, cross: null, x: (v) => ((v - t0) / (t1 - t0)) * W };
  const keys = series.filter((d) => !d.own).map((d) => d.vals);
  const hasBand = spec.band && s[spec.band[0]]?.some((v) => v !== null);
  if (hasBand) keys.push(s[spec.band[0]], s[spec.band[1]]);
  let lo = Infinity, hi = -Infinity;
  for (const arr of keys) for (const v of arr) if (v !== null) { if (v < lo) lo = v; if (v > hi) hi = v; }
  for (const tk of timeTicks(t0, t1)) svg.appendChild(el("line", { class: "grid", x1: row.x(tk.t), x2: row.x(tk.t), y1: 0, y2: H }));
  if (!isFinite(lo)) {
    svg.appendChild(el("text", { x: W / 2, y: H / 2 + 4, class: "empty" }, "No data in this range"));
    return row;
  }
  if (spec.fixed) { lo = spec.min; hi = spec.max; }
  if (spec.zero) lo = Math.min(0, lo);
  if (spec.span && hi - lo < spec.span) { if (spec.zero && lo === 0) hi = spec.span; else { const mid = (hi + lo) / 2; lo = mid - spec.span / 2; hi = mid + spec.span / 2; } }
  if (hi - lo < 1e-9) { lo -= 1; hi += 1; }
  const yOf = (a, b) => (v) => pad.t + (1 - (v - a) / (b - a)) * (H - pad.t - pad.b);
  const y = yOf(lo, hi), x = row.x;
  // Series on their own scale: 0 to their own maximum (at least own.span).
  const own = new Map();
  for (const d of series) {
    if (!d.own) continue;
    let top = 0;
    for (const v of d.vals) if (v !== null && v > top) top = v;
    top = Math.max(top, d.own.span || 1e-9);
    own.set(d, { hi: top, y: yOf(0, top) });
  }
  svg.appendChild(el("line", { class: "grid", x1: 0, x2: W, y1: y((lo + hi) / 2), y2: y((lo + hi) / 2) }));
  const gap = data.step * 2.5;
  const line = (vals, y) => {
    let d = "", run = 0;
    for (let i = 0; i < t.length; i++) {
      if (vals[i] === null || (run && t[i] - t[i - 1] > gap)) run = 0;
      if (vals[i] === null) continue;
      d += `${run ? "L" : "M"}${x(t[i]).toFixed(1)} ${y(vals[i]).toFixed(1)}`;
      run += 1;
    }
    return d;
  };
  if (hasBand) {
    const blo = s[spec.band[0]], bhi = s[spec.band[1]];
    let d = "", run = [];
    const flush = () => {
      if (run.length) d += "M" + run.map((i) => `${x(t[i]).toFixed(1)} ${y(bhi[i]).toFixed(1)}`).join("L") + "L" + run.slice().reverse().map((i) => `${x(t[i]).toFixed(1)} ${y(blo[i]).toFixed(1)}`).join("L") + "Z";
      run = [];
    };
    for (let i = 0; i < t.length; i++) {
      if (blo[i] === null || bhi[i] === null || (run.length && t[i] - t[i - 1] > gap)) flush();
      if (blo[i] !== null && bhi[i] !== null) run.push(i);
    }
    flush();
    svg.appendChild(el("path", { d, fill: "var(--band)", stroke: "none" }));
  }
  const barW = Math.max(1, Math.min(8, (data.step / (t1 - t0)) * W * 0.9));
  for (const d of series.slice().reverse()) {
    const y = own.get(d)?.y ?? yOf(lo, hi);
    if (d.kind === "bars") {
      let path = "";
      for (let i = 0; i < t.length; i++) {
        const v = d.vals[i];
        if (v !== null && v > 0) path += `M${(x(t[i]) - barW / 2).toFixed(1)} ${y(0).toFixed(1)}V${y(v).toFixed(1)}h${barW.toFixed(1)}V${y(0).toFixed(1)}Z`;
      }
      svg.appendChild(el("path", { d: path, fill: `var(${d.color})` }));
    } else if (d.kind === "dots") {
      let path = "";
      const stride = Math.max(1, Math.floor(t.length / 900));
      for (let i = 0; i < t.length; i += stride) if (d.vals[i] !== null) path += `M${x(t[i]).toFixed(1)} ${y(d.vals[i]).toFixed(1)}h0.01`;
      svg.appendChild(el("path", { d: path, stroke: `var(${d.color})`, "stroke-width": 2.6, "stroke-linecap": "round", fill: "none" }));
    } else {
      svg.appendChild(el("path", { d: line(d.vals, y), fill: "none", stroke: `var(${d.color})`, "stroke-width": 1.5, "stroke-linejoin": "round", "stroke-linecap": "round" }));
    }
  }
  // The row's scale, small, at its top and bottom edges.
  const yl = (v) => (spec.yfmt ? spec.yfmt(v) : `${+v.toFixed(spec.digits ?? 1)}`);
  svg.appendChild(el("text", { class: "yl", x: 3, y: 11 }, yl(hi)));
  svg.appendChild(el("text", { class: "yl", x: 3, y: H - 3 }, yl(lo)));
  for (const [d, o] of own) {
    const ylo = (v) => `${+v.toFixed(d.digits ?? spec.digits ?? 1)}`;
    svg.appendChild(el("text", { class: "yl yr", x: W - 3, y: 11, style: `fill:var(${d.color})` }, ylo(o.hi)));
    svg.appendChild(el("text", { class: "yl yr", x: W - 3, y: H - 3, style: `fill:var(${d.color})` }, ylo(0)));
  }
  row.cross = el("line", { class: "cross", y1: 0, y2: H, visibility: "hidden" });
  svg.appendChild(row.cross);
  return row;
}

function renderCharts() {
  const data = state.history;
  if (!data) return;
  const t = data.t;
  const t0 = data.start, t1 = Math.max((t.length ? t[t.length - 1] : t0) + data.step, t0 + 1);
  chartState.t0 = t0; chartState.t1 = t1;
  if (chartState.index !== null && chartState.index >= t.length) chartState.index = null;
  chartState.rows = CHARTS.map((spec) => drawRow($(`row-${spec.id}`), data, spec, t0, t1));
  $("time-axis").innerHTML = timeTicks(t0, t1).map((tk) => ({ ...tk, at: ((tk.t - t0) / (t1 - t0)) * 100 })).filter((tk) => tk.at > 4 && tk.at < 96)
    .map((tk) => `<span style="left:${tk.at.toFixed(2)}%">${tk.label}</span>`).join("");
  const keep = chartState.index;
  chartState.index = undefined;
  setCursor(keep);
}

// ---------------------------------------------------------------- history
function buildRanges() {
  // Buttons on wide screens, a drop-down list on phones; both set the same range.
  $("ranges").innerHTML = RANGES.map((r) => `<button type="button" data-range="${r}">${RANGE_LABEL[r]}</button>`).join("");
  $("range-select").innerHTML = RANGES.map((r) => `<option value="${r}">${RANGE_LABEL[r]}</option>`).join("");
  const choose = (r) => {
    state.range = r;
    store.set("range", state.range);
    syncRange();
    if (state.range !== "custom") loadHistory(); else if (state.from) loadHistory();
  };
  $("ranges").addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (b) choose(b.dataset.range);
  });
  $("range-select").addEventListener("change", () => choose($("range-select").value));
}
function rangeParams() {
  const p = { range: state.range };
  if (state.range === "custom") { p.start = state.from; if (state.to) p.end = state.to; }
  return p;
}
function syncRange() {
  for (const b of document.querySelectorAll("#ranges button")) b.setAttribute("aria-pressed", String(b.dataset.range === state.range));
  $("range-select").value = state.range;
  $("hist-title").textContent = RANGE_TITLE[state.range];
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
    if (first) chartState.index = null;
    renderCharts();
  } catch (e) {
    if (key !== q(rangeParams())) return;
    state.historyFailed = true;
    if (first) loadingDone("history", e);
    else $("res-note").textContent = e.message;
  }
}

// ---------------------------------------------------------------- records and daily table
// The unit sits in the row name, so the four value columns fit on a phone. Rows run temperature, wind,
// rain ("rain_total" marks where the period's rain total goes), pressure, UV.
const RECORD_ROWS = [
  ["hottest", "Hottest", (v) => `${num(v)}°`, true], ["coldest", "Coldest", (v) => `${num(v)}°`, true],
  ["strongest_gust", "Strongest gust, mph", (v) => num(v), true], ["wettest_day", "Wettest day, in", (v) => num(v, 2), false], "rain_total",
  ["highest_pressure", "High pressure, inHg", (v) => num(v, 2), false], ["lowest_pressure", "Low pressure, inHg", (v) => num(v, 2), false],
  ["highest_uv", "Highest UV", (v) => num(v, 0), false],
];
// [scope, heading, short heading for phones]
const SCOPES = [["week", "This week", "Week"], ["month", "This month", "Month"], ["year", "This year", "Year"], ["all", "All time", "All time"]];
const dayLabel = (iso) => fmtDate(Date.parse(`${iso}T12:00:00Z`) / 1000, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
const monthLabel = (ym) => fmtDate(Date.parse(`${ym}-15T12:00:00Z`) / 1000, { month: "long", year: "numeric", timeZone: "UTC" });
// When a record was set, short: "Dec 10, 3 PM" this year, "Jan 16, 2025, 3 AM" before it.
function whenLabel(e, withTime) {
  return whenText(e, withTime).replace(/ /g, "\u00a0").replace(/,\u00a0/g, ", ");  // wrap only after a comma
}
function whenText(e, withTime) {
  const thisYear = e.day.slice(0, 4) === fmtDate(Date.now() / 1000, { year: "numeric" });
  if (withTime && e.at) return fmtDate(e.at, { month: "short", day: "numeric", ...(thisYear ? {} : { year: "numeric" }), hour: "numeric" });
  return fmtDate(Date.parse(`${e.day}T12:00:00Z`) / 1000, { month: "short", day: "numeric", ...(thisYear ? {} : { year: "numeric" }), timeZone: "UTC" });
}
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
  // One table: a row per record, a column per period, with the date under each value.
  const head = `<thead><tr><th><span class="sr">Record</span></th>${SCOPES.map(([, label, short]) => `<th><span class="long">${label}</span><span class="short">${short}</span></th>`).join("")}</tr></thead>`;
  const rain = `<tr><td>Rain total, in</td>${SCOPES.map(([scope]) => `<td>${num(rec[scope].rain_total, 2)}<small>${rec[scope].days} days</small></td>`).join("")}</tr>`;
  const rows = RECORD_ROWS.map((row) => {
    if (row === "rain_total") return rain;
    const [key, name, f, withTime] = row;
    return `<tr><td>${name}</td>${SCOPES.map(([scope]) => {
      const e = rec[scope][key];
      return e ? `<td>${f(e.value)}<small>${whenLabel(e, withTime)}</small></td>` : "<td>--</td>";
    }).join("")}</tr>`;
  }).join("");
  $("records").innerHTML = `<caption class="sr">Records for this week, this month, this year and all time</caption>${head}<tbody>${rows}</tbody>`;
  await loadDaily($("month").value || undefined);
}
// The daily summary: every day of the month and every column, on all screen sizes.
async function loadDaily(month) {
  const d = await api(`/api/daily?${q(month ? { month } : {})}`);
  const sel = $("month");
  sel.innerHTML = d.months.map((m) => `<option value="${m}"${m === d.month ? " selected" : ""}>${monthLabel(m)}</option>`).join("");
  const short = (iso) => fmtDate(Date.parse(`${iso}T12:00:00Z`) / 1000, { month: "short", day: "numeric", timeZone: "UTC" });
  const rows = d.days.slice().reverse().map((r) =>
    `<tr><td>${short(r.day)}</td><td>${num(r.high)}</td><td>${num(r.low)}</td><td class="opt">${num(r.avg)}</td><td>${num(r.gust)}</td>`
    + `<td class="opt">${num(r.wind_avg)}</td><td>${num(r.rain, 2)}</td><td class="opt">${num(r.baro_lo, 2)}–${num(r.baro_hi, 2)}</td><td class="opt">${num(r.uv_max, 0)}</td></tr>`).join("");
  $("daily").innerHTML = `<caption class="sr">Daily summary for ${monthLabel(d.month)}</caption><thead><tr><th>Day</th><th>High °F</th><th>Low °F</th><th class="opt">Avg °F</th>`
    + `<th>Gust mph</th><th class="opt">Wind mph</th><th>Rain in</th><th class="opt">Baro inHg</th><th class="opt">UV</th></tr></thead><tbody>${rows}</tbody>`;
}
$("month").addEventListener("change", () => loadDaily($("month").value));

// ---------------------------------------------------------------- stations and refresh
async function loadStations() {
  const list = await api("/api/stations");
  const sel = $("station");
  sel.innerHTML = list.map((s) => `<option value="${esc(s.id)}">${esc(s.name === s.id ? s.id : `${s.name} (${s.id})`)}</option>`).join("");
  $("picker-wrap").hidden = list.length < 2;
  $("title").classList.toggle("sr", list.length >= 2);  // the picker names the station, so the heading is kept for screen readers only
  const saved = store.get("station", "");
  state.station = list.some((s) => s.id === saved) ? saved : list[0]?.id ?? null;
  if (state.station) sel.value = state.station;
  return list;
}
$("station").addEventListener("change", () => {
  state.station = $("station").value;
  store.set("station", state.station);
  state.history = null;
  fitHeader();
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

/* The first load asks for the settings, the station list and the saved station's current
   conditions at the same time, rather than one after another. */
let prefetch = null;
function takePrefetch(sid) {
  const p = prefetch && prefetch.sid === sid ? prefetch.promise : null;
  prefetch = null;
  return p;
}

async function start() {
  const view = ["now", "history", "records"].includes(store.get("view", "now")) ? store.get("view", "now") : "now";
  // Show the saved view's loading message straight away, before any reply arrives.
  for (const v of document.querySelectorAll(".view")) v.hidden = v.id !== `view-${view}`;
  loadingStart(view, 0);
  const saved = store.get("station", "");
  if (saved) {
    prefetch = { sid: saved, promise: api(`/api/current?${new URLSearchParams({ station: saved })}`) };
    prefetch.promise.catch(() => { /* reported when used; an unknown station is simply not used */ });
  }
  const stations = loadStations();
  stations.catch(() => { /* reported below */ });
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
    await stations;
  } catch (e) {
    $("updated").textContent = e.message;
  }
  if (!state.station) {
    loadingDone(view);
    if ($("updated").textContent === "Loading") $("updated").textContent = "No stations yet. Waiting for the first upload.";
  }
  syncRange();
  setView(view);
  // The live reading every 5 s; the full current load (30-day ranges, rain totals) every 60 s.
  const updateCurrent = () => (Date.now() - (state.currentAt || 0) > 60000 ? loadCurrent() : loadLive());
  // A tick is skipped while the last one's requests are still out (a slow NAS or VPN), so they never pile up.
  let polling = false;
  const poll = async () => {
    if (!state.station) {  // opened before the first upload: look for a station again
      const before = $("station").options.length;
      await loadStations();
      if (state.station && !before) { fitHeader(); syncRange(); await refresh(); }
      return;
    }
    const jobs = [updateCurrent()];
    if (state.view === "history" && (state.historyFailed || (state.range !== "custom" && Date.now() - state.historyAt > 60000))) jobs.push(loadHistory());
    if (state.view === "records" && state.recordsFor !== state.station && !state.recordsBusy) jobs.push(loadRecords());  // retry after a failed load
    await Promise.allSettled(jobs);
  };
  setInterval(() => {
    if (document.hidden || polling) return;
    polling = true;
    poll().catch(() => { /* each load reports its own errors */ }).finally(() => { polling = false; });
  }, 5000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
}
start();
