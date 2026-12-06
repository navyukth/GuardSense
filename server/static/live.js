const grid = document.getElementById("grid");
const controls = document.getElementById("controls");
let cameras = [];

function show(view) {
    controls.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    const list = view === "grid" ? cameras : [view];
    grid.className = view === "grid" ? "" : "single";
    // Replacing the <img> elements closes the old MJPEG connections.
    grid.innerHTML = list.map((id) =>
        '<div class="camera-tile"><img alt="' + escapeHtml(id) + '" src="/stream/' + encodeURIComponent(id) +
        '.mjpg"><div class="camera-label">' + escapeHtml(id) + "</div></div>").join("");
    grid.querySelectorAll(".camera-tile").forEach((tile, i) => {
        tile.addEventListener("click", () => { if (view === "grid") show(list[i]); });
    });
}

async function setup() {
    const data = await (await fetch("/api/cameras")).json();
    cameras = data.camera_ids;
    controls.innerHTML = ['<button data-view="grid">Grid</button>']
        .concat(cameras.map((c) => '<button data-view="' + escapeHtml(c) + '">' + escapeHtml(c) + "</button>")).join("");
    controls.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => show(b.dataset.view)));
    show("grid");
}

async function refreshVisits() {
    const el = document.getElementById("visits");
    try {
        const data = await (await fetch("/api/visits?limit=12")).json();
        el.innerHTML = data.visits.length === 0 ? "No visits yet." : data.visits.map((v) =>
            '<div class="row"><span>' + escapeHtml(v.label || "Unknown person") + " - " + escapeHtml(v.camera_id) +
            "</span><span>" + escapeHtml(localTime(v.start_ts)) + "</span></div>").join("");
    } catch (e) { el.textContent = "Failed to load visits."; }
}

async function refreshServer() {
    const el = document.getElementById("server-info");
    try {
        const d = await (await fetch("/api/status")).json();
        const rows = [["Capture", d.capture_node_connected ? "connected" : "DISCONNECTED"],
                      ["Cameras", d.camera_ids.join(", ")], ["Uptime", d.uptime_human]];
        const s = d.storage;
        if (s && s.disk_total) {
            rows.push(["Disk", formatBytes(s.disk_used) + " / " + formatBytes(s.disk_total)],
                      ["GuardSense data", formatBytes(s.crops_bytes + s.db_bytes) + " (" + s.crops_count + " crops)"]);
        }
        el.innerHTML = rows.map(([k, v]) => '<div class="status-row"><span>' + escapeHtml(k) + "</span><span>" +
            escapeHtml(v) + "</span></div>").join("");
    } catch (e) { el.textContent = "Failed to load server info."; }
}

setup();
refreshVisits();
refreshServer();
setInterval(refreshVisits, 5000);
setInterval(refreshServer, 5000);
