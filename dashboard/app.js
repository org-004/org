// The dashboard: a public page that reads the copy of the ledger kept in Supabase
// (org/store.py) through the dash_* views of read-policy.sql. It only ever selects. Every value it shows was
// written by a manager or an engineer, so it is put on the page as text and never as markup.
"use strict";

const CONFIG = window.ORG_DASH || {};
const WEEK = 7 * 86400e3;
const ROWS = 1000; // the newest rows of each table; what is older is not shown
const LOCAL = ["localhost", "127.0.0.1"].includes(location.hostname);
// A dump of the tables stands in for the database: a file named in the address when the page is
// served from this machine, or rows a preview build puts in the page (window.ORG_FIXTURE).
const FIXTURE = window.ORG_FIXTURE ? "inline" : LOCAL ? new URLSearchParams(location.search).get("fixture") : null;
// Each table is read through its view, dash_<name> (read-policy.sql), which holds the columns
// a visitor may see; a dump of the tables (a fixture) is keyed by the tables' own names.
const TABLES = {
  org_runs: ["created_at", "*"],
  org_tasks: ["spec_id", "*"],
  org_turns: ["turn", "*"],
  org_sessions: ["at", "*"],
  org_programs: ["window_start", "*"],
  org_heartbeat: ["at", "*"],
  org_kpis: ["program", "*"],
  org_kpi_points: ["at", "*"],
};
// Tables a database made before them may not have yet: read as empty, not as an error.
const OPTIONAL = new Set(["org_kpis", "org_kpi_points"]);

// A repository the footer links, as the programs' rows name it: owner/name on GitHub.
const REPO_RE = /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/;
const state = { tab: decodeURIComponent(location.hash.slice(1)) || "overview", data: null, error: null, chosen: null, readAt: null, drawn: new Map() };

// ---------------------------------------------------------------- small things

function el(tag, props, ...kids) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props || {})) {
    if (value == null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid); // a string becomes a text node
  return node;
}

const put = (node, ...kids) => node.replaceChildren(...kids.flat().filter((kid) => kid != null && kid !== false));
const usd = (v) => (v == null ? "—" : "$" + Number(v).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }));
const hours = (v) => (v == null ? "—" : Number(v).toFixed(1) + " h");
const when = (v) => (v ? new Date(v).toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) : "—");
const day = (ms) => new Date(ms).toLocaleDateString(undefined, { month: "short", day: "numeric" });
const sum = (rows, f) => rows.reduce((total, row) => total + (Number(f(row)) || 0), 0);
const clip = (text, n) => { text = String(text || ""); return text.length > n ? text.slice(0, n - 1) + "…" : text; };
const number = (specId) => String(specId || "").split("-")[0];

function ago(ms) {
  const minutes = Math.round((Date.now() - ms) / 60000);
  if (minutes < 2) return "just now";
  if (minutes < 120) return minutes + " min ago";
  if (minutes < 48 * 60) return Math.round(minutes / 60) + " h ago";
  return Math.round(minutes / 1440) + " days ago";
}

// ---------------------------------------------------------------- reading

async function read() {
  if (window.ORG_FIXTURE) return JSON.parse(JSON.stringify(window.ORG_FIXTURE));
  if (FIXTURE) return (await fetch(FIXTURE)).json();
  const out = {};
  await Promise.all(Object.entries(TABLES).map(async ([table, [order, columns]]) => {
    const view = "dash_" + table.slice(4);
    const address = CONFIG.url + "/rest/v1/" + view + "?select=" + columns + "&order=" + order + ".desc&limit=" + ROWS;
    const answer = await fetch(address, { headers: { apikey: CONFIG.key }, cache: "no-store" });
    if (!answer.ok) {
      if (OPTIONAL.has(table)) { out[table] = []; return; }
      throw new Error("the table of " + table.slice(4) + " answered " + answer.status); // in plain words: a visitor reads it
    }
    out[table] = await answer.json();
  }));
  return out;
}

async function refresh() {
  try {
    const data = await read();
    for (const table of Object.keys(TABLES)) data[table] = data[table] || [];
    // The heartbeat changes every minute; the rest is drawn again only when it changed,
    // so that a page being read does not jump.
    const print = JSON.stringify({ ...data, org_heartbeat: null });
    const same = !state.error && print === state.print;
    state.data = data;
    state.print = print;
    state.error = null;
    state.readAt = Date.now();
    if (same) return header();
  } catch (e) {
    state.error = String((e && e.message) || e);
  }
  render();
}

// ---------------------------------------------------------------- budget cycles

/* A cycle is seven days from the start the programs table gives for the newest one; the
   earlier ones are counted back from it in whole weeks. A run belongs to the cycle it was
   dispatched in (or made in, while it waits), a session to the one it ended in. */
function cycles(data) {
  const starts = data.org_programs.map((p) => Date.parse(p.window_start)).filter(Number.isFinite);
  const anchor = starts.length ? Math.max(...starts) : Date.UTC(2026, 11, 1, 10);
  const index = (iso) => Math.floor((Date.parse(iso) - anchor) / WEEK);
  const runs = data.org_runs.map((r) => ({ ...r, cycle: index(r.dispatched_at || r.created_at) }));
  const sessions = data.org_sessions.map((s) => ({ ...s, cycle: index(s.at) }));
  const turns = data.org_turns.map((t) => ({ ...t, cycle: index(t.started_at) }));
  runs.sort((a, b) => String(b.dispatched_at || b.created_at).localeCompare(String(a.dispatched_at || a.created_at)));
  turns.sort((a, b) => b.turn - a.turn);
  const now = Math.floor((Date.now() - anchor) / WEEK);
  const seen = [...runs, ...sessions, ...turns].map((x) => x.cycle).filter(Number.isFinite);
  const first = Math.min(0, ...seen), last = Math.max(0, now, ...seen);
  const list = [];
  for (let i = last; i >= first; i--) {
    const start = anchor + i * WEEK;
    const mine = { runs: runs.filter((r) => r.cycle === i), sessions: sessions.filter((s) => s.cycle === i), turns: turns.filter((t) => t.cycle === i) };
    const programs = data.org_programs.filter((p) => Date.parse(p.window_start) === start);
    const runsUsd = sum(mine.runs, (r) => r.cost_usd), sessionsUsd = sum(mine.sessions, (s) => s.cost_usd);
    list.push({ i, start, end: start + WEEK, current: i === now, ...mine, programs, runsUsd, sessionsUsd, total: runsUsd + sessionsUsd });
  }
  return list;
}

// ---------------------------------------------------------------- sections

