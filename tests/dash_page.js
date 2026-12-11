// Runs dashboard/app.js on a fixture in node, with a small stand-in for the browser's document, and
// prints what a visitor would see at each address asked for, as JSON (tests/test_dash_page.py).
//
//   node tests/dash_page.js <app.js> <fixture.json> <hash>...
"use strict";
const fs = require("fs");
const vm = require("vm");

class Node {
  constructor(tag) { this.tag = tag; this.kids = []; this.attrs = {}; this.className = ""; this.style = {}; this.listeners = {}; this.hidden = false; this.clientWidth = 600; }
  append(...kids) { for (const k of kids) if (Array.isArray(k)) throw new Error("an array appended: a browser would write it as text"); else this.kids.push(typeof k === "string" ? new Text(k) : k); }
  replaceChildren(...kids) { this.kids = []; this.append(...kids); }
  setAttribute(k, v) { this.attrs[k] = String(v); }
  getAttribute(k) { return k in this.attrs ? this.attrs[k] : null; }
  addEventListener(type, f) { (this.listeners[type] = this.listeners[type] || []).push(f); }
  get textContent() { return this.kids.map((k) => k.textContent).join(""); }
  set innerHTML(v) { this.kids = [new Text("[drawing]")]; }
  get classes() { return (this.className || this.attrs.class || "").split(/\s+/).filter(Boolean); }
  all(pred, out = []) { for (const k of this.kids) if (k instanceof Node) { if (pred(k)) out.push(k); k.all(pred, out); } return out; }
  querySelectorAll(sel) { const cls = sel.replace(/^\./, ""); return this.all((n) => n.classes.includes(cls)); }
  getBoundingClientRect() { return { left: 0, top: 0 }; }
}
class Text { constructor(t) { this.text = String(t); } get textContent() { return this.text; } }

const [appPath, fixturePath, ...hashes] = process.argv.slice(2);
const ids = Object.fromEntries(["beat", "who", "main", "repos"].map((id) => [id, new Node("div")]));
const listeners = {};
const location = { hostname: "example.invalid", search: "", hash: "#" + (hashes[0] || "") };
const window = { ORG_FIXTURE: JSON.parse(fs.readFileSync(fixturePath, "utf8")), innerWidth: 1200,
  matchMedia: () => ({ matches: false }), addEventListener: (t, f) => { (listeners[t] = listeners[t] || []).push(f); }, scrollTo() {} };
const document = { createElement: (t) => new Node(t), createElementNS: (ns, t) => new Node(t), getElementById: (id) => ids[id] || null, hidden: false };
const errors = [];
const context = vm.createContext({ window, document, location, console: { log() {}, error: (...a) => errors.push(a.join(" ")) },
  URLSearchParams, setTimeout, clearTimeout, setInterval: () => 0, getComputedStyle: () => ({ fontFamily: "" }), fetch: () => { throw new Error("no network"); } });
vm.runInContext(fs.readFileSync(appPath, "utf8"), context, { filename: "app.js" });

const tabs = (nav) => (nav ? nav.all((n) => n.tag === "a").map((a) => ({ label: a.kids.filter((k) => k instanceof Text).map((k) => k.text).join(""),
  href: a.attrs.href, current: a.attrs["aria-current"] === "page", paused: a.classes.includes("paused") })) : null);

function seen() {
  const main = ids.main;
  const navs = main.all((n) => n.tag === "nav");
  return {
    tabs: tabs(navs.find((n) => !n.classes.includes("subtabs"))),
    subtabs: tabs(navs.find((n) => n.classes.includes("subtabs"))),
    h2: main.all((n) => n.tag === "h2").map((n) => n.textContent),
    h3: main.all((n) => n.tag === "h3").map((n) => n.textContent),
    groups: main.all((n) => n.classes.includes("venture-row")).map((n) => n.textContent),
    notes: main.all((n) => n.classes.includes("venture-note")).map((n) => n.textContent),
    cards: main.all((n) => n.classes.includes("kcard")).map((n) => n.attrs.href),
    warnings: main.all((n) => n.classes.includes("warn")).map((n) => n.textContent),
    footer: ids.repos.all((n) => n.tag === "a").map((a) => a.attrs.href),
    footerText: ids.repos.textContent,
    text: main.textContent,
  };
}

(async () => {
  const out = {};
  await new Promise((r) => setTimeout(r, 20)); // start(): read the fixture, then render
  for (const [i, hash] of hashes.entries()) {
    if (i) { location.hash = "#" + hash; for (const f of listeners.hashchange || []) f(); }
    out[hash] = seen();
  }
  process.stdout.write(JSON.stringify({ pages: out, errors }));
})().catch((e) => { process.stdout.write(JSON.stringify({ crash: String(e && e.stack || e) })); });
