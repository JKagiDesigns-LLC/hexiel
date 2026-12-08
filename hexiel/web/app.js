/* hexiel web UI front-end: WS chat, approvals, todo/memory/skills panels. */
"use strict";

const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);
const esc = (s) => (s ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;");

let ws = null;
let busy = false;
let live = null; // {flow, body, thinking} during a turn
let wsQueue = [];

// ---------------------------------------------------------------- rendering

function newLive() {
  const wrap = document.createElement("div");
  wrap.className = "msg assistant";
  // text segments and tool cards are appended to one flow in the order they
  // happen, so each step's reply sits below the tool calls that preceded it
  wrap.innerHTML = `<div class="bubble"><div class="flow"></div><div class="thinking">thinking…</div></div>`;
  $("#chat").appendChild(wrap);
  const live = {
    wrap,
    flow: wrap.querySelector(".flow"),
    thinking: wrap.querySelector(".thinking"),
    body: null, // current text segment (null = start a new one)
    text: "",
    byId: new Map(),
  };
  $("#chat").scrollTop = $("#chat").scrollHeight;
  return live;
}

// Streamed text is drawn at most once per animation frame, however many deltas arrive in between, and only
// the still-open tail of a segment is re-rendered: blocks that ended at a blank line keep their DOM. (It used
// to re-render the whole reply on every delta, so a long reply slowed down as it grew.)
const textDirty = new Set(); // text segments with deltas not yet drawn
let textFrame = 0;

function appendText(delta) {
  if (!live) live = newLive();
  if (!live.body) {
    live.body = document.createElement("div");
    live.body.className = "body";
    live.body._md = { text: "", done: 0, tail: [] };
    live.flow.appendChild(live.body);
    live.text = "";
  }
  live.text += delta;
  live.body._md.text = live.text;
  textDirty.add(live.body);
  if (!textFrame) textFrame = requestAnimationFrame(flushText);
}

function drawStreamed(el) {
  const st = el._md;
  if (!st) return;
  for (const n of st.tail) n.remove();
  const end = markdownSettled(st.text, st.done);
  if (end > st.done) {
    el.insertAdjacentHTML("beforeend", renderMarkdown(st.text.slice(st.done, end)));
    st.done = end;
  }
  const tpl = document.createElement("template");
  tpl.innerHTML = renderMarkdown(st.text.slice(st.done));
  st.tail = [...tpl.content.childNodes];
  el.append(tpl.content);
}

function flushText() {
  textFrame = 0;
  if (!textDirty.size) return;
  const chat = $("#chat");
  // follow the reply only if the reader is at the bottom; someone who scrolled up to read stays put
  const follow = chat.scrollHeight - chat.scrollTop - chat.clientHeight < 120;
  for (const el of textDirty) drawStreamed(el);
  textDirty.clear();
  if (follow) chat.scrollTop = chat.scrollHeight;
}

// The reply is complete (or the chat is redrawn): one full render of each segment still waiting for a frame.
function settleText() {
  if (textFrame) cancelAnimationFrame(textFrame);
  textFrame = 0;
  for (const el of textDirty) {
    el.innerHTML = renderMarkdown(el._md.text);
    el._md = null;
  }
  textDirty.clear();
}

function addTool(toolMsg) {
  if (!live) live = newLive();
  const el = document.createElement("div");
  el.className = "tool running";
  el.innerHTML = `<div class="head">${esc(toolMsg.name)} — ${esc(toolMsg.short)}<span class="chev">▸</span></div><div class="preview">…</div>`;
  el.addEventListener("click", () => {
    el.classList.toggle("open");
    el.querySelector(".chev").textContent = el.classList.contains("open")
      ? "▾"
      : "▸";
  });
  live.body = null; // next text starts a new segment below this tool
  live.flow.appendChild(el);
  live.byId.set(toolMsg.id, el);
  $("#chat").scrollTop = $("#chat").scrollHeight;
  return el;
}

// ---------------------------------------------------------------- images and PDFs
const mediaUrl = (m) => `api/media/${encodeURIComponent(m.id)}`;
function mediaCard(m) {
  const card = document.createElement("div");
  card.className = "media " + m.kind;
  if (m.kind === "image") {
    const img = document.createElement("img");
    img.src = mediaUrl(m);
    img.alt = m.name;
    img.loading = "lazy";
    img.addEventListener("click", () => openViewer(m));
    card.append(img);
    const cap = document.createElement("div");
    cap.className = "cap";
    cap.textContent = m.name + (m.w ? ` · ${m.w}×${m.h}` : "");
    card.append(cap);
  } else if (m.kind === "video" || m.kind === "audio") {
    const player = document.createElement(m.kind);
    player.controls = true;
    player.preload = "metadata";
    player.src = mediaUrl(m);
    if (m.poster) player.poster = mediaUrl({ id: m.poster });
    card.append(player);
    const cap = document.createElement("div");
    cap.className = "cap";
    const mins = m.duration ? `${Math.floor(m.duration / 60)}:${String(Math.round(m.duration % 60)).padStart(2, "0")}` : "";
    cap.textContent = [m.name, mins, m.w ? `${m.w}×${m.h}` : ""].filter(Boolean).join(" · ");
    card.append(cap);
    card.style.cursor = "default";
  } else {
    card.innerHTML = `<div class="pdfcard"><span class="ico">📄</span><span><b></b><br><small></small></span></div>`;
    card.querySelector("b").textContent = m.name;
    card.querySelector("small").textContent =
      (m.pages ? `${m.pages} page${m.pages === 1 ? "" : "s"} · ` : "") +
      "click to read";
    card.addEventListener("click", () => openViewer(m));
  }
  return card;
}
function mediaStrip(items) {
  const strip = document.createElement("div");
  strip.className = "media-strip";
  for (const m of items || []) strip.append(mediaCard(m));
  return strip;
}
// a weather card hexiel fetched itself (open-meteo) — shown above the model's prose
function weatherHTML(c) {
  const cur = c.current || {},
    u = c.unit || "";
  const hours = (c.hours || [])
    .slice(0, 6)
    .map((h) => {
      const pop = h.pop >= 30 ? `<span class="hpop">☔${h.pop}%</span>` : "";
      return (
        `<div class="hcell"><span class="ht">${esc(h.t)}</span><span class="he">${h.emoji}</span>` +
        `<span class="hv">${h.temp}${u}</span>${pop}</div>`
      );
    })
    .join("");
  const days = (c.days || [])
    .map((d) => {
      const pop = d.pop >= 30 ? `<span class="dpop">☔${d.pop}%</span>` : "";
      return (
        `<div class="dcell"><span class="dlab">${esc(d.d)}</span><span class="de">${d.emoji}</span>` +
        `<span class="hv">${d.hi}° / ${d.lo}°</span>${pop}</div>`
      );
    })
    .join("");
  return (
    `<div class="wcard"><div class="whead"><span class="wemoji">${cur.emoji}</span>` +
    `<div class="wtitles"><div class="wplace">${esc(c.place || "")}</div>` +
    `<div class="wtemp">${cur.temp}${u} <small>feels ${cur.feels}${u} · ${esc(cur.label || "")}</small></div></div>` +
    `<div class="wmeta">${cur.wind} ${esc(c.wind_unit || "")} wind · 💧 ${cur.humidity}% · ` +
    `<span class="wupd">updated ${esc(c.updated || "")}</span></div></div>` +
    `<div class="wstrip whours">${hours}</div>` +
    `<div class="wstrip wdays">${days}</div></div>`
  );
}
function addGraphic(card) {
  if (!card || card.kind !== "weather") return;
  const div = document.createElement("div");
  div.className = "msg weather";
  div.innerHTML = weatherHTML(card);
  if (live) {
    live.body = null;
    live.flow.appendChild(div);
  } else $("#chat").appendChild(div);
  $("#chat").scrollTop = $("#chat").scrollHeight;
}
function openViewer(m) {
  const back = $("#viewer-back"),
    body = $("#viewer-body");
  body.innerHTML = "";
  if (m.kind === "image") {
    const img = document.createElement("img");
    img.src = mediaUrl(m);
    img.alt = m.name;
    body.append(img);
  } else {
    const frame = document.createElement("iframe");
    frame.src = mediaUrl(m);
    frame.title = m.name;
    body.append(frame);
  }
  $("#viewer-title").textContent = m.name;
  $("#viewer-open").href = mediaUrl(m);
  back.classList.add("show");
}
$("#viewer-close").addEventListener("click", () => {
  $("#viewer-back").classList.remove("show");
  $("#viewer-body").innerHTML = "";
});
$("#viewer-back").addEventListener("click", (ev) => {
  if (ev.target.id === "viewer-back") $("#viewer-close").click();
});
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape" && $("#viewer-back").classList.contains("show"))
    $("#viewer-close").click();
});

