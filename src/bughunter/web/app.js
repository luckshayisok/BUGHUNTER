"use strict";
// Everything from an audited site is put on the page as text (never as HTML).

const $ = (sel) => document.querySelector(sel);
const main = $("#main");
let pollTimer = null;
let currentReport = null;

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = value;
    else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

function safeLink(url) {
  try {
    const parsed = new URL(url);
    if (parsed.protocol === "http:" || parsed.protocol === "https:") {
      return el("a", { href: parsed.href, target: "_blank", rel: "noopener noreferrer", text: url });
    }
  } catch (_) { /* not a URL */ }
  return document.createTextNode(url);
}

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  };
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

function stopPolling() {
  if (pollTimer) clearTimeout(pollTimer);
  pollTimer = null;
}

function fmtDate(iso) {
  const date = new Date(iso);
  return isNaN(date) ? iso : date.toLocaleString(undefined, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}

// ---------- reports list ----------

async function refreshReports() {
  const list = $("#reports");
  let data;
  try { data = await api("/api/reports"); } catch (err) { list.replaceChildren(el("li", { class: "none", text: err.message })); return null; }
  if (!data.reports.length) {
    list.replaceChildren(el("li", { class: "none", text: "No reports yet." }));
  } else {
    list.replaceChildren(...data.reports.map((r) => el("li", {},
      el("a", { href: `#/report/${encodeURIComponent(r.name)}`, class: r.name === currentReport ? "active" : null },
        el("span", { class: "site", text: r.site }),
        el("span", { class: "meta" }, `${fmtDate(r.audited_at)} · ${r.issues} issues`,
          el("span", { class: "dots" }, ...["High", "Medium", "Low"].filter((s) => r.by_severity[s])
            .map((s) => el("span", { class: `dot ${s}`, title: s, text: `●${r.by_severity[s]}` }))))))));
  }
  return data;
}

// ---------- jobs ----------

function showJob(job) {
  stopPolling();
  currentReport = null;
  const log = el("pre", { class: "log" });
  const state = el("div", { class: `state ${job.state}`, text: job.state });
  const error = el("p", { class: "error", hidden: true });
  main.replaceChildren(el("section", { class: "job" },
    el("h1", { text: job.target }),
    el("div", { class: "sub", text: "Audit in progress. This usually takes a few minutes." }),
    state, log, error));
  let since = 0;
  const tick = async () => {
    let data;
    try { data = await api(`/api/jobs/${job.id}?since=${since}`); } catch (err) {
      error.hidden = false; error.textContent = err.message; return;
    }
    if (data.log.length) {
      log.append(data.log.join("\n") + "\n");
      log.scrollTop = log.scrollHeight;
    }
    since = data.log_size;
    state.className = `state ${data.state}`;
    state.textContent = data.state;
    if (data.state === "done" && data.report) {
      setBusy(false);
      await refreshReports();
      location.hash = `#/report/${encodeURIComponent(data.report)}`;
      return;
    }
    if (data.state === "failed") {
      error.hidden = false;
      error.textContent = data.error || "The audit failed.";
      setBusy(false);
      return;
    }
    pollTimer = setTimeout(tick, 1000);
  };
  tick();
}

function setBusy(busy) {
  $("#start").disabled = busy;
  $("#start").textContent = busy ? "Audit running…" : "Start audit";
}

// ---------- report ----------

function findingCard(f) {
  const urls = f.urls || [];
  const shown = 5;
  const urlList = el("ul", {}, ...urls.slice(0, shown).map((u) => el("li", {}, safeLink(u))));
  if (urls.length > shown) {
    const more = el("button", { class: "more", type: "button", text: `Show ${urls.length - shown} more pages` });
    more.addEventListener("click", () => {
      urlList.append(...urls.slice(shown).map((u) => el("li", {}, safeLink(u))));
      more.remove();
    });
    urlList.append(el("li", { class: "plain" }, more));
  }
  const evidence = (f.evidence || []).slice(0, 8);
  return el("article", { class: `finding ${f.severity}` },
    el("h3", {}, el("span", { class: `sev ${f.severity}`, text: f.severity }), el("span", { text: f.title })),
    el("p", { text: f.detail }),
    urls.length ? urlList : null,
    evidence.length ? el("ul", { class: "evidence" }, ...evidence.map((e) => el("li", { text: e }))) : null);
}

function videoBox(name, files) {
  const box = el("div", { class: "video-box" });
  const file = files.mp4 || files.webm;
  if (file) {
    box.append(el("video", { controls: true, preload: "metadata", src: `/files/${encodeURIComponent(file)}` }));
  }
  return box;
}

async function showReport(name) {
  stopPolling();
  currentReport = name;
  refreshReports();
  let data;
  try { data = await api(`/api/reports/${encodeURIComponent(name)}`); } catch (err) {
    main.replaceChildren(el("p", { class: "error", text: err.message })); return;
  }
  const report = data.report, files = data.files, cov = report.coverage || {};
  const findings = report.findings || [];
  const counts = { High: 0, Medium: 0, Low: 0 };
  findings.forEach((f) => { counts[f.severity] = (counts[f.severity] || 0) + 1; });

  const recordBtn = el("button", { type: "button", class: files.webm || files.mp4 ? "ghost" : null,
    text: files.webm || files.mp4 ? "Record again" : "Record bug video" });
  const video = videoBox(name, files);
  const signature = el("input", { type: "text", maxlength: "120",
    placeholder: "Closing card line (optional), e.g. Found by Asha · asha@example.com" });
  const go = el("button", { type: "button", text: "Start recording" });
  const recordForm = el("div", { class: "record-form", hidden: true }, signature, go);
  recordBtn.addEventListener("click", () => { recordForm.hidden = !recordForm.hidden; if (!recordForm.hidden) signature.focus(); });
  go.addEventListener("click", () => { recordForm.hidden = true; recordVideo(name, recordBtn, video, signature.value); });
  signature.addEventListener("keydown", (e) => { if (e.key === "Enter") go.click(); });

  const download = (kind, label) => files[kind]
    ? el("a", { href: `/files/${encodeURIComponent(files[kind])}?download=1` }, el("button", { type: "button", class: "ghost", text: label }))
    : null;

  const notes = [report.limit_note, report.browser_note, report.ai_note, ...(report.widget_notes || [])].filter(Boolean);
  main.replaceChildren(el("section", { class: "report" },
    el("div", { class: "report-head" },
      el("div", {},
        el("h1", { text: report.site }),
        el("div", { class: "sub", text: `Audited ${fmtDate(report.audited_at)} · ${cov.pages_checked ?? 0} URLs checked · `
          + `${cov.browser_pages ?? 0} in a real browser · ${cov.widget_pages ?? 0} with calculators · `
          + `${cov.ai_pages_reviewed ?? 0} read by AI` })),
      el("div", { class: "actions" }, recordBtn, download("md", "Markdown"), download("json", "JSON"))),
    recordForm,
    el("div", { class: "counts" },
      el("div", { class: "count" }, el("b", { text: findings.length }), el("span", { text: "issues" })),
      ...["High", "Medium", "Low"].map((s) => el("div", { class: `count ${s}` }, el("b", { text: counts[s] }), el("span", { text: s })))),
    video,
    findings.length ? findings.map(findingCard) : el("p", { text: "No issues found." }),
    notes.length ? el("div", { class: "notes" }, ...notes.map((n) => el("p", { text: `Note: ${n}` }))) : null,
    (report.passed || []).length ? el("details", {}, el("summary", { text: `What passed (${report.passed.length})` }),
      el("ul", {}, ...report.passed.map((p) => el("li", { text: p })))) : null));
}

async function recordVideo(name, button, box, signature) {
  button.disabled = true;
  button.textContent = "Recording…";
  const log = el("pre", { class: "log" });
  box.replaceChildren(log);
  let job;
  try { job = await api(`/api/reports/${encodeURIComponent(name)}/video`, { signature }); } catch (err) {
    log.textContent = err.message; button.disabled = false; button.textContent = "Record bug video"; return;
  }
  let since = 0;
  const tick = async () => {
    const data = await api(`/api/jobs/${job.id}?since=${since}`);
    if (data.log.length) { log.append(data.log.join("\n") + "\n"); log.scrollTop = log.scrollHeight; }
    since = data.log_size;
    if (data.state === "done" || data.state === "failed") {
      if (data.state === "failed" || (data.message && data.message.startsWith("No video"))) {
        log.append((data.error || data.message) + "\n");
        button.disabled = false;
        button.textContent = "Record bug video";
        return;
      }
      if (currentReport === name) showReport(name);
      return;
    }
    pollTimer = setTimeout(tick, 1000);
  };
  tick();
}

// ---------- form & routing ----------

$("#audit-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.target);
  const error = $("#form-error");
  error.hidden = true;
  setBusy(true);
  try {
    const job = await api("/api/audits", {
      url: form.get("url"), ai: form.get("ai"),
      max_pages: Number(form.get("max_pages")), browser_pages: Number(form.get("browser_pages")),
      widget_pages: Number(form.get("widget_pages")),
    });
    location.hash = `#/job/${job.id}`;
  } catch (err) {
    error.hidden = false;
    error.textContent = err.message;
    setBusy(false);
  }
});

async function route() {
  const [, kind, id] = location.hash.match(/^#\/(job|report)\/(.+)$/) || [];
  if (kind === "report") return showReport(decodeURIComponent(id));
  if (kind === "job") {
    try { showJob(await api(`/api/jobs/${id}`)); } catch (err) { main.replaceChildren(el("p", { class: "error", text: err.message })); }
    return;
  }
  stopPolling();
}

async function start() {
  const config = await api("/api/config");
  const ai = $("#ai");
  const labels = { auto: config.ai_key_set ? "Auto (Groq key found)" : "Auto (no key set: off)", none: "Off" };
  ai.replaceChildren(...config.ai_choices.map((c) => el("option", { value: c, text: labels[c] || c })));
  const status = $("#ai-status");
  status.textContent = config.ai_key_set ? "AI review on" : "AI review off";
  if (config.ai_key_set) status.classList.add("on");

  const data = await refreshReports();
  const running = data && data.running.find((j) => j.kind === "audit");
  if (running) { setBusy(true); if (!location.hash) location.hash = `#/job/${running.id}`; }
  window.addEventListener("hashchange", route);
  route();
}

start();
