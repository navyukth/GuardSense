const consoleEl = document.getElementById("console");
const autoscrollEl = document.getElementById("autoscroll");


function renderLine(entry) {
    const div = document.createElement("div");
    div.className = "line";
    div.innerHTML =
        '<span class="ts">' + escapeHtml(entry.timestamp) + '</span> ' +
        '<span class="lvl-' + escapeHtml(entry.level) + '">[' + escapeHtml(entry.level) + ']</span> ' +
        escapeHtml(entry.message);
    return div;
}

async function refresh() {
    try {
        const response = await fetch("/api/logs");
        const data = await response.json();

        if (data.logs.length === 0) {
            consoleEl.innerHTML = '<div class="empty">No log lines yet.</div>';
            return;
        }

        const wasAtBottom = consoleEl.scrollTop + consoleEl.clientHeight >= consoleEl.scrollHeight - 20;

        consoleEl.innerHTML = "";
        for (const entry of data.logs) {
            consoleEl.appendChild(renderLine(entry));
        }

        if (autoscrollEl.checked || wasAtBottom) {
            consoleEl.scrollTop = consoleEl.scrollHeight;
        }
    } catch (error) {
        consoleEl.innerHTML = '<div class="empty">Failed to load logs.</div>';
    }
}

refresh();
setInterval(refresh, 3000);
