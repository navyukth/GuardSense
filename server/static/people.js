let peopleCache = [];
let unassignedCache = [];
let selectedUnassigned = new Set();
let gallerySelected = new Set();
let galleryPersonId = null;
let galleryCrops = [];


async function api(path, options) {
    const response = await fetch(path, options);
    if (!response.ok) {
        const text = await response.text().catch(() => "");
        throw new Error("Request failed (" + response.status + "): " + text);
    }
    if (response.status === 204) return null;
    return response.json();
}

function openLightbox(url) {
    document.getElementById("lightbox-img").src = url;
    document.getElementById("lightbox-backdrop").hidden = false;
}

document.getElementById("lightbox-backdrop").addEventListener("click", () => {
    document.getElementById("lightbox-backdrop").hidden = true;
});

let suppressLightboxUntil = 0;

function bindLightbox(root) {
    root.querySelectorAll("img[data-zoom]").forEach((img) => {
        img.draggable = false;
        img.addEventListener("click", (e) => {
            e.stopPropagation();
            // a drag-select just finished - don't also open the lightbox
            if (Date.now() < suppressLightboxUntil) return;
            openLightbox(img.dataset.zoom);
        });
    });
}

// Gallery-style drag select. Touch: long-press a photo (~350ms), then drag
// over others - the first photo's state decides whether the drag selects or
// deselects. Mouse: press on a photo and drag onto another one. Quick taps
// still open the lightbox, and scrolling still works (a long-press that
// hasn't fired yet is cancelled if the finger moves).
//   onSet(id, on) is called once per photo touched by the drag.
//   isOn(id) tells whether a photo is currently selected.
function enableDragSelect(container, isOnFn, onSetFn) {
    // Grids re-render into the same container element - bind listeners once
    // and just swap in the latest callbacks on later calls.
    if (container._dragSel) {
        container._dragSel.isOn = isOnFn;
        container._dragSel.onSet = onSetFn;
        return;
    }
    const cb = container._dragSel = { isOn: isOnFn, onSet: onSetFn };
    const isOn = (id) => cb.isOn(id);
    const onSet = (id, on) => cb.onSet(id, on);

    const LONG_PRESS_MS = 350;
    const MOVE_TOLERANCE = 10;

    let timer = null;
    let active = false;
    let mode = true;
    let visited = new Set();
    let startX = 0, startY = 0;
    let startCell = null;
    let mouseDown = false;

    const idOf = (cell) => parseInt(cell.dataset.cropId, 10);

    const cellAt = (x, y) => {
        const el = document.elementFromPoint(x, y);
        const cell = el && el.closest ? el.closest(".crop-cell") : null;
        return cell && container.contains(cell) ? cell : null;
    };

    const touch = (cell) => {
        if (!cell) return;
        const id = idOf(cell);
        if (visited.has(id)) return;
        visited.add(id);
        onSet(id, mode);
    };

    const begin = (cell) => {
        active = true;
        visited = new Set();
        mode = !isOn(idOf(cell));
        touch(cell);
    };

    const finish = () => {
        clearTimeout(timer);
        timer = null;
        if (active) suppressLightboxUntil = Date.now() + 400;
        active = false;
        mouseDown = false;
        startCell = null;
    };

    // ---- touch ----
    container.addEventListener("touchstart", (e) => {
        if (e.touches.length !== 1) return;
        const cell = e.target.closest ? e.target.closest(".crop-cell") : null;
        if (!cell) return;
        startX = e.touches[0].clientX;
        startY = e.touches[0].clientY;
        startCell = cell;
        timer = setTimeout(() => {
            begin(startCell);
            if (navigator.vibrate) navigator.vibrate(20);
        }, LONG_PRESS_MS);
    }, { passive: true });

    container.addEventListener("touchmove", (e) => {
        const t = e.touches[0];
        if (!active) {
            if (Math.abs(t.clientX - startX) > MOVE_TOLERANCE || Math.abs(t.clientY - startY) > MOVE_TOLERANCE) {
                clearTimeout(timer);
                timer = null;
            }
            return;
        }
        e.preventDefault(); // stop the page scrolling while dragging a selection
        touch(cellAt(t.clientX, t.clientY));
    }, { passive: false });

    container.addEventListener("touchend", finish);
    container.addEventListener("touchcancel", finish);

    // Android long-press on an image opens a context menu - suppress it
    container.addEventListener("contextmenu", (e) => {
        if (e.target.closest && e.target.closest(".crop-cell")) e.preventDefault();
    });

    // ---- mouse ----
    container.addEventListener("mousedown", (e) => {
        if (e.button !== 0) return;
        if (e.target.closest && e.target.closest("button, input")) return;
        const cell = e.target.closest ? e.target.closest(".crop-cell") : null;
        if (!cell) return;
        mouseDown = true;
        startCell = cell;
    });

    container.addEventListener("mousemove", (e) => {
        if (!mouseDown) return;
        const cell = cellAt(e.clientX, e.clientY);
        if (!cell) return;
        if (!active) {
            if (cell === startCell) return;
            begin(startCell);
        }
        touch(cell);
    });

    document.addEventListener("mouseup", finish);
}

