// The page of the Control Center. It asks this computer, only with GET, and shows what it is told. Every text goes in as text, never as markup.
"use strict";

// ---------------------------------------------------------------- the theme, before anything is drawn
const chosen = (() => { try { return localStorage.getItem("theme"); } catch { return null; } })();
if (chosen === "light" || chosen === "dark") document.documentElement.dataset.theme = chosen;

// ---------------------------------------------------------------- making elements
const SVG = "http://www.w3.org/2000/svg";
function put(node, props, kids) {
  for (const [name, value] of Object.entries(props || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name.startsWith("on")) node.addEventListener(name.slice(2), value);
    else if (name.startsWith("--")) node.style.setProperty(name, value);
    else node.setAttribute(name, value === true ? "" : value);
  }
  node.append(...kids.flat(Infinity).filter((k) => k !== null && k !== undefined && k !== false));
  return node;
}
const h = (tag, props, ...kids) => put(document.createElement(tag), props, kids);
const s = (tag, props, ...kids) => put(document.createElementNS(SVG, tag), props, kids);
const $ = (id) => document.getElementById(id);

// a lamp: its shape says as much as its colour
const SHAPES = {
  on: ["ok", () => s("circle", { cx: 8, cy: 8, r: 5.5 })], done: ["ok", () => s("path", { d: "M1.8 8.4 4 6.2l2.7 2.7 5.4-5.5 2.2 2.2-7.6 7.7z" })],
  pause: ["warn", () => s("path", { d: "M3 2.5h3.6v11H3zM9.4 2.5H13v11H9.4z" })], late: ["warn", () => s("path", { d: "M8 1.8 15 14H1z" })],
  stop: ["bad", () => s("path", { d: "M5.2 1.5h5.6l3.7 3.7v5.6l-3.7 3.7H5.2l-3.7-3.7V5.2z" })], cross: ["bad", () => s("path", { d: "M2 4.2 4.2 2 8 5.8 11.8 2 14 4.2 10.2 8l3.8 3.8-2.2 2.2L8 10.2 4.2 14 2 11.8 5.8 8z" })],
  off: ["off", () => s("path", { d: "M2 6.4h12v3.2H2z" })], dot: ["off", () => s("circle", { cx: 8, cy: 8, r: 3.2 })], flag: ["ok", () => s("path", { d: "M8 1.2 14.8 8 8 14.8 1.2 8z" })], flagoff: ["warn", () => s("path", { d: "M8 1.2 14.8 8 8 14.8 1.2 8z" })],
};
const lamp = (shape, size = 13, pulse = false) => s("svg", { viewBox: "0 0 16 16", width: size, height: size, "aria-hidden": "true", class: `lamp-${SHAPES[shape][0]}${pulse ? " pulse" : ""}` }, SHAPES[shape][1]());
const TEXT = { ok: "ok", warn: "warn", bad: "bad", off: "muted" };
const state = (shape, words, pulse) => h("span", { class: `state ${TEXT[SHAPES[shape][0]]}` }, lamp(shape, 13, pulse), words);

// ---------------------------------------------------------------- words and numbers
const STATES = { active: ["on", "At work"], late: ["late", "No sign"], interrupted: ["pause", "Interrupted"], blocked: ["stop", "Blocked"], failed: ["cross", "No attempt left"], finished: ["done", "Finished"], abandoned: ["off", "Abandoned"] };
const LIFECYCLES = { DISCOVERED: "off", ONBOARDING: "off", REGISTERED: "dot", READY: "on", PAUSED: "pause", BLOCKED: "stop", ARCHIVED: "off" };
const OUTCOMES = { done: ["done", "Done"], failed: ["cross", "Failed"], "timed-out": ["cross", "Out of time"], "over-budget": ["cross", "Over budget"], interrupted: ["pause", "Interrupted"] };
const PROVIDERS = { claude: "Claude Code", codex: "Codex" };
const plain = new Intl.NumberFormat("en"), short = new Intl.NumberFormat("en", { notation: "compact", maximumFractionDigits: 1 });
const usd = (x) => new Intl.NumberFormat("en", { style: "currency", currency: "USD", maximumFractionDigits: x && x < 0.01 ? 4 : 2 }).format(x);
const count = (n, one, many = one + "s") => `${plain.format(n)} ${n === 1 ? one : many}`;
const unknown = (why = "It was not said") => h("span", { class: "unknown", title: why }, "unknown");
const when = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" }), clock = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
const ago = (at) => {
  const seconds = Math.round((now() - Date.parse(at)) / 1000);
  if (seconds < 45) return "just now";
  for (const [size, unit] of [[86400, "day"], [3600, "hour"], [60, "minute"]]) if (seconds >= size * 0.95) return `${count(Math.max(1, Math.round(seconds / size)), unit)} ago`;
  return "just now";
};
const time = (at, relative = true) => (at && isNaN(Date.parse(at)) ? unknown("It is no time that there is") : at ? h("time", { datetime: at, title: when.format(new Date(at)) }, relative ? ago(at) : clock.format(new Date(at))) : h("span", { class: "muted" }, "–"));
const both = (n, size, large, small) => `${Math.floor(n / size)} ${large}${n % size ? ` ${n % size} ${small}` : ""}`;
const lasted = (ms) => {
  const seconds = Math.round(ms / 1000);
  return seconds < 1 ? `${ms} ms` : seconds < 60 ? `${seconds} s` : seconds < 3600 ? both(seconds, 60, "min", "s") : both(Math.floor(seconds / 60), 60, "h", "min");
};
const hash = (x) => (x ? h("code", { title: x }, x.replace("sha256:", "").slice(0, 10)) : h("span", { class: "muted" }, "–"));
const tokensOf = (u) => (u.input_tokens === null ? null : u.input_tokens + u.output_tokens);

// a sum says what is missing in it, and an estimate that it is one
const part = (u, which) => (u[which] === null ? amount(u, "tokens") : h("span", null, plain.format(u[which]), u.tokens_unknown ? h("span", { class: "muted" }, ` + ${u.tokens_unknown} unknown`) : null));
const missing = (n) => (n ? `, ${count(n, "session")} unknown` : "");
// what stands below a sum of tokens. Nothing was observed when no session said anything
const below = (u, words) => (!u.sessions ? "no session in this period" : u.input_tokens !== null ? `${words}${missing(u.tokens_unknown)}` : u.tokens_unknown ? `nothing is known: ${count(u.tokens_unknown, "session")} did not say` : "no session has ended yet");
function amount(u, what, long = false) {
  const without = what === "tokens" ? u.tokens_unknown : u.cost_unknown, value = what === "tokens" ? tokensOf(u) : u.cost_usd;
  if (u.sessions === 0) return h("span", { class: "muted" }, "none");
  if (value === null) return without ? unknown(`${count(without, "session")} did not say`) : h("span", { class: "muted" }, "not yet");
  const text = what === "tokens" ? (long ? plain : short).format(value) : `${u.cost_quality === "estimated" ? "≈ " : ""}${usd(value)}`;
  return h("span", { title: what === "tokens" ? `${plain.format(u.input_tokens)} in, ${plain.format(u.output_tokens)} out` : u.cost_quality === "estimated" ? "An estimate of the provider, at API prices" : null }, text, without ? h("span", { class: "muted" }, ` + ${without} unknown`) : null);
}
const one = (u) => (u === null ? { sessions: 1, open: 1, tokens_unknown: 0, cost_unknown: 0, input_tokens: null, output_tokens: null, cost_usd: null, cost_quality: "unknown" }
  : { sessions: 1, open: 0, tokens_unknown: Number(u.quality === "unknown"), cost_unknown: Number(u.cost_quality === "unknown"), input_tokens: u.input_tokens, output_tokens: u.output_tokens, cost_usd: u.cost_usd, cost_quality: u.cost_quality });
const QUALITY = { observed: ["tag", "observed"], estimated: ["tag estimated", "estimated"], unknown: ["tag unknown-tag", "unknown"] };
const quality = (q) => h("span", { class: QUALITY[q][0] }, QUALITY[q][1]);

