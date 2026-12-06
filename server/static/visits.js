const dateEl = document.getElementById("date");
const cameraEl = document.getElementById("camera");
const identityEl = document.getElementById("identity");
const listEl = document.getElementById("list");

function shiftDay(delta) {
    const [y, m, d] = dateEl.value.split("-").map(Number);
    dateEl.value = localDateString(new Date(y, m - 1, d + delta));
    load();
}

async function loadCameras() {
    const data = await (await fetch("/api/cameras")).json();
    data.camera_ids.forEach((c) => cameraEl.insertAdjacentHTML("beforeend",
        '<option value="' + escapeHtml(c) + '">' + escapeHtml(c) + "</option>"));
}

function visitHtml(v) {
    const unknown = v.person_id == null;
    const tags = (v.category ? '<span class="tag">' + escapeHtml(v.category) + "</span>" : "") +
                 (v.is_night ? '<span class="tag">night</span>' : "") +
                 (v.status === "active" ? '<span class="tag">active</span>' : "");
    return '<div class="visit" data-id="' + escapeHtml(v.id) + '"><div class="head"><span class="who ' +
        (unknown ? "unknown" : "") + '">' + escapeHtml(v.label || "Unknown person") + tags + '</span><span class="muted">' +
        escapeHtml(v.camera_id) + " &middot; " + escapeHtml(localTime(v.start_ts)) + " &middot; " +
        escapeHtml(formatDuration(v.duration_s)) + '</span></div><div class="detail"></div></div>';
}

async function toggleDetail(el) {
    const detail = el.querySelector(".detail");
    if (detail.innerHTML) { detail.innerHTML = ""; return; }
    const v = (await (await fetch("/api/visits/" + encodeURIComponent(el.dataset.id))).json()).visit;
    const snaps = v.snapshots.map((s) => (s.crop_url ? '<img src="' + escapeHtml(s.crop_url) + '">' : "") +
        (s.frame_url ? '<img src="' + escapeHtml(s.frame_url) + '">' : "")).join("");
    detail.innerHTML = '<div class="muted">' + escapeHtml(v.summary || v.description || "No description.") +
        '</div><div class="snaps">' + snaps + '</div><button class="notperson">Not a person</button>' +
        '<span class="muted notperson-msg"></span>';
    detail.querySelector(".notperson").addEventListener("click", async (ev) => {
        ev.stopPropagation();
        const res = await fetch("/api/not-person", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ visit_id: v.id }) });
        const msg = detail.querySelector(".notperson-msg");
        if (!res.ok) { msg.textContent = " Failed."; return; }
        const n = (await res.json()).suggestions.length;
        msg.textContent = n ? " Marked. This spot has been mistaken 3+ times: see /zones for a suggested exclude zone."
                            : " Marked as not a person.";
    });
}

async function load() {
    const params = new URLSearchParams({ date: dateEl.value, limit: "500", identity: identityEl.value });
    if (cameraEl.value) params.set("camera", cameraEl.value);
    try {
        const data = await (await fetch("/api/visits?" + params)).json();
        listEl.innerHTML = data.visits.length ? data.visits.map(visitHtml).join("") : '<div class="empty">No visits.</div>';
        listEl.querySelectorAll(".visit").forEach((el) => el.addEventListener("click", () => toggleDetail(el)));
    } catch (e) { listEl.innerHTML = '<div class="empty">Failed to load visits.</div>'; }
}

document.getElementById("prev").addEventListener("click", () => shiftDay(-1));
document.getElementById("next").addEventListener("click", () => shiftDay(1));
document.getElementById("today").addEventListener("click", () => { dateEl.value = localDateString(new Date()); load(); });
[dateEl, cameraEl, identityEl].forEach((el) => el.addEventListener("change", load));
dateEl.value = localDateString(new Date());
loadCameras().then(load);
setInterval(() => { if (dateEl.value === localDateString(new Date())) load(); }, 10000);
