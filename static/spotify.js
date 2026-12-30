const $ = (id) => document.getElementById(id);

const LINK_TTL_MS = 24 * 60 * 60 * 1000;

let token = null; // the loaded Master Crate, on the server
let tags = []; // [{tag, count, raw_count, owned_count, parts, new_count, sends}]
const rowState = {}; // tag -> {busy, message, isError}
let batchRunning = false;
let stopRequested = false;

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function setStatus(el, message, isError = false) {
  el.textContent = message;
  el.classList.toggle("error", isError);
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function api(url, body) {
  const res = await fetch(url, body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  let data = {};
  try {
    data = await res.json();
  } catch (err) {
    // non-JSON error page
  }
  return { ok: res.ok, status: res.status, data };
}

function expiresAt(send, part) {
  const parsed = Date.parse(part?.expires_at || "");
  if (!Number.isNaN(parsed)) return parsed;
  return Date.parse(send.created_at) + LINK_TTL_MS;
}

function formatWhen(ms) {
  return new Date(ms).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

function partsHtml(send) {
  return send.parts
    .map((p) => {
      const expired = Date.now() > expiresAt(send, p);
      const note = expired
        ? `<span class="link-expired">Expired ${formatWhen(expiresAt(send, p))}. Generate a new link.</span>`
        : `<span class="track-sub link-note">Valid until ${formatWhen(expiresAt(send, p))} (24 hours)</span>`;
      return `<div class="send-link">
          <a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.title)}</a>
          <span class="track-sub">${p.track_count} ${p.track_count === 1 ? "track" : "tracks"}</span>
          <button type="button" class="secondary copy-btn" data-url="${esc(p.url)}">Copy</button>
          ${note}
        </div>`;
    })
    .join("");
}

function currentSends(sends) {
  // The newest full send plus any "new tracks" sends after it, newest first.
  const out = [];
  for (const send of sends || []) {
    out.push(send);
    if (send.mode !== "new") break;
  }
  return out;
}

function lastSentHtml(t) {
  const sends = currentSends(t.sends);
  if (!sends.length) return `<span class="track-sub">Not sent yet</span>`;
  return sends
    .map((send) => {
      const when = formatWhen(Date.parse(send.created_at));
      const label = send.mode === "new" ? "New tracks sent" : "Sent";
      return `<span class="track-line">${label} ${esc(when)}</span>${partsHtml(send)}`;
    })
    .join("");
}

function renderTags() {
  const body = $("tags_table").querySelector("tbody");
  body.innerHTML = "";
  for (const t of tags) {
    const state = rowState[t.tag] || {};
    const details = [`${t.raw_count} rows`];
    if (t.owned_count) details.push(`${t.owned_count} owned, skipped`);
    if (t.parts > 1) details.push(`${t.parts} parts`);
    const newBtn = t.sends?.length && t.new_count
      ? `<button type="button" class="secondary send-btn" data-mode="new">Send ${t.new_count} new</button>`
      : "";
    const newNote = t.sends?.length
      ? `<span class="track-sub">${t.new_count ? `${t.new_count} added since last send` : "Nothing new since last send"}</span>`
      : "";
    const tr = document.createElement("tr");
    tr.dataset.tag = t.tag;
    tr.innerHTML = `
      <td><span class="track-line">${esc(t.tag)}</span><span class="track-sub">${esc(t.playlist_title)}</span></td>
      <td class="num"><span class="track-line">${t.count}</span><span class="track-sub">${details.join(" · ")}</span></td>
      <td>${lastSentHtml(t)}${newNote}
        ${state.message ? `<div class="status ${state.isError ? "error" : ""}" style="margin-left:0;">${esc(state.message)}</div>` : ""}
      </td>
      <td class="actions">
        <button type="button" class="send-btn" data-mode="all" ${state.busy || batchRunning || !t.count ? "disabled" : ""}>Generate link</button>
        ${newBtn}
      </td>`;
    body.appendChild(tr);
  }
  const total = tags.reduce((n, t) => n + t.count, 0);
  const sent = tags.filter((t) => t.sends?.length).length;
  $("tags_summary").textContent =
    `${tags.length} tags, ${total} tracks after dedupe. ${sent} of ${tags.length} sent before.`;
}

function renderHistory(history) {
  const entries = Object.entries(history || {});
  $("history_panel").classList.toggle("hidden", !entries.length || !!token);
  $("history_list").innerHTML = entries
    .map(([tag, sends]) => `<div class="source-row" style="display:block;">
        <span class="track-line"><strong>${esc(tag)}</strong> · sent ${esc(formatWhen(Date.parse(sends[0].created_at)))}</span>
        ${currentSends(sends).map(partsHtml).join("")}
      </div>`)
    .join("");
}

function renderLastResponse(raw) {
  if (raw) $("last_response").textContent = JSON.stringify(raw, null, 2);
}

async function waitForSlot(onWait) {
  // The server also enforces the limit; this just shows the wait.
  for (;;) {
    const { data } = await api("/api/spotify/throttle");
    const wait = Math.ceil(data.wait_seconds || 0);
    if (wait <= 0 || stopRequested) return;
    onWait(wait);
    await sleep(Math.min(wait, 5) * 1000);
  }
}

async function sendTag(tag, mode, { retryOn429 = false, onWait = () => {} } = {}) {
  rowState[tag] = { busy: true, message: mode === "new" ? "Sending new tracks..." : "Generating link..." };
  renderTags();
  let attempt = 0;
  for (;;) {
    const { ok, status, data } = await api("/api/spotify/send", { token, tag, mode });
    if (data.tag) {
      const i = tags.findIndex((t) => t.tag === tag);
      if (i >= 0) tags[i] = data.tag;
    }
    const fresh = await api("/api/spotify/history");
    renderLastResponse(fresh.data.last_response);
    if (ok) {
      rowState[tag] = { message: "" };
      renderTags();
      return true;
    }
    if (status === 429 && retryOn429 && attempt === 0 && !stopRequested) {
      attempt += 1;
      const wait = Math.ceil(data.retry_after || 60);
      for (let s = wait; s > 0 && !stopRequested; s--) {
        onWait(s);
        await sleep(1000);
      }
      continue;
    }
    rowState[tag] = { message: data.error || `Failed (${status})`, isError: true };
    renderTags();
    return false;
  }
}

$("mc_file").addEventListener("change", async () => {
  const file = $("mc_file").files[0];
  if (file) $("mc_input").value = await file.text();
});

$("load_btn").addEventListener("click", async () => {
  setStatus($("load_status"), "Loading...");
  $("load_btn").disabled = true;
  try {
    const { ok, data } = await api("/api/spotify/load", {
      input_text: $("mc_input").value,
      skip_owned: $("skip_owned").checked,
      library_dir: $("library_dir").value.trim(),
    });
    if (!ok) throw new Error(data.error || "Couldn't load the Master Crate");
    token = data.token;
    tags = data.tags;
    Object.keys(rowState).forEach((k) => delete rowState[k]);
    const skipped = data.skipped_rows ? ` Skipped ${data.skipped_rows} ${data.skipped_rows === 1 ? "row" : "rows"} missing an artist, track or tag.` : "";
    setStatus($("load_status"), `Read ${data.total_rows} rows.${skipped}`);
    $("tags_panel").classList.remove("hidden");
    $("history_panel").classList.add("hidden");
    renderTags();
  } catch (err) {
    setStatus($("load_status"), err.message, true);
  } finally {
    $("load_btn").disabled = false;
  }
});

$("tags_table").addEventListener("click", async (event) => {
  const btn = event.target.closest("button");
  if (!btn) return;
  if (btn.classList.contains("copy-btn")) return; // handled below
  if (!btn.classList.contains("send-btn") || batchRunning) return;
  const tag = btn.closest("tr").dataset.tag;
  stopRequested = false;
  await waitForSlot((s) => {
    rowState[tag] = { busy: true, message: `Waiting ${s}s for Soundiiz's rate limit (10 a minute)...` };
    renderTags();
  });
  await sendTag(tag, btn.dataset.mode);
});

$("generate_all_btn").addEventListener("click", async () => {
  const queue = tags.filter((t) => t.count > 0).map((t) => t.tag);
  if (!queue.length) return;
  batchRunning = true;
  stopRequested = false;
  $("generate_all_btn").disabled = true;
  $("stop_all_btn").disabled = false;
  $("batch_progress_wrap").classList.remove("hidden");
  renderTags();

  let done = 0;
  let failed = 0;
  const progress = (msg) => {
    $("batch_progress").style.width = `${Math.round((done / queue.length) * 100)}%`;
    setStatus($("batch_status"), msg);
  };
  for (const tag of queue) {
    if (stopRequested) break;
    await waitForSlot((s) => progress(`${done} of ${queue.length} done. Waiting ${s}s for Soundiiz's rate limit (10 a minute)...`));
    if (stopRequested) break;
    progress(`${done} of ${queue.length} done. Generating "${tag}"...`);
    const ok = await sendTag(tag, "all", {
      retryOn429: true,
      onWait: (s) => progress(`Soundiiz asked to slow down. Retrying "${tag}" in ${s}s...`),
    });
    done += 1;
    if (!ok) failed += 1;
  }
  const failNote = failed ? ` ${failed} failed; see the red notes below and click Generate link to retry.` : "";
  progress(`${stopRequested ? "Stopped. " : ""}${done - failed} of ${queue.length} links made.${failNote}`);
  batchRunning = false;
  $("generate_all_btn").disabled = false;
  $("stop_all_btn").disabled = true;
  renderTags();
});

$("stop_all_btn").addEventListener("click", () => {
  stopRequested = true;
  $("stop_all_btn").disabled = true;
});

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch (err) {
    // The desktop app's webview may not allow the async clipboard API.
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

document.addEventListener("click", async (event) => {
  const btn = event.target.closest(".copy-btn");
  if (!btn) return;
  const ok = await copyText(btn.dataset.url);
  btn.textContent = ok ? "Copied" : "Copy failed";
  setTimeout(() => (btn.textContent = "Copy"), 1500);
});

(async function init() {
  const { data } = await api("/api/spotify/history");
  if (data.source) $("mc_input").value = data.source;
  renderHistory(data.tags);
  renderLastResponse(data.last_response);
})();