function cyclesSection(list, chosen) {
  const most = Math.max(1, ...list.map((c) => c.total));
  const rows = list.map((c) => {
    const kinds = ["turn", "review", "chat"].map((k) => k + "s " + usd(sum(c.sessions.filter((s) => s.kind === k), (s) => s.cost_usd)));
    const pick = () => { state.chosen = c.i; render(); };
    return el("div", { class: "cycle", "aria-current": c.i === chosen.i ? "true" : null, onclick: pick,
                       title: "runs " + usd(c.runsUsd) + " · " + kinds.join(" · ") },
      el("button", { class: "name" }, day(c.start) + " – " + day(c.end) + (c.current ? " (now)" : "")),
      el("div", { class: "bar" },
        c.runsUsd > 0 && el("i", { class: "runs", style: "width:" + (100 * c.runsUsd / most).toFixed(2) + "%" }),
        c.sessionsUsd > 0 && el("i", { class: "sessions", style: "width:" + (100 * c.sessionsUsd / most).toFixed(2) + "%" })),
      el("div", { class: "num" }, usd(c.total), el("span", { class: "muted" }, "  " + c.runs.length + " runs")));
  });
  return el("section", null,
    el("h2", null, "Budget cycles"),
    el("div", { class: "legend" },
      el("span", null, el("i", { style: "background:var(--series-1)" }), "engineers' runs"),
      el("span", null, el("i", { style: "background:var(--series-2)" }), "manager turns, reviews and chats"),
      el("span", null, "Choose a cycle: everything below is that cycle's.")),
    el("div", { class: "cycles" }, rows));
}

function tile(label, value, note, share) {
  return el("div", { class: "tile" }, el("div", { class: "label" }, label), el("div", { class: "value" }, value),
    note && el("div", { class: "note" }, note),
    share != null && el("div", { class: "meter" }, el("i", { style: "width:" + Math.min(100, 100 * share).toFixed(1) + "%" })));
}

function spendSection(c, programs, ventures) {
  const toShare = sum(c.programs, (p) => p.share_usd);
  const slotShare = sum(c.programs, (p) => p.share_slot_hours);
  const count = (s) => c.runs.filter((r) => r.state === s).length;
  const kind = (k) => sum(c.sessions.filter((s) => s.kind === k), (s) => s.cost_usd);
  const tiles = el("div", { class: "tiles" },
    tile("Spent", usd(c.total), toShare ? Math.round(100 * c.total / toShare) + "% of " + usd(toShare) + " to share" : "no budget recorded for this cycle", toShare ? c.total / toShare : null),
    tile("Engineers' runs", usd(c.runsUsd), c.runs.length + " runs: " + count("done") + " done, " + count("partial") + " partial, " + (count("failed") + count("stopped")) + " failed or stopped"),
    tile("Manager turns and reviews", usd(kind("turn") + kind("review")), c.turns.length + " turns"),
    tile("Chats with the owner", usd(kind("chat")), "only those held on the org's own machine"),
    slotShare > 0 && tile("Slot-hours", sum(c.programs, (p) => p.slot_hours).toFixed(1), "of " + slotShare.toFixed(0), sum(c.programs, (p) => p.slot_hours) / slotShare));
  return el("section", null,
    el("h2", null, "Spend, " + day(c.start) + " – " + day(c.end)),
    tiles,
    spendTable(c, programs, ventures, null));
}

/* The cycle's spend a program a row. With ventures, the rows are grouped under a row for each
   venture with what its programs spent together; `only`, a venture, keeps its programs alone. A
   program no longer current, and work that names no program, go under "Other programs". */
function spendTable(c, programs, ventures, only) {
  const current = new Map(programs.map((p) => [p.key, p]));
  const names = new Map(c.programs.map((p) => [p.program, p]));
  for (const x of [...c.runs, ...c.sessions]) if (!names.has(x.program || "")) names.set(x.program || "", null);
  const spentOf = (key) => {
    const runsUsd = sum(c.runs.filter((r) => (r.program || "") === key), (r) => r.cost_usd);
    const sessionsUsd = sum(c.sessions.filter((s) => (s.program || "") === key), (s) => s.cost_usd);
    return { runsUsd, sessionsUsd, spent: runsUsd + sessionsUsd };
  };
  const entries = [...names.entries()].filter(([key]) => !only || only.programs.some((pr) => pr.key === key))
    .sort((a, b) => String((a[1] && a[1].name) || "~" + a[0]).localeCompare(String((b[1] && b[1].name) || "~" + b[0])));
  const row = ([key, p]) => {
    const { runsUsd, sessionsUsd, spent } = spentOf(key);
    const pr = current.get(key);
    return el("tr", null,
      el("td", null, key ? (pr ? el("a", { href: addr(pr, ventures) }, p ? p.name : key) : (p ? p.name : key)) : "(no program)", pr && pr.paused && badge("paused")),
      el("td", { class: "num" }, p ? Math.round(100 * p.usd_share) + "% · " + usd(p.share_usd) : "—"),
      el("td", null, usd(spent) + (p && p.share_usd ? " · " + (100 * spent / p.share_usd).toFixed(1) + "% of its share" : ""),
        p && p.share_usd ? el("div", { class: "meter" }, el("i", { style: "width:" + Math.min(100, 100 * spent / p.share_usd).toFixed(1) + "%" })) : null),
      el("td", { class: "num" }, usd(runsUsd)),
      el("td", { class: "num" }, usd(sessionsUsd)),
      el("td", { class: "num" }, p ? usd(Math.max(0, p.committed_usd - p.spent_usd)) : "—"),
      el("td", { class: "num" }, p ? Number(p.slot_hours).toFixed(1) + " of " + Number(p.share_slot_hours).toFixed(0) : "—"),
      el("td", { class: "num" }, p ? p.running + " · " + p.queued + " · " + p.held : "—"));
  };
  let rows = entries.map(row);
  if (ventures && !only) {
    const ventureOf = (key) => { const v = ventures.find((x) => x.programs.some((pr) => pr.key === key)); return v ? v.key : OTHER; };
    const groups = ventures.map((v) => ({ v, entries: [] }));
    if (!groups.some((g) => g.v.key === OTHER)) groups.push({ v: { key: OTHER, name: "Other programs", programs: [] }, entries: [] });
    for (const e of entries) groups.find((g) => g.v.key === ventureOf(e[0])).entries.push(e);
    rows = groups.filter((g) => g.entries.length).flatMap((g) => {
      const spent = sum(g.entries, (e) => spentOf(e[0]).spent), share = sum(g.entries, (e) => e[1] && e[1].share_usd);
      return [el("tr", { class: "venture-row" }, el("td", { colspan: 8 },
        g.v.key === OTHER ? el("b", null, g.v.name) : el("a", { href: "#" + g.v.key }, g.v.name), g.v.paused && badge("paused"),
        el("span", { class: "muted" }, "  " + usd(spent) + " spent" + (share ? " of " + usd(share) + " to share, " + (100 * spent / share).toFixed(1) + "%" : "")))),
        ...g.entries.map(row)];
    });
  }
  return el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Program"), el("th", { class: "num" }, "Share"), el("th", null, "Spent"),
        el("th", { class: "num" }, "Runs"), el("th", { class: "num" }, "Turns, reviews, chats"), el("th", { class: "num" }, "Committed, not yet spent"),
        el("th", { class: "num" }, "Slot-hours"), el("th", { class: "num" }, "Running · queued · held"))),
      el("tbody", null, rows));
}