function toolDone(data) {
  if (!live) return;
  const el = live.byId.get(data.id);
  if (!el) return;
  el.classList.remove("running");
  el.classList.add(data.ok ? "done-ok" : "done-err");
  const head = el.querySelector(".head");
  const name = head.textContent.split(" — ")[0];
  head.innerHTML =
    `<span style="opacity:.8">${data.ok ? "✓" : "✗"}</span> ${esc(name)} — ${esc(head.textContent.split(" — ").slice(1).join(" — "))}` +
    `<span style="opacity:.6"> ${data.elapsed}s</span><span class="chev">▸</span>`;
  const pv = el.querySelector(".preview");
  if (data.html) pv.innerHTML = data.html; else pv.textContent = data.preview || "(no output)";
  if (data.media && data.media.length) el.append(mediaStrip(data.media));
}

function renderHistory(items) {
  settleText();
  $("#chat").innerHTML = "";
  for (const item of items) {
    if (item.t === "user") {
      const div = document.createElement("div");
      div.className = "msg user";
      div.innerHTML = `<div class="bubble">${esc(item.text)}</div>`;
      if (item.media && item.media.length)
        div.querySelector(".bubble").append(mediaStrip(item.media));
      $("#chat").appendChild(div);
    } else if (item.t === "assistant") {
      const div = document.createElement("div");
      div.className = "msg assistant";
      div.innerHTML = `<div class="bubble"><div class="body"></div></div>`;
      div.querySelector(".body").innerHTML = renderMarkdown(item.text);
      $("#chat").appendChild(div);
    } else if (item.t === "graphic") {
      const div = document.createElement("div");
      div.className = "msg weather";
      div.innerHTML = weatherHTML(item.card);
      $("#chat").appendChild(div);
    } else if (item.t === "tool") {
      // history tool cards render standalone: no thinking label, no live group
      if (!live) live = newLive();
      live.thinking.style.display = "none";
      addTool(item);
      if (item.ok !== undefined)
        toolDone({
          id: item.id,
          ok: item.ok,
          preview: item.preview,
          html: item.html,
          elapsed: 0,
          media: item.media,
        });
      const wrap = live.wrap;
      live = null;
      wrap.querySelectorAll(".thinking").forEach((el) => el.remove());
      $("#chat").appendChild(wrap);
    } else if (item.t === "note") {
      const div = document.createElement("div");
      div.className = "note";
      div.textContent = item.text;
      $("#chat").appendChild(div);
    }
  }
  live = null;
  $("#chat").scrollTop = $("#chat").scrollHeight;
}

function finishTurn(data) {
  if (live) {
    settleText();
    if (live.body && live.text.trim()) {
      live.body.innerHTML = renderMarkdown(live.text.trim());
      live.body._md = null;
    }
    live.thinking.remove();
    // collapse finished tools' previews
    live.wrap
      .querySelectorAll(".tool.done-ok .preview, .tool.done-err .preview")
      .forEach((p) => p.parentElement.classList.remove("open"));
    live = null;
  }
  busy = false;
  updateSendButton();
  if (data && data.messages) renderHistory(data.messages);
  renderWelcome();
  if (data && (data.error || data.stopped)) {
    // after the history, which redraws the chat
    const div = document.createElement("div");
    div.className = data.error ? "note incident" : "note";
    div.textContent = data.error ? "error: " + data.error : "Stopped.";
    $("#chat").appendChild(div);
    $("#chat").scrollTop = $("#chat").scrollHeight;
  }
  refreshState();
}

// While hexiel works, Stop sits beside Send: a message sent then is read before its next step.
function updateSendButton() {
  $("#send").disabled = false;
  $("#stop").hidden = !busy;
  $("#input").placeholder = busy
    ? "Add to what hexiel is doing — it reads this before its next step"
    : "Ask hexiel to build, fix, research… (Enter to send, Shift+Enter for newline)";
  $("#ctx-label").textContent = lastStatus?.model_id || "";
}

function stopTurn() {
  sendWs({ t: "stop" });
  $("#stop").textContent = "Stopping…";
  setTimeout(() => {
    $("#stop").textContent = "Stop";
  }, 4000);
}

// ---------------------------------------------------------------- websocket

function connect() {
  if (ws && ws.readyState <= 1) return; // already open or opening
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const sock = new WebSocket(
    `${proto}://${location.host}${location.pathname.replace(/[^/]*$/, "")}ws`,
  );
  ws = sock;
  // (ws.send passed unbound throws "Illegal invocation", which used to drop anything typed before the socket opened)
  sock.onopen = () => {
    wsQueue.splice(0).forEach((m) => sock.send(m));
  };
  sock.onmessage = (ev) => handleFrame(JSON.parse(ev.data));
  sock.onclose = (ev) => {
    if (sock !== ws) return;
    if (ev.code === 4001) return sessionEnded(); // Hexiel Remote: the chat on the machine ended
    setTimeout(connect, 1500);
  };
}

let ended = false;
function sessionEnded() {
  if (ended) return;
  ended = true;
  ws = null;
  busy = false;
  updateSendButton();
  const div = document.createElement("div");
  div.className = "note incident";
  div.append(
    "This chat's remote session has ended — it was closed on the machine, or remote control was turned off. ",
  );
  const back = document.createElement("a");
  back.href = "/";
  back.textContent = "Back to your sessions";
  div.append(back);
  $("#chat").appendChild(div);
  $("#chat").scrollTop = $("#chat").scrollHeight;
}

// A phone or a background tab can leave the socket dead without telling the page: when the page is looked at
// again, reconnect now (the server then replays whatever happened meanwhile) instead of waiting for a timeout.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState !== "visible" || ended) return;
  if (ws && ws.readyState === 1) {
    try {
      ws.send(JSON.stringify({ t: "ping" }));
    } catch {
      ws.close();
    }
    setTimeout(() => {
      if (ws && ws.readyState > 1) connect();
    }, 300);
  } else {
    if (ws) {
      const old = ws;
      ws = null;
      old.onclose = null;
      try {
        old.close();
      } catch {}
    }
    connect();
  }
});
window.addEventListener("online", () => {
  if (!ended && (!ws || ws.readyState > 1)) {
    ws = null;
    connect();
  }
});

