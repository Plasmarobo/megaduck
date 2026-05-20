const fmtBytes = (n) => {
  if (!n && n !== 0) return "—";
  const u = ["B","KB","MB","GB","TB"]; let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return n.toFixed(n >= 100 || i === 0 ? 0 : 1) + " " + u[i];
};
const fmtRate = (b) => fmtBytes(b) + "/s";

// Bucket every row by status into one of three visible groups.
const VERIFYING = new Set(["verifying"]);
const FINISHED = new Set(["done"]);
function groupOf(status) {
  if (VERIFYING.has(status)) return "verifying";
  if (FINISHED.has(status)) return "finished";
  return "downloading"; // queued | active | paused | error
}

const groupBodies = {
  downloading: document.querySelector("#grp-downloading tbody"),
  verifying:   document.querySelector("#grp-verifying tbody"),
  finished:    document.querySelector("#grp-finished tbody"),
};
const groupCounts = {
  downloading: document.querySelector("#cnt-downloading"),
  verifying:   document.querySelector("#cnt-verifying"),
  finished:    document.querySelector("#cnt-finished"),
};

function rowHtml(r, group) {
  const pct = r.size ? Math.min(100, (r.bytes_done / r.size) * 100) : 0;
  const speedCell = group === "downloading"
    ? `<td class="speed">${r.status === "active" && r.bps > 0 ? fmtRate(r.bps) : "—"}</td>`
    : "";
  return `
    <td>${r.id}</td>
    <td>${r.name ?? "<resolving…>"}</td>
    <td>${fmtBytes(r.size)}</td>
    ${speedCell}
    <td>
      <div class="progress"><div style="width:${pct}%"></div></div>
      <small>${fmtBytes(r.bytes_done)} / ${fmtBytes(r.size)} (${pct.toFixed(1)}%)</small>
    </td>
    <td><span class="status ${r.status}">${r.status}</span>
      ${r.error ? `<div><small style="color:#fca5a5">${r.error}</small></div>` : ""}</td>
    <td>
      ${r.status === "active" ? `<button data-act="pause" data-id="${r.id}">Pause</button>` : ""}
      ${(r.status === "paused" || r.status === "error") ? `<button data-act="resume" data-id="${r.id}">Resume</button>` : ""}
      <button data-act="delete" data-id="${r.id}">✕</button>
    </td>`;
}

function renderDownloads(rows) {
  const buckets = { downloading: [], verifying: [], finished: [] };
  for (const r of rows) buckets[groupOf(r.status)].push(r);
  for (const g of Object.keys(buckets)) {
    const tbody = groupBodies[g];
    tbody.innerHTML = "";
    for (const r of buckets[g]) {
      const tr = document.createElement("tr");
      tr.innerHTML = rowHtml(r, g);
      tbody.appendChild(tr);
    }
    groupCounts[g].textContent = buckets[g].length;
  }
}

document.addEventListener("click", async (e) => {
  const b = e.target.closest("button[data-act]");
  if (!b) return;
  const id = b.dataset.id, act = b.dataset.act;
  if (act === "delete") {
    await fetch(`/api/downloads/${id}`, { method: "DELETE" });
  } else {
    await fetch(`/api/downloads/${id}/${act}`, { method: "POST" });
  }
});