// ---------------------------------------------------------------- KPIs

/* A program's KPIs are rows of org_kpis (org/kpi.py: from each project's kpi/kpis.json on main,
   and platform's own from the ledger): a name, a unit, which way is better, a description, and
   one or more series. Their values are rows of org_kpi_points, each a value at a commit's time
   with the commit measured. A KPI whose `computed` is "day" has one value a UTC day (platform's),
   drawn as columns. */
const DAY = 86400e3;
const SVGNS = "http://www.w3.org/2000/svg";

function svg(tag, attrs, ...kids) {
  const node = document.createElementNS(SVGNS, tag);
  for (const [key, value] of Object.entries(attrs || {})) if (value != null && value !== false) node.setAttribute(key, value);
  for (const kid of kids.flat()) if (kid != null && kid !== false) node.append(kid);
  return node;
}

function fmt(value, unit) {
  if (value == null || !Number.isFinite(Number(value))) return "—";
  const v = Number(value);
  if (unit === "$") return usd(v);
  if (/^of \d+$/.test(unit || "")) return v.toLocaleString("en-US") + " " + unit;
  if (unit === "h") return v.toFixed(1) + " h";
  if (unit === "%") return (100 * v).toLocaleString("en-US", { maximumFractionDigits: 1 }) + "%";
  return v.toLocaleString("en-US", { maximumFractionDigits: 2 }) + (unit ? " " + unit : "");
}
// A KPI of unit "%" is a share stored as a fraction (0 to 1) and shown as a percentage, its axis
// ending at 100%; one of unit "of N" is a count whose axis ends at N.
const outOf = (unit) => { if (unit === "%") return 1; const m = /^of (\d+)$/.exec(unit || ""); return m ? Number(m[1]) : null; };

function kpisOf(data, program) {
  return data.org_kpis.filter((k) => k.program === program).sort((a, b) => (a.ord || 0) - (b.ord || 0)).map((k) => {
    const series = (k.series || [{ id: "", name: k.name }]).map((s, i) => {
      const points = data.org_kpi_points.filter((p) => p.program === program && p.kpi === k.kpi && (p.series || "") === (s.id || ""))
        .map((p) => ({ t: Date.parse(p.at), value: Number(p.value), run: p.run, note: p.note, commit: sha(p.commit) }));
      return { ...s, i, points: points.filter((p) => Number.isFinite(p.t) && p.value != null).sort((a, b) => a.t - b.t) };
    });
    return { ...k, series, columns: k.computed === "day" };
  });
}

// A commit's short sha, or null for a point that is not a commit's (platform's are days).
const sha = (c) => (/^[0-9a-f]{40}$/.test(c || "") ? c.slice(0, 7) : null);

// The value a series holds at time t: its last point at or before t.
const holds = (s, t) => { let v = null; for (const p of s.points) if (p.t <= t) v = p; else break; return v; };

function niceStep(span, count) {
  const raw = span / Math.max(1, count), mag = Math.pow(10, Math.floor(Math.log10(raw)));
  return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw) || 10 * mag;
}

const TIME_STEPS = [3600e3, 2 * 3600e3, 3 * 3600e3, 6 * 3600e3, 12 * 3600e3, DAY, 2 * DAY, 7 * DAY];
function timeTicks(t0, t1, room) {
  const step = TIME_STEPS.find((s) => (t1 - t0) / s <= room) || 7 * DAY;
  const offset = new Date().getTimezoneOffset() * 60e3; // ticks on local hours and days
  const out = [];
  for (let t = Math.ceil((t0 - offset) / step) * step + offset; t <= t1; t += step) out.push(t);
  return { step, ticks: out };
}
const tickLabel = (t, step) => step >= DAY ? day(t)
  : new Date(t).getHours() === 0 ? day(t) : new Date(t).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });

