const cameraEl = document.getElementById("camera");
const viewEl = document.getElementById("view");
const canvas = document.getElementById("overlay");
const feedback = document.getElementById("feedback");
let zones = {};          // {camera: {include: [polygon], exclude: [polygon]}}
let drawing = [];        // points of the polygon being drawn, normalised 0..1

function spec(camera) {
    if (!zones[camera]) zones[camera] = { include: [], exclude: [] };
    return zones[camera];
}

function redraw() {
    canvas.width = viewEl.clientWidth || 640;
    canvas.height = viewEl.clientHeight || 360;
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const path = (poly, colour, close) => {
        if (!poly.length) return;
        ctx.beginPath();
        poly.forEach((p, i) => ctx[i ? "lineTo" : "moveTo"](p[0] * canvas.width, p[1] * canvas.height));
        if (close) ctx.closePath();
        ctx.fillStyle = colour + "40"; ctx.strokeStyle = colour; ctx.lineWidth = 2;
        if (close) ctx.fill();
        ctx.stroke();
    };
    const s = spec(cameraEl.value);
    s.exclude.forEach((p) => path(p, "#e03030", true));
    s.include.forEach((p) => path(p, "#30b030", true));
    path(drawing, "#ffffff", false);
}

function listZones() {
    const box = document.getElementById("zones");
    const rows = [];
    Object.keys(zones).forEach((camera) => ["exclude", "include"].forEach((kind) =>
        zones[camera][kind].forEach((_, i) => rows.push('<div class="zone-row"><span>' + escapeHtml(camera) + " &middot; " +
            escapeHtml(kind) + " #" + (i + 1) + '</span><button data-c="' + escapeHtml(camera) + '" data-k="' + kind +
            '" data-i="' + i + '">Remove</button></div>'))));
    box.innerHTML = rows.length ? rows.join("") : '<div class="empty">No zones.</div>';
    box.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
        zones[b.dataset.c][b.dataset.k].splice(Number(b.dataset.i), 1);
        listZones(); redraw();
    }));
}

function add(kind) {
    if (drawing.length < 3) { feedback.textContent = "Click at least 3 points first."; return; }
    spec(cameraEl.value)[kind].push(drawing);
    drawing = []; feedback.textContent = "Added (not saved yet).";
    listZones(); redraw();
}

async function save() {
    const res = await fetch("/api/zones", { method: "PUT", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ zones }) });
    feedback.textContent = res.ok ? "Saved. Capture picks it up automatically." : "Failed: " + (await res.text());
}

async function loadSuggestions() {
    const data = await (await fetch("/api/zones/suggestions")).json();
    const box = document.getElementById("suggestions");
    box.innerHTML = data.suggestions.length ? data.suggestions.map((s, i) =>
        '<div class="zone-row"><span>' + escapeHtml(s.camera_id) + ": " + s.marks + ' marks</span><button data-i="' + i +
        '">Use as exclude zone</button></div>').join("") : '<div class="empty">None.</div>';
    box.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
        const s = data.suggestions[Number(b.dataset.i)];
        spec(s.camera_id).exclude.push(s.polygon);
        cameraEl.value = s.camera_id;
        listZones(); redraw(); feedback.textContent = "Added (not saved yet).";
    }));
}

function showCamera() {
    drawing = [];
    viewEl.src = "/snapshot/" + encodeURIComponent(cameraEl.value) + ".jpg?t=" + Date.now();
}

canvas.addEventListener("click", (ev) => {
    const r = canvas.getBoundingClientRect();
    drawing.push([+((ev.clientX - r.left) / r.width).toFixed(4), +((ev.clientY - r.top) / r.height).toFixed(4)]);
    redraw();
});
canvas.addEventListener("contextmenu", (ev) => { ev.preventDefault(); drawing = []; redraw(); });
viewEl.addEventListener("load", redraw);
cameraEl.addEventListener("change", () => { showCamera(); redraw(); });
document.getElementById("exclude").addEventListener("click", () => add("exclude"));
document.getElementById("include").addEventListener("click", () => add("include"));
document.getElementById("save").addEventListener("click", save);

(async () => {
    const data = await (await fetch("/api/zones")).json();
    zones = data.zones || {};
    data.cameras.forEach((c) => cameraEl.insertAdjacentHTML("beforeend",
        '<option value="' + escapeHtml(c) + '">' + escapeHtml(c) + "</option>"));
    Object.keys(zones).forEach((c) => { spec(c).include = spec(c).include || []; spec(c).exclude = spec(c).exclude || []; });
    showCamera(); listZones(); loadSuggestions();
})();
