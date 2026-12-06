const queue = document.getElementById("queue");

function stepsHtml(steps) {
    return steps.map((s) => "<div>" + escapeHtml(s.node) + (s.tool ? " / " + escapeHtml(s.tool) : "") + ": " +
        escapeHtml(JSON.stringify(s.output)).slice(0, 240) + "</div>").join("");
}

async function decide(id, decision) {
    const r = await postJson("/api/review/" + encodeURIComponent(id) + "/resolve", { decision });
    if (!r.ok) { alert(r.offline ? "AI features are offline; try again when the agent is running." : (r.data.error || "Failed")); return; }
    load();
}

async function load() {
    const data = await (await fetch("/api/review")).json();
    if (!data.visits.length) { queue.innerHTML = '<div class="empty">Nothing waiting.</div>'; return; }
    queue.innerHTML = data.visits.map((v) => {
        const verdict = v.verdict || {};
        return '<div class="item" id="v-' + escapeHtml(v.id) + '"><b>' + escapeHtml(v.camera_id) + "</b> &middot; " +
            escapeHtml(localTime(v.start_ts)) + " &middot; " + escapeHtml(v.label || "unknown person") +
            ' <span class="tag">' + escapeHtml(verdict.assessment || "?") + " / " + escapeHtml(verdict.severity || "?") + "</span>" +
            '<div class="muted">' + escapeHtml(v.description || "") + "</div><div>" + escapeHtml(verdict.reasoning || "") +
            '</div><details><summary>How the agent got there</summary><div class="muted steps"></div></details>' +
            '<div class="buttons"><button data-d="expected">Expected / fine</button>' +
            '<button data-d="suspicious">Suspicious</button><button data-d="dismiss">Dismiss</button></div></div>';
    }).join("");
    data.visits.forEach(async (v) => {
        const el = document.getElementById("v-" + v.id);
        el.querySelectorAll("[data-d]").forEach((b) => b.addEventListener("click", () => decide(v.id, b.dataset.d)));
        const detail = await (await fetch("/api/review/" + encodeURIComponent(v.id))).json();
        el.querySelector(".steps").innerHTML = stepsHtml(detail.steps);
        const snap = detail.visit.snapshots.find((s) => s.crop_url);
        if (snap) el.insertAdjacentHTML("afterbegin", '<img src="' + escapeHtml(snap.crop_url) + '">');
    });
}
load();