async function loadAll() {
    const [unassignedData, peopleData] = await Promise.all([
        api("/api/people/unassigned"),
        api("/api/people"),
    ]);
    peopleCache = peopleData.people;
    unassignedCache = unassignedData.groups;

    // drop selections for groups that no longer exist
    const stillThere = new Set(unassignedCache.map((g) => g.session_key));
    selectedUnassigned = new Set([...selectedUnassigned].filter((k) => stillThere.has(k)));

    renderUnassigned();
    renderPeople(peopleData.people);
}

function personSelectOptions(excludeId, selectedId) {
    let html = '<option value="">+ New person...</option>';
    for (const p of peopleCache) {
        if (p.id === excludeId) continue;
        html += `<option value="${p.id}" ${p.id === selectedId ? "selected" : ""}>${escapeHtml(p.name)} (${p.crop_count})</option>`;
    }
    return html;
}

// ---------------- Unassigned sightings ----------------

function renderUnassigned() {
    const el = document.getElementById("unassigned");
    const emptyEl = document.getElementById("unassigned-empty");
    const groups = unassignedCache;

    if (groups.length === 0) {
        el.innerHTML = "";
        emptyEl.hidden = false;
        updateUnassignedToolbar();
        return;
    }
    emptyEl.hidden = true;

    el.innerHTML = groups.map((g) => `
        <div class="card ${selectedUnassigned.has(g.session_key) ? "selected" : ""}" data-card-session="${escapeHtml(g.session_key)}">
            <input type="checkbox" class="card-select" data-select-session="${escapeHtml(g.session_key)}" ${selectedUnassigned.has(g.session_key) ? "checked" : ""}>
            <div class="thumb-pair">
                <div class="thumb"><img data-zoom="${g.oldest.url}" src="${g.oldest.url}"><span class="tag">oldest</span></div>
                <div class="thumb"><img data-zoom="${g.newest.url}" src="${g.newest.url}"><span class="tag">newest</span></div>
            </div>
            <div class="meta">
                <strong>${escapeHtml(g.camera_id)}</strong> · track #${g.track_id} · ${g.crop_count} crop(s)
                ${g.suggested_name ? `<br><em>looks like ${escapeHtml(g.suggested_name)} (${g.suggested_similarity.toFixed(2)}) - pick them below to confirm</em>` : ""}
            </div>
            <div class="card-actions">
                <select data-session="${escapeHtml(g.session_key)}">
                    ${personSelectOptions(null, g.suggested_person_id)}
                </select>
                <button data-confirm="${escapeHtml(g.session_key)}">Save</button>
                <button class="danger" data-delete-group="${escapeHtml(g.session_key)}">Delete</button>
            </div>
        </div>
    `).join("");

    bindLightbox(el);

    el.querySelectorAll("button[data-confirm]").forEach((btn) => {
        btn.addEventListener("click", () => onAssignClick(btn.dataset.confirm));
    });

    el.querySelectorAll("button[data-delete-group]").forEach((btn) => {
        btn.addEventListener("click", () => onDeleteGroup(btn.dataset.deleteGroup));
    });

    el.querySelectorAll("input[data-select-session]").forEach((cb) => {
        cb.addEventListener("change", () => {
            const key = cb.dataset.selectSession;
            if (cb.checked) selectedUnassigned.add(key);
            else selectedUnassigned.delete(key);
            cb.closest(".card").classList.toggle("selected", cb.checked);
            updateUnassignedToolbar();
        });
    });

    updateUnassignedToolbar();
}

function updateUnassignedToolbar() {
    const count = selectedUnassigned.size;
    document.getElementById("unassigned-selected-count").innerText = count + " selected";
    document.getElementById("bulk-delete-unassigned").disabled = count === 0;

    const allSelected = unassignedCache.length > 0 && count === unassignedCache.length;
    document.getElementById("select-all-unassigned").checked = allSelected;
}