const stateOf = (r) => (r.state === "active" && r.late ? "late" : r.phase === "FAILED" && r.state !== "blocked" && !r.ended_at ? "failed" : r.state);
const lampOf = (r) => { const [shape, words] = STATES[stateOf(r)]; return state(shape, words, stateOf(r) === "active"); };
const PHASES = { READY: "Ready", CLAIMED: "Claimed", IMPLEMENTING: "Implementing", IMPLEMENTED: "Implemented", VERIFYING: "Verifying", REVIEWING: "Reviewing", BLOCKED: "Blocked", FAILED: "Failed" };
const VERDICTS = { pass: ["done", "Passed"], fail: ["cross", "Failed"], inconclusive: ["late", "No answer"], open: ["on", "Not ended"] };
const VERIFIED = { ...VERDICTS, skip: ["late", "Left something out"] };  // a verification can say that too
const SEVERITIES = { critical: ["cross", "Critical"], high: ["cross", "High"], medium: ["late", "Medium"], low: ["dot", "Low"] };
const ROLES = { implementation: "Implementation", review: "Review" };
const ISSUES = { open: ["dot", "Open"], completed: ["done", "Completed"], "not planned": ["off", "Not planned"] };
const PULLS = { draft: ["dot", "Draft"], open: ["on", "Open"], merged: ["done", "Merged"], closed: ["off", "Closed"] };
const CHECKS = { pass: "checks passed", fail: "checks failed", pending: "checks not done yet" };
const COMMIT_IS = {
  found: "a review says that something in its commit has to be settled",
  reviewed: "review recorded PASS for this commit",
  verified: "verification recorded PASS for this commit",
  failed: "verification recorded FAIL for this commit",
  unsure: "evidence may be missing or unreadable, or its relevance is unknown",
  implemented: "implementation recorded for this commit",
  observed: "commit observed without a confirmed implementation",
  another: "its commit differs from the latest recorded work",
  unknown: "the latest attempt may still be running or its work was not measured",
};
const EVIDENCE = { part: ["late", "Evidence is there, but not of all checks"], none: ["off", "No evidence was kept"], gone: ["cross", "Evidence is gone, or is not what it was"], unread: ["late", "Evidence cannot be read now"] };
const SAYS = { pass: ["done", "passed"], fail: ["cross", "failed"], inconclusive: ["late", "gave no answer"], skip: ["late", "left something out"] };
const RESULTS = { PASS: "done", FAIL: "cross", UNKNOWN: "late", SKIPPED: "late" };

// what an event says, in a sentence. Its data are words that the core knows
const TELLS = {
  "registry.registered": () => ["dot", "Project registered"], "registry.updated": (p) => ["dot", `Record updated, revision ${p.revision}`], "registry.lifecycle": (p) => [p.lifecycle === "BLOCKED" ? "stop" : "dot", `Project is ${p.lifecycle.toLowerCase()} now`],
  "onboarding.planned": () => ["dot", "Onboarding began"], "onboarding.applied": () => ["done", "Onboarding applied"], "onboarding.verified": () => ["done", "Onboarding verified"],
  "run.started": (p) => ["on", `Run began at commit ${p.base_commit.slice(0, 10)}`], "run.finished": (p) => (p.outcome === "finished" ? ["done", "Run finished"] : ["off", "Run abandoned"]),
  "phase.transition": (p) => [p.to === "BLOCKED" ? "stop" : p.to === "FAILED" ? "cross" : "dot", p.from === p.to ? p.reason[0].toUpperCase() + p.reason.slice(1) : p.to === "CLAIMED" && p.from === "READY" ? "The ticket was claimed" : `Now ${(PHASES[p.to] || p.to).toLowerCase()}: ${p.reason}`],
  "checkpoint.written": (p) => [["IMPLEMENTED", "VERIFIED", "REVIEWED"].includes(p.classification) ? "flag" : "flagoff", `Checkpoint: ${p.classification.toLowerCase()}`],
  "lease.acquired": (p) => ["dot", p.resumed ? "Went on after an interruption" : "Took the lease of the repository"], "lease.released": () => ["dot", "Let go of the lease"], "lease.expired": (p) => ["pause", `Interrupted: ${p.why}`],
  "usage.observed": (p) => ["review" in p ? SAYS[p.status][0] : OUTCOMES[p.outcome][0], ["review" in p ? `Review ${p.review} ended. Tokens ` : `Attempt ${p.attempt} ended: ${OUTCOMES[p.outcome][1].toLowerCase()}. Tokens `, amount(one(p), "tokens"), ", cost ", amount(one(p), "cost")]],
  "github.observed": (p) => p.found ? ["late", "An approval has ended"] : "commit" in p ? [PULLS[p.state][0], `Pull request #${p.number} for #${p.issue} was seen: ${p.state}${p.checks ? `, ${CHECKS[p.checks]}` : ""}`] : [ISSUES[p.state][0], `Issue #${p.number} was seen: ${p.state}`],
  "gate.decision": (p, e) => {
    const [shape, result] = SAYS[p.status];
    if (p.gate !== "review") return [shape, `${p.mode === "diagnosis" ? "Diagnosis" : "Verification"} ${p.number} ${result}: ${p.passed} of ${count(p.passed + p.failed + p.unknown + p.skipped, "criterion", "criteria")} met`];
    const high = p.critical + p.high, other = p.medium + p.low;
    if (e?.alarm == null) return [p.status === "fail" ? "cross" : "late", `Review ${p.number} ${result}. Warning status unknown. ${count(high, "critical or high finding")}, ${count(other, "smaller finding")}`];
    if (e.alarm && p.status !== "fail") return ["cross", `Review ${p.number} said that something is wrong, and ${result}: a person has to look`];
    if (p.status === "inconclusive") return [shape, `Review ${p.number} ${result}, and what is kept of it need not be all: ${count(high, "finding")} to settle, ${count(other, "smaller one")}`];
    return [shape, `Review ${p.number} ${result}: ${high} to settle before a merge, ${count(other, "smaller finding")}`];
  },
};
const told = (e) => (e.event ? TELLS[e.event.type](e.event.payload, e) : ["cross", `Event ${e.event_id} is damaged, and is not shown`]);
const KINDS = { project: ["Projects", ["registry.registered", "registry.updated", "registry.lifecycle", "onboarding.planned", "onboarding.applied", "onboarding.verified"]], run: ["Runs", ["run.started", "run.finished", "phase.transition"]], lease: ["Leases", ["lease.acquired", "lease.expired", "lease.released"]],
  checkpoint: ["Checkpoints", ["checkpoint.written"]], usage: ["Usage", ["usage.observed"]], approval: ["GitHub and approvals", ["github.observed"]], verification: ["Verifications and reviews", ["gate.decision"]] };

// ---------------------------------------------------------------- where we are: all of it is in the address
const PAGES = { overview: "Overview", tickets: "Tickets", runs: "Runs", reviews: "Reviews", projects: "Projects", journal: "Event Journal", usage: "Usage" };
const PERIODS = { "24h": "Last 24 hours", "7d": "Last 7 days", "30d": "Last 30 days", all: "All time", custom: "From … to …" };
const KEPT = ["project", "period", "from", "to"];  // what goes along to another page
let here = { page: "overview", run: null, q: {} }, known,  // the journal that is shown: undefined before there was an answer, null while there is none
  names = {}, skew = 0, cursor = 0, shown = "", turn = 0;
const now = () => Date.now() + skew;