function handleFrame(data) {
  {
    switch (data.t) {
      case "history":
        renderHistory(data.items);
        if (!busy && !(data.replay || []).length) renderWelcome(); // an empty chat greets with examples
        applyStatus(data.status);
        $("#modal-back").classList.remove("show"); // answered elsewhere while away
        for (const frame of data.replay || []) handleFrame(frame); // what happened while this page was away
        for (const frame of data.approvals || []) handleFrame(frame); // a prompt still waiting for an answer
        break;
      case "status":
        applyStatus(data.status);
        break;
      case "text":
        appendText(data.delta);
        break;
      case "thinking":
        if (!live) live = newLive();
        live.thinking.textContent = "thinking" + "…";
        break;
      case "heal_review":
        showHealReview(data);
        break;
      case "remote_login":
        $("#remote-back").classList.add("show");
        $("#remote-email").focus();
        break;
      case "tool":
        addTool(data);
        break;
      case "tool_done":
        toolDone(data);
        break;
      case "note": {
        const div = document.createElement("div");
        div.className = "note";
        div.textContent = data.text;
        if (live) {
          // keep the note in order with the reply it interrupts
          live.body = null; // the next text starts a new segment below it
          live.flow.appendChild(div);
        } else {
          $("#chat").appendChild(div);
        }
        $("#chat").scrollTop = $("#chat").scrollHeight;
        break;
      }
      case "incident": {
        const div = document.createElement("div");
        div.className = "note incident";
        div.textContent =
          "⚠ hexiel recorded an incident (run /heal): " + data.text;
        $("#chat").appendChild(div);
        break;
      }
      case "graphic":
        addGraphic(data.card);
        break;
      case "turn_end":
        finishTurn(data);
        break;
      case "approval":
        showApproval(data);
        break;
      case "approval_done":
        hideApproval(data);
        break;
    }
  }
}

function sendWs(obj) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj));
  else wsQueue.push(JSON.stringify(obj));
}

// ---------------------------------------------------------------- approvals

function showApproval(data) {
  $("#approve-tool").textContent = data.tool;
  $("#approve-args").textContent = data.args;
  showCommitPreview(data.commit);
  $("#modal-back").classList.add("show");
  $("#modal-back").dataset.id = data.id;
  $("#approve-always").style.display = "inline-block";
}

function showCommitPreview(commit) {
  const box = $("#approve-commit"), btn = $("#approve-diff-btn"), diff = $("#approve-diff");
  box.hidden = !commit;
  diff.hidden = true;
  btn.textContent = "Show diff (d)";
  if (!commit) return;
  $("#approve-summary").textContent = commit.summary;
  diff.textContent = commit.diff || "";
  btn.hidden = !commit.diff;
}

function toggleCommitDiff() {
  const btn = $("#approve-diff-btn"), diff = $("#approve-diff");
  if ($("#approve-commit").hidden || btn.hidden) return;
  diff.hidden = !diff.hidden;
  btn.textContent = diff.hidden ? "Show diff (d)" : "Hide diff (d)";
}
$("#approve-diff-btn").addEventListener("click", toggleCommitDiff);

function verdict(v) {
  sendWs({ t: "approve", id: Number($("#modal-back").dataset.id), verdict: v });
}
$("#approve-yes").addEventListener("click", () => verdict("yes"));
$("#approve-always").addEventListener("click", () => verdict("always"));
$("#approve-no").addEventListener("click", () => verdict("no"));
document.addEventListener("keydown", (ev) => {
  if ($("#modal-back").classList.contains("show")) {
    if (ev.key === "y") verdict("yes");
    if (ev.key === "n") verdict("no");
    if (ev.key === "d") toggleCommitDiff();
    if (ev.key === "Escape") verdict("no");
  }
});

function hideApproval(data) {
  if (String($("#modal-back").dataset.id) === String(data.id)) {
    $("#modal-back").classList.remove("show");
  }
}

// ---------------------------------------------------------------- state/panels

let lastStatus = null;
async function refreshState() {
  try {
    const state = await (await fetch("api/state")).json();
    document.lastApiState = state;
    applyStatus(state.status);
    $("#model-name").textContent =
      state.status?.model_id || state.current_profile || "model";
    renderTodo(state.todo || []);
    renderSidebar(state);
  } catch {
    /* server restarting */
  }
}

function applyStatus(status) {
  if (!status) return;
  lastStatus = status;
  busy = status.busy;
  const c = status.context;
  const label =
    `${status.model_id} · ctx ${Math.round(c.pct)}% used of ${Math.round(c.window / 1000)}k` +
    (c.compact_at_pct ? ` (compact @${c.compact_at_pct}%)` : "") +
    (status.auto_mode === "all"
      ? " · AUTO-APPROVE ALL"
      : status.auto_mode === "except-commits"
        ? " · auto-approve (asks before commits)"
        : "") +
    (status.agent_mode === "solo" ? " · solo" : status.agent_mode ? " · lead + subagents" : "");
  $("#ctx-label").textContent = label;
  $("#ctx-label").title = label; // hover/long-press reads the whole string
  $("#todo-badge").textContent = status.todo || "";
  $("#todo-badge").title = status.todo || "";
  tests = status.tests || [];
  renderTests();
  timers = status.timers || [];
  if (status.now) clockSkew = status.now * 1000 - Date.now();
  renderTimers();
  updateSendButton();
}

// ---------------------------------------------------------------- test runs (progress hexiel reads off the suite itself)

let tests = [];

function testPct(t, now) {
  if (t.how === "time" && t.est)
    return Math.min((now - t.started) / t.est, 0.95); // no output signal: follow the clock
  return t.pct; // null = unknown (indeterminate bar)
}

function renderTests() {
  const badge = $("#test-badge");
  if (!tests.length) {
    badge.hidden = true;
    return;
  }
  const now = (Date.now() + clockSkew) / 1000;
  const t = [...tests].sort((a, b) => a.started - b.started)[0];
  const pct = testPct(t, now);
  const elapsed = now - t.started;
  const bits = [fmtDuration(elapsed)];
  if (t.done && t.total) bits.unshift(`${t.done}/${t.total}`);
  if (pct && pct > 0.02 && elapsed > 3)
    bits.push(`~${fmtDuration((elapsed * (1 - pct)) / pct)} left`);
  if (t.failed) bits.push(`${t.failed} failed`);
  badge.hidden = false;
  badge.classList.toggle("failing", t.failed > 0);
  badge.innerHTML =
    `<span class="tb-label">${t.kind === "command" ? "⏳" : "🧪"} ${esc(t.label)}</span><span class="tb-bar${pct == null ? " indeterminate" : ""}">` +
    `<i style="width:${pct == null ? 30 : Math.round(pct * 100)}%"></i></span>` +
    `<span class="tb-text">${pct == null ? "" : Math.round(pct * 100) + "% · "}${bits.join(" · ")}` +
    `${tests.length > 1 ? ` (+${tests.length - 1})` : ""}</span>`;
  badge.title = tests.map((x) => `${x.cmd}\n${x.last || ""}`).join("\n\n");
}