document.getElementById("select-all-unassigned").addEventListener("change", (e) => {
    selectedUnassigned = e.target.checked ? new Set(unassignedCache.map((g) => g.session_key)) : new Set();
    renderUnassigned();
});

document.getElementById("bulk-delete-unassigned").addEventListener("click", async () => {
    const keys = [...selectedUnassigned];
    if (keys.length === 0) return;
    if (!confirm(`Discard ${keys.length} selected sighting(s) and all their crops? This can't be undone.`)) return;

    await api("/api/people/unassigned/bulk-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ session_keys: keys }),
    });
    selectedUnassigned.clear();
    await loadAll();
});

// ---------------- Known people ----------------

function renderPeople(people) {
    const el = document.getElementById("people");
    const emptyEl = document.getElementById("people-empty");

    if (people.length === 0) {
        el.innerHTML = "";
        emptyEl.hidden = false;
        return;
    }
    emptyEl.hidden = true;

    el.innerHTML = people.map((p) => `
        <div class="card">
            <div class="thumb-pair">
                ${p.oldest ? `<div class="thumb"><img data-zoom="${p.oldest.url}" src="${p.oldest.url}"><span class="tag">oldest</span></div>` : ""}
                ${p.newest ? `<div class="thumb"><img data-zoom="${p.newest.url}" src="${p.newest.url}"><span class="tag">newest</span></div>` : ""}
            </div>
            <div class="meta">
                <strong>${escapeHtml(p.name)}</strong> · ${p.crop_count} crop(s)
                <a href="#" class="view-all" data-view-gallery="${p.id}">view all →</a>
            </div>
            <div class="card-actions">
                <select data-merge-target="${p.id}">
                    <option value="">Merge into...</option>
                    ${personSelectOptions(p.id)}
                </select>
                <button data-merge-go="${p.id}">Merge</button>
                <button class="danger" data-delete="${p.id}" data-name="${escapeHtml(p.name)}">Delete</button>
            </div>
        </div>
    `).join("");

    bindLightbox(el);

    el.querySelectorAll("button[data-merge-go]").forEach((btn) => {
        btn.addEventListener("click", () => {
            const fromId = parseInt(btn.dataset.mergeGo, 10);
            const select = el.querySelector(`select[data-merge-target="${fromId}"]`);
            const intoId = parseInt(select.value, 10);
            if (!select.value) {
                alert("Pick a person to merge into first.");
                return;
            }
            onMergeClick(fromId, intoId);
        });
    });

    el.querySelectorAll("button[data-delete]").forEach((btn) => {
        btn.addEventListener("click", () => onDeletePerson(
            parseInt(btn.dataset.delete, 10), btn.dataset.name
        ));
    });

    el.querySelectorAll("a[data-view-gallery]").forEach((a) => {
        a.addEventListener("click", (e) => {
            e.preventDefault();
            openGallery(parseInt(a.dataset.viewGallery, 10));
        });
    });
}

// ---------------- Assign / merge (two-table review) ----------------

async function onAssignClick(sessionKey) {
    const select = document.querySelector(`select[data-session="${sessionKey}"]`);
    const value = select.value;

    if (!value) {
        const name = prompt("Name for this new person:");
        if (!name || !name.trim()) return;
        await api("/api/people/assign", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ session_key: sessionKey, name: name.trim() }),
        });
        await loadAll();
        return;
    }

    const personId = parseInt(value, 10);
    const groupCrops = await api(`/api/people/group/${encodeURIComponent(sessionKey)}/crops`);
    const personCrops = await api(`/api/people/${personId}/crops`);
    const person = peopleCache.find((p) => p.id === personId);
    const name = person ? person.name : personId;

    openMergeModal({
        title: `Merge into "${name}"`,
        sub: "Review crops from both sides. Click a crop to exclude it before merging; click to enlarge.",
        existingHeading: `Already "${name}" (${personCrops.crops.length})`,
        existingCrops: personCrops.crops,
        newHeading: `New crops being added (${groupCrops.crops.length})`,
        newCrops: groupCrops.crops,
        onConfirm: async (excludedIds) => {
            await api("/api/people/assign", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    session_key: sessionKey,
                    person_id: personId,
                    exclude_crop_ids: excludedIds,
                }),
            });
        },
    });
}