function chart(k, width, band) {
  const H = 210, m = { l: 52, r: k.columns ? 12 : 96, t: 12, b: 26 };
  const W = Math.max(280, width), iw = W - m.l - m.r, ih = H - m.t - m.b;
  const all = k.series.flatMap((s) => s.points);
  const now = Date.now();
  let t0, t1;
  if (k.columns) { t0 = Math.min(...all.map((p) => p.t)); t1 = Math.max(...all.map((p) => p.t)) + DAY; }
  else { t0 = Math.min(...all.map((p) => p.t)); t1 = now; const pad = Math.max(3600e3, (t1 - t0) * 0.04); t0 -= pad; t1 += pad / 2; }
  const x = (t) => m.l + (iw * (t - t0)) / Math.max(1, t1 - t0);
  const most = outOf(k.unit) || Math.max(...all.map((p) => p.value), 0) * 1.08 || 1;
  const step = niceStep(most, 4), top = outOf(k.unit) || Math.ceil(most / step) * step;
  const y = (v) => m.t + ih - (ih * v) / top;

  const root = svg("svg", { width: W, height: H, viewBox: "0 0 " + W + " " + H, class: "chart", role: "img", "aria-label": k.name + ", over time" });
  if (band && band[1] > t0 && band[0] < t1 && !(band[0] <= t0 && band[1] >= t1)) {
    const a = x(Math.max(band[0], t0)), b = x(Math.min(band[1], t1));
    root.append(svg("rect", { x: a, y: m.t, width: Math.max(0, b - a), height: ih, class: "band" }),
      svg("text", { x: a + 4, y: m.t + 11, class: "axis-label" }, "chosen cycle"));
  }
  for (let v = 0; v <= top + 1e-9; v += k.unit === "%" ? 0.25 : outOf(k.unit) ? niceStep(top, 3) : step) {
    root.append(svg("line", { x1: m.l, x2: m.l + iw, y1: y(v), y2: y(v), class: v === 0 ? "axis" : "grid" }),
      svg("text", { x: m.l - 6, y: y(v) + 4, "text-anchor": "end", class: "axis-label" }, fmt(v, k.unit === "$" || k.unit === "%" ? k.unit : "").replace(/\.00$/, "")));
  }
  const { step: tstep, ticks } = timeTicks(t0, t1, Math.max(2, Math.floor(iw / 80)));
  for (const t of ticks) root.append(svg("text", { x: k.columns ? x(t + DAY / 2) : x(t), y: H - 8, "text-anchor": "middle", class: "axis-label" }, tickLabel(t, k.columns ? DAY : tstep)));

  const marks = svg("g");
  const ends = [];
  for (const s of k.series) {
    if (!s.points.length) continue;
    const cls = "s" + (s.i + 1);
    if (k.columns) {
      const bw = Math.min(24, (x(t0 + DAY) - x(t0)) * 0.6);
      for (const p of s.points) {
        const cx = x(p.t + DAY / 2), h = Math.max(0, y(0) - y(p.value)), r = Math.min(4, h, bw / 2);
        const x0 = cx - bw / 2, y0 = y(0);
        marks.append(svg("path", { class: "col " + cls, d: "M" + x0 + "," + y0 + "V" + (y0 - h + r) + "Q" + x0 + "," + (y0 - h) + " " + (x0 + r) + "," + (y0 - h) + "H" + (x0 + bw - r) + "Q" + (x0 + bw) + "," + (y0 - h) + " " + (x0 + bw) + "," + (y0 - h + r) + "V" + y0 + "Z" }));
      }
      continue;
    }
    const last = s.points[s.points.length - 1];
    // A dashed series is a reference, such as a floor: drawn flat across the chart at its latest
    // value, so a change of it does not read as movement of the measure. Its history is in the table.
    if (s.dashed) {
      marks.append(svg("path", { d: "M" + m.l + "," + y(last.value) + "H" + x(now), class: "line " + cls + " dashed" }));
      ends.push({ y: y(last.value), text: fmt(last.value, k.unit), at: x(now) });
      continue;
    }
    let d = "M" + x(s.points[0].t) + "," + y(s.points[0].value);
    for (const p of s.points.slice(1)) d += "H" + x(p.t) + "V" + y(p.value);
    d += "H" + x(now);
    marks.append(svg("path", { d, class: "line " + cls }));
    for (const p of s.points) marks.append(svg("circle", { cx: x(p.t), cy: y(p.value), r: 4, class: "dot " + cls }));
    ends.push({ y: y(last.value), text: fmt(last.value, k.unit), at: x(now) });
  }
  root.append(marks);
  // End labels, the latest value of each series; one that would sit on another is left to the tooltip.
  ends.sort((a, b) => a.y - b.y);
  let prev = -Infinity;
  for (const e of ends) { if (e.y - prev < 14) continue; prev = e.y; root.append(svg("text", { x: e.at + 8, y: e.y + 4, class: "end-label" }, e.text)); }

  // The hover layer: a hairline that snaps to the nearest time with a value, and one tooltip
  // that lists every series there.
  const stops = k.series.filter((s) => k.columns || !s.dashed).flatMap((s) => s.points);
  const times = [...new Set((stops.length ? stops : all).map((p) => p.t))].sort((a, b) => a - b);
  const cross = svg("line", { y1: m.t, y2: m.t + ih, class: "cross", visibility: "hidden" });
  const hit = svg("rect", { x: m.l, y: m.t, width: iw, height: ih, class: "hit" });
  root.append(cross, hit);
  const wrap = el("div", { class: "chart-wrap" }, root);
  const tip = el("div", { class: "tip", hidden: true });
  wrap.append(tip);
  const show = (t) => {
    const cx = k.columns ? x(t + DAY / 2) : x(t);
    cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.setAttribute("visibility", "visible");
    const rows = k.series.map((s) => {
      const p = k.columns ? s.points.find((q) => q.t === t) : s.dashed ? s.points[s.points.length - 1] : holds(s, t);
      const here = p && p.t === t;
      return el("div", { class: "tip-row" }, el("i", { class: "key s" + (s.i + 1) + (s.dashed ? " dashed" : "") }),
        el("b", null, p ? fmt(p.value, k.unit) : "—"), " ", el("span", { class: "muted" }, s.name),
        here && (p.commit || p.run || p.note) ? el("div", { class: "muted tip-note" }, [p.commit, p.run ? "run " + p.run : null, p.note].filter(Boolean).join(" · ")) : null);
    });
    put(tip, el("div", { class: "tip-when" }, k.columns ? day(t) : when(t)), rows);
    tip.hidden = false;
    const left = Math.min(Math.max(0, cx + 12), W - 230);
    tip.style.left = (cx + 12 + 220 > W ? Math.max(0, cx - 232) : left) + "px";
  };
  const hide = () => { tip.hidden = true; cross.setAttribute("visibility", "hidden"); };
  const nearest = (px) => times.reduce((best, t) => Math.abs((k.columns ? x(t + DAY / 2) : x(t)) - px) < Math.abs((k.columns ? x(best + DAY / 2) : x(best)) - px) ? t : best, times[0]);
  hit.addEventListener("pointermove", (e) => { const r = root.getBoundingClientRect(); show(nearest(e.clientX - r.left)); });
  hit.addEventListener("pointerleave", hide);
  let at = times.length - 1;
  root.setAttribute("tabindex", "0");
  root.addEventListener("keydown", (e) => {
    if (e.key === "ArrowLeft") at = Math.max(0, at - 1); else if (e.key === "ArrowRight") at = Math.min(times.length - 1, at + 1); else return;
    e.preventDefault(); show(times[at]);
  });
  root.addEventListener("blur", hide);
  return wrap;
}

// A chart is drawn at the width it is given, so it is drawn once its place is on the page.
function slot(draw) { const box = el("div", { class: "chart-slot" }); box.draw = draw; return box; }
const fill = (root) => root.querySelectorAll(".chart-slot").forEach((box) => box.replaceChildren(box.draw(box.clientWidth)));

function sparkline(k) {
  const s = k.series[0], W = 120, H = 30;
  if (!s || !s.points.length) return null;
  const ps = s.points, t0 = ps[0].t, t1 = k.columns ? ps[ps.length - 1].t : Date.now();
  const top = outOf(k.unit) || Math.max(...ps.map((p) => p.value)) || 1;
  const x = (t) => 2 + ((W - 8) * (t - t0)) / Math.max(1, t1 - t0), y = (v) => H - 3 - ((H - 8) * v) / top;
  let d = "M" + x(ps[0].t) + "," + y(ps[0].value);
  for (const p of ps.slice(1)) d += (k.columns ? "L" + x(p.t) + "," : "H" + x(p.t) + "V") + y(p.value);
  if (!k.columns) d += "H" + x(t1);
  const last = ps[ps.length - 1];
  return svg("svg", { width: W, height: H, class: "spark", "aria-hidden": "true" },
    svg("path", { d, class: "line s1" }), svg("circle", { cx: x(k.columns ? last.t : t1), cy: y(last.value), r: 3, class: "dot s1" }));
}

function latest(k) {
  const s = k.series[0], ps = (s && s.points) || [];
  if (!ps.length) return null;
  const last = ps[ps.length - 1];
  const first = ps[0];
  return { last, first, moved: ps.length > 1 && first.value !== last.value };
}