setInterval(() => {
  if (tests.length) renderTests();
}, 1000);

// ---------------------------------------------------------------- timers (the agent's estimates for long waits)

let timers = [],
  clockSkew = 0;

function fmtDuration(seconds) {
  seconds = Math.max(0, Math.round(seconds));
  const h = Math.floor(seconds / 3600),
    m = Math.floor((seconds % 3600) / 60),
    s = seconds % 60;
  const pad = (n) => String(n).padStart(2, "0");
  return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
}

function renderTimers() {
  const badge = $("#timer-badge");
  if (!timers.length) {
    badge.hidden = true;
    return;
  }
  const now = (Date.now() + clockSkew) / 1000;
  const soonest = [...timers].sort((a, b) => a.ends - b.ends)[0];
  const left = soonest.ends - now;
  badge.hidden = false;
  badge.classList.toggle("over", left <= 0);
  badge.textContent =
    `⏱ ${esc(soonest.label)} · ` +
    (left > 0 ? `${fmtDuration(left)} left` : `over by ${fmtDuration(-left)}`) +
    (timers.length > 1 ? ` (+${timers.length - 1})` : "");
  badge.title = timers
    .map(
      (t) =>
        `${esc(t.label)}: estimated ${fmtDuration(t.ends - t.started)}, ` +
        (t.ends > now
          ? `${fmtDuration(t.ends - now)} left`
          : `over by ${fmtDuration(now - t.ends)}`),
    )
    .join("\n");
}

setInterval(() => {
  if (timers.length) renderTimers();
}, 1000);

function renderTodo(items) {
  if (!items.length) {
    $("#todo-panel").innerHTML =
      "<em class='dim'>no todo list — hexiel creates one automatically for multi-step tasks</em>";
    return;
  }
  $("#todo-panel").innerHTML = items
    .map((it) => {
      const cls =
        it.state === "x" ? "done" : it.state === "~" ? "doing" : "queued";
      const mark = it.state === "x" ? "☑" : it.state === "~" ? "◐" : "☐";
      return `<div class="task ${cls}">${mark} ${esc(it.text)}</div>`;
    })
    .join("");
}

function renderSidebar(state) {
  $("#mem-summary").textContent = state.memory_index || "no memories yet";
  $("#skills-list").innerHTML =
    (state.skills || [])
      .map(
        (s) =>
          `<div class="side-item" title="${esc(s.description)}">⚡ ${esc(s.name)}</div>`,
      )
      .join("") || "<em class='dim'>none</em>";
  $("#sessions-list").innerHTML = (state.sessions || [])
    .slice(1)
    .map(
      (s) =>
        `<div class="side-item" title="resume id ${esc(s.id)}">${esc(s.preview || s.id)}</div>`,
    )
    .join("");
  const chain = state.toolchain || {};
  $("#toolchain-list").innerHTML =
    `<div class="side-item">${chain.container ? "📦 " + esc(chain.container) : "—"}` +
    (chain.test_runners && chain.test_runners.length
      ? " · ♪ " + esc(chain.test_runners.join(", "))
      : "") +
    "</div>";
  renderBudget(state.budget || []);
}

// The bill of the model at work now: spent / budget, a meter, what is left and when the plan renews,
// today's cost and the pace. Hidden while a model on your own machine works (nothing is billed).
const money = (n) =>
  n >= 1000 ? "$" + Math.round(n).toLocaleString() : "$" + Number(n).toFixed(2);
const shortDay = (iso) =>
  iso
    ? new Date(iso + "T12:00:00").toLocaleDateString(undefined, { month: "short", day: "numeric" })
    : "";
function renderBudget(rows) {
  const head = $("#budget-head");
  const list = $("#budget-list");
  head.hidden = list.hidden = !rows.length;
  list.innerHTML = rows
    .map((r) => {
      const share = r.limit ? r.usd / r.limit : 0;
      const tone = !r.limit ? "" : share >= 1 ? "over" : share >= (r.warn_at || 0.8) ? "warn" : "";
      const figure =
        (r.estimate ? "≈" : "") + money(r.usd) + (r.limit ? " / " + money(r.limit) : "");
      const pct = r.limit ? Math.min(100, r.pct || 0) : 0;
      const detail = [];
      if (r.limit && r.left !== null) detail.push(money(r.left) + " left");
      if (r.limit && r.renews) detail.push("renews " + shortDay(r.renews));
      const runway =
        r.runway && r.runway.startsWith("runs out")
          ? `<div class="budget-detail budget-runway">⚠ ${esc(r.runway)} at this pace</div>`
          : "";
      const title = r.label ? `budget follows your ${r.label}` : "budget from config.toml";
      return (
        `<div class="budget ${tone}" title="${esc(title)}">` +
        `<div class="budget-row"><span class="budget-name">${esc(r.account)}</span>` +
        `<span class="budget-figure">${esc(figure)}${r.label ? ` <small>${esc(r.label)}</small>` : ""}</span></div>` +
        (r.limit
          ? `<div class="budget-meter"><div class="budget-fill" style="width:${pct}%"></div></div>` +
            `<div class="budget-detail">${esc(detail.join(" · "))}<span>${r.pct}%</span></div>`
          : "") +
        `<div class="budget-detail">today ${esc(money(r.today))} · ~${esc(money(r.per_day))}/day</div>` +
        runway +
        "</div>"
      );
    })
    .join("");
}

// ---------------------------------------------------------------- settings

// Ask "this session or permanent?"; resolves to "session" | "permanent" | null.
function askScope(title) {
  return new Promise((resolve) => {
    $("#scope-title").textContent = title;
    $("#scope-back").classList.add("show");
    const done = (scope) => {
      $("#scope-back").classList.remove("show");
      ["#scope-session", "#scope-permanent", "#scope-cancel"].forEach(
        (id) => ($(id).onclick = null),
      );
      document.removeEventListener("keydown", onKey, true);
      resolve(scope);
    };
    const onKey = (ev) => {
      if (ev.key === "Escape") {
        ev.stopPropagation();
        done(null);
      }
    };
    document.addEventListener("keydown", onKey, true);
    $("#scope-session").onclick = () => done("session");
    $("#scope-permanent").onclick = () => done("permanent");
    $("#scope-cancel").onclick = () => done(null);
  });
}

async function changeSetting(key, label, value) {
  const scope = await askScope(`${label} → ${value}`);
  if (!scope) {
    loadSettings();
    return;
  }
  const resp = await (
    await fetch("api/config", {
      method: "POST",
      body: JSON.stringify({ key, value, scope }),
      headers: { "content-type": "application/json" },
    })
  ).json();
  $("#settings-msg").textContent = resp.error
    ? "⚠ " + resp.error
    : "✓ " + resp.message;
  if (resp.rows) renderSettings(resp.rows);
  refreshState();
}