async function onMergeClick(fromId, intoId) {
    const fromPerson = peopleCache.find((p) => p.id === fromId);
    const intoPerson = peopleCache.find((p) => p.id === intoId);

    const [fromCrops, intoCrops] = await Promise.all([
        api(`/api/people/${fromId}/crops`),
        api(`/api/people/${intoId}/crops`),
    ]);

    openMergeModal({
        title: `Merge "${fromPerson.name}" into "${intoPerson.name}"`,
        sub: "Review crops from both people. Click a crop to exclude it before merging; click to enlarge.",
        existingHeading: `Already "${intoPerson.name}" (${intoCrops.crops.length})`,
        existingCrops: intoCrops.crops,
        newHeading: `Being merged in from "${fromPerson.name}" (${fromCrops.crops.length})`,
        newCrops: fromCrops.crops,
        onConfirm: async (excludedIds) => {
            await api("/api/people/merge", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ from_id: fromId, into_id: intoId, exclude_crop_ids: excludedIds }),
            });
        },
    });
}

function renderCropGrid(container, crops, excluded) {
    container.innerHTML = crops.map((c) => `
        <div class="crop-cell" data-crop-id="${c.id}">
            <img data-zoom="${c.url}" src="${c.url}">
            <button class="x" data-toggle-crop="${c.id}" title="Exclude this crop">×</button>
        </div>
    `).join("");

    bindLightbox(container);

    container.querySelectorAll("[data-toggle-crop]").forEach((btn) => {
        btn.addEventListener("click", (e) => {
            e.stopPropagation();
            const id = parseInt(btn.dataset.toggleCrop, 10);
            const cell = btn.closest(".crop-cell");
            if (excluded.has(id)) {
                excluded.delete(id);
                cell.classList.remove("excluded");
            } else {
                excluded.add(id);
                cell.classList.add("excluded");
            }
        });
    });

    // long-press + drag across photos to exclude (or un-exclude) several at once
    enableDragSelect(
        container,
        (id) => excluded.has(id),
        (id, on) => {
            if (on) excluded.add(id); else excluded.delete(id);
            const cell = container.querySelector(`.crop-cell[data-crop-id="${id}"]`);
            if (cell) cell.classList.toggle("excluded", on);
        }
    );
}

function openMergeModal({ title, sub, existingHeading, existingCrops, newHeading, newCrops, onConfirm }) {
    const excluded = new Set();

    document.getElementById("modal-title").innerText = title;
    document.getElementById("modal-sub").innerText = sub;
    document.getElementById("modal-existing-heading").innerText = existingHeading;
    document.getElementById("modal-new-heading").innerText = newHeading;

    renderCropGrid(document.getElementById("modal-existing-crops"), existingCrops, excluded);
    renderCropGrid(document.getElementById("modal-new-crops"), newCrops, excluded);

    const backdrop = document.getElementById("modal-backdrop");
    backdrop.hidden = false;

    const confirmBtn = document.getElementById("modal-confirm");
    const cancelBtn = document.getElementById("modal-cancel");

    const close = () => { backdrop.hidden = true; };

    const confirmHandler = async () => {
        confirmBtn.disabled = true;
        try {
            await onConfirm(Array.from(excluded));
            close();
            await loadAll();
        } catch (e) {
            alert(e.message);
        } finally {
            confirmBtn.disabled = false;
        }
    };

    confirmBtn.onclick = confirmHandler;
    cancelBtn.onclick = close;
}

async function onDeleteGroup(sessionKey) {
    if (!confirm("Discard this whole track and its crops? This can't be undone.")) return;
    await api(`/api/people/group/${encodeURIComponent(sessionKey)}`, { method: "DELETE" });
    await loadAll();
}

async function onDeletePerson(id, name) {
    if (!confirm(`Delete "${name}" and all their crops? This can't be undone.`)) return;
    await api(`/api/people/${id}`, { method: "DELETE" });
    await loadAll();
}

// ---------------- Person gallery (mass select -> delete/move) ----------------

async function openGallery(personId) {
    const person = peopleCache.find((p) => p.id === personId);
    galleryPersonId = personId;
    gallerySelected = new Set();

    const data = await api(`/api/people/${personId}/crops`);
    galleryCrops = data.crops;

    document.getElementById("gallery-title").innerText = `${person ? person.name : personId} — all crops`;

    populateMoveTargets();
    renderGallery();
    document.getElementById("gallery-backdrop").hidden = false;
}