function kpiCard(k, band) {
  const head = el("div", { class: "kpi-head" },
    el("h3", null, k.name), el("span", { class: "chip" }, k.tier || ""),
    el("span", { class: "muted" }, k.better === "lower" ? "lower is better" : k.better === "higher" ? "higher is better" : ""));
  const has = k.series.some((s) => s.points.length);
  const lt = latest(k);
  const figure = lt && el("div", { class: "kpi-figure" },
    el("span", { class: "kpi-value" }, fmt(lt.last.value, k.unit)),
    el("span", { class: "muted" }, k.columns ? " on " + day(lt.last.t) : lt.moved ? "  from " + fmt(lt.first.value, k.unit) + (lt.first.run ? " at run " + lt.first.run : lt.first.commit ? " at " + lt.first.commit : "") + (lt.last.run ? ", now run " + lt.last.run : lt.last.commit ? ", now " + lt.last.commit : "") : lt.last.run ? "  at run " + lt.last.run : ""));
  const legend = k.series.length > 1 && el("div", { class: "legend" }, k.series.map((s) => el("span", null, el("i", { class: "key s" + (s.i + 1) + (s.dashed ? " dashed" : "") }), s.name)));
  const table = has && el("details", { class: "kpi-table" }, el("summary", { class: "muted" }, "As a table"),
    el("table", null,
      el("thead", null, el("tr", null, el("th", null, "When"), el("th", null, "Series"), el("th", { class: "num" }, "Value"), el("th", null, "Commit"), el("th", null, "Run"), el("th", null, "Note"))),
      // One series after another, each in time order, so the rows split by series.
      el("tbody", null, k.series.flatMap((s) => s.points.map((p, j) => ({ s, p, first: j === 0 && s.i > 0 }))).map(({ s, p, first }) =>
        el("tr", { class: first ? "group-start" : null }, el("td", null, k.columns ? day(p.t) : when(p.t)), el("td", null, s.name), el("td", { class: "num" }, fmt(p.value, k.unit)), el("td", { class: "mono" }, p.commit || "—"), el("td", null, p.run || "—"), el("td", null, p.note || "—"))))));
  return el("div", { class: "kpi" }, head, figure, legend,
    has ? slot((w) => chart(k, w, band)) : el("div", { class: "kpi-empty muted" }, "No value recorded yet."),
    el("p", { class: "kpi-about" }, k.description || ""), table);
}

function kpiSection(data, program, c) {
  const kpis = kpisOf(data, program);
  return el("section", null, el("h2", null, "KPIs"),
    kpis.length ? kpis.map((k) => kpiCard(k, [c.start, c.end])) : el("p", { class: "muted" }, "No KPI of this program is computed yet."));
}

// The same picture as programs/<p>/graph.md in the desk (org/board.py).
const LIGHT = ["classDef planned fill:#f6f8fa,stroke:#8c959f,stroke-dasharray: 4 3,color:#24292f", "classDef queued fill:#ddf4ff,stroke:#54aeff,color:#24292f",
  "classDef held fill:#fff8c5,stroke:#d4a72c,color:#24292f", "classDef running fill:#54aeff,stroke:#0969da,color:#ffffff",
  "classDef done fill:#dafbe1,stroke:#2da44e,color:#24292f", "classDef partial fill:#fff1e5,stroke:#bc4c00,color:#24292f",
  "classDef failed fill:#ffebe9,stroke:#cf222e,color:#24292f"];
const DARK = ["classDef planned fill:#21262d,stroke:#8b949e,stroke-dasharray: 4 3,color:#e6edf3", "classDef queued fill:#0c2d6b,stroke:#388bfd,color:#e6edf3",
  "classDef held fill:#4b2900,stroke:#bb8009,color:#e6edf3", "classDef running fill:#1f6feb,stroke:#58a6ff,color:#ffffff",
  "classDef done fill:#0f5323,stroke:#3fb950,color:#e6edf3", "classDef partial fill:#5a1e02,stroke:#db6d28,color:#e6edf3",
  "classDef failed fill:#67060c,stroke:#f85149,color:#e6edf3"];