function renderSettings(rows) {
  const fmt = (v) => (v === null || v === undefined ? "" : String(v));
  $("#settings-table tbody").innerHTML = rows
    .map((r, i) => {
      const opts = r.options;
      let cell;
      if (opts === null || opts === undefined) {
        cell = `<input data-i="${i}" value="${esc(fmt(r.value))}" placeholder="(empty)">`;
      } else {
        const all = opts.map(fmt).includes(fmt(r.value))
          ? opts
          : [r.value, ...opts];
        cell =
          `<select data-i="${i}">` +
          all
            .map(
              (o) =>
                `<option value="${esc(fmt(o))}"${fmt(o) === fmt(r.value) ? " selected" : ""}>${esc(fmt(o))}</option>`,
            )
            .join("") +
          "</select>";
      }
      const badge = r.session_only
        ? `<span class="badge session">this session</span>`
        : `<span class="badge saved">saved</span>`;
      return (
        `<tr title="${esc(r.help)}"><td class="label">${esc(r.label)}</td><td>${cell}</td>` +
        `<td class="saved">${esc(fmt(r.saved))}</td><td>${badge}</td></tr>`
      );
    })
    .join("");
  $$("#settings-table select, #settings-table input").forEach((el) => {
    const r = rows[+el.dataset.i];
    const fire = () => {
      if (el.value !== fmt(r.value)) changeSetting(r.key, r.label, el.value);
    };
    if (el.tagName === "SELECT") el.addEventListener("change", fire);
    else
      el.addEventListener("keydown", (ev) => {
        if (ev.key === "Enter") fire();
      });
  });
}

async function loadSettings() {
  const data = await (await fetch("api/config")).json();
  renderSettings(data.rows || []);
}

$("#settings-btn").addEventListener("click", () => {
  $("#settings-msg").textContent = "";
  $("#settings-back").classList.add("show");
  loadSettings();
});
$("#settings-close").addEventListener("click", () =>
  $("#settings-back").classList.remove("show"),
);
document.addEventListener("keydown", (ev) => {
  if (ev.key !== "Escape" || $("#scope-back").classList.contains("show"))
    return;
  $("#settings-back").classList.remove("show");
  $("#prompt-back").classList.remove("show");
});

// ---------------------------------------------------------------- system prompt editor

async function loadPrompt() {
  const d = await (await fetch("api/prompt")).json();
  $("#prompt-source").textContent =
    d.source === "default"
      ? "This is the default prompt hexiel builds from your project and settings. Edit it, then pick where your edit lives (and it applies to the model's very next step)."
      : `Currently shown: an override saved for ${d.source === "session" ? "this session" : d.source === "directory" ? "this directory" : "global use"}. Reset restores the default.`;
  $("#prompt-text").value = d.text || "";
}

async function savePrompt(scope) {
  const text = $("#prompt-text").value.trim();
  if (!text) {
    $("#prompt-msg").textContent =
      "⚠ the prompt can't be empty — Reset to go back to the default";
    return;
  }
  const resp = await (
    await fetch("api/prompt", {
      method: "POST",
      body: JSON.stringify({ text, scope }),
      headers: { "content-type": "application/json" },
    })
  ).json();
  $("#prompt-msg").textContent = resp.error
    ? "⚠ " + resp.error
    : "✓ " + resp.message;
  refreshState();
}

async function resetPrompt() {
  const resp = await (
    await fetch("api/prompt", {
      method: "POST",
      body: JSON.stringify({ action: "reset" }),
      headers: { "content-type": "application/json" },
    })
  ).json();
  $("#prompt-msg").textContent = resp.error
    ? "⚠ " + resp.error
    : "✓ " + resp.message;
  await loadPrompt();
  refreshState();
}

function openPrompt() {
  $("#prompt-msg").textContent = "";
  $("#prompt-back").classList.add("show");
  loadPrompt();
}

$("#prompt-session").addEventListener("click", () => savePrompt("session"));
$("#prompt-dir").addEventListener("click", () => savePrompt("directory"));
$("#prompt-global").addEventListener("click", () => savePrompt("global"));
$("#prompt-reset").addEventListener("click", resetPrompt);
$("#prompt-close").addEventListener("click", () =>
  $("#prompt-back").classList.remove("show"),
);
$("#prompt-cancel").addEventListener("click", () =>
  $("#prompt-back").classList.remove("show"),
);

// ---------------------------------------------------------------- self-heal review
let healFiles = [],
  healSel = 0;

function renderHealDiff() {
  const f = healFiles[healSel];
  $("#heal-diff").innerHTML = !f
    ? ""
    : esc(f.diff || "(binary or empty change)")
        .split("\n")
        .map((line) =>
          line.startsWith("+") && !line.startsWith("+++")
            ? `<span class="add">${line}</span>`
            : line.startsWith("-") && !line.startsWith("---")
              ? `<span class="del">${line}</span>`
              : line.startsWith("@@")
                ? `<span class="hunk">${line}</span>`
                : line,
        )
        .join("\n");
  $$("#heal-files label").forEach((el, i) =>
    el.classList.toggle("sel", i === healSel),
  );
}

function showHealReview(data) {
  healFiles = data.files.map((f) => ({ ...f, selected: true }));
  healSel = 0;
  $("#heal-summary").textContent = data.summary;
  const letter = { modified: "M", added: "A", deleted: "D" };
  $("#heal-files").innerHTML = healFiles
    .map(
      (f, i) =>
        `<label data-i="${i}"><input type="checkbox" checked data-i="${i}"><span class="st ${letter[f.status]}">${letter[f.status] || "?"}</span>` +
        `<span>${esc(f.path)}</span><span class="n">+${f.added} −${f.removed}</span></label>`,
    )
    .join("");
  $$("#heal-files label").forEach((el) =>
    el.addEventListener("click", () => {
      healSel = +el.dataset.i;
      renderHealDiff();
    }),
  );
  $$("#heal-files input").forEach((el) =>
    el.addEventListener("change", () => {
      healFiles[+el.dataset.i].selected = el.checked;
    }),
  );
  renderHealDiff();
  $("#heal-back").classList.add("show");
}

async function decideHeal(choice) {
  const files = healFiles.filter((f) => f.selected).map((f) => f.path);
  const r = await (
    await fetch("api/heal/decide", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ choice, files }),
    })
  ).json();
  if (r.error && !r.kept) {
    alert(r.error);
    return;
  }
  $("#heal-back").classList.remove("show");
  const div = document.createElement("div");
  div.className = "note";
  div.textContent =
    (r.error ? "⚠ " + r.error : "✓ " + r.message) +
    (r.restarting ? " — restarting…" : "");
  $("#chat").appendChild(div);
  if (r.restarting) {
    const wait = async () => {
      try {
        await fetch("api/state");
        location.reload();
      } catch {
        setTimeout(wait, 1000);
      }
    };
    setTimeout(wait, 2500);
  }
}
["send", "keep", "discard", "later"].forEach((c) =>
  $(`#heal-${c}`).addEventListener("click", () => decideHeal(c)),
);

// ---------------------------------------------------------------- live model picker
let pickerItems = [],
  pickerSel = 0;

function fuzzy(q, text) {
  let i = 0;
  text = text.toLowerCase();
  for (const ch of q.toLowerCase().replace(/\s/g, "")) {
    i = text.indexOf(ch, i);
    if (i < 0) return false;
    i++;
  }
  return true;
}

