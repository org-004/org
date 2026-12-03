// The dashboard: a page that signs in with GitHub through Supabase and reads the copy of
// the ledger kept there (org/store.py). It only ever selects. Every value it shows was
// written by a manager or an engineer, so it is put on the page as text and never as markup.
"use strict";

const CONFIG = window.ORG_DASH || {};
const WEEK = 7 * 86400e3;
const ROWS = 1000; // the newest rows of each table; what is older is not shown
const LOCAL = ["localhost", "127.0.0.1"].includes(location.hostname);
// A dump of the tables stands in for the database, when the page is served from this machine.
const FIXTURE = LOCAL ? new URLSearchParams(location.search).get("fixture") : null;
const TABLES = {
  org_runs: ["created_at", "run_id,spec_id,program,title,state,created_at,dispatched_at,finished_at,cost_usd,cost_cap_usd,expect_usd,expect_hours,elapsed_s,model,result"],
  org_tasks: ["spec_id", "*"],
  org_turns: ["turn", "*"],
  org_sessions: ["at", "*"],
  org_programs: ["window_start", "*"],
  org_heartbeat: ["at", "*"],
};

let sb = null; // the Supabase client, made in start()
const state = { session: null, data: null, error: null, chosen: null, readAt: null, drawn: new Map() };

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
  if (FIXTURE) return (await fetch(FIXTURE)).json();
  const out = {};
  await Promise.all(Object.entries(TABLES).map(async ([table, [order, columns]]) => {
    const { data, error } = await sb.from(table).select(columns).order(order, { ascending: false }).limit(ROWS);
    if (error) throw new Error(table + ": " + error.message);
    out[table] = data || [];
  }));
  return out;
}

async function refresh() {
  if (!FIXTURE && !state.session) return render();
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

function spendSection(c) {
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

  const names = new Map(c.programs.map((p) => [p.program, p]));
  for (const x of [...c.runs, ...c.sessions]) if (!names.has(x.program || "")) names.set(x.program || "", null);
  const rows = [...names.entries()].sort((a, b) => String((a[1] && a[1].name) || "~" + a[0]).localeCompare(String((b[1] && b[1].name) || "~" + b[0]))).map(([key, p]) => {
    const runsUsd = sum(c.runs.filter((r) => (r.program || "") === key), (r) => r.cost_usd);
    const sessionsUsd = sum(c.sessions.filter((s) => (s.program || "") === key), (s) => s.cost_usd);
    const spent = runsUsd + sessionsUsd;
    return el("tr", null,
      el("td", null, p ? p.name : key || "(no program)"),
      el("td", { class: "num" }, p ? Math.round(100 * p.usd_share) + "% · " + usd(p.share_usd) : "—"),
      el("td", null, usd(spent) + (p && p.share_usd ? " · " + (100 * spent / p.share_usd).toFixed(1) + "% of its share" : ""),
        p && p.share_usd ? el("div", { class: "meter" }, el("i", { style: "width:" + Math.min(100, 100 * spent / p.share_usd).toFixed(1) + "%" })) : null),
      el("td", { class: "num" }, usd(runsUsd)),
      el("td", { class: "num" }, usd(sessionsUsd)),
      el("td", { class: "num" }, p ? usd(Math.max(0, p.committed_usd - p.spent_usd)) : "—"),
      el("td", { class: "num" }, p ? Number(p.slot_hours).toFixed(1) + " of " + Number(p.share_slot_hours).toFixed(0) : "—"),
      el("td", { class: "num" }, p ? p.running + " · " + p.queued + " · " + p.held : "—"));
  });
  return el("section", null,
    el("h2", null, "Spend, " + day(c.start) + " – " + day(c.end)),
    tiles,
    el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Program"), el("th", { class: "num" }, "Share"), el("th", null, "Spent"),
        el("th", { class: "num" }, "Runs"), el("th", { class: "num" }, "Turns, reviews, chats"), el("th", { class: "num" }, "Committed, not yet spent"),
        el("th", { class: "num" }, "Slot-hours"), el("th", { class: "num" }, "Running · queued · held"))),
      el("tbody", null, rows)));
}

