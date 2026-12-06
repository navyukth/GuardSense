const q = document.getElementById("question");
const statusEl = document.getElementById("status");
const chat = document.getElementById("chat");
const KEY = "guardsense.askHistory";
let history = [];
try { history = JSON.parse(localStorage.getItem(KEY) || "[]"); } catch (e) { history = []; }

function save() { localStorage.setItem(KEY, JSON.stringify(history.slice(-30))); }

function render() {
    chat.innerHTML = history.slice().reverse().map((h) =>
        '<div class="panel"><div class="muted">You: ' + escapeHtml(h.q) + (h.t ? " (" + escapeHtml(h.t) + ")" : "") + "</div>" +
        '<div class="' + (h.bad ? "bad" : "") + '">' + escapeHtml(h.a) + "</div>" +
        (h.how ? '<div class="muted">Looked up: ' + escapeHtml(h.how) + "</div>" : "") +
        (h.visits || []).map((id) => '<div class="item muted">visit ' + escapeHtml(id.slice(0, 8)) + " (see Visits page)</div>").join("") +
        "</div>").join("");
}

async function ask() {
    const question = q.value.trim();
    if (!question) return;
    statusEl.textContent = "Thinking (a small local model: can take 10-30 s)...";
    document.getElementById("go").disabled = true;
    const context = history.filter((h) => !h.bad).slice(-4).map((h) => ({ q: h.q, a: h.a }));
    const r = await postJson("/api/ai/ask", { question, history: context });
    document.getElementById("go").disabled = false;
    statusEl.textContent = "";
    const time = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    if (!r.ok) {
        history.push({ q: question, t: time, bad: true,
            a: r.offline ? "AI features are offline. Everything else still works." : (r.data.error || "Failed.") });
    } else {
        history.push({ q: question, t: time, a: r.data.answer,
            how: r.data.steps.length ? r.data.steps.map((s) => s.tool).join(", ") : "", visits: r.data.visit_ids });
        q.value = "";
    }
    save();
    render();
}
document.getElementById("go").addEventListener("click", ask);
document.getElementById("clear").addEventListener("click", () => { history = []; save(); render(); });
q.addEventListener("keydown", (e) => { if (e.key === "Enter") ask(); });
render();