const CLASSES = { planned: "planned", approved: "planned", queued: "queued", held: "held", running: "running", done: "done", partial: "partial", failed: "failed", stopped: "failed" };
const dark = () => window.matchMedia("(prefers-color-scheme: dark)").matches;
const label = (text) => String(text || "").replace(/\s+/g, " ").replace(/["\[\]{}<>|`#&;\\]/g, " ").trim();
const nodeId = (specId) => "t" + number(specId).replace(/\W/g, "");

// Words into at most `rows` lines of about `width` characters; what is left over ends in "…".
function wrap(text, width, rows) {
  const out = [];
  let line = "";
  for (const word of text.split(" ")) {
    if (line && (line + " " + word).length > width) { out.push(line); line = word; } else line = line ? line + " " + word : word;
  }
  if (line) out.push(line);
  return out.length > rows ? out.slice(0, rows - 1).concat(clip(out.slice(rows - 1).join(" "), width)) : out;
}

function graphText(tasks) {
  const lines = ["flowchart LR"];
  const ids = new Set(tasks.map((t) => t.spec_id));
  const extra = new Set();
  for (const t of tasks) {
    const open = CLASSES[t.status] === "planned" ? ['("', '")'] : ['["', '"]'];
    const cost = t.spent_usd != null ? " · " + usd(t.spent_usd) : t.expect_usd ? " · forecast " + usd(t.expect_usd) : "";
    lines.push("  " + nodeId(t.spec_id) + open[0] + wrap(label(number(t.spec_id) + " " + t.title), 34, 2).join("<br/>") + "<br/>" + label(t.status) + cost + open[1] + ":::" + (CLASSES[t.status] || "planned"));
  }
  for (const t of tasks) for (const dep of t.needs || []) {
    if (!ids.has(dep) && !extra.has(dep)) { extra.add(dep); lines.push("  " + nodeId(dep) + '("' + label(dep) + ', not of this program or cycle")'); }
    lines.push("  " + nodeId(dep) + " --> " + nodeId(t.spec_id));
  }
  return lines.concat((dark() ? DARK : LIGHT).map((line) => "  " + line)).join("\n");
}

let drawings = 0;
async function draw(box, text) {
  if (!window.mermaid) { box.append(el("p", { class: "muted" }, "The drawing library did not load; the table below has the same tasks.")); return; }
  try {
    if (!state.drawn.has(text)) state.drawn.set(text, (await window.mermaid.render("graph" + ++drawings, text)).svg);
    box.innerHTML = state.drawn.get(text); // Mermaid's own output, made at securityLevel "strict" from labels stripped of markup
  } catch (e) {
    box.replaceChildren(el("p", { class: "muted" }, "The graph could not be drawn (" + String((e && e.message) || e).slice(0, 200) + "); the table below has the same tasks."));
  }
}

// The tasks split into chains (joined by "needs"); a chain with any task not yet ended is active.
const ACTIVE = new Set(["planned", "approved", "queued", "held", "running"]);
function chains(tasks) {
  const ids = new Map(tasks.map((t) => [t.spec_id, t.spec_id]));
  const root = (id) => { while (ids.get(id) !== id) id = ids.get(id); return id; };
  for (const t of tasks) for (const dep of t.needs || []) if (ids.has(dep)) ids.set(root(dep), root(t.spec_id));
  const live = new Set(tasks.filter((t) => ACTIVE.has(t.status)).map((t) => root(t.spec_id)));
  return { active: tasks.filter((t) => live.has(root(t.spec_id))), ended: tasks.filter((t) => !live.has(root(t.spec_id))) };
}

function graphsSection(c, data, only) {
  const cycleOf = new Map(c.all.flatMap((x) => x.runs.map((r) => [r.run_id, x.i])));
  const inCycle = (t) => {
    const found = (t.runs || []).map((id) => cycleOf.get(id)).filter((i) => i != null);
    return found.length ? found.includes(c.i) : c.current; // a task with no run yet is the current cycle's
  };
  const keys = new Map();
  for (const p of data.org_programs) if (!keys.has(p.program)) keys.set(p.program, p); // newest first: the newest name
  for (const t of data.org_tasks) if (!keys.has(t.program)) keys.set(t.program, null);
  const parts = [];
  for (const [key, p] of [...keys.entries()].filter(([key]) => only == null || key === only).sort((a, b) => String((a[1] && a[1].name) || a[0]).localeCompare(String((b[1] && b[1].name) || b[0])))) {
    const tasks = data.org_tasks.filter((t) => t.program === key && inCycle(t)).sort((a, b) => String(a.spec_id).localeCompare(String(b.spec_id)));
    const counts = {};
    for (const t of tasks) counts[t.status] = (counts[t.status] || 0) + 1;
    if (only == null) parts.push(el("h3", null, (p && p.name) || key || "(no program)"));
    if (!tasks.length) { parts.push(el("p", { class: "muted" }, "No task of this program in this cycle.")); continue; }
    parts.push(el("div", null, tasks.length + " task(s): " + Object.entries(counts).map(([s, n]) => n + " " + s).join(", ") + "."));
    const { active, ended } = chains(tasks);
    for (const [title, group] of [["Active chains: a task queued, running, held or planned", active], ["Finished chains", ended]]) {
      if (!group.length) continue;
      const box = el("div", { class: "graph" });
      parts.push(el("h4", null, title + " (" + group.length + ")"), box);
      draw(box, graphText(group));
    }
    tasks.splice(0, tasks.length, ...active, ...ended);
    parts.push(el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Task"), el("th", null, "Status"), el("th", null, "Needs"), el("th", { class: "num" }, "Forecast"), el("th", { class: "num" }, "Took"), el("th", null, "Result"))),
      el("tbody", null, tasks.map((t) => el("tr", null,
        el("td", { class: "wide" }, number(t.spec_id) + " " + t.title),
        el("td", null, el("span", { class: "state " + (CLASSES[t.status] ? t.status : "") }, t.status)),
        el("td", null, (t.needs || []).map(number).join(", ") || "—"),
        el("td", { class: "num" }, usd(t.expect_usd) + " · " + hours(t.expect_hours)),
        el("td", { class: "num" }, t.spent_usd == null ? "—" : usd(t.spent_usd) + " · " + hours(t.hours)),
        el("td", { class: "wide" }, t.result || "—"))).map((row, j) => (j === active.length && j > 0 ? (row.className = "group-start", row) : row)))));
  }
  return el("section", null, el("h2", null, only == null ? "Task graphs" : "Task graph"),
    el("div", { class: "muted" }, "An arrow runs from a task to each task that needs its result. A dashed outline is a task planned and not yet approved."), parts);
}

function runsSection(c, only) {
  const runs = c.runs.filter((r) => only === undefined || (r.program || "") === only);
  c = { ...c, runs };
  if (!c.runs.length) return el("section", null, el("h2", null, "Runs"), el("p", { class: "muted" }, "No run in this cycle."));
  const state_ = (s) => (s === "executing" ? "running" : s);
  return el("section", null, el("h2", null, (only === "" ? "Runs with no program (" : "Runs (") + c.runs.length + ")"),
    el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Run"), el("th", null, "Program"), el("th", null, "State"), el("th", null, "Started"),
        el("th", { class: "num" }, "Spent"), el("th", { class: "num" }, "Forecast"), el("th", { class: "num" }, "Cap"), el("th", { class: "num" }, "Hours"), el("th", null, "Result"))),
      el("tbody", null, c.runs.map((r) => el("tr", null,
        el("td", null, r.run_id),
        el("td", null, r.program || "—"),
        el("td", null, el("span", { class: "state " + state_(r.state) }, r.state || "")),
        el("td", null, r.dispatched_at ? when(r.dispatched_at) : "not yet"),
        el("td", { class: "num" }, usd(r.cost_usd)),
        el("td", { class: "num" }, usd(r.expect_usd)),
        el("td", { class: "num" }, usd(r.cost_cap_usd)),
        el("td", { class: "num" }, r.elapsed_s == null ? "—" : hours(r.elapsed_s / 3600) + (r.expect_hours ? " of " + hours(r.expect_hours) : "")),
        el("td", { class: "wide" }, long(r.result, 160)))))));
}

function long(text, n) {
  text = String(text || "");
  if (!text) return "—";
  if (text.length <= n) return text;
  return el("details", null, el("summary", null, clip(text, n)), el("p", null, text));
}

function turnsSection(c, only) {
  c = { ...c, turns: c.turns.filter((t) => only === undefined || (t.program || "") === only) };
  if (!c.turns.length) return el("section", null, el("h2", null, "Manager turns"), el("p", { class: "muted" }, "No turn in this cycle."));
  return el("section", null, el("h2", null, "Manager turns (" + c.turns.length + ")"),
    el("table", null,
      el("thead", null, el("tr", null, el("th", { class: "num" }, "Turn"), el("th", null, "Program"), el("th", null, "Started"), el("th", null, "Why"),
        el("th", null, "Outcome"), el("th", { class: "num" }, "Cost"), el("th", null, "What it did"))),
      el("tbody", null, c.turns.map((t) => el("tr", null,
        el("td", { class: "num" }, String(t.turn)),
        el("td", null, t.program || "—"),
        el("td", null, when(t.started_at)),
        el("td", null, t.why || "—"),
        el("td", null, t.outcome || (t.ended_at ? "—" : "running")),
        el("td", { class: "num" }, usd(t.cost_usd)),
        el("td", { class: "wide" }, long(t.did || t.reason, 200)))))));
}

// ---------------------------------------------------------------- tabs

// The programs `org` holds as current: the list the newest heartbeat that carries one gives
// (org_heartbeat.programs, written by every pump pass), or null when none does (a database
// before that column, an old fixture). An empty list is no list.
function currentKeys(data) {
  const beat = data.org_heartbeat.find((b) => Array.isArray(b.programs) && b.programs.length);
  return beat ? beat.programs.map(String) : null;
}

