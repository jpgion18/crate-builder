function $(id) {
  return document.getElementById(id);
}

function setStatus(el, message, isError = false) {
  el.textContent = message;
  el.classList.toggle("error", isError);
}

let lastResults = null;
let sortKey = "artist";
let sortDir = 1;
let pollTimer = null;

$("en_help_btn").addEventListener("click", () => {
  const open = $("en_help").classList.toggle("hidden") === false;
  $("en_help_btn").setAttribute("aria-expanded", String(open));
});

// ---------------------------------------------------------------- crates

function renderNode(node) {
  const li = document.createElement("li");
  const label = document.createElement("label");
  const box = document.createElement("input");
  box.type = "checkbox";
  if (node.ref) box.dataset.ref = node.ref;
  box.addEventListener("change", () => {
    li.querySelectorAll("ul input[type=checkbox]").forEach((child) => {
      child.checked = box.checked;
    });
  });
  label.appendChild(box);
  label.appendChild(document.createTextNode(" " + node.name));
  if (node.ref) {
    const count = document.createElement("span");
    count.className = "track-count";
    count.textContent = `${node.track_count}`;
    label.appendChild(count);
  }
  li.appendChild(label);
  if (node.children.length) {
    const ul = document.createElement("ul");
    node.children.forEach((child) => ul.appendChild(renderNode(child)));
    li.appendChild(ul);
  }
  return li;
}

