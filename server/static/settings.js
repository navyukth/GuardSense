function rows(pairs) {
    return pairs.map(([k, v]) => '<div class="row"><span>' + escapeHtml(k) + '</span><span class="muted">' +
        escapeHtml(v == null || v === "" ? "-" : v) + "</span></div>").join("");
}
fetch("/api/settings").then((r) => r.json()).then((d) => {
    document.getElementById("cameras").innerHTML = rows(d.camera_ids.map((c) => ["Camera", c]));
    document.getElementById("models").innerHTML = rows(Object.entries(d.models));
    document.getElementById("server").innerHTML = rows([
        ["Protocol version", d.protocol_version], ["Schema version", d.schema_version],
        ["Re-id model in database", d.reid_model_stored], ["Notification backends", d.notify_backends.join(", ")],
        ["Stream max FPS", d.stream_max_fps],
    ]);
});