// The tabs: the current programs when the heartbeat lists them, newest name first from
// org_programs. Without a list, every program any table names: org_programs, tasks or KPIs.
function programsOf(data) {
  const current = currentKeys(data);
  const out = new Map();
  for (const p of data.org_programs) if (!out.has(p.program) && (!current || current.includes(p.program))) out.set(p.program, { key: p.program, name: p.name || p.program, p });
  const named = current ? current : [...data.org_tasks, ...data.org_kpis].map((x) => x.program).filter(Boolean);
  for (const k of named) if (!out.has(k)) out.set(k, { key: k, name: k, p: null });
  // Its venture and whether it is paused, from its newest row: a database before ventures has none.
  for (const pr of out.values()) {
    pr.venture = (pr.p && typeof pr.p.venture === "string" && pr.p.venture) || "";
    pr.paused = !!pr.p && pr.p.usd_share != null && Number(pr.p.usd_share) === 0;
  }
  return [...out.values()].sort((a, b) => String(a.name).localeCompare(String(b.name)));
}

/* The ventures, the owner's division of the work above programs (the Venture column of the
   table of shares, on each program's row): null when no program has one, and the tabs are then
   the programs, as before ventures. A program with none is under "Other programs". A venture
   whose programs all have a share of 0% is paused; the active ones come first, and within a
   venture its active programs. Its repositories are those its programs' tasks name. */
const OTHER = "other-programs";
function venturesOf(programs) {
  if (!programs.some((pr) => pr.venture)) return null;
  const out = new Map();
  for (const pr of programs) {
    const key = pr.venture || OTHER;
    if (!out.has(key)) out.set(key, { key, name: pr.venture || "Other programs", programs: [] });
    out.get(key).programs.push(pr);
  }
  for (const v of out.values()) {
    v.paused = v.programs.every((pr) => pr.paused);
    v.programs.sort((a, b) => a.paused - b.paused || String(a.name).localeCompare(String(b.name)));
    v.repos = reposOf(v.programs);
  }
  return [...out.values()].sort((a, b) => a.paused - b.paused || (a.key === OTHER) - (b.key === OTHER) || a.name.localeCompare(b.name));
}

function reposOf(programs) {
  const out = [];
  for (const pr of programs) for (const r of (pr.p && Array.isArray(pr.p.repos) ? pr.p.repos : [])) if (REPO_RE.test(String(r)) && !out.includes(r)) out.push(r);
  return out;
}

// The address of a program's view: #<venture>/<program>, or #<program> when there are no ventures.
const addr = (pr, ventures) => "#" + (ventures ? (pr.venture || OTHER) + "/" : "") + pr.key;

/* What the address asks for: {} (Overview), {v} (a venture), {v, pr} (a program of a venture),
   or {pr} without ventures. An address of a program alone (#rover-cell, from before ventures),
   or of a venture the program is no longer in, opens the program in its venture. */
function route(tab, programs, ventures) {
  const find = (k) => programs.find((p) => p.key === k);
  if (!ventures) { const pr = find(tab.split("/").pop()); return pr ? { pr } : {}; }
  const [a, b] = tab.split("/");
  const v = ventures.find((x) => x.key === a);
  if (v && b) { const pr = v.programs.find((p) => p.key === b); if (pr) return { v, pr }; }
  if (v && !b) return { v };
  const pr = find(b || a);
  return pr ? { v: ventures.find((x) => x.programs.includes(pr)), pr } : v ? { v } : {};
}

const badge = (text) => el("span", { class: "badge " + text.split(" ")[0] }, text);

function tabsBar(items, label, cls) {
  return el("nav", { class: cls, "aria-label": label },
    items.map((it) => el("a", { href: it.href, class: "tab" + (it.paused ? " paused" : ""), "aria-current": it.current ? "page" : null }, it.label, it.paused && badge("paused"))));
}

function topTabs(programs, ventures, at) {
  const items = [{ href: "#overview", label: "Overview", current: !at.v && !at.pr }];
  if (ventures) for (const v of ventures) items.push({ href: "#" + v.key, label: v.name, paused: v.paused, current: at.v === v });
  else for (const pr of programs) items.push({ href: "#" + pr.key, label: pr.key, paused: pr.paused, current: at.pr === pr });
  return tabsBar(items, "Views", "tabs");
}

function kpiCards(data, programs, ventures) {
  return el("div", { class: "kcards" }, programs.map((pr) => {
    const kpis = kpisOf(data, pr.key);
    return el("a", { class: "kcard", href: addr(pr, ventures) },
      el("div", { class: "kcard-name" }, pr.key, pr.paused && badge("paused")),
      kpis.length ? kpis.map((k) => {
        const lt = latest(k);
        return el("div", { class: "kcard-row" },
          el("div", null, el("div", { class: "label" }, k.name), el("div", { class: "value" }, lt ? fmt(lt.last.value, k.unit) : "—"),
            el("div", { class: "note" }, lt ? (k.columns ? "on " + day(lt.last.t) : lt.moved ? "from " + fmt(lt.first.value, k.unit) : lt.last.run ? "run " + lt.last.run : "") : "no value yet")),
          sparkline(k));
      }) : el("div", { class: "note" }, "no KPI computed yet"));
  }));
}

// Each program's latest KPI values; with ventures and no `only`, under a heading for each venture.
function kpiOverview(data, programs, ventures, only) {
  const body = ventures && !only
    ? ventures.map((v) => el("div", { class: "kgroup" }, el("h3", null, el("a", { href: "#" + v.key }, v.name), v.paused && badge("paused")), kpiCards(data, v.programs, ventures)))
    : kpiCards(data, only ? only.programs : programs, ventures);
  return el("section", null, el("h2", null, "KPIs"), el("div", { class: "muted", style: "margin:-6px 0 10px" }, "Each program's latest values. Choose one for its graphs."), body);
}

const PAUSED_PROGRAM = "Paused: this program's share of the budget is 0%, so none of its work starts and its manager takes no turns. What it did stays here.";

// The top of a venture's page: whether it is active, what its programs spent together, and a tab for each program.
function ventureHead(c, v, at, ventures) {
  const keys = new Set(v.programs.map((pr) => pr.key));
  const rows = c.programs.filter((p) => keys.has(p.program));
  const runs = c.runs.filter((r) => keys.has(r.program)), sessions = c.sessions.filter((s) => keys.has(s.program));
  const runsUsd = sum(runs, (r) => r.cost_usd), sessionsUsd = sum(sessions, (s) => s.cost_usd), spent = runsUsd + sessionsUsd;
  const share = sum(rows, (p) => p.share_usd);
  const active = v.programs.filter((pr) => !pr.paused).length;
  const items = [{ href: "#" + v.key, label: "All its programs", current: !at.pr }, ...v.programs.map((pr) => ({ href: addr(pr, ventures), label: pr.key, paused: pr.paused, current: at.pr === pr }))];
  return el("section", { class: "venture-head" + (v.paused ? " is-paused" : "") },
    el("h2", { class: "venture-title" }, v.name, " ", badge(v.paused ? "paused" : "active")),
    el("p", { class: v.paused ? "venture-note paused" : "venture-note" }, v.paused
      ? "Paused: every program of this venture has a share of 0%, so none of its work starts and its managers take no turns. What it did stays here."
      : v.key === OTHER ? "Programs the table of shares puts in no venture." : "Active: " + active + " of its " + v.programs.length + " programs have a share of the budget."),
    el("div", { class: "tiles" },
      tile("Spent, " + day(c.start) + " – " + day(c.end), usd(spent), share ? (100 * spent / share).toFixed(1) + "% of its " + usd(share) + " share" : "no share in this cycle", share ? spent / share : null),
      tile("Engineers' runs", usd(runsUsd), runs.length + " runs"),
      tile("Manager turns and reviews", usd(sessionsUsd), c.turns.filter((t) => keys.has(t.program)).length + " turns"),
      tile("Programs", String(v.programs.length), active + " active, " + (v.programs.length - active) + " paused")),
    tabsBar(items, "Programs of " + v.name, "tabs subtabs"));
}

