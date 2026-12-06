// Shared helpers. escapeHtml escapes all five characters so it is safe in text AND attributes.
function escapeHtml(value) {
    return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => (
        { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]
    ));
}

function formatBytes(bytes) {
    if (bytes == null) return "-";
    const units = ["B", "KB", "MB", "GB", "TB"];
    let value = bytes, i = 0;
    while (value >= 1024 && i < units.length - 1) { value /= 1024; i++; }
    return value.toFixed(i === 0 ? 0 : 1) + " " + units[i];
}

function formatDuration(seconds) {
    seconds = Math.round(seconds || 0);
    if (seconds < 60) return seconds + " s";
    return Math.floor(seconds / 60) + " m " + (seconds % 60) + " s";
}

function localDateString(d) {
    const pad = (n) => String(n).padStart(2, "0");
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
}

function localTime(ts) {
    return new Date(ts * 1000).toLocaleTimeString();
}

(function () {
    const pages = [["/", "Live"], ["/visits", "Visits"], ["/people", "People"], ["/ask", "Ask"], ["/review", "Review"], ["/rules", "Rules"], ["/digests", "Digests"],
                   ["/health", "Health"], ["/zones", "Zones"],
                   ["/logs", "Logs"], ["/settings", "Settings"], ["/logout", "Log out"]];
    const nav = document.createElement("div");
    nav.id = "nav";
    nav.innerHTML = pages.map(([href, name]) =>
        '<a href="' + escapeHtml(href) + '"' + (location.pathname === href ? ' class="current"' : "") + ">" +
        escapeHtml(name) + "</a>").join("");
    document.body.prepend(nav);

    const toasts = document.createElement("div");
    toasts.id = "toasts";
    document.body.appendChild(toasts);

    function beep() {
        try {
            const ctx = new (window.AudioContext || window.webkitAudioContext)();
            const osc = ctx.createOscillator();
            osc.connect(ctx.destination);
            osc.frequency.value = 880;
            osc.start();
            osc.stop(ctx.currentTime + 0.15);
        } catch (e) { /* audio needs a user gesture first; ignore */ }
    }

    // AI features are optional: say so when the agent / Ollama is down instead of failing silently.
    if (location.pathname !== "/login") {
        const banner = document.createElement("div");
        banner.id = "ai-banner";
        banner.hidden = true;
        banner.textContent = "AI features are offline - alerts, rules, live view and visits still work.";
        document.body.prepend(banner);
        const check = () => fetch("/api/ai/status").then((r) => r.json())
            .then((d) => { banner.hidden = !!d.online; }).catch(() => { banner.hidden = false; });
        check();
        setInterval(check, 30000);
    }

    if (!window.EventSource || location.pathname === "/login") return;
    const source = new EventSource("/api/notifications/stream");
    source.onmessage = (event) => {
        const n = JSON.parse(event.data);
        const el = document.createElement("div");
        el.className = "toast " + n.level;
        el.innerHTML = "<b>" + escapeHtml(n.title) + "</b>" + escapeHtml(n.body);
        toasts.appendChild(el);
        setTimeout(() => el.remove(), 12000);
        beep();
        // the browser Notification API only works on secure origins (localhost counts)
        if (location.hostname === "localhost" && window.Notification && Notification.permission === "granted") {
            new Notification(n.title, { body: n.body });
        }
    };
    if (location.hostname === "localhost" && window.Notification && Notification.permission === "default") {
        Notification.requestPermission();
    }
})();

// Small helper shared by the AI pages: JSON POST that reports "AI offline" instead of throwing.
async function postJson(path, body) {
    const response = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body || {}) });
    const text = await response.text();
    let data;
    try { data = JSON.parse(text); } catch (e) { data = { error: text }; }
    return { ok: response.ok, offline: response.status === 503, data };
}