// Extract every mega.nz link from a free-form blob of text. Handles both the
// modern (file/folder/ID#KEY, with optional /file/NODE suffix) and legacy
// (#!ID!KEY) URL forms. Separators don't matter — the regex scans the whole
// blob and any non-URL noise around it is ignored.
const MEGA_URL_RE = /https?:\/\/mega\.(?:nz|co\.nz)\/(?:#!?[A-Za-z0-9_!-]+(?:![A-Za-z0-9_,\-]+)?|(?:file|folder)\/[A-Za-z0-9_-]+#[A-Za-z0-9_,\-]+(?:\/file\/[A-Za-z0-9_-]+)?)/g;

function extractUrls(text) {
  const seen = new Set();
  const out = [];
  for (const m of text.matchAll(MEGA_URL_RE)) {
    const u = m[0];
    if (!seen.has(u)) { seen.add(u); out.push(u); }
  }
  return out;
}

const urlsBox = document.querySelector("#urls");
const urlCount = document.querySelector("#url-count");

function refreshCount() {
  const n = extractUrls(urlsBox.value).length;
  urlCount.textContent = n === 1 ? "1 link detected" : `${n} links detected`;
}
urlsBox.addEventListener("input", refreshCount);
refreshCount();

document.querySelector("#add-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const urls = extractUrls(urlsBox.value);
  if (!urls.length) {
    alert("No mega.nz links found in the pasted text.");
    return;
  }
  const r = await fetch("/api/downloads/batch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ urls }),
  });
  if (!r.ok) {
    alert("Batch add failed: " + (await r.text()));
    return;
  }
  const j = await r.json();
  const fails = j.results.filter(x => !x.ok);
  if (fails.length) {
    const msg = fails.slice(0, 5).map(f => `• ${f.url}\n  ${f.error}`).join("\n");
    alert(`Queued ${j.queued} item(s). ${fails.length} failed:\n${msg}`);
  }
  urlsBox.value = "";
  refreshCount();
});

document.querySelector("#rotate").addEventListener("click", async () => {
  const r = await fetch("/api/vpn/rotate", { method: "POST" });
  const j = await r.json();
  if (!j.rotated) alert("Rotate skipped: " + (j.reason ?? j.error ?? "unknown"));
});

// --- VPN rotation modal -----------------------------------------------------
const vpnModal = document.querySelector("#vpn-modal");
const vpnModalClose = document.querySelector("#vpn-modal-close");
// While `userDismissed` is true we suppress auto-reopen for the current
// rotation; cleared once we observe rotating=false so a future swap shows it.
let userDismissed = false;
let wasRotating = false;

function showModal() { vpnModal.classList.remove("hidden"); }
function hideModal() { vpnModal.classList.add("hidden"); }

vpnModalClose.addEventListener("click", () => {
  userDismissed = true;
  hideModal();
});

function updateVpnModal(vpn, totalBps) {
  if (!vpn) return;
  if (vpn.rotating) {
    wasRotating = true;
    if (!userDismissed) showModal();
    return;
  }
  // Rotation finished. Once throughput resumes, auto-close and re-arm
  // for the next rotation.
  if (wasRotating) {
    if (totalBps > 64 * 1024) { // > 64 KB/s means data is flowing again
      wasRotating = false;
      userDismissed = false;
      hideModal();
    }
  }
}

function connect() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/status`);
  ws.onmessage = (ev) => {
    const m = JSON.parse(ev.data);
    document.querySelector("#bps").textContent = fmtRate(m.total_bps);
    document.querySelector("#peak").textContent = fmtRate(m.peak_bps);
    document.querySelector("#slots").textContent = m.global_active;
    document.querySelector("#limit").textContent = m.global_limit;
    if (m.vpn) {
      document.querySelector("#vpn").textContent =
        (m.vpn.region ?? "—") + (m.vpn.available ? "" : " (dev)") +
        (m.vpn.rotating ? " · rotating…" : "");
    }
    renderDownloads(m.downloads);
    updateVpnModal(m.vpn, m.total_bps);
  };
  ws.onclose = () => setTimeout(connect, 1500);
}

async function refreshVpn() {
  try {
    const s = await (await fetch("/api/status")).json();
    document.querySelector("#vpn").textContent =
      (s.vpn.region ?? "—") + (s.vpn.available ? "" : " (dev)") +
      (s.vpn.rotating ? " · rotating…" : "");
  } catch {}
}
setInterval(refreshVpn, 5000);
refreshVpn();
connect();