// Rebuilt after every move too, so a person created via "+ New person..."
// shows up as a target without having to reopen the gallery.
function populateMoveTargets() {
    const moveTarget = document.getElementById("gallery-move-target");
    moveTarget.innerHTML = '<option value="">Move to...</option>' +
        '<option value="__new__">+ New person...</option>' +
        peopleCache.filter((p) => p.id !== galleryPersonId)
            .map((p) => `<option value="${p.id}">${escapeHtml(p.name)}</option>`).join("");
}

function renderGallery() {
    const el = document.getElementById("gallery-crops");
    el.innerHTML = galleryCrops.map((c) => `
        <div class="crop-cell ${gallerySelected.has(c.id) ? "checked" : ""}" data-crop-id="${c.id}">
            <input type="checkbox" class="pick" data-pick="${c.id}" ${gallerySelected.has(c.id) ? "checked" : ""}>
            <img data-zoom="${c.url}" src="${c.url}">
        </div>
    `).join("");

    bindLightbox(el);

    el.querySelectorAll("input[data-pick]").forEach((cb) => {
        cb.addEventListener("change", (e) => {
            e.stopPropagation();
            const id = parseInt(cb.dataset.pick, 10);
            if (cb.checked) gallerySelected.add(id);
            else gallerySelected.delete(id);
            cb.closest(".crop-cell").classList.toggle("checked", cb.checked);
            updateGalleryToolbar();
        });
    });

    // long-press + drag across photos to select (or deselect) several at once
    enableDragSelect(
        el,
        (id) => gallerySelected.has(id),
        (id, on) => {
            if (on) gallerySelected.add(id); else gallerySelected.delete(id);
            const cell = el.querySelector(`.crop-cell[data-crop-id="${id}"]`);
            if (cell) {
                cell.classList.toggle("checked", on);
                const cb = cell.querySelector("input[data-pick]");
                if (cb) cb.checked = on;
            }
            updateGalleryToolbar();
        }
    );

    updateGalleryToolbar();
}

function updateGalleryToolbar() {
    const count = gallerySelected.size;
    document.getElementById("gallery-selected-count").innerText = count + " selected";
    document.getElementById("gallery-delete-selected").disabled = count === 0;
    document.getElementById("gallery-move-selected").disabled = count === 0 || !document.getElementById("gallery-move-target").value;

    const allSelected = galleryCrops.length > 0 && count === galleryCrops.length;
    document.getElementById("gallery-select-all").checked = allSelected;
}

document.getElementById("gallery-select-all").addEventListener("change", (e) => {
    gallerySelected = e.target.checked ? new Set(galleryCrops.map((c) => c.id)) : new Set();
    renderGallery();
});

document.getElementById("gallery-move-target").addEventListener("change", updateGalleryToolbar);

document.getElementById("gallery-delete-selected").addEventListener("click", async () => {
    const ids = [...gallerySelected];
    if (ids.length === 0) return;
    if (!confirm(`Delete ${ids.length} selected crop(s)? This can't be undone.`)) return;

    await api("/api/crops/bulk-delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ crop_ids: ids }),
    });

    galleryCrops = galleryCrops.filter((c) => !gallerySelected.has(c.id));
    gallerySelected.clear();
    renderGallery();
    await loadAll();
});

document.getElementById("gallery-move-selected").addEventListener("click", async () => {
    const ids = [...gallerySelected];
    const targetValue = document.getElementById("gallery-move-target").value;
    if (ids.length === 0 || !targetValue) return;

    let body;
    if (targetValue === "__new__") {
        // Two different people ended up under one name - split them out into
        // a brand new person without leaving the gallery.
        const name = prompt(`Name for the new person these ${ids.length} crop(s) belong to:`);
        if (!name || !name.trim()) return;
        body = { crop_ids: ids, new_person_name: name.trim() };
    } else {
        const toId = parseInt(targetValue, 10);
        const toName = peopleCache.find((p) => p.id === toId)?.name || toId;
        if (!confirm(`Move ${ids.length} selected crop(s) to "${toName}"?`)) return;
        body = { crop_ids: ids, to_person_id: toId };
    }

    await api("/api/crops/move", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
    });

    galleryCrops = galleryCrops.filter((c) => !gallerySelected.has(c.id));
    gallerySelected.clear();
    renderGallery();
    await loadAll();
    populateMoveTargets();
});

document.getElementById("gallery-close").addEventListener("click", () => {
    document.getElementById("gallery-backdrop").hidden = true;
});

loadAll();
setInterval(loadAll, 15000);