// Each program's measure as its plan states it (the "Measure:" line of programs/<p>/program.md),
// as last copied in the chosen cycle: the current cycle's is live, a past cycle's is where it ended.
function measuresSection(c) {
  const rows = [...c.programs].sort((a, b) => String(a.name || a.program).localeCompare(String(b.name || b.program)))
    .map((p) => el("tr", null, el("td", null, p.name || p.program), el("td", { class: "wide" }, p.measure || "not stated yet")));
  return el("section", null,
    el("h2", null, "Measures, " + day(c.start) + " – " + day(c.end)),
    rows.length ? el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Program"), el("th", null, "Measure, as its plan states it"))),
      el("tbody", null, rows))
      : el("p", { class: "muted" }, "No program was recorded in this cycle."));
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

function graphText(tasks) {
  const lines = ["flowchart LR"];
  const ids = new Set(tasks.map((t) => t.spec_id));
  const extra = new Set();
  for (const t of tasks) {
    const open = CLASSES[t.status] === "planned" ? ['("', '")'] : ['["', '"]'];
    const cost = t.spent_usd != null ? " · " + usd(t.spent_usd) : t.expect_usd ? " · forecast " + usd(t.expect_usd) : "";
    lines.push("  " + nodeId(t.spec_id) + open[0] + label(number(t.spec_id) + " " + clip(t.title, 60)) + "<br/>" + label(t.status) + cost + open[1] + ":::" + (CLASSES[t.status] || "planned"));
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

function graphsSection(c, data) {
  const cycleOf = new Map(c.all.flatMap((x) => x.runs.map((r) => [r.run_id, x.i])));
  const inCycle = (t) => {
    const found = (t.runs || []).map((id) => cycleOf.get(id)).filter((i) => i != null);
    return found.length ? found.includes(c.i) : c.current; // a task with no run yet is the current cycle's
  };
  const keys = new Map();
  for (const p of data.org_programs) if (!keys.has(p.program)) keys.set(p.program, p); // newest first: the newest name
  for (const t of data.org_tasks) if (!keys.has(t.program)) keys.set(t.program, null);
  const parts = [];
  for (const [key, p] of [...keys.entries()].sort((a, b) => String((a[1] && a[1].name) || a[0]).localeCompare(String((b[1] && b[1].name) || b[0])))) {
    const tasks = data.org_tasks.filter((t) => t.program === key && inCycle(t)).sort((a, b) => String(a.spec_id).localeCompare(String(b.spec_id)));
    const counts = {};
    for (const t of tasks) counts[t.status] = (counts[t.status] || 0) + 1;
    parts.push(el("h3", null, (p && p.name) || key || "(no program)"));
    if (!tasks.length) { parts.push(el("p", { class: "muted" }, "No task of this program in this cycle.")); continue; }
    parts.push(el("div", null, tasks.length + " task(s): " + Object.entries(counts).map(([s, n]) => n + " " + s).join(", ") + "."));
    const box = el("div", { class: "graph" });
    parts.push(box);
    draw(box, graphText(tasks));
    parts.push(el("table", null,
      el("thead", null, el("tr", null, el("th", null, "Task"), el("th", null, "Status"), el("th", null, "Needs"), el("th", { class: "num" }, "Forecast"), el("th", { class: "num" }, "Took"), el("th", null, "Result"))),
      el("tbody", null, tasks.map((t) => el("tr", null,
        el("td", { class: "wide" }, number(t.spec_id) + " " + t.title),
        el("td", null, el("span", { class: "state " + (CLASSES[t.status] ? t.status : "") }, t.status)),
        el("td", null, (t.needs || []).map(number).join(", ") || "—"),
        el("td", { class: "num" }, usd(t.expect_usd) + " · " + hours(t.expect_hours)),
        el("td", { class: "num" }, t.spent_usd == null ? "—" : usd(t.spent_usd) + " · " + hours(t.hours)),
        el("td", { class: "wide" }, t.result || "—"))))));
  }
  return el("section", null, el("h2", null, "Task graphs"),
    el("div", { class: "muted" }, "An arrow runs from a task to each task that needs its result. A dashed outline is a task planned and not yet approved."), parts);
}

function runsSection(c) {
  if (!c.runs.length) return el("section", null, el("h2", null, "Runs"), el("p", { class: "muted" }, "No run in this cycle."));
  const state_ = (s) => (s === "executing" ? "running" : s);
  return el("section", null, el("h2", null, "Runs (" + c.runs.length + ")"),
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

function turnsSection(c) {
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

// ---------------------------------------------------------------- the page

function header() {
  const beat = document.getElementById("beat"), who = document.getElementById("who");
  const b = state.data && state.data.org_heartbeat[0];
  if (b) {
    const at = Date.parse(b.at), stale = Date.now() - at > 20 * 60000;
    put(beat, el("span", { class: stale ? "warn" : null }, b.machine + " wrote " + ago(at) + (stale ? ", so what is below may be old" : "")),
      " · release " + clip(b.release, 12) + " · " + (b.loop || ""));
  } else put(beat);
  const user = state.session && state.session.user;
  const name = user && ((user.user_metadata && user.user_metadata.user_name) || user.email || "signed in");
  put(who,
    state.readAt && el("span", { class: "muted" }, "read " + new Date(state.readAt).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })),
    (state.session || FIXTURE) && el("button", { onclick: refresh }, "Refresh"),
    name && el("span", null, name),
    state.session && el("button", { onclick: () => sb.auth.signOut() }, "Sign out"));
}

function render() {
  header();
  const main = document.getElementById("main");
  if (!FIXTURE && !sb) return main.replaceChildren(el("section", { class: "signin" }, "The sign-in library did not load. Reload the page."));
  if (!FIXTURE && !state.session) {
    const go = () => sb.auth.signInWithOAuth({ provider: "github", options: { redirectTo: location.origin + location.pathname } });
    return main.replaceChildren(el("section", { class: "signin" },
      el("p", null, "The organization's runs, tasks and spend, read only."),
      el("p", null, el("button", { class: "primary", onclick: go }, "Sign in with GitHub")),
      el("p", { class: "muted" }, "Only GitHub accounts on the reader list are shown anything.")));
  }
  if (state.error) return main.replaceChildren(el("section", null, el("p", { class: "warn" }, "Could not read: " + state.error), el("button", { onclick: refresh }, "Try again")));
  if (!state.data) return main.replaceChildren(el("p", { class: "muted" }, "Reading…"));
  const data = state.data;
  if (!Object.keys(TABLES).some((t) => data[t].length)) {
    return main.replaceChildren(el("section", null, el("p", { class: "warn" },
      "The database returned no rows. Either this GitHub account is not on the reader list (public.org_readers), or nothing has been copied yet.")));
  }
  const list = cycles(data);
  const chosen = list.find((c) => c.i === state.chosen) || list.find((c) => c.current) || list[0];
  chosen.all = list;
  main.replaceChildren(cyclesSection(list, chosen), measuresSection(chosen), spendSection(chosen), graphsSection(chosen, data), runsSection(chosen), turnsSection(chosen));
}

/* The sign-in library takes a browser lock (navigator.locks) around every use of the
   session, so that two tabs do not renew it at once. Where the browser never grants one
   (a headless Chromium does not), the page would wait for ever: there, one use at a time
   within this page stands in. */
async function locksGrant() {
  if (!navigator.locks) return true; // the library has its own answer to that
  const late = new Promise((resolve) => setTimeout(() => resolve(false), 1500));
  return Promise.race([navigator.locks.request("org-dash-probe", async () => true).catch(() => false), late]);
}
let turn = Promise.resolve();
function inTurn(name, timeout, fn) {
  const mine = turn.then(() => fn());
  turn = mine.catch(() => {});
  return mine;
}

async function start() {
  if (window.mermaid) window.mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: dark() ? "dark" : "default", flowchart: { useMaxWidth: false } });
  if (FIXTURE) return refresh();
  if (!window.supabase || !CONFIG.url) return render();
  sb = window.supabase.createClient(CONFIG.url, CONFIG.key, (await locksGrant()) ? {} : { auth: { lock: inTurn } });
  sb.auth.onAuthStateChange((event, session) => {
    const was = state.session && state.session.user && state.session.user.id;
    state.session = session;
    if (!session) { state.data = null; state.print = null; state.readAt = null; return render(); }
    if (session.user.id !== was) setTimeout(refresh, 0); // not from inside the callback: the client holds a lock there
  });
  state.session = (await sb.auth.getSession()).data.session;
  await refresh();
  setInterval(() => { if (!document.hidden && state.session) refresh(); }, 60000);
}

start().catch((e) => put(document.getElementById("main"), el("section", null, el("p", { class: "warn" }, "The page could not start: " + String((e && e.message) || e)))));
