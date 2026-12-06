async function loadStatus() {
    const r = await (await fetch("/healthz")).json();
    document.getElementById("healthz").textContent = JSON.stringify(r, null, 2);
}
document.getElementById("go").addEventListener("click", async () => {
    const statusEl = document.getElementById("status");
    const answer = document.getElementById("answer");
    statusEl.textContent = "Checking...";
    const r = await postJson("/api/ai/health", { question: document.getElementById("question").value });
    statusEl.textContent = "";
    answer.className = r.ok ? "" : "bad";
    answer.textContent = r.ok ? r.data.answer : (r.offline ? "AI features are offline. The status above is still live." : (r.data.error || "Failed."));
});
loadStatus();
setInterval(loadStatus, 10000);