function renderPicker(data) {
  const q = $("#picker-search").value.trim();
  pickerItems = [];
  let html = "";
  for (const g of data.groups || []) {
    const ms = g.models.filter(
      (m) => !q || fuzzy(q, `${m.model} ${g.label} ${m.profile}`),
    );
    if (!ms.length) continue;
    html += `<div class="group">${esc(g.label)}</div>`;
    for (const m of ms) {
      const idx = pickerItems.push(m) - 1;
      html +=
        `<div class="item${idx === pickerSel ? " sel" : ""}" data-i="${idx}"><span>${esc(m.model)}</span>` +
        (m.detail ? `<span class="meta">${esc(m.detail)}</span>` : "") +
        (m.profile
          ? `<span class="meta">profile ${esc(m.profile)}</span>`
          : "") +
        (m.current ? `<span class="cur">● current</span>` : "") +
        `</div>`;
    }
  }
  $("#picker-list").innerHTML =
    html || "<div class='dim' style='padding:10px'>no matching models</div>";
  $$("#picker-list .item").forEach((el) =>
    el.addEventListener("click", () => choosePicked(+el.dataset.i)),
  );
  const errs = Object.entries(data.errors || {}).map(
    ([k, v]) => `<span class="err">✗ ${esc(k)}: ${esc(v)}</span>`,
  );
  const n = (data.groups || []).reduce((a, g) => a + g.models.length, 0);
  $("#picker-status").innerHTML = [`${n} model(s) available now`, ...errs].join(
    " · ",
  );
}

let pickerData = { groups: [] };
async function openPicker() {
  $("#picker-search").value = "";
  pickerSel = 0;
  $("#picker-list").innerHTML =
    "<div class='dim' style='padding:10px'>asking every provider what's available…</div>";
  $("#picker-status").textContent = "";
  $("#picker-back").classList.add("show");
  $("#picker-search").focus();
  pickerData = await (await fetch("api/models/live")).json(); // fresh every time — never cached
  renderPicker(pickerData);
}

async function choosePicked(i) {
  const m = pickerItems[i];
  if (!m) return;
  $("#picker-back").classList.remove("show");
  const scope = await askScope(`Switch to ${m.model}`);
  if (!scope) return;
  const r = await (
    await fetch("api/models/select", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ id: m.id, scope }),
    })
  ).json();
  const div = document.createElement("div");
  div.className = "note";
  div.textContent = r.error ? "⚠ " + r.error : "✓ " + r.message;
  $("#chat").appendChild(div);
  refreshState();
}

$("#model-btn").addEventListener("click", openPicker);
$("#picker-close").addEventListener("click", () =>
  $("#picker-back").classList.remove("show"),
);
$("#picker-search").addEventListener("input", () => {
  pickerSel = 0;
  renderPicker(pickerData);
});
$("#picker-search").addEventListener("keydown", (ev) => {
  if (ev.key === "ArrowDown") {
    pickerSel = Math.min(pickerSel + 1, pickerItems.length - 1);
    renderPicker(pickerData);
    ev.preventDefault();
  } else if (ev.key === "ArrowUp") {
    pickerSel = Math.max(pickerSel - 1, 0);
    renderPicker(pickerData);
    ev.preventDefault();
  } else if (ev.key === "Enter") {
    choosePicked(pickerSel);
    ev.preventDefault();
  } else if (ev.key === "Escape") {
    $("#picker-back").classList.remove("show");
  }
});
document.addEventListener("keydown", (ev) => {
  if ((ev.ctrlKey || ev.metaKey) && ev.key.toLowerCase() === "p") {
    ev.preventDefault();
    openPicker();
  }
});
$("#clear-btn").addEventListener("click", async () => {
  if (!confirm("Clear this conversation?")) return;
  await fetch("api/clear", { method: "POST" });
  $("#chat").innerHTML = "";
  renderWelcome();
  refreshState();
});
$("#compact-btn").addEventListener("click", async () => {
  await fetch("api/compact", { method: "POST" });
  const div = document.createElement("div");
  div.className = "note";
  div.textContent = "compacting…";
  $("#chat").appendChild(div);
});

// composer
const input = $("#input");

// ---------------------------------------------------------------- slash menu
let slashCommands = [],
  slashItems = [],
  slashSel = 0;
fetch("api/commands")
  .then((r) => r.json())
  .then((d) => {
    slashCommands = d.commands || [];
    if (location.hash === "#slash") {
      input.value = "/u";
      renderSlash();
    } // demo / screenshots
  })
  .catch(() => {});
const CLIENT_COMMANDS = {
  model: () => openPicker(),
  config: () => $("#settings-btn").click(),
  prompt: () => openPrompt(),
  update: () => {
    const b = $("#update-btn");
    b.style.display ? checkUpdate() : b.click();
  },
};

function renderSlash() {
  const text = input.value;
  const menu = $("#slash-menu");
  if (!text.startsWith("/") || text.includes(" ") || text.includes("\n")) {
    menu.hidden = true;
    slashItems = [];
    return;
  }
  const q = text.slice(1).toLowerCase();
  slashItems = slashCommands
    .filter((c) => c.name.startsWith(q))
    .concat(
      q.length >= 2
        ? slashCommands.filter(
            (c) => !c.name.startsWith(q) && c.name.includes(q),
          )
        : [],
    );
  if (!slashItems.length) {
    menu.hidden = true;
    return;
  }
  slashSel = Math.min(slashSel, slashItems.length - 1);
  menu.innerHTML = slashItems
    .map(
      (c, i) =>
        `<div class="row${i === slashSel ? " sel" : ""}" data-i="${i}">` +
        `<span class="name">/${esc(c.name)}</span><span class="args">${esc(c.args || "")}</span>` +
        `<span class="desc">${esc(c.desc || "")}</span></div>`,
    )
    .join("");
  $$("#slash-menu .row").forEach((el) =>
    el.addEventListener("mousedown", (ev) => {
      ev.preventDefault();
      pickSlash(+el.dataset.i, true);
    }),
  );
  menu.hidden = false;
}

function pickSlash(i, run) {
  const c = slashItems[i];
  if (!c) return;
  $("#slash-menu").hidden = true;
  if (CLIENT_COMMANDS[c.name]) {
    input.value = "";
    CLIENT_COMMANDS[c.name]();
    return;
  }
  if (c.args || !run) {
    input.value = `/${c.name} `;
    input.focus();
    return;
  }
  input.value = `/${c.name}`;
  submit();
}

