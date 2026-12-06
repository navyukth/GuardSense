const list = document.getElementById("list");

async function load() {
    const data = await (await fetch("/api/digests")).json();
    list.innerHTML = data.digests.length ? data.digests.map((d) => '<div class="item"><b>' + escapeHtml(d.date) +
        '</b> <span class="muted">(' + escapeHtml(d.model) + ")</span><div>" + escapeHtml(d.summary) + "</div></div>").join("") :
        '<div class="empty">No digests yet.</div>';
}
document.getElementById("run").addEventListener("click", async () => {
    const statusEl = document.getElementById("status");
    statusEl.textContent = "Working...";
    const r = await postJson("/api/digests/run", {});
    statusEl.textContent = r.ok ? "Done." : (r.offline ? "AI features are offline." : (r.data.error || "Failed."));
    load();
});
load();