async function loadCrates() {
  const tree = $("en_crate_tree");
  tree.innerHTML = "";
  setStatus($("en_crates_status"), "Loading crates...");
  try {
    const res = await fetch(`/api/rekordbox/crates?serato_dir=${encodeURIComponent(seratoDir())}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
    const ul = document.createElement("ul");
    data.crates.forEach((node) => ul.appendChild(renderNode(node)));
    tree.appendChild(ul);
    setStatus($("en_crates_status"), `${data.count} crate${data.count === 1 ? "" : "s"}. Tick some, or leave all unticked for your whole library.`);
  } catch (err) {
    setStatus($("en_crates_status"), err.message, true);
  }
}

function seratoDir() {
  return $("serato_dir").value.trim();
}

function selectedCrates() {
  return Array.from($("en_crate_tree").querySelectorAll("input[type=checkbox][data-ref]:checked")).map(
    (box) => box.dataset.ref,
  );
}

function request() {
  return {
    serato_dir: seratoDir(),
    crates: selectedCrates(),
    high_words: $("en_high_words").value,
    low_words: $("en_low_words").value,
  };
}

$("en_load_btn").addEventListener("click", loadCrates);
$("en_none_btn").addEventListener("click", () => {
  $("en_crate_tree").querySelectorAll("input[type=checkbox]").forEach((box) => {
    box.checked = false;
  });
});

// ---------------------------------------------------------------- run

async function postJson(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || `Request failed (${res.status})`);
  return data;
}

$("en_start_btn").addEventListener("click", async () => {
  try {
    const data = await postJson("/api/energy/start", { ...request(), reanalyze: $("en_reanalyze").checked });
    if (data.queued === 0) {
      setStatus($("en_status"), `All ${data.selected} tracks are already analyzed.`);
      await showResults();
      return;
    }
    setStatus($("en_status"), `Analyzing ${data.queued} of ${data.selected} tracks...`);
    startPolling();
  } catch (err) {
    setStatus($("en_status"), err.message, true);
  }
});

$("en_stop_btn").addEventListener("click", async () => {
  await postJson("/api/energy/stop");
  setStatus($("en_status"), "Stopping after the current track...");
});

function startPolling() {
  $("en_start_btn").disabled = true;
  $("en_stop_btn").disabled = false;
  clearInterval(pollTimer);
  pollTimer = setInterval(poll, 1000);
}

async function poll() {
  const res = await fetch("/api/energy/status");
  const s = await res.json();
  if (s.status === "running") {
    const failed = s.failed ? `, ${s.failed} couldn't be read` : "";
    setStatus($("en_status"), `${s.done} of ${s.total} analyzed${failed}. Now: ${s.current || "..."}`);
    return;
  }
  clearInterval(pollTimer);
  $("en_start_btn").disabled = false;
  $("en_stop_btn").disabled = true;
  const verb = s.status === "stopped" ? "Stopped" : "Done";
  setStatus($("en_status"), `${verb}: ${s.done} of ${s.total} analyzed.`);
  await showResults();
}

// ---------------------------------------------------------------- results

$("en_results_btn").addEventListener("click", showResults);
$("en_flagged_only").addEventListener("change", renderTable);

async function showResults() {
  try {
    lastResults = await postJson("/api/energy/results", request());
  } catch (err) {
    setStatus($("en_status"), err.message, true);
    return;
  }
  const c = lastResults.counts;
  const cal = lastResults.calibration;
  const parts = [`${c.analyzed} of ${lastResults.total} analyzed`];
  if (c.pending) parts.push(`${c.pending} not yet`);
  if (c.skipped) parts.push(`${c.skipped} skipped (format)`);
  if (c.error) parts.push(`${c.error} couldn't be read`);
  parts.push(`${c.flagged} flagged`);
  const how = cal.calibrated
    ? `Scores tuned to your Mixed In Key scale (${cal.trained_on} tracks).`
    : `Using the default scale until ${cal.min_needed} analyzed tracks have a Mixed In Key Energy (${cal.trained_on} so far).`;
  $("en_summary").textContent = `${parts.join(", ")}. ${how}`;
  $("en_results_panel").classList.remove("hidden");
  renderTable();
}

function cell(text, className = "") {
  const td = document.createElement("td");
  td.textContent = text;
  if (className) td.className = className;
  return td;
}

function sortValue(row, key) {
  const v = row[key];
  if (key === "score" || key === "mik_energy" || key === "bpm") {
    const n = parseFloat(v);
    return Number.isNaN(n) ? -Infinity : n;
  }
  return (v || "").toString().toLowerCase();
}

function renderTable() {
  if (!lastResults) return;
  const tbody = $("en_table").querySelector("tbody");
  tbody.innerHTML = "";
  let rows = lastResults.rows;
  if ($("en_flagged_only").checked) rows = rows.filter((r) => r.flags.length);
  rows = [...rows].sort((a, b) => {
    const x = sortValue(a, sortKey);
    const y = sortValue(b, sortKey);
    return x < y ? -sortDir : x > y ? sortDir : 0;
  });
  for (const r of rows) {
    const tr = document.createElement("tr");
    const track = cell(r.artist ? `${r.artist} — ${r.title}` : r.title);
    track.title = r.path;
    tr.appendChild(track);
    tr.appendChild(cell(r.bpm, "num"));
    tr.appendChild(cell(r.key));
    tr.appendChild(cell(r.mik_energy ?? "", "num"));
    let score = r.score ?? "";
    if (r.status === "pending") score = "—";
    if (r.status === "skipped" || r.status === "error") score = r.error;
    const scoreCell = cell(score, r.score == null ? "muted" : "num");
    if (r.features) {
      const f = r.features;
      scoreCell.title = `Loudness ${f.loudness_db} dBFS · Brightness ${(f.brightness * 100).toFixed(1)}% · ${f.onset_rate} hits/sec`;
    }
    tr.appendChild(scoreCell);
    tr.appendChild(cell(r.grouping));
    tr.appendChild(cell(r.flags.join("; "), r.flags.length ? "flag" : ""));
    tbody.appendChild(tr);
  }
}

document.querySelectorAll("#en_table th[data-sort]").forEach((th) => {
  th.style.cursor = "pointer";
  th.addEventListener("click", () => {
    const key = th.dataset.sort;
    sortDir = sortKey === key ? -sortDir : key === "score" || key === "mik_energy" ? -1 : 1;
    sortKey = key;
    renderTable();
  });
});

$("en_export_btn").addEventListener("click", () => {
  const form = $("en_export_form");
  const req = request();
  form.serato_dir.value = req.serato_dir;
  form.crates_json.value = JSON.stringify(req.crates);
  form.high_words.value = req.high_words;
  form.low_words.value = req.low_words;
  form.submit();
});

// Pick up a run that's still going (e.g. after switching tabs).
fetch("/api/energy/status")
  .then((res) => res.json())
  .then((s) => {
    if (s.status === "running") startPolling();
  });