input.addEventListener("keydown", (ev) => {
  if (!$("#slash-menu").hidden && slashItems.length) {
    if (ev.key === "ArrowDown") {
      slashSel = (slashSel + 1) % slashItems.length;
      renderSlash();
      ev.preventDefault();
      return;
    }
    if (ev.key === "ArrowUp") {
      slashSel = (slashSel - 1 + slashItems.length) % slashItems.length;
      renderSlash();
      ev.preventDefault();
      return;
    }
    if (ev.key === "Tab") {
      pickSlash(slashSel, false);
      ev.preventDefault();
      return;
    }
    if (ev.key === "Enter" && !ev.shiftKey) {
      pickSlash(slashSel, true);
      ev.preventDefault();
      return;
    }
    if (ev.key === "Escape") {
      $("#slash-menu").hidden = true;
      return;
    }
  }
  if (ev.key === "Enter" && !ev.shiftKey) {
    ev.preventDefault();
    submit();
  }
});
const FILE_TYPES = [
  "image/png",
  "image/jpeg",
  "image/webp",
  "image/gif",
  "application/pdf",
];
let attached = []; // images and PDFs waiting to be sent with the next message
async function addFile(file) {
  try {
    const res = await (
      await fetch("api/paste-image", {
        method: "POST",
        headers: { "content-type": file.type, "x-filename": file.name || "" },
        body: file,
      })
    ).json();
    if (!res.path) throw new Error(res.error || "upload failed");
    const ref = res.path.includes(" ") ? `"${res.path}" ` : `${res.path} `;
    input.setRangeText(ref, input.selectionStart, input.selectionEnd, "end");
    attached.push(res);
    renderAttached();
    input.dispatchEvent(new Event("input"));
  } catch (e) {
    alert(`could not attach ${file.name || "file"}: ${e.message}`);
  }
}
function renderAttached() {
  const box = $("#attached");
  box.innerHTML = "";
  attached.forEach((m, i) => {
    const chip = document.createElement("span");
    chip.className = "chip";
    if (m.kind === "image") {
      const img = document.createElement("img");
      img.src = mediaUrl(m);
      chip.append(img);
    } else chip.append("📄 ");
    chip.append(m.name);
    chip.addEventListener("click", () => openViewer(m));
    const x = document.createElement("button");
    x.type = "button";
    x.textContent = "✕";
    x.title = "Remove";
    x.addEventListener("click", (ev) => {
      ev.stopPropagation();
      input.value = input.value.replace(
        m.path.includes(" ") ? `"${m.path}" ` : `${m.path} `,
        "",
      );
      attached.splice(i, 1);
      renderAttached();
    });
    chip.append(x);
    box.append(chip);
  });
  box.hidden = attached.length === 0;
}
input.addEventListener("paste", async (ev) => {
  const files = [...(ev.clipboardData?.files || [])].filter((f) =>
    FILE_TYPES.includes(f.type),
  );
  if (!files.length) return; // plain text pastes normally
  ev.preventDefault();
  for (const f of files) await addFile(f);
});
for (const type of ["dragenter", "dragover"])
  document.addEventListener(type, (ev) => {
    if ([...(ev.dataTransfer?.types || [])].includes("Files")) {
      ev.preventDefault();
      document.body.classList.add("dropping");
    }
  });
document.addEventListener("dragleave", (ev) => {
  if (!ev.relatedTarget) document.body.classList.remove("dropping");
});
document.addEventListener("drop", async (ev) => {
  document.body.classList.remove("dropping");
  const files = [...(ev.dataTransfer?.files || [])].filter((f) =>
    FILE_TYPES.includes(f.type),
  );
  if (!files.length) return;
  ev.preventDefault();
  for (const f of files) await addFile(f);
  input.focus();
});
input.addEventListener("input", () => {
  slashSel = 0;
  renderSlash();
});
input.addEventListener("input", () => {
  input.style.height = "auto";
  input.style.height = Math.min(input.scrollHeight, 200) + "px";
});
function submit() {
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  input.style.height = "auto";
  document.querySelectorAll("#chat .welcome").forEach((w) => w.remove()); // the empty-chat card goes once the chat starts
  const div = document.createElement("div");
  div.className = "msg user";
  div.innerHTML = `<div class="bubble">${esc(text)}</div>`;
  const sent = attached.filter((m) => text.includes(m.path));
  if (sent.length) div.querySelector(".bubble").append(mediaStrip(sent));
  attached = [];
  renderAttached();
  $("#chat").appendChild(div);
  busy = true;
  updateSendButton();
  sendWs({ t: "send", text });
}
$("#send").addEventListener("click", submit);
$("#stop").addEventListener("click", stopTurn);

connect();
refreshState();
setInterval(refreshState, 20000);

// ---------------------------------------------------------------- download counter
async function loadDownloadCount() {
  const badge = $("#download-badge");
  const count = $("#download-count");
  try {
    const r = await fetch("/api/stats");
    if (!r.ok) throw new Error("status " + r.status);
    const data = await r.json();
    const n = Number(data.downloads);
    if (!n) {
      badge.hidden = true;
      return;
    }
    count.textContent = n.toLocaleString();
    badge.hidden = false;
  } catch {
    badge.hidden = true;
  }
}
loadDownloadCount();

// ---------------------------------------------------------------- self-update

async function checkUpdate() {
  try {
    const info = await (await fetch("api/update")).json();
    const btn = $("#update-btn");
    if (info.available) {
      btn.textContent = `⬆ Update to ${info.latest}`;
      btn.title = `You have ${info.current}. Install ${info.latest} and restart (your conversation is kept).`;
      btn.style.display = "";
    } else {
      btn.style.display = "none";
    }
  } catch {
    /* offline */
  }
}
$("#update-btn").addEventListener("click", async () => {
  const btn = $("#update-btn");
  if (!confirm(`${btn.title}\n\nUpdate now?`)) return;
  btn.disabled = true;
  btn.textContent = "updating…";
  const r = await (await fetch("api/update", { method: "POST" })).json();
  const div = document.createElement("div");
  div.className = "note";
  div.textContent =
    (r.ok ? "✓ " : "⚠ ") + r.log + (r.restarting ? "\nrestarting…" : "");
  $("#chat").appendChild(div);
  if (r.restarting) {
    // wait for the new server, then reload onto the new UI
    const wait = async () => {
      try {
        await fetch("api/state");
        location.reload();
      } catch {
        setTimeout(wait, 1000);
      }
    };
    setTimeout(wait, 2500);
  } else {
    btn.disabled = false;
    checkUpdate();
  }
});
checkUpdate();

// deep link: /#settings opens the settings panel (bookmarks, screenshots)
if (location.hash === "#settings") $("#settings-btn").click();
if (location.hash === "#models") openPicker();

// on phones the desktop hint row is hidden, so keep the placeholder itself short
// (it fits the smaller textarea instead of being clipped mid-sentence)
if (matchMedia("(max-width: 760px)").matches) {
  $("#input").placeholder = "Ask hexiel to build, fix, research…";
}

// ---------------------------------------------------------------- /remote-control sign-in
function closeRemoteLogin() {
  $("#remote-back").classList.remove("show");
  $("#remote-password").value = "";
}
$("#remote-close").addEventListener("click", closeRemoteLogin);
async function remoteLogin() {
  const msg = $("#remote-msg");
  msg.textContent = "signing in…";
  try {
    const res = await fetch("/api/remote/login", {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        email: $("#remote-email").value,
        password: $("#remote-password").value,
      }),
    });
    const r = await res.json();
    if (r.error) {
      msg.textContent = "⚠ " + r.error;
      return;
    }
    closeRemoteLogin();
    msg.textContent = "";
    const div = document.createElement("div");
    div.className = "note";
    div.textContent = "✓ " + r.message;
    $("#chat").appendChild(div);
  } catch (e) {
    msg.textContent = "⚠ " + e;
  }
}
$("#remote-go").addEventListener("click", remoteLogin);
$("#remote-password").addEventListener("keydown", (ev) => {
  if (ev.key === "Enter") remoteLogin();
});

// ---------------------------------------------------------------- mobile drawer
// On small screens the sidebar becomes an overlay drawer behind the ☰ button.
const closeDrawer = () => document.body.classList.remove("side-open");
$("#menu-btn").addEventListener("click", () =>
  document.body.classList.toggle("side-open"),
);
$("#side-back").addEventListener("click", closeDrawer);
document.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") closeDrawer();
});
// opening any topbar panel also folds the drawer back in
["#model-btn", "#compact-btn", "#clear-btn", "#settings-btn"].forEach((sel) =>
  $(sel).addEventListener("click", closeDrawer),
);
// ---------------------------------------------------------------- welcome card (empty chat)