function programHead(c, pr) {
  const p = c.programs.find((x) => x.program === pr.key);
  const runsUsd = sum(c.runs.filter((r) => r.program === pr.key), (r) => r.cost_usd);
  const sessionsUsd = sum(c.sessions.filter((s) => s.program === pr.key), (s) => s.cost_usd);
  const spent = runsUsd + sessionsUsd;
  return el("section", null,
    el("h2", null, pr.name + ", " + day(c.start) + " – " + day(c.end), pr.paused && " ", pr.paused && badge("paused")),
    pr.paused && el("p", { class: "venture-note paused" }, PAUSED_PROGRAM),
    el("div", { class: "tiles" },
      tile("Spent", usd(spent), p && p.share_usd ? (100 * spent / p.share_usd).toFixed(1) + "% of its " + usd(p.share_usd) + " share" : "no share recorded for this cycle", p && p.share_usd ? spent / p.share_usd : null),
      tile("Engineers' runs", usd(runsUsd), c.runs.filter((r) => r.program === pr.key).length + " runs"),
      tile("Manager turns and reviews", usd(sessionsUsd), c.turns.filter((t) => t.program === pr.key).length + " turns"),
      p && tile("Running · queued · held", p.running + " · " + p.queued + " · " + p.held, usd(Math.max(0, p.committed_usd - p.spent_usd)) + " committed, not yet spent"),
      p && tile("Slot-hours", Number(p.slot_hours).toFixed(1), "of " + Number(p.share_slot_hours).toFixed(0), p.share_slot_hours ? p.slot_hours / p.share_slot_hours : null)));
}

// ---------------------------------------------------------------- the page

function header() {
  const beat = document.getElementById("beat"), who = document.getElementById("who");
  const b = state.data && state.data.org_heartbeat[0];
  if (b) {
    const at = Date.parse(b.at), stale = Date.now() - at > 20 * 60000;
    put(beat, el("span", { class: stale ? "warn" : null }, b.machine + " wrote " + ago(at) + (stale ? ", so what is below may be old" : "")),
      " · release " + clip(b.release, 12) + " · " + (b.loop || ""));
  } else put(beat);
  put(who,
    state.readAt && el("span", { class: "muted" }, "read " + new Date(state.readAt).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })),
    el("button", { onclick: refresh }, "Refresh"));
}

// The footer's links: each venture's repositories as its programs' rows name them, none written here.
function footer(programs, ventures) {
  const box = document.getElementById("repos");
  if (!box) return;
  const link = (r) => el("a", { href: "https://github.com/" + r }, r);
  const groups = (ventures || [{ name: null, repos: reposOf(programs) }]).filter((v) => v.repos.length);
  put(box, groups.length ? ["The work itself: ", ...groups.flatMap((v, i) => [i ? "; " : "", v.name ? v.name + ": " : "", ...v.repos.flatMap((r, j) => [j ? ", " : "", link(r)])]), "."] : null);
}

function render() {
  header();
  const main = document.getElementById("main");
  if (!FIXTURE && !CONFIG.url) return main.replaceChildren(el("section", null, el("p", { class: "warn" }, "The page's settings did not load. Reload the page.")));
  if (state.error) return main.replaceChildren(el("section", null, el("p", { class: "warn" }, "Could not read the database: " + state.error), el("button", { onclick: refresh }, "Try again")));
  if (!state.data) return main.replaceChildren(el("p", { class: "muted" }, "Reading…"));
  const data = state.data;
  if (!Object.keys(TABLES).some((t) => data[t].length)) {
    return main.replaceChildren(el("section", null, el("p", { class: "warn" },
      "The database returned no rows: nothing has been copied to it yet.")));
  }
  const list = cycles(data);
  const chosen = list.find((c) => c.i === state.chosen) || list.find((c) => c.current) || list[0];
  chosen.all = list;
  const programs = programsOf(data);
  const ventures = venturesOf(programs);
  const at = route(state.tab, programs, ventures);
  footer(programs, ventures);
  const program = (pr) => [programHead(chosen, pr), kpiSection(data, pr.key, chosen), graphsSection(chosen, data, pr.key), runsSection(chosen, pr.key), turnsSection(chosen, pr.key)];
  const body = at.pr && at.v ? [ventureHead(chosen, at.v, at, ventures), ...program(at.pr)]
    : at.pr ? program(at.pr)
    : at.v ? [ventureHead(chosen, at.v, at, ventures), el("section", null, el("h2", null, "Spend of its programs, " + day(chosen.start) + " – " + day(chosen.end)), spendTable(chosen, programs, ventures, at.v)), kpiOverview(data, programs, ventures, at.v)]
    : [spendSection(chosen, programs, ventures), kpiOverview(data, programs, ventures, null), chosen.runs.some((r) => !r.program) && runsSection(chosen, "")];
  main.replaceChildren(cyclesSection(list, chosen), topTabs(programs, ventures, at), ...body.filter(Boolean));
  fill(main);
}

window.addEventListener("hashchange", () => { state.tab = decodeURIComponent(location.hash.slice(1)) || "overview"; if (state.data) render(); window.scrollTo(0, 0); });
let wide = window.innerWidth;
window.addEventListener("resize", () => { clearTimeout(window.__redraw); window.__redraw = setTimeout(() => { if (state.data && window.innerWidth !== wide) { wide = window.innerWidth; render(); } }, 200); });

async function start() {
  if (window.mermaid) window.mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: dark() ? "dark" : "default", themeVariables: { fontSize: "13px", fontFamily: getComputedStyle(document.body).fontFamily },
    flowchart: { useMaxWidth: false, nodeSpacing: 14, rankSpacing: 28, padding: 6, diagramPadding: 4 } });
  await refresh();
  if (!FIXTURE) setInterval(() => { if (!document.hidden) refresh(); }, 60000);
}

start().catch((e) => put(document.getElementById("main"), el("section", null, el("p", { class: "warn" }, "The page could not start: " + String((e && e.message) || e)))));
