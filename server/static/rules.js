const EXAMPLE = {
    name: "Unknown at front gate at night", enabled: true, cameras: ["front_gate"], identity: { type: "unknown" },
    time_window: { start: "23:00", end: "06:00" }, days: ["mon", "tue", "wed", "thu", "fri", "sat", "sun"],
    min_duration_seconds: 10, categories: null,
    actions: [{ type: "notify", level: "high" }], cooldown_seconds: 600,
};
const editor = document.getElementById("editor");
const feedback = document.getElementById("feedback");
editor.value = JSON.stringify(EXAMPLE, null, 2);

async function api(path, options) {
    const response = await fetch(path, options);
    const text = await response.text();
    let data;
    try { data = JSON.parse(text); } catch (e) { data = { error: text }; }
    return { ok: response.ok, data };
}

async function loadMutes() {
    const [cams, mutes] = await Promise.all([api("/api/cameras"), api("/api/muted-cameras")]);
    document.getElementById("mutes").innerHTML = cams.data.camera_ids.map((c) =>
        '<label><input type="checkbox" data-camera="' + escapeHtml(c) + '"' +
        (mutes.data.muted.includes(c) ? " checked" : "") + "> mute " + escapeHtml(c) + "</label> ").join("");
    document.querySelectorAll("#mutes input").forEach((box) => box.addEventListener("change", () =>
        api("/api/muted-cameras", { method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ camera_id: box.dataset.camera, muted: box.checked }) })));
}

async function loadRules() {
    const { data } = await api("/api/rules");
    const el = document.getElementById("rules");
    el.innerHTML = data.rules.length ? data.rules.map((r) =>
        '<div class="rule"><b>' + escapeHtml(r.rule.name) + "</b>" + (r.enabled ? "" : " (disabled)") +
        '<div class="muted">' + escapeHtml(r.description) + '</div><div class="actions">' +
        '<button data-toggle="' + r.id + '">' + (r.enabled ? "Disable" : "Enable") + "</button>" +
        '<button data-edit="' + r.id + '">Edit JSON</button>' +
        '<button data-delete="' + r.id + '">Delete</button></div></div>').join("") :
        '<div class="empty">No custom rules yet.</div>';
    const byId = Object.fromEntries(data.rules.map((r) => [r.id, r]));
    el.querySelectorAll("[data-toggle]").forEach((b) => b.addEventListener("click", async () => {
        const r = byId[b.dataset.toggle];
        await api("/api/rules/" + r.id, { method: "PUT", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ ...r.rule, enabled: !r.enabled }) });
        loadRules();
    }));
    el.querySelectorAll("[data-edit]").forEach((b) => b.addEventListener("click", () => {
        editor.value = JSON.stringify(byId[b.dataset.edit].rule, null, 2);
        editor.dataset.editing = b.dataset.edit;
    }));
    el.querySelectorAll("[data-delete]").forEach((b) => b.addEventListener("click", async () => {
        if (confirm("Delete this rule?")) { await api("/api/rules/" + b.dataset.delete, { method: "DELETE" }); loadRules(); }
    }));
}

async function submit(path, method) {
    let body;
    try { body = JSON.parse(editor.value); } catch (e) { feedback.className = "bad"; feedback.textContent = "Not valid JSON: " + e.message; return null; }
    const result = await api(path, { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    feedback.className = result.ok ? "ok" : "bad";
    feedback.textContent = result.ok ? (result.data.description || "Saved.") : (result.data.error || "Rejected.");
    return result;
}

document.getElementById("preview").addEventListener("click", () => submit("/api/rules/preview", "POST"));
document.getElementById("save").addEventListener("click", async () => {
    const editing = editor.dataset.editing;
    const source = editor.dataset.source ? "?source_text=" + encodeURIComponent(editor.dataset.source) : "";
    const result = editing ? await submit("/api/rules/" + editing, "PUT") : await submit("/api/rules" + source, "POST");
    if (result && result.ok) { delete editor.dataset.editing; delete editor.dataset.source; loadRules(); }
});

async function loadNotifications() {
    const { data } = await api("/api/notifications?limit=15");
    document.getElementById("notifications").innerHTML = data.notifications.length ? data.notifications.map((n) =>
        '<div class="row"><span><b>' + escapeHtml(n.title) + "</b> " + escapeHtml(n.body) + '</span><span class="muted">' +
        escapeHtml(localTime(n.ts)) + "</span></div>").join("") : '<div class="empty">None yet.</div>';
}

loadMutes();
loadRules();
loadNotifications();

document.getElementById("draft").addEventListener("click", async () => {
    const out = document.getElementById("draft-feedback");
    out.textContent = "Drafting (can take a few seconds)...";
    const { ok, data } = await api("/api/ai/rule-draft", { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ text: document.getElementById("draft-text").value }) });
    if (!ok || !data.rule) { out.textContent = data.offline ? "AI features are offline." : (data.error || "Could not draft a rule."); return; }
    editor.value = JSON.stringify(data.rule, null, 2);
    delete editor.dataset.editing;
    editor.dataset.source = data.source_text || "";
    const warn = [];
    if (data.unknown_cameras.length) warn.push("unknown camera(s): " + data.unknown_cameras.join(", ") + " (valid: " + data.valid_cameras.join(", ") + ")");
    if (data.unknown_people.length) warn.push("unknown person/people: " + data.unknown_people.join(", ") + " (known: " + (data.valid_people.join(", ") || "none") + ")");
    out.textContent = "";
    feedback.className = warn.length ? "bad" : "ok";
    feedback.textContent = "This rule will: " + data.description + (warn.length ? "
Fix before saving - " + warn.join("; ") : "
Check it, then press Save rule.");
});