function renderWelcome() {
  if ($("#chat").children.length) return;
  const project = (document.title.split("·")[1] || "").trim() || "this project";
  const div = document.createElement("div");
  div.className = "welcome";
  div.innerHTML =
    `<div class="welcome-title"><b>hexiel</b> <span class="dim">· your codebase's guardian angel</span></div>` +
    `<div class="dim">Ask a question, describe a change, or type <b>/</b> for commands.</div>` +
    `<div class="welcome-examples">` +
    ["explain how this project is structured", "fix the failing tests", "what does this spreadsheet say about last month?",
     "review my last commit"].map((t) => `<button class="example">❯ ${esc(t)}</button>`).join("") +
    `</div>` +
    `<div class="dim small">Enter sends · Shift+Enter adds a line · paste or drop an image to show it · ` +
    `<a href="#setup" id="welcome-setup">Setup</a> stores keys and picks a model · <a href="#health" id="welcome-health">Health</a> checks everything</div>`;
  $("#chat").appendChild(div);
  div.querySelectorAll(".example").forEach((b) =>
    b.addEventListener("click", () => {
      $("#input").value = b.textContent.replace(/^❯\s*/, "");
      $("#input").focus();
    }),
  );
  div.querySelector("#welcome-setup").addEventListener("click", (e) => { e.preventDefault(); openSetup(); });
  div.querySelector("#welcome-health").addEventListener("click", (e) => { e.preventDefault(); openHealth(); });
}

// ---------------------------------------------------------------- Setup page (keys, model, budget, import)

async function openSetup() {
  $("#setup-back").classList.add("show");
  $("#setup-msg").textContent = "";
  const data = await (await fetch("api/setup")).json();
  renderSetup(data);
}

function renderSetup(data) {
  const keys = data.keys || [];
  $("#setup-keys tbody").innerHTML = keys
    .map(
      (k) =>
        `<tr><td class="label">${esc(k.env)}<div class="dim small">${esc(k.profiles.join(", "))}</div></td>` +
        `<td>${k.set ? `<span class="badge saved">${esc(k.masked)}</span> <span class="dim small">${esc(k.source)}</span>` : `<span class="badge session">not set</span>`}</td>` +
        `<td><input type="password" data-env="${esc(k.env)}" placeholder="paste a key" autocomplete="off"> ` +
        `<button class="small" data-save="${esc(k.env)}">Save</button></td></tr>`,
    )
    .join("");
  $("#setup-keys").querySelectorAll("button[data-save]").forEach((b) =>
    b.addEventListener("click", async () => {
      const env = b.dataset.save;
      const input = $("#setup-keys").querySelector(`input[data-env="${env}"]`);
      const value = input.value.trim();
      if (!value) return;
      const r = await (
        await fetch("api/auth", { method: "POST", body: JSON.stringify({ env, value }), headers: { "content-type": "application/json" } })
      ).json();
      $("#setup-msg").textContent = r.error ? "⚠ " + r.error : "✓ " + r.message;
      input.value = "";
      openSetup();
    }),
  );
  const sel = $("#setup-default");
  sel.innerHTML = (data.profiles || [])
    .map((p) => `<option value="${esc(p.name)}"${p.name === data.default ? " selected" : ""}>${esc(p.name)} — ${esc(p.model)}${p.ready ? "" : " (no key)"}</option>`)
    .join("");
  sel.onchange = async () => {
    const r = await (
      await fetch("api/config", { method: "POST", body: JSON.stringify({ key: "default", value: sel.value, scope: "permanent" }), headers: { "content-type": "application/json" } })
    ).json();
    $("#setup-msg").textContent = r.error ? "⚠ " + r.error : "✓ " + r.message;
    refreshState();
  };
  $("#setup-budget tbody").innerHTML = (data.budget || [])
    .map(
      (b) =>
        `<tr><td class="label">${esc(b.account)}</td><td>${esc(b.limit ? "$" + b.limit : "—")}${b.label ? ` <span class="dim small">${esc(b.label)}</span>` : ""}</td>` +
        `<td><input type="number" min="0" step="1" data-account="${esc(b.account)}" placeholder="$ a cycle"> ` +
        `<button class="small" data-limit="${esc(b.account)}">Save</button></td>` +
        `<td><label><input type="checkbox" data-stop="${esc(b.account)}"${b.stop_at ? " checked" : ""}> stop at 100%</label></td></tr>`,
    )
    .join("");
  $("#setup-budget").querySelectorAll("button[data-limit]").forEach((b) =>
    b.addEventListener("click", async () => {
      const account = b.dataset.limit;
      const input = $("#setup-budget").querySelector(`input[data-account="${account}"]`);
      if (!input.value) return;
      const r = await (
        await fetch("api/setup/budget", { method: "POST", body: JSON.stringify({ account, limit: Number(input.value) }), headers: { "content-type": "application/json" } })
      ).json();
      $("#setup-msg").textContent = r.error ? "⚠ " + r.error : "✓ " + r.message;
      openSetup();
    }),
  );
  $("#setup-budget").querySelectorAll("input[data-stop]").forEach((c) =>
    c.addEventListener("change", async () => {
      const r = await (
        await fetch("api/setup/budget", { method: "POST", body: JSON.stringify({ account: c.dataset.stop, stop_at: c.checked ? 1.0 : 0 }), headers: { "content-type": "application/json" } })
      ).json();
      $("#setup-msg").textContent = r.error ? "⚠ " + r.error : "✓ " + r.message;
    }),
  );
  $("#setup-findings").textContent = data.findings && data.findings.length ? data.findings.join("\n") : "nothing found yet — click Import to look";
}

$("#setup-import").addEventListener("click", async () => {
  $("#setup-findings").textContent = "looking for keys and agents on this machine …";
  const r = await (await fetch("api/import", { method: "POST" })).json();
  $("#setup-findings").textContent = r.report || r.error || "";
  openSetup();
});
$("#setup-btn").addEventListener("click", openSetup);
$("#setup-close").addEventListener("click", () => $("#setup-back").classList.remove("show"));

// ---------------------------------------------------------------- Health page (the doctor)

async function openHealth() {
  $("#health-back").classList.add("show");
  $("#health-body").innerHTML = `<div class="dim">running the checks …</div>`;
  const data = await (await fetch("api/doctor")).json();
  const groups = {};
  for (const c of data.checks || []) (groups[c.group] = groups[c.group] || []).push(c);
  $("#health-body").innerHTML =
    Object.entries(groups)
      .map(
        ([g, rows]) =>
          `<h5>${esc(g)}</h5>` +
          rows
            .map(
              (c) =>
                `<div class="check ${esc(c.level)}"><span class="lvl">${esc(c.level.toUpperCase())}</span> ${esc(c.label)}` +
                (c.detail ? ` <span class="dim">— ${esc(c.detail)}</span>` : "") +
                (c.advice && c.advice.length ? `<div class="advice">${c.advice.map((a) => "→ " + esc(a)).join("<br>")}</div>` : "") +
                `</div>`,
            )
            .join(""),
      )
      .join("") + `<div class="dim" style="margin-top:8px">${esc(data.summary || "")}</div>`;
}
$("#health-btn").addEventListener("click", openHealth);
$("#health-close").addEventListener("click", () => $("#health-back").classList.remove("show"));
if (location.hash === "#setup") openSetup();
if (location.hash === "#health") openHealth();