function read() {
  const [path, query] = location.hash.replace(/^#\/?/, "").split("?"), [page, run] = path.split("/");
  return { page: PAGES[page] ? page : "overview", run: page === "runs" && run ? run : null, q: Object.fromEntries(new URLSearchParams(query || "")) };
}
function link(page, q = {}, run = null) {
  const all = { ...Object.fromEntries(KEPT.filter((k) => here.q[k]).map((k) => [k, here.q[k]])), ...q };
  const text = new URLSearchParams(Object.entries(all).filter(([, v]) => v)).toString();
  return `#/${page}${run ? `/${run}` : ""}${text ? `?${text}` : ""}`;
}
const change = (q) => { here = read(); location.hash = link(here.page, { ...here.q, before: "", skip: "", ...q }); };  // from the first page on; and the address can be newer than what is drawn

const stamp = (ms) => new Date(ms).toISOString().replace(/\.\d+Z$/, "Z");
function period() {
  const p = here.q.period || "30d", days = { "24h": 1, "7d": 7, "30d": 30 }[p];
  if (days) return { since: stamp(Math.floor(now() / 60000) * 60000 - days * 86400000) };
  const day = (text, plus) => { const at = text ? new Date(`${text}T00:00:00`) : null; if (!at || isNaN(at)) return null; at.setDate(at.getDate() + plus); return stamp(at.getTime()); };
  return p === "custom" ? { since: day(here.q.from, 0), until: day(here.q.to, 1) } : {};
}

function anew() { location.reload(); throw Object.assign(new Error("another registry is in its place"), { status: 0 }); }
// SQLite cursors can exceed Number's integer range. Keep the original digits
// for navigation. If a client cannot recover them it must not resume from a guess.
function exactCursor(key, value, context) {
  if (typeof value !== "number" || Number.isSafeInteger(value) || !["event_id", "last_event_id", "next"].includes(key)) return value;
  if (!context?.source || !/^[0-9]+$/.test(context.source)) throw new Error("Invalid Journal cursor");
  return context.source;
}
async function ask(where, q = {}) {
  const text = new URLSearchParams();
  for (const [name, value] of Object.entries(q)) for (const v of [value].flat()) if (v !== null && v !== undefined && v !== "") text.append(name, v);
  let r, doc;
  try { r = await fetch(`/api/${where}${text.size ? `?${text}` : ""}`); doc = JSON.parse(await r.text(), exactCursor); } catch { throw Object.assign(new Error("the dashboard did not answer"), { status: 0 }); }
  if (known !== undefined && doc.journal !== undefined && doc.journal !== known) anew();  // two answers of two registries never make one page
  if (!r.ok) throw Object.assign(new Error(doc.error), { status: r.status });
  skew = Date.parse(doc.now) - Date.now();
  return doc;
}

// ---------------------------------------------------------------- pieces of a page
const head = (title, words) => h("div", { class: "head" }, h("h1", { tabindex: "-1" }, title), words ? h("p", null, words) : null);
const panel = (title, words, ...kids) => h("section", { class: "panel" }, title ? h("h2", null, title) : null, words ? h("p", { class: "muted" }, words) : null, kids);
const field = (label, name, control) => h("div", null, h("label", { for: `f-${name}` }, label), control);
const pick = (label, name, options, value) => field(label, name, h("select", { id: `f-${name}`, onchange: (e) => change({ [name]: e.target.value }) }, Object.entries(options).map(([v, words]) => h("option", { value: v, selected: v === (value || "") }, words))));
function filters(...which) {
  const q = here.q, parts = {
    project: () => pick("Project", "project", { "": "All projects", ...names }, q.project),
    period: () => [pick("Period", "period", PERIODS, q.period || "30d"), q.period === "custom" ? ["from", "to"].map((n) => field(n === "from" ? "From" : "To", n, h("input", { type: "date", value: q[n], id: `f-${n}`, onchange: (e) => change({ [n]: e.target.value }) }))) : null],
    state: () => pick("State", "state", { "": "Any state", active: "At work", interrupted: "Interrupted", blocked: "Blocked", finished: "Finished", abandoned: "Abandoned" }, q.state),
    lifecycle: () => pick("State", "lifecycle", { "": "Any state", REGISTERED: "Registered", BLOCKED: "Blocked" }, q.lifecycle),
    ticket: () => field("Ticket", "ticket", h("input", { type: "text", inputmode: "numeric", maxlength: 17, size: 6, placeholder: "#", autocomplete: "off", id: "f-ticket", value: q.ticket, onchange: (e) => change({ ticket: e.target.value.replace(/\D/g, "").replace(/^0+/, "") }) })),
    any: () => pick("State", "state", { "": "Any state", active: "At work", interrupted: "Interrupted", blocked: "Blocked", finished: "Finished", abandoned: "Abandoned", none: "No run yet" }, q.state),
    verdict: () => pick("State", "verdict", { "": "Any verdict", ...Object.fromEntries(Object.entries(VERDICTS).map(([k, [, words]]) => [k, words])) }, q.verdict),
    role: () => pick("For", "role", { "": "Both", ...ROLES }, q.role),
    provider: () => pick("Provider", "provider", { "": "Any provider", ...PROVIDERS }, q.provider),
    kind: () => pick("About", "kind", { "": "Everything", ...Object.fromEntries(Object.entries(KINDS).map(([k, [words]]) => [k, words])) }, q.kind),
  };
  const set = which.map((w) => ({ period: ["period", "from", "to"], any: ["state"] }[w] || [w])).flat().filter((n) => q[n]);
  return h("form", { class: "filters", "aria-label": "Filters", onsubmit: (e) => e.preventDefault() }, which.map((w) => parts[w]()), set.length ? h("button", { type: "button", class: "button", id: "f-clear", onclick: () => change(Object.fromEntries(set.map((n) => [n, ""]))) }, "Clear") : null);
}
// [[title, how a row says it, right-aligned?]]
const table = (label, columns, rows, props = () => ({})) => h("div", { class: "scroll" }, h("table", { class: "stack", "aria-label": label }, h("thead", null, h("tr", null, columns.map(([title, , right]) => h("th", { scope: "col", class: right && "r" }, title)))),
  h("tbody", null, rows.map((row) => h("tr", props(row), columns.map(([title, cell, right]) => h("td", { class: right && "r", "data-label": title }, h("span", null, cell(row)))))))));
const empty = (title, ...kids) => h("div", { class: "empty" }, h("h2", null, title), kids);
const pagesOf = (d, page, key) => h("p", { class: "muted" }, `${plain.format(d.total)} in all. `, here.q[key] ? h("a", { href: link(page, { ...here.q, [key]: "" }) }, "The newest") : null, d.next ? [" ", h("a", { href: link(page, { ...here.q, [key]: String(d.next) }) }, "Older ones")] : null);
const damagedNote = (n, what) => (n ? h("p", { class: "bad" }, `${count(n, "project")} cannot be shown here in full: ${what} do not add up.`) : null);
// whether something still counts, as the core recorded it last, and whether what was kept of it is there
const proof = (x) => h("ul", { class: "proof" }, x.verification_missing ? h("li", null, state("late", "Verification evidence unavailable")) : null, x.counts && x.evidence === "there" ? h("li", { class: "muted" }, "Nothing newer, evidence is there") : [x.counts === null ? h("li", null, state("late", x.head_sha === null ? "A diagnosis: not recorded whether it still holds" : "Not recorded whether it counts")) : x.counts ? h("li", { class: "muted" }, "Nothing newer") : h("li", null, state("late", x.head_sha === null ? "An outdated diagnosis: something newer took its place" : "Outdated: something newer took its place")),
  x.evidence === "there" ? h("li", { class: "muted" }, "Evidence is there") : x.evidence ? h("li", null, state(...EVIDENCE[x.evidence])) : null]);
const foundOf = (r) => { const some = r.found ? Object.keys(SEVERITIES).filter((k) => r.found[k]) : []; return !r.found ? h("span", { class: "muted" }, "–") : some.length ? h("ul", { class: "proof" }, some.map((k) => h("li", null, state(SEVERITIES[k][0], `${r.found[k]} ${SEVERITIES[k][1].toLowerCase()}`)))) : h("span", { class: "muted" }, "nothing"); };
const historicalPass = (x) => x.status === "pass" && (x.counts !== true || x.evidence !== "there" || x.verification_missing === true);
function gateResult(x, words) {
  const [shape, label] = VERIFIED[x.status || "open"];
  return historicalPass(x) ? state("dot", `${words || label} (recorded)`) : state(shape, words || label);
}
const verdictOf = (r) => h("span", null, gateResult(r), r.reason ? h("span", { class: "under" }, r.reason) : null, r.alarm && r.status !== "fail" ? h("span", { class: "under bad" }, "It said that something is wrong. A person has to look.") : null);
const tookOf = (r) => (r.status === null ? h("span", { class: "muted" }, "not ended") : !r.asked ? h("span", { class: "muted" }, "nobody was asked") : r.duration_ms === null ? unknown("Nobody saw it end") : lasted(r.duration_ms));
const provenance = (r) => { const p = r.provenance; return h("details", { "data-k": `p-${r.run_id}-${r.number}` }, h("summary", null, "commit ", hash(p.head)), h("dl", { class: "facts" }, fact("Commit", hash(p.head)), fact("Began at commit", hash(p.base)), fact("Attempt", p.attempt), fact("Verification", h("span", null, `${p.verification}, `, hash(p.verification_manifest))), fact("Manifest", hash(p.manifest)),
  fact("Text of the ticket", hash(p.ticket)), fact("Approval of the ticket", hash(p.ticket_approval)), fact("Approval of the project", hash(p.project_approval)), fact("Configuration", hash(p.configuration)), fact("Policy", hash(p.policy)), fact("Skills", p.skills ? hash(p.skills) : "none"), fact("Program", hash(p.program)), fact("Its options", hash(p.arguments)), fact("Its environment", hash(p.environment)), fact("Rules", p.rules),
  fact("Model", r.usage && r.usage.model ? r.usage.model.split(",").join(", ") : unknown("The provider did not say it, or it is a name that the core does not know")))); };
const runLink = (r) => h("a", { href: link("runs", {}, r.run_id) }, `#${r.issue}`);
const projectLink = (p) => (!p.project_id ? h("span", { class: "muted" }, "a damaged project") : p.alias ? h("a", { href: link("projects", { project: p.project_id }) }, p.alias) : h("span", { class: "id muted" }, p.project_id));

function tip(node, words) {
  const show = () => { const t = $("tip"), box = node.getBoundingClientRect(); t.textContent = words; t.hidden = false; t.style.setProperty("left", `${Math.max(8, Math.min(box.left + box.width / 2 - t.offsetWidth / 2, innerWidth - t.offsetWidth - 8))}px`); t.style.setProperty("top", `${box.top - t.offsetHeight - 8 < 8 ? box.bottom + 8 : box.top - t.offsetHeight - 8}px`); };
  const hide = () => { $("tip").hidden = true; };
  for (const [name, does] of [["pointerenter", show], ["focus", show], ["click", show], ["pointerleave", hide], ["blur", hide]]) node.addEventListener(name, does);
  return node;
}

// one column for each day, also the ones on which nothing was used. Over a long time only those that there are, and it says so
function columns(days, what, sessions) {
  const value = (u) => (what === "tokens" ? tokensOf(u) : u.cost_usd), without = (u) => (what === "tokens" ? u.tokens_unknown : u.cost_unknown), words = what === "tokens" ? (v) => `${plain.format(v)} tokens` : (v) => `≈ ${usd(v)}`;
  if (!days.length) return h("p", { class: "muted" }, "No session ended in this period.");
  const by = new Map(days.map((d) => [d.day, d])), every = [], first = new Date(`${days[0].day}T12:00:00Z`), last = new Date(`${days[days.length - 1].day}T12:00:00Z`);
  const start = new Date(Math.min(first, last - 6 * 86400000));  // a week at least: one column alone says nothing
  const long = last - start > 400 * 86400000;  // it can be one clock that was wrong once: not a column for each day since then
  if (long) every.push(...days.map((d) => d.day));
  else for (const d = start; d <= last; d.setUTCDate(d.getUTCDate() + 1)) every.push(d.toISOString().slice(0, 10));
  const year = every[0].slice(0, 4) === every[every.length - 1].slice(0, 4) ? undefined : "numeric";
  const most = Math.max(0, ...days.map((d) => value(d) || 0)), name = (day) => new Intl.DateTimeFormat(undefined, { year, month: "short", day: "numeric", timeZone: "UTC" }).format(new Date(`${day}T12:00:00Z`));
  const says = (day) => { const u = by.get(day); return `${name(day)}\n${!u ? "no session" : [value(u) === null ? null : words(value(u)), without(u) ? `${count(without(u), "session")} unknown` : null, u.open ? `${u.open} not ended` : null].filter(Boolean).join("\n") || "nothing known"}`; };
  return h("div", { class: `days ${what === "tokens" ? "tokens" : "money"}` },
    h("span", { class: "most" }, most ? words(most) : "nothing known"), h("div", { class: "wide" }, h("div", null, h("div", { class: "plot" },
      every.map((day) => { const u = by.get(day), v = u && value(u); return tip(h("button", { type: "button", class: `col${v ? "" : " none"}${u && without(u) ? " missing" : ""}`, "aria-label": says(day).replaceAll("\n", ", "), "--h": v && most ? Math.max(1.5, 100 * (v / most)) : 0 }, h("i")), says(day)); })),
    h("p", { class: "ends" }, h("span", null, name(every[0])), h("span", null, name(every[every.length - 1]))))),
    long ? h("p", { class: "muted" }, "Days without a session are left out.") : null,
    days.reduce((n, d) => n + d.sessions, 0) < sessions ? h("p", { class: "muted" }, `Only the last ${count(days.length, "day")} with a session are here.`) : null,
    days.some(without) ? h("p", { class: "muted" }, "A dotted box is a session that did not say what it used.") : null,
    h("details", { "data-k": `days-${what}` }, h("summary", null, "The numbers"), table(`${what} by day`, [["Day", (d) => name(d.day)], ["Sessions", (d) => plain.format(d.sessions), true], [what === "tokens" ? "Tokens" : "Cost", (d) => amount(d, what, true), true]], [...days].reverse())));
}

// ---------------------------------------------------------------- the pages
function nobody() {
  return empty("No project is registered on this computer yet", h("p", null, "This page fills by itself when there is one. A project is registered by name, from a directory that you authorized:"), h("code", null, "bin/greenlight register --repo /path/to/the/repository --name its-name"));
}
const WAITS = { blocked: ["blocked", "It cannot go on. A person has to look, and abandon the run."], interrupted: ["interrupted", "Its process is gone. It goes on where it was, when somebody resumes it."], late: ["late", "Its process gave no sign in time. Its lease has to be reconciled."], failed: ["failed", "The attempts, or the budget, are used up. A person has to look."] };

const pages = {
  async overview() {
    const d = await ask("summary", { project: here.q.project, ...period(), tz: new Date().getTimezoneOffset() });
    const page = [head(here.q.project ? names[here.q.project] || "One project" : "Overview", "What is at work, what waits for you, and what it used."), filters("project", "period")];
    if (!d.projects.total) return [d, [head("Overview"), nobody()]];
    const runs = d.runs.state;
    page.push(d.at_work.map((r) => h("section", { class: "panel" }, h("h2", null, "At work now"), h("dl", { class: "facts" }, fact("Run", h("span", null, runLink(r), " of ", projectLink(r))), fact("State", lampOf(r)), fact("Phase", PHASES[r.phase] || r.phase), fact("Attempt", `${r.attempts} of ${r.max_attempts}`), fact("Provider", PROVIDERS[r.provider]), fact("Last sign", time(r.last_sign))))));
    if (!d.at_work.length) page.push(h("p", { class: "muted" }, "Nothing is at work now."));
    const roles = (what) => h("span", null, "implementation ", amount(d.roles.implementation, what), ", review ", amount(d.roles.review, what));
    page.push(h("dl", { class: "figures" },
      figure("Runs", plain.format(d.runs.total), Object.keys(STATES).filter((k) => runs[k]).map((k) => `${runs[k]} ${STATES[k][1].toLowerCase()}`).join(", ") || "none in this period"),
      figure("Sessions of providers", plain.format(d.usage.sessions), `${d.roles.implementation.sessions} for implementation, ${d.roles.review.sessions} for review${d.usage.open ? `, ${d.usage.open} not ended` : ""}`),
      figure("Tokens", amount({ ...d.usage, tokens_unknown: d.usage.input_tokens === null ? d.usage.tokens_unknown : 0 }, "tokens"), d.usage.input_tokens === null ? below(d.usage, "") : roles("tokens")),
      figure("Cost", amount({ ...d.usage, cost_unknown: d.usage.cost_usd === null ? d.usage.cost_unknown : 0 }, "cost"), d.usage.cost_usd === null ? "no cost is known" : [roles("cost"), h("span", { class: "under" }, "an estimate, not a bill")])));
    page.push(damagedNote(d.uncounted, "records that these sums need"));
    page.push(h("div", { class: "pair" },
      panel("Waits for somebody", null, d.attention.length ? h("ul", { class: "list" }, d.attention.map((a) => {
        if (a.what === "damaged") return h("li", null, state("cross", "Damaged"), projectLink(a), h("span", { class: "muted" }, "Its records do not add up, so nothing else is shown of it."));
        if (a.what === "project-blocked") return h("li", null, state("stop", "Project blocked"), projectLink(a), h("span", { class: "muted" }, "greenlight projects show says why."), time(a.since));
        const [key, why] = WAITS[a.what], [shape, words] = STATES[key];
        return h("li", null, state(shape, words), h("span", null, runLink(a), " of ", projectLink(a)), h("span", { class: "muted" }, why), time(a.since));
      })) : h("p", { class: "muted" }, "Nothing. No run is blocked, interrupted or late, and no project is blocked.")),
      panel("Tokens by day", "Input and output of all sessions that said what they used.", columns(d.days, "tokens", d.usage.sessions))));
    page.push(panel("Last events", null, d.recent.length ? h("ol", { class: "list" }, d.recent.slice(0, 8).map((e) => { const [shape, words] = told(e); return h("li", null, lamp(shape), h("span", null, words), h("span", { class: "muted" }, names[e.project_id] || "", e.event && e.event.ticket ? [" ", h("a", { href: link("runs", {}, e.event.run_id) }, `#${e.event.ticket.issue}`)] : null), e.event ? time(e.event.recorded_at) : null); })) : h("p", { class: "muted" }, "None in this period."), h("p", null, h("a", { href: link("journal") }, "All of them"))));
    return [d, page];
  },

  async projects() {
    const d = await ask("projects", { project: here.q.project, lifecycle: here.q.lifecycle, provider: here.q.provider });
    if (!d.projects.length && !Object.keys(names).length) return [d, [head("Projects"), nobody()]];
    const budget = (p) => Object.entries(p.budget).flatMap(([who, scopes]) => Object.entries(scopes).flatMap(([scope, all]) => Object.entries(all).map(([what, n]) => `${PROVIDERS[who]}, each ${scope}: ${what === "cents" ? usd(n / 100) : `${plain.format(n)} tokens`}`)));
    return [d, [head("Projects", "Each is kept apart: what is wrong with one stops none of the others."), filters("project", "lifecycle", "provider"),
      d.projects.length ? d.projects.map((p) => (p.damaged ? h("section", { class: "panel alarm" }, h("h2", null, p.alias || p.project_id || "A project whose id is none"), h("p", null, state("cross", "Damaged"), " Its records do not add up, so nothing else is shown of it. The other projects are not affected.")) : h("section", { class: "panel", "aria-label": p.alias },
        h("div", { class: "head" }, h("h2", null, p.alias), state(LIFECYCLES[p.lifecycle], p.lifecycle[0] + p.lifecycle.slice(1).toLowerCase()), h("p", { class: "id" }, p.repo)),
        h("dl", { class: "facts" },
          fact("Open run", p.open_run ? h("span", null, runLink(p.open_run), " ", lampOf(p.open_run)) : "none"), fact("Runs", h("a", { href: link("runs", { project: p.project_id, period: "all" }) }, count(Object.values(p.runs).reduce((a, b) => a + b, 0), "run"))), fact("Last activity", time(p.last_run_at)),
          fact("Implements", PROVIDERS[p.agents.implementer]), fact("Reviews", PROVIDERS[p.agents.reviewer]), fact("Configuration", p.configured ? (p.profile ? `${p.profile.name}@${p.profile.version}` : "applied") : "none applied"),
          fact("Onboarding", p.onboarding), fact("Last check", p.doctor === "unknown" ? "never" : h("span", null, p.doctor === "ok" ? "passed, " : "failed, ", time(p.doctor_at))),
          p.blocked_reasons ? fact("Reasons for the block", `${p.blocked_reasons}, told by greenlight projects show ${p.alias}`) : null,
          fact("Limits of a run", `${count(p.limits.max_attempts, "attempt")}, ${lasted(p.limits.task_timeout_s * 1000)} each`), fact("Budget", budget(p).length ? h("ul", null, budget(p).map((b) => h("li", null, b))) : "none set"),
          fact("Implementation, all time", both2(p.usage)), fact("Reviews, all time", both2(p.review_usage)))))) : empty("No project is like that", h("p", null, "Clear the filters to see all of them."))]];
  },

  async tickets() {
    const d = await ask("tickets", { project: here.q.project, ticket: here.q.ticket, state: here.q.state, provider: here.q.provider, ...period(), skip: here.q.skip, limit: 50 });
    const since = (x) => h("span", { class: "under" }, "seen ", time(x.seen_at), x.before ? ", and something happened since" : x.before === null ? ", and it is not known what happened since" : "");
    const commit = (x) => x.head_sha ? h("span", { class: "under" }, hash(x.head_sha)) : null;
    const pull = (t) => (t.pulls === null ? h("span", { class: "bad" }, "damaged") : !t.pulls.length ? h("span", { class: "muted" }, t.seen ? "none was seen" : "nobody looked") : h("ul", { class: "proof" }, t.pulls.map((p) => h("li", null, state(PULLS[p.state][0], `#${p.number} ${PULLS[p.state][1].toLowerCase()}`),
      h("span", { class: `under ${p.checks === "fail" ? "bad" : ""}` }, p.checks ? CHECKS[p.checks] : "checks unknown"), p.commit_is ? h("span", { class: `under ${{ another: "warn", observed: "warn", unsure: "warn", unknown: "warn", found: "bad", failed: "bad" }[p.commit_is] || ""}` }, COMMIT_IS[p.commit_is]) : null, commit(p), since(p)))));
    return [d, [head("Tickets", "Issues, their pull requests and the latest run for each ticket. A recorded PASS gives no approval to merge."), filters("project", "ticket", "any", "provider", "period"), damagedNote(d.damaged, "their records"),
      d.tickets.length ? panel(null, null, table("Tickets", [["Ticket", (t) => [h("span", { class: "ticket" }, `#${t.issue}`), h("span", { class: "under" }, projectLink(t))]], ["Issue", (t) => (t.seen ? [state(...ISSUES[t.seen.state]), since(t.seen)] : t.pulls === null ? h("span", { class: "bad" }, "damaged") : h("span", { class: "muted" }, "nobody looked"))], ["Pull request", pull],
        ["Last run", (t) => (t.runs === null ? h("span", { class: "bad" }, "damaged") : t.run ? [h("a", { href: link("runs", {}, t.run.run_id) }, STATES[stateOf(t.run)][1]), h("span", { class: "under" }, `${t.run.phase ? PHASES[t.run.phase].toLowerCase() : "no phase"}, ${count(t.runs, "run")}`)] : h("span", { class: "muted" }, "none"))],
        ["Verification", (t) => (t.verification_damaged ? h("span", { class: "bad" }, "damaged") : t.verification ? [gateResult(t.verification), commit(t.verification), proof(t.verification)] : h("span", { class: "muted" }, "none"))],
        ["Review", (t) => (t.review_damaged ? h("span", { class: "bad" }, "damaged") : t.review ? [verdictOf(t.review), h("span", { class: "under" }, `${PROVIDERS[t.review.provider]}, ${t.review.found ? count(Object.values(t.review.found).reduce((a, b) => a + b, 0), "finding") : "nothing yet"}`), commit(t.review), proof(t.review)] : h("span", { class: "muted" }, "none"))],
        ["Last change", (t) => time(t.changed_at || null)]], d.tickets, () => ({ class: "go" }))) : empty("No ticket is like that", h("p", null, "Try a longer period, or clear the filters. No command of Greenlight takes work or looks at GitHub for this page yet, so a real computer has none.")),
      h("p", { class: "muted" }, "What is said of GitHub is what was seen, and when. Nothing here asks GitHub, and nothing is decided by it."), pagesOf(d, "tickets", "skip")]];
  },

  async reviews() {
    const d = await ask("reviews", { project: here.q.project, ticket: here.q.ticket, verdict: here.q.verdict, provider: here.q.provider, ...period(), before: here.q.before });
    return [d, [head("Reviews", "What a model that did not write the work said of it. It is an opinion, and authorizes nothing."), filters("project", "ticket", "verdict", "provider", "period"), damagedNote(d.damaged, "their reviews"),
      d.reviews.length ? panel(null, null, table("Reviews", [["Ticket", (r) => [runLink(r), h("span", { class: "under" }, projectLink(r))]], ["Review", (r) => r.number, true], ["Provider", (r) => PROVIDERS[r.provider]], ["Verdict", verdictOf], ["Findings", foundOf], ["Took", tookOf, true], ["Still counts", proof], ["Depends on", provenance], ["Ended", (r) => time(r.recorded_at, false)]], d.reviews))
        : empty("No review is like that", h("p", null, "Try a longer period, or clear the filters. No real computer has a reviewer yet.")), pagesOf(d, "reviews", "before")]];
  },

  async runs() {
    if (here.run) return pages.run();
    const d = await ask("runs", { project: here.q.project, ticket: here.q.ticket, state: here.q.state, provider: here.q.provider, ...period(), before: here.q.before });
    const took = (r) => lasted((r.ended_at ? Date.parse(r.ended_at) : now()) - Date.parse(r.claimed_at));
    return [d, [head("Runs", "One run is the work on one ticket, from its claim to its end. It can take several attempts."), filters("project", "ticket", "state", "provider", "period"), damagedNote(d.damaged, "their runs"),
      d.runs.length ? panel(null, null, table("Runs", [["Ticket", (r) => runLink(r)], ["Project", (r) => projectLink(r)], ["State", (r) => [lampOf(r), r.phase && r.phase !== "BLOCKED" ? h("span", { class: "under" }, PHASES[r.phase].toLowerCase()) : null]], ["Attempts", (r) => `${r.attempts} of ${r.max_attempts}`, true], ["Provider", (r) => PROVIDERS[r.provider]], ["Began", (r) => time(r.claimed_at, false)], ["Took", took, true], ["Tokens", (r) => apart(r, "tokens"), true], ["Cost", (r) => apart(r, "cost"), true]], d.runs, () => ({ class: "go" })))
        : d.damaged ? empty("No matching runs to show", h("p", null, "Some projects could not be checked."))
        : empty("No run is like that", h("p", null, d.total ? "There are no more." : "Nothing ran in this period with these filters. No command of Greenlight takes work yet, so a real computer has none.")),
      pagesOf(d, "runs", "before")]];
  },

  async run() {
    const r = await ask(`runs/${encodeURIComponent(here.run)}`);
    if (r.damaged) return [r, [head("A run"), h("section", { class: "panel alarm" }, h("p", null, state("cross", "Damaged"), " The records of its project do not add up, so nothing else is shown of it."))]];
    if (here.q.project && here.q.project !== r.project_id) return [r, [head("A run of another project"), h("p", null, "This address has a filter for a project, and the run is not of that one. ", h("a", { href: link("runs", { project: "" }, r.run_id) }, "Look at it without the filter"))]];
    const attempts = r.sessions.length;
    return [r, [h("div", { class: "head" }, h("h1", { tabindex: "-1" }, `#${r.issue} of ${r.alias}`), lampOf(r), h("p", { class: "id" }, r.run_id)),
      phases(r),
      panel("Timeline", null, track(r)),
      h("div", { class: "pair" },
        panel("What happened", null, h("ol", { class: "story" }, [...r.events].reverse().map((e) => { const [shape, words] = told(e); return h("li", null, lamp(shape), h("span", null, words), e.event ? time(e.event.recorded_at, false) : null); })), r.events.length ? null : h("p", { class: "muted" }, "It was claimed before there was a Journal.")),
        h("div", { class: "head", "data-column": true },
          panel(`Budget of the implementation`, r.budgets.length ? "A session that does not say what it used counts for all that it was allowed." : null, r.budgets.length ? r.budgets.map(meter) : h("p", { class: "muted" }, `None is set for ${PROVIDERS[r.provider]}. A run has ${count(r.max_attempts, "attempt")} of ${lasted(r.timeout_s * 1000)}.`)),
          r.review_budgets && r.review_budgets.length ? panel("Budget of the reviews", null, r.review_budgets.map(meter)) : null,
          panel("Checkpoints", "What was observed. A checkpoint is no approval.", r.checkpoints === null ? h("p", null, state("cross", "Damaged"), " They do not add up, so the core uses none of them.") : r.checkpoints.length ? h("ul", { class: "list" }, [...r.checkpoints].reverse().map((c) => h("li", null, state(["IMPLEMENTED", "VERIFIED", "REVIEWED"].includes(c.classification) ? "flag" : "flagoff", c.classification[0] + c.classification.slice(1).toLowerCase()), h("span", { class: "muted" }, `attempt ${c.attempt}, ${c.head_sha ? `commit ${c.head_sha.slice(0, 10)}, ` : ""}${count(c.changed_files + c.untracked_files, "file")} not committed`), time(c.created_at)))) : h("p", { class: "muted" }, "None yet.")),
          panel("Of the ticket", null, h("dl", { class: "facts" }, fact("Began at commit", hash(r.base_commit)), fact("Text of the ticket", hash(r.spec_hash)), fact("Configuration", hash(r.config_hash)), fact("Criteria", r.criteria.join(", ") || "none on record"), fact("Worktree", r.worktree || "none"), fact("Last sign", time(r.last_sign)))))),
      panel("Verifications", "By commands that the configuration names, and by nobody’s opinion. Nothing goes on because of one: it only says what it found.", r.verifications === null ? h("p", null, state("cross", "Damaged"), " They do not add up, so the core uses none of them.") : r.verifications.length ? table("Verifications of the run", [["No.", (v) => v.number],
        ["Of", (v) => (v.head_sha ? h("span", null, "commit ", hash(v.head_sha)) : "work that is not committed: a diagnosis")], ["Says", (v) => (v.status ? h("span", null, gateResult(v, `It ${SAYS[v.status][1]}`), v.reason ? h("span", { class: "under" }, v.reason) : null) : state("on", "Not yet", true))],
        ["Criteria", (v) => results(Object.entries(v.criteria))], ["Checks", (v) => results(v.checks.map((c) => [c.id, c.result, c.reason]))], ["Still counts", proof], ["Ended", (v) => time(v.recorded_at, false)]], r.verifications) : h("p", { class: "muted" }, "None yet.")),
      panel("Reviews", "The opinion of a model that did not write the work. It changes no verification, and a person decides.", r.reviews === null ? h("p", null, state("cross", "Damaged"), " They do not add up, so the core uses none of them.") : r.reviews.length ? [...r.reviews].reverse().map((x) => reviewed(x, r.findings_shown)) : h("p", { class: "muted" }, "None yet.")),
      panel("Sessions of the implementation", null, attempts ? table("Sessions of the run", [["Attempt", (a) => a.number], ["Provider", (a) => PROVIDERS[a.provider]], ["Ended", (a) => (a.outcome ? state(...OUTCOMES[a.outcome]) : state("on", "Not yet", true))], ["Began", (a) => time(a.started_at, false)], ["Took", (a) => (a.duration_ms === null ? unknown("Nobody saw it end") : lasted(a.duration_ms)), true],
        ["Tokens", (a) => [amount(one(a.usage), "tokens", true), " ", a.usage && a.usage.quality !== "unknown" ? quality(a.usage.quality) : null], true], ["Cost", (a) => [amount(one(a.usage), "cost"), " ", a.usage && a.usage.cost_quality !== "unknown" ? quality(a.usage.cost_quality) : null], true], ["Model", (a) => (a.usage && a.usage.model ? a.usage.model.split(",").join(", ") : unknown("The provider did not say it, or it is a name that the core does not know"))]], r.sessions) : h("p", { class: "muted" }, "No provider was started yet."))]];
  },

  async journal() {
    const q = { project: here.q.project, ticket: here.q.ticket, type: here.q.kind && KINDS[here.q.kind] ? KINDS[here.q.kind][1] : null, ...period(), before: here.q.before, limit: 50 };
    const d = await ask("events", q);
    const fresh = last.at === location.hash ? last.id : Infinity;  // whatever came since this page was drawn is marked once
    last = { at: location.hash, id: d.last_event_id };
    return [d, [head("Event Journal", "Everything that the core wrote down, in its order. Nothing here is ever changed or deleted."), filters("project", "ticket", "kind", "period"),
      d.events.length ? h("section", { class: "panel journal" }, table("Events", [["No.", (e) => h("span", { class: "num" }, e.event_id), false], ["When", (e) => (e.event ? time(e.event.recorded_at, false) : "–")], ["Project", (e) => (names[e.project_id] ? projectLink({ project_id: e.project_id, alias: names[e.project_id] }) : "–")], ["Ticket", (e) => (e.event && e.event.ticket ? h("a", { href: link("runs", {}, e.event.run_id) }, `#${e.event.ticket.issue}`) : e.event && e.event.payload.number && e.event.type === "github.observed" ? h("a", { href: link("tickets", { project: e.project_id, ticket: String(e.event.payload.issue || e.event.payload.number), period: "all" }) }, `#${e.event.payload.issue || e.event.payload.number}`) : "–")],
        ["What", (e) => { const [shape, words] = told(e); return e.event ? h("details", { "data-k": `e-${e.event_id}` }, h("summary", null, h("span", { class: "state-line" }, lamp(shape), " ", words)), h("pre", null, JSON.stringify(e.event, null, 2))) : h("span", { class: "state bad" }, lamp(shape), words); }]], d.events, (e) => ({ class: BigInt(e.event_id) > fresh ? "new" : null, "data-event": e.event_id })))
        : empty("No event is like that", h("p", null, Object.keys(names).length ? "Try a longer period, or clear the filters." : "They begin with the first project that is registered.")),
      h("p", { class: "muted" }, here.q.before ? h("a", { href: link("journal", { ...here.q, before: "" }) }, "The newest") : `Up to event ${plain.format(BigInt(d.last_event_id))}. `, d.next ? [" ", h("a", { href: link("journal", { ...here.q, before: String(d.next) }) }, "Older ones")] : null)]];
  },

  async usage() {
    const d = await ask("usage", { project: here.q.project, ticket: here.q.ticket, state: here.q.state, role: here.q.role, provider: here.q.provider, ...period(), tz: new Date().getTimezoneOffset() }), t = d.total;
    const by = (label, rows, name) => panel(label, null, rows.length ? table(label, [["", name], ["Sessions", (x) => plain.format(x.sessions), true], ["Tokens in", (x) => part(x, "input_tokens"), true], ["Tokens out", (x) => part(x, "output_tokens"), true], ["Cost", (x) => amount(x, "cost"), true]], rows) : h("p", { class: "muted" }, "None in this period."));
    return [d, [head("Usage", "What the sessions of the providers said that they used, for the implementation and for the reviews."), filters("project", "ticket", "role", "provider", "state", "period"),
      h("dl", { class: "figures" }, figure("Sessions", plain.format(t.sessions), t.open ? `${t.open} not ended` : "all ended"), figure("Tokens in", t.input_tokens === null ? amount(t, "tokens") : short.format(t.input_tokens), below(t, "observed")), figure("Tokens out", t.output_tokens === null ? amount(t, "tokens") : short.format(t.output_tokens), below(t, "observed")),
        figure("Cost", amount({ ...t, cost_unknown: t.cost_usd === null ? t.cost_unknown : 0 }, "cost"), t.cost_usd === null ? "no cost is known" : `estimated${missing(t.cost_unknown)}`)),
      panel("How to read this", null, h("dl", { class: "facts" }, fact(quality("observed"), "The provider counted it and said so."), fact(quality("estimated"), "The provider worked it out from its API prices. It is no bill, and says nothing of a subscription."), fact(quality("unknown"), "It was not said. It is not 0, and a sum says how many sessions are missing in it."))),
      d.damaged ? h("p", { class: "bad" }, `${count(d.damaged, "project")} cannot be counted in full: the records do not add up.`) : null,
      by("Implementation and review", d.roles, (x) => ROLES[x.role]),
      h("div", { class: "pair" }, panel("Tokens by day", null, columns(d.days, "tokens", t.sessions)), panel("Estimated cost by day", null, columns(d.days, "cost", t.sessions))),
      h("div", { class: "pair" }, by("By project", d.projects, projectLink), by("By provider", d.providers, (x) => [PROVIDERS[x.provider], h("span", { class: "under" }, ROLES[x.role].toLowerCase())])), by("By model", d.models, (x) => [x.model ? x.model.split(",").join(", ") : h("span", null, `${PROVIDERS[x.provider]}, model `, unknown()), h("span", { class: "under" }, ROLES[x.role].toLowerCase())]),
      panel("Sessions", d.total.sessions > d.sessions.length ? `The last ${d.sessions.length}.` : null, d.sessions.length ? table("Sessions", [["Ticket", (x) => runLink(x)], ["Project", projectLink], ["For", (x) => `${x.role === "review" ? "Review" : "Attempt"} ${x.number}`], ["Provider", (x) => PROVIDERS[x.provider]], ["Ended", (x) => (x.outcome ? state(...(x.role === "review" ? VERDICTS : OUTCOMES)[x.outcome]) : state("on", "Not yet", true))], ["Began", (x) => time(x.started_at, false)], ["Tokens", (x) => amount(one(x.usage), "tokens", true), true], ["Cost", (x) => amount(one(x.usage), "cost"), true]], d.sessions) : h("p", { class: "muted" }, "None in this period."))]];
  },
};
let last = { at: null, id: 0 };
const fact = (term, value) => h("div", null, h("dt", null, term), h("dd", null, value));
const figure = (term, value, words) => h("div", null, h("dt", null, term), h("dd", null, h("p", { class: "big" }, value), h("p", { class: "small" }, words)));

// the two roles are never one number: what a provider does not say of one would be hidden in the other
const both2 = (u) => (u === null ? h("span", { class: "bad" }, "damaged") : u.sessions ? h("span", null, "tokens ", amount(u, "tokens"), ", cost ", amount(u, "cost")) : h("span", { class: "muted" }, "none"));
const apart = (r, what) => [amount(r.usage, what), r.review_usage === null ? h("span", { class: "under bad" }, "reviews are damaged") : r.review_usage.sessions ? h("span", { class: "under" }, "review: ", amount(r.review_usage, what)) : null];

// one review of a run. What it found is a text of a model: it goes in as text, and only where the server gives it
function reviewed(x, shown) {
  const n = x.found ? Object.values(x.found).reduce((a, b) => a + b, 0) : 0;
  return h("article", { class: "review", "aria-label": `Review ${x.number}` },
    h("div", { class: "head" }, h("h3", null, `Review ${x.number} by ${PROVIDERS[x.provider]}`), verdictOf(x), time(x.recorded_at || x.started_at, false)),
    h("dl", { class: "facts" }, fact("Found", foundOf(x)), fact("Took", tookOf(x)), fact("Still counts", proof(x)), fact("Used", !x.asked ? "nothing: nobody was asked" : h("span", null, "tokens ", amount(one(x.usage), "tokens", true), ", cost ", amount(one(x.usage), "cost"))), fact("Depends on", provenance(x))),
    x.findings ? h("ol", { class: "findings" }, x.findings.map((f) => h("li", null, h("p", null, state(...SEVERITIES[f.severity]), " ", h("strong", null, f.title)), f.file ? h("p", null, h("code", null, f.line ? `${f.file}:${f.line}` : f.file)) : null, h("p", { class: "text" }, f.scenario), h("p", { class: "text" }, h("span", { class: "muted" }, "Recommended: "), f.recommendation))))
      : n ? h("p", { class: "muted" }, shown ? "What it found is not there any more: only how many of each." : "What it found is not shown of a real project. It is with the private evidence of the run.") : null);
}

const results = (all) => h("ul", { class: "list" }, all.map(([name, result, why]) => h("li", null, state(RESULTS[result], `${name} ${result}`), why ? h("span", { class: "muted" }, why) : null)));

function phases(r) {
  const at = ["CLAIMED", "IMPLEMENTING", "IMPLEMENTED", "VERIFYING", "REVIEWING"], n = at.indexOf(r.phase), reached = new Set(r.events.map((e) => e.event?.type === "phase.transition" && e.event.payload.to));
  return h("div", null, h("ol", { class: "phases", "aria-label": "Phases" }, at.map((p, i) => h("li", { "aria-current": i === n ? "step" : null }, lamp(i === n || reached.has(p) ? "dot" : "off"), PHASES[p])), n < 0 && PHASES[r.phase] ? h("li", { "aria-current": "step" }, lamp(r.phase === "BLOCKED" ? "stop" : "cross"), PHASES[r.phase]) : null),
    h("p", { class: "muted" }, "Pull request and merge are not built yet. “Implemented” is not “verified”. Phases show activity only. See the results below to check what still counts. No phase grants approval to merge."));
}

function meter(b) {
  const says = b.measure === "cents" ? (n) => usd(n / 100) : (n) => plain.format(n), kept = b.reserved === null ? b.limit : b.reserved, used = Math.min(100, (100 * (b.used || 0)) / b.limit), rest = Math.min(100 - used, (100 * kept) / b.limit), full = used + rest;
  return h("div", { class: "meter" }, h("p", null, h("span", null, `Each ${b.scope}, ${b.measure === "cents" ? "cost" : "tokens"}`), h("span", { class: "num" }, b.used === null ? unknown() : `${b.measure === "cents" ? "≈ " : ""}${says(b.used)}`, b.unknown ? `${b.used === null ? ", " : " + "}${b.reserved === null ? "an unknown part" : `${says(b.reserved)} held for ${count(b.unknown, "unknown session")}`}` : "", h("span", { class: "muted" }, ` of ${says(b.limit)}`))),
    h("div", { class: "rail", role: "meter", "aria-valuemin": 0, "aria-valuemax": 100, "aria-valuenow": Math.round(full), "aria-valuetext": b.used === null ? "unknown" : null, "aria-label": `Budget of the ${b.scope} in ${b.measure}` }, h("div", { class: `used ${full >= 100 ? "badfill" : full >= 80 ? "warnfill" : ""}`, "--w": used }), h("div", { class: "kept", "--w": rest })));
}

// The buttons can move apart. Their labels and tooltips always give the recorded times.
const trackTime = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
const slot = 26;  // 24 px of button and 2 px of space
function track(r) {
  const from = Date.parse(r.claimed_at), last = Math.max(from, r.ended_at ? Date.parse(r.ended_at) : 0, ...r.events.filter((e) => e.event).map((e) => Date.parse(e.event.recorded_at)), stateOf(r) === "active" ? now() : 0), at = (t) => Math.max(0, Math.min(100, (100 * ((typeof t === "string" ? Date.parse(t) : t) - from)) / (last - from || 1)));
  const held = [], marks = [];
  for (const { event: e } of r.events.filter((x) => x.event).reverse()) {
    if (e.type === "lease.acquired") held.push([e.recorded_at, null]);
    if ((e.type === "lease.expired" || e.type === "lease.released") && held.length && held.at(-1)[1] === null) held.at(-1)[1] = e.type === "lease.expired" ? e.payload.last_sign : e.recorded_at;
    if (["lease.expired", "checkpoint.written", "run.finished"].includes(e.type) || (e.type === "phase.transition" && (e.payload.to === "BLOCKED" || e.payload.to === "FAILED"))) marks.push(e);
  }
  const bar = (kind, a, b, words) => {
    const times = `${trackTime.format(new Date(a))}${b ? ` to ${trackTime.format(new Date(b))}` : ", no end recorded"}`;
    return tip(h("button", { type: "button", class: `bar ${kind}`, "data-at": at(a), "data-end": at(b || last), "aria-label": words.replaceAll("\n", ", "), "aria-description": times }), `${words}\n${times}`);
  };
  const KIND = { done: "done", interrupted: "cut" }, SAID = { pass: "done", fail: "fail", inconclusive: "cut", skip: "cut" };
  const lane = (name, all, more) => [h("span", null, name), h("div", { class: "lane" }, (all || []).map((x) => {
    const kind = historicalPass(x) ? "recorded" : x.status ? SAID[x.status] : "open";
    const relevance = x.counts === false ? ", outdated" : x.status && x.counts === null ? ", relevance unknown" : "";
    const evidence = x.verification_missing ? ", verification evidence unavailable" : x.evidence && x.evidence !== "there" ? `, ${EVIDENCE[x.evidence][1].toLowerCase()}` : "";
    return bar(kind, x.started_at, x.recorded_at, `${x.head_sha === null ? "Diagnosis" : name} ${x.number}: ${VERIFIED[x.status || "open"][1].toLowerCase()}${relevance}${evidence}${more(x)}`);
  }))];
  const room = slot * Math.max(marks.length, held.length, r.sessions.length, r.verifications?.length || 0, r.reviews?.length || 0);
  return h("div", { class: "wide" }, h("div", { class: "track", "--room": room },
    h("span", null, "At work"), h("div", { class: "lane" }, held.map(([a, b]) => bar("held", a, b, "A process held the lease"))),
    h("span", null, "Implementation"), h("div", { class: "lane" }, r.sessions.map((a) => bar(a.outcome ? KIND[a.outcome] || "fail" : "open", a.started_at, a.recorded_at, `Attempt ${a.number}: ${a.outcome ? OUTCOMES[a.outcome][1].toLowerCase() : "not ended"}\n${PROVIDERS[a.provider]}, ${a.duration_ms === null || a.duration_ms === undefined ? "nobody saw how long" : lasted(a.duration_ms)}`))),
    lane("Verification", r.verifications, () => ""), lane("Review", r.reviews, (x) => `\n${PROVIDERS[x.provider]}${x.duration_ms === null || x.duration_ms === undefined ? "" : `, ${lasted(x.duration_ms)}`}`),
    h("span", null, "Checkpoints"), h("div", { class: "lane line" }, marks.map((e) => { const [shape, words] = TELLS[e.type](e.payload), text = `${words}\n${trackTime.format(new Date(e.recorded_at))}`; return tip(h("button", { type: "button", class: "mark", "data-at": at(e.recorded_at), "aria-label": text.replaceAll("\n", ", ") }, lamp(shape, 14)), text); })),
    h("p", { class: "ends" }, h("span", null, clock.format(new Date(from))), h("span", null, `${lasted(last - from)}${stateOf(r) === "active" ? ", still going" : ""}`), h("span", null, clock.format(new Date(last))))));
}

// Read original times on every resize. Reserve space to the right for the remaining
// buttons, then clip the end of each bar at the next button in its own lane.
function spread() {
  for (const line of document.querySelectorAll(".track .lane")) {
    const buttons = [...line.children], width = line.clientWidth;
    if (!width || !buttons.length) continue;
    const px = 100 / width, apart = slot * px, places = [];
    for (const button of buttons) {
      const at = Number(button.dataset.at) - (button.dataset.end === undefined ? 12 * px : 0);
      const first = places.length ? places.at(-1) + apart : 0, last = 100 - (buttons.length - places.length) * apart;
      places.push(Math.max(first, Math.min(at, last)));
    }
    buttons.forEach((button, i) => {
      button.style.setProperty("--from", places[i]);
      if (button.dataset.end !== undefined) button.style.setProperty("--to", Math.min(Math.max(Number(button.dataset.end), places[i] + apart), places[i + 1] ?? 100));
    });
  }
}

// ---------------------------------------------------------------- drawing
function frame(d) {
  $("nav").replaceChildren(...Object.entries(PAGES).map(([page, words]) => h("a", { href: link(page), "aria-current": here.page === page ? "page" : null }, words)));
  $("scopes").replaceChildren(h("p", null, "Projects"), h("a", { href: link(here.run ? "runs" : here.page, { project: "" }), "aria-current": here.q.project ? null : "true" }, lamp("off", 11), h("span", null, "All of them")),
    ...Object.entries(names).map(([id, alias]) => h("a", { href: link(here.run ? "runs" : here.page, { project: id }), "aria-current": here.q.project === id ? "true" : null }, lamp(lamps[id] || "dot", 11), h("span", null, alias))));
  $("origin").hidden = d.origin !== "synthetic";
  document.documentElement.dataset.origin = d.origin;
  $("source").replaceChildren(lamp(d.origin === "synthetic" ? "late" : "dot", 11), d.origin === "synthetic" ? "Synthetic data" : "Real data of this computer");
}
let lamps = {};
async function projectNames() {
  const d = await ask("projects");
  if (known === undefined) { known = d.journal; cursor = d.last_event_id; }
  const some = d.projects.filter((p) => p.project_id);
  names = Object.fromEntries(some.map((p) => [p.project_id, p.alias || "damaged project"]));
  lamps = Object.fromEntries(some.map((p) => [p.project_id, p.damaged ? "cross" : p.lifecycle === "BLOCKED" ? "stop" : p.open_run ? STATES[stateOf(p.open_run)][0] : "dot"]));
  return d;
}

// whoever uses the keyboard is where they were after the page was drawn again
function focused() {
  const x = document.activeElement, part = x && x.tagName === "SUMMARY" && x.parentElement.dataset.k;
  if (part) return () => { const y = document.querySelector(`details[data-k="${CSS.escape(part)}"] > summary`); if (y && y !== document.activeElement) y.focus({ preventScroll: true }); return Boolean(y); };
  const name = x && x !== document.body && ["id", "href", "aria-label"].find((n) => x.getAttribute(n));
  if (!name) return () => false;
  const alike = () => [...document.querySelectorAll(`${x.tagName}[${name}="${CSS.escape(x.getAttribute(name))}"]`)], nth = alike().indexOf(x);
  return () => { const y = alike()[nth]; if (y && y !== document.activeElement) y.focus({ preventScroll: true }); return Boolean(y); };
}

const answered = (since) => { if (since === turns) behind = false; live(""); };  // the stream says nothing of its own when an answer is there again. One that was asked for before the stream went or came says nothing of what was missed
async function draw(moved = false) {
  const mine = ++turn, since = turns, main = $("main");
  if (moved) main.classList.add("waiting");
  let first = null;
  try {
    first = await projectNames();
    const [d, page] = await pages[here.page]();
    if (mine !== turn) return;
    main.classList.remove("waiting");
    answered(since);
    const text = location.hash + JSON.stringify({ ...d, now: null }) + JSON.stringify(lamps) + Math.floor(now() / 30000);  // the last: "a minute ago" goes on
    if (!moved && text === shown) return;
    shown = text;
    const open = [...main.querySelectorAll("details[open][data-k]")].map((x) => x.dataset.k), refocus = focused(), places = [...main.querySelectorAll(".wide")].map((x) => (x.scrollLeft < x.scrollWidth - x.clientWidth - 1 ? x.scrollLeft : null));
    frame(d);
    $("tip").hidden = true;
    main.replaceChildren(...page.flat(Infinity).filter(Boolean));
    spread();
    [...main.querySelectorAll(".wide")].forEach((x, i) => { x.scrollLeft = moved !== "there" && typeof places[i] === "number" ? places[i] : x.scrollWidth; });  // the last days are what somebody looks for, until they look at others
    for (const k of open) main.querySelector(`details[data-k="${k}"]`)?.setAttribute("open", "");
    const kept = refocus();
    document.title = `${main.querySelector("h1").textContent} – Greenlight${d.origin === "synthetic" ? " (synthetic data)" : ""}`;
    if (moved === "there" && !(kept && document.activeElement.id)) main.querySelector("h1").focus({ preventScroll: true });
  } catch (e) {
    if (mine !== turn) return;
    main.classList.remove("waiting");
    if (first && (e.status === 404 || e.status === 400)) { shown = ""; answered(since); frame(first); main.replaceChildren(head(e.status === 404 ? "There is no such run" : "This address cannot be read"), h("p", null, h("a", { href: "#/overview" }, "To the overview"))); }
    else live(e.status === 0 ? "off" : "failed");  // what is there stays, and it says that it is not of now
  }
}

// ---------------------------------------------------------------- as it happens
const LIVE = { on: ["on", "Live"], again: ["late", "Connecting again"], off: ["cross", "The dashboard does not answer"], failed: ["cross", "No answer to this: the page is not of now"], waiting: ["off", "Paused while hidden"] };
let source = null, soon = null, stream = "again", trouble = "", behind = false, turns = 0;  // whether events come, what was wrong with the last answer, whether none was asked for since events came or were missed, and how often that was: only without these the page is of now
function live(what) {
  if (what in LIVE && !["off", "failed"].includes(what)) { stream = what; behind = true; turns++; } else trouble = what;
  what = stream === "waiting" ? stream : trouble || (behind ? "again" : stream);
  if ($("live").dataset.is === what) return;
  $("live").dataset.is = what;
  $("live").replaceChildren(lamp(LIVE[what][0], 11, what === "on"), LIVE[what][1]);
}
const later = () => { if (soon === null) soon = setTimeout(() => { soon = null; if (!document.hidden) draw(); }, 250); };
function listen() {
  source?.close();
  if (document.hidden) { source = null; live("waiting"); return; }  // a browser has few connections for each address, and a page that nobody sees needs none
  const mine = source = new EventSource(`/api/stream?after=${cursor}${known ? `&journal=${known}` : ""}`);
  mine.addEventListener("hello", (m) => {
    const d = JSON.parse(m.data);
    if (known === undefined) known = d.journal;
    if (d.reset || d.journal !== known) { mine.close(); location.reload(); return; }  // it says so also when the cursor is of no event that is there  // another journal: nothing of what is shown belongs to it
    live("on");
    later();
  });
  mine.addEventListener("journal", (m) => { if (BigInt(m.lastEventId) > BigInt(cursor)) cursor = m.lastEventId; later(); });
  mine.addEventListener("error", () => {
    if (mine !== source) return;
    live("again");
    if (mine.readyState === EventSource.CLOSED) setTimeout(() => { if (mine === source) listen(); }, 3000);  // it was refused: the browser does not try again by itself
  });
}

addEventListener("hashchange", () => { here = read(); draw("there"); });  // whoever went to another page is at its title. Whoever just came is where the browser put them
document.addEventListener("visibilitychange", listen);
addEventListener("resize", spread);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") $("tip").hidden = true; });
document.addEventListener("DOMContentLoaded", async () => {
  here = read();
  const theme = $("theme");
  theme.value = document.documentElement.dataset.theme || "auto";
  theme.addEventListener("change", () => {
    if (theme.value === "auto") delete document.documentElement.dataset.theme; else document.documentElement.dataset.theme = theme.value;
    try { localStorage.setItem("theme", theme.value); } catch { /* it is only for this time then */ }
  });
  live("again");
  await draw("here");
  listen();
  setInterval(() => { if (!document.hidden) draw(); }, 15000);  // what changes without an event: how long ago, and whether a sign is late. And if the stream is lost, this goes on
});
