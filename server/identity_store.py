"""
SQLite store for named people and their re-id crops, the audit log and
(via server/visits.py) visits. Schema is managed by server/migrations.py.

All DB calls are blocking sqlite3 - callers from aiohttp handlers should
run them via asyncio.to_thread.
"""

import os
import sqlite3
import time
import uuid

import cv2
import numpy as np

from embedding.vectors import l2_normalize, mean_embedding
from server import migrations

DATA_DIR = os.environ.get("DATA_DIR", "data")
DB_PATH = os.environ.get("IDENTITY_DB_PATH", os.path.join(DATA_DIR, "guardsense.db"))
CROPS_DIR = os.environ.get("CROPS_DIR_SERVER", os.path.join(DATA_DIR, "crops"))


def connect():
    # generous busy timeout so writers wait out a maintenance pass instead of erroring
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


_connect = connect


def init_db():
    os.makedirs(CROPS_DIR, exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)

    is_new = not os.path.exists(DB_PATH)
    conn = connect()
    try:
        if is_new:
            # only takes effect before the first table exists
            conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
        conn.execute("PRAGMA journal_mode = WAL")

        migrations.migrate(conn)

        # A brand-new DB has no stale embeddings, so it starts on the configured model.
        has_data = conn.execute("SELECT EXISTS(SELECT 1 FROM crops)").fetchone()[0]
        if not has_data:
            conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('reid_model', ?)",
                         (configured_reid_version(),))
        conn.commit()
    finally:
        conn.close()


def configured_reid_version():
    name = os.environ.get("REID_MODEL_NAME", "osnet_ain_x1_0")
    weights = os.path.basename(os.environ.get("REID_MODEL_PATH", ""))
    return f"{name}:{weights}" if weights else name


def get_reid_model_version():
    conn = connect()
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'reid_model'").fetchone()
        return row["value"] if row else None
    finally:
        conn.close()


def set_reid_model_version(version):
    conn = connect()
    try:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('reid_model', ?)", (version,))
        conn.commit()
    finally:
        conn.close()


def compute_quality(image_bgr):
    """0..1 heuristic for 'is this crop worth keeping': sharpness (variance
    of the Laplacian - blurry/motion-smeared crops score low) weighted over
    size (tiny far-away crops carry little identity signal)."""

    if image_bgr is None or image_bgr.size == 0:
        return 0.0

    height, width = image_bgr.shape[:2]
    gray = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2GRAY)
    sharpness = min(1.0, float(cv2.Laplacian(gray, cv2.CV_64F).var()) / 150.0)
    size = min(1.0, (height * width) / 20000.0)
    return round(0.6 * sharpness + 0.4 * size, 4)


def _quality_from_jpeg(jpeg_bytes):
    image = cv2.imdecode(np.frombuffer(jpeg_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    return compute_quality(image)


def _pack(embedding):
    return l2_normalize(embedding).astype(np.float32).tobytes()


def _unpack(blob):
    if blob is None:
        return None
    return np.frombuffer(blob, dtype=np.float32)


def _crop_url(filename):
    return f"/crop-image/{filename}"


def _row_to_crop(row):
    return {
        "id": row["id"],
        "person_id": row["person_id"],
        "session_key": row["session_key"],
        "camera_id": row["camera_id"],
        "track_id": row["track_id"],
        "url": _crop_url(row["filename"]),
        "created_at": row["created_at"],
    }


def _remove_files(filenames):
    """Called only after the DB commit, so a failed commit never leaves rows
    pointing at deleted files (R4). Missing files are fine."""
    for name in filenames:
        try:
            os.remove(os.path.join(CROPS_DIR, name))
        except OSError:
            pass


def add_crop(camera_id, run_id, track_id, jpeg_bytes, embedding, person_id=None,
             suggested_person_id=None, suggested_similarity=None):
    """person_id is set only when capture judged the match strong enough to
    enrol (it then feeds that person's embedding). A weaker match arrives as
    suggested_person_id/suggested_similarity on an unassigned crop instead."""

    filename = f"{uuid.uuid4().hex}.jpg"
    with open(os.path.join(CROPS_DIR, filename), "wb") as f:
        f.write(jpeg_bytes)

    # run_id: ByteTrack restarts its IDs at 1 on every capture start
    session_key = f"{camera_id}:{run_id}:{track_id}"
    quality = _quality_from_jpeg(jpeg_bytes)

    conn = connect()
    try:
        cur = conn.execute(
            """INSERT INTO crops (person_id, session_key, camera_id, track_id,
                                   filename, embedding, created_at, quality, run_id,
                                   suggested_person_id, suggested_similarity)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (person_id, session_key, camera_id, track_id, filename, _pack(embedding),
             time.time(), quality, run_id, suggested_person_id, suggested_similarity)
        )
        if person_id is not None:
            _add_to_person_embedding(conn, person_id, embedding)
        conn.commit()
        return cur.lastrowid
    except Exception:
        conn.rollback()
        _remove_files([filename])
        raise
    finally:
        conn.close()


def list_person_embeddings():
    """Every named person that has an embedding yet, for the capture
    node's live re-id matcher to pull down periodically."""

    conn = connect()
    try:
        rows = conn.execute(
            "SELECT id, name, embedding FROM persons WHERE embedding IS NOT NULL"
        ).fetchall()
        return [
            {"id": row["id"], "name": row["name"], "embedding": _unpack(row["embedding"]).tolist()}
            for row in rows
        ]
    finally:
        conn.close()


def list_unassigned_groups():
    """One query (R6): window functions pick each group's oldest, newest and
    best-suggested crop."""

    conn = connect()
    try:
        rows = conn.execute(
            """SELECT c.*, p.name AS suggested_name,
                      COUNT(*) OVER w AS crop_count,
                      ROW_NUMBER() OVER (PARTITION BY c.session_key ORDER BY c.created_at ASC) AS rn_old,
                      ROW_NUMBER() OVER (PARTITION BY c.session_key ORDER BY c.created_at DESC) AS rn_new,
                      ROW_NUMBER() OVER (PARTITION BY c.session_key
                                         ORDER BY c.suggested_similarity DESC) AS rn_sug
               FROM crops c LEFT JOIN persons p ON p.id = c.suggested_person_id
               WHERE c.person_id IS NULL
               WINDOW w AS (PARTITION BY c.session_key)"""
        ).fetchall()
    finally:
        conn.close()

    groups = {}
    for row in rows:
        g = groups.setdefault(row["session_key"], {
            "session_key": row["session_key"], "camera_id": row["camera_id"],
            "track_id": row["track_id"], "crop_count": row["crop_count"],
            "suggested_person_id": None, "suggested_name": None, "suggested_similarity": None,
        })
        if row["rn_old"] == 1:
            g["oldest"] = _row_to_crop(row)
        if row["rn_new"] == 1:
            g["newest"] = _row_to_crop(row)
            g["_last"] = row["created_at"]
        if row["rn_sug"] == 1 and row["suggested_person_id"] is not None:
            g["suggested_person_id"] = row["suggested_person_id"]
            g["suggested_name"] = row["suggested_name"]
            g["suggested_similarity"] = row["suggested_similarity"]

    ordered = sorted(groups.values(), key=lambda g: g["_last"], reverse=True)
    for g in ordered:
        del g["_last"]
    return ordered


def get_group_crops(session_key):
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT * FROM crops WHERE session_key = ? AND person_id IS NULL
               ORDER BY created_at ASC""",
            (session_key,)
        ).fetchall()
        return [_row_to_crop(r) for r in rows]
    finally:
        conn.close()


def list_persons():
    conn = connect()
    try:
        rows = conn.execute(
            """SELECT p.id AS pid, p.name,
                      COUNT(c.id) OVER (PARTITION BY p.id) AS crop_count,
                      ROW_NUMBER() OVER (PARTITION BY p.id ORDER BY c.created_at ASC) AS rn_old,
                      ROW_NUMBER() OVER (PARTITION BY p.id ORDER BY c.created_at DESC) AS rn_new,
                      c.*
               FROM persons p LEFT JOIN crops c ON c.person_id = p.id"""
        ).fetchall()
    finally:
        conn.close()

    people = {}
    for row in rows:
        person = people.setdefault(row["pid"], {
            "id": row["pid"], "name": row["name"],
            "crop_count": row["crop_count"] if row["id"] is not None else 0,
            "oldest": None, "newest": None,
        })
        if row["id"] is not None:
            if row["rn_old"] == 1:
                person["oldest"] = _row_to_crop(row)
            if row["rn_new"] == 1:
                person["newest"] = _row_to_crop(row)
    return sorted(people.values(), key=lambda p: p["name"].lower())


def get_person_crops(person_id):
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT * FROM crops WHERE person_id = ? ORDER BY created_at ASC",
            (person_id,)
        ).fetchall()
        return [_row_to_crop(r) for r in rows]
    finally:
        conn.close()


def get_person(person_id):
    conn = connect()
    try:
        row = conn.execute("SELECT * FROM persons WHERE id = ?", (person_id,)).fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _add_to_person_embedding(conn, person_id, vector):
    """Incremental update (R7): keep the running sum of normalised crop vectors
    and re-derive the mean from it instead of reloading every crop."""
    row = conn.execute("SELECT emb_sum, emb_count FROM persons WHERE id = ?", (person_id,)).fetchone()
    if row is None:
        return
    vec = l2_normalize(vector).astype(np.float32)
    if row["emb_sum"] is None or row["emb_count"] == 0:
        total, count = vec, 1
    else:
        total, count = _unpack(row["emb_sum"]) + vec, row["emb_count"] + 1
    conn.execute(
        "UPDATE persons SET emb_sum = ?, emb_count = ?, embedding = ? WHERE id = ?",
        (total.astype(np.float32).tobytes(), count, l2_normalize(total).tobytes(), person_id)
    )


def _recompute_person_embedding(conn, person_id):
    rows = conn.execute(
        "SELECT embedding FROM crops WHERE person_id = ? AND embedding IS NOT NULL",
        (person_id,)
    ).fetchall()

    vectors = [_unpack(r["embedding"]) for r in rows]

    if vectors:
        total = l2_normalize(np.stack(vectors)).sum(axis=0).astype(np.float32)
        conn.execute(
            "UPDATE persons SET embedding = ?, emb_sum = ?, emb_count = ? WHERE id = ?",
            (mean_embedding(vectors).tobytes(), total.tobytes(), len(vectors), person_id)
        )
    else:
        # No crops left -> nothing to base an identity on. Leaving the old
        # mean in place let an emptied person keep matching new detections
        # forever. The person (name) stays; only the embedding goes.
        conn.execute(
            "UPDATE persons SET embedding = NULL, emb_sum = NULL, emb_count = 0 WHERE id = ?",
            (person_id,)
        )


def create_person(name):
    conn = connect()
    try:
        cur = conn.execute(
            "INSERT INTO persons (name, embedding, created_at) VALUES (?, NULL, ?)",
            (name, time.time())
        )
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _delete_crops(conn, crop_ids):
    """Deletes the rows and returns their file names; the caller removes the
    files after committing (R4)."""
    placeholders = ",".join("?" * len(crop_ids))
    names = [r["filename"] for r in conn.execute(
        f"SELECT filename FROM crops WHERE id IN ({placeholders})", crop_ids
    ).fetchall()]
    conn.execute(f"DELETE FROM crops WHERE id IN ({placeholders})", crop_ids)
    return names


def _delete_crops_chunked(conn, crop_ids, chunk=500):
    # SQLite caps bound variables per statement - a big purge can be tens of thousands of ids
    names = []
    for i in range(0, len(crop_ids), chunk):
        names += _delete_crops(conn, crop_ids[i:i + chunk])
    return names


def assign_group_to_person(session_key, person_id, exclude_crop_ids=None):
    """Assigns every remaining (non-excluded) crop of an unlabeled group to
    an existing or newly-created person. Excluded crops are deleted outright
    - they're outliers the admin chose to drop, not just unlinked."""

    exclude_crop_ids = exclude_crop_ids or []

    conn = connect()
    try:
        names = _delete_crops(conn, exclude_crop_ids) if exclude_crop_ids else []

        conn.execute(
            "UPDATE crops SET person_id = ? WHERE session_key = ? AND person_id IS NULL",
            (person_id, session_key)
        )
        _recompute_person_embedding(conn, person_id)
        conn.commit()
    finally:
        conn.close()
    _remove_files(names)


def merge_persons(from_id, into_id, exclude_crop_ids=None):
    """Moves every remaining crop from `from_id` into `into_id`, deletes any
    crops the admin excluded as outliers, then deletes the now-empty
    `from_id` person. Embeddings on `into_id` are recomputed from the
    combined crop set."""

    if from_id == into_id:
        raise ValueError("cannot merge a person into themselves")

    exclude_crop_ids = exclude_crop_ids or []

    conn = connect()
    try:
        names = _delete_crops(conn, exclude_crop_ids) if exclude_crop_ids else []

        conn.execute("UPDATE crops SET person_id = ? WHERE person_id = ?", (into_id, from_id))
        conn.execute("UPDATE visits SET person_id = ? WHERE person_id = ?", (into_id, from_id))
        conn.execute("DELETE FROM persons WHERE id = ?", (from_id,))
        _recompute_person_embedding(conn, into_id)
        conn.commit()
    finally:
        conn.close()
    _remove_files(names)


def add_audit(ts, action, detail, remote):
    conn = connect()
    try:
        conn.execute(
            "INSERT INTO audit_log (ts, action, detail, remote) VALUES (?, ?, ?, ?)",
            (ts, action, detail, remote)
        )
        conn.commit()
    finally:
        conn.close()


def list_audit(limit=200):
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT ts, action, detail, remote FROM audit_log ORDER BY ts DESC LIMIT ?", (limit,)
        ).fetchall()]
    finally:
        conn.close()


def move_crops(crop_ids, to_person_id):
    """Reassigns specific crops to a different person - the fix for 'this
    person card actually has two different people mixed into it': select
    the wrong ones, move them to a (possibly new) correct person."""

    if not crop_ids:
        return

    conn = connect()
    try:
        placeholders = ",".join("?" * len(crop_ids))
        rows = conn.execute(
            f"SELECT DISTINCT person_id FROM crops WHERE id IN ({placeholders})", crop_ids
        ).fetchall()
        source_person_ids = {r["person_id"] for r in rows if r["person_id"] is not None}

        conn.execute(
            f"UPDATE crops SET person_id = ? WHERE id IN ({placeholders})",
            [to_person_id, *crop_ids]
        )

        for person_id in source_person_ids | {to_person_id}:
            _recompute_person_embedding(conn, person_id)

        conn.commit()
    finally:
        conn.close()


def delete_crops_bulk(crop_ids):
    """Bulk crop delete - recomputes each affected person's embedding once at the end."""

    if not crop_ids:
        return 0

    conn = connect()
    try:
        placeholders = ",".join("?" * len(crop_ids))
        rows = conn.execute(
            f"SELECT DISTINCT person_id FROM crops WHERE id IN ({placeholders})", crop_ids
        ).fetchall()
        affected_person_ids = {r["person_id"] for r in rows if r["person_id"] is not None}

        names = _delete_crops_chunked(conn, crop_ids)

        for person_id in affected_person_ids:
            _recompute_person_embedding(conn, person_id)

        conn.commit()
    finally:
        conn.close()
    _remove_files(names)
    return len(crop_ids)


def delete_crop(crop_id):
    delete_crops_bulk([crop_id])


def delete_groups(session_keys):
    """Bulk delete of unlabeled groups - one admin action to clear out a pile
    of false-positive sightings (bikes, shadows, ...)."""

    if not session_keys:
        return 0

    conn = connect()
    try:
        placeholders = ",".join("?" * len(session_keys))
        ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM crops WHERE session_key IN ({placeholders}) AND person_id IS NULL",
            session_keys
        ).fetchall()]

        names = _delete_crops_chunked(conn, ids) if ids else []
        conn.commit()
    finally:
        conn.close()
    _remove_files(names)
    return len(ids)


def delete_group(session_key):
    delete_groups([session_key])


def purge_unassigned(max_age_seconds):
    """Deletes every unlabeled crop (row, embedding and image file) older
    than max_age_seconds. Named people's crops are never touched."""

    cutoff = time.time() - max_age_seconds
    conn = connect()
    try:
        ids = [r["id"] for r in conn.execute(
            "SELECT id FROM crops WHERE person_id IS NULL AND created_at < ?", (cutoff,)
        ).fetchall()]
        names = _delete_crops_chunked(conn, ids)
        conn.commit()
    finally:
        conn.close()
    _remove_files(names)
    return len(ids)


def _backfill_quality(conn, rows):
    """Crops stored before the quality column existed have NULL there -
    score them from their image files so pruning has something to rank on."""

    updated = 0
    for row in rows:
        if row["quality"] is not None:
            continue
        path = os.path.join(CROPS_DIR, row["filename"])
        image = cv2.imread(path)
        quality = compute_quality(image) if image is not None else 0.0
        conn.execute("UPDATE crops SET quality = ? WHERE id = ?", (quality, row["id"]))
        updated += 1
    if updated:
        conn.commit()


def prune_person(person_id, keep, min_similarity=0.45, min_quality=0.1):
    """Shrinks one person's crops down to at most `keep`: drops outliers far
    from the person's centroid and junk (blurry/tiny) crops, then greedily
    picks a varied set (farthest-point sampling, weighted by quality).
    Returns how many crops were deleted."""

    conn = connect()
    try:
        rows = conn.execute(
            """SELECT id, filename, embedding, quality FROM crops
               WHERE person_id = ? AND embedding IS NOT NULL""",
            (person_id,)
        ).fetchall()

        if len(rows) <= keep:
            return 0

        _backfill_quality(conn, rows)
        rows = conn.execute(
            """SELECT id, embedding, quality FROM crops
               WHERE person_id = ? AND embedding IS NOT NULL""",
            (person_id,)
        ).fetchall()

        ids = np.array([r["id"] for r in rows])
        vectors = l2_normalize(np.stack([_unpack(r["embedding"]) for r in rows]))
        quality = np.array([r["quality"] or 0.0 for r in rows], dtype=np.float32)

        centroid = l2_normalize(vectors.mean(axis=0))
        similarity = vectors @ centroid

        eligible = similarity >= min_similarity
        if eligible.sum() > keep:
            good = eligible & (quality >= min_quality)
            if good.sum() >= keep:
                eligible = good

        candidates = np.where(eligible)[0]
        if len(candidates) == 0:
            return 0

        if len(candidates) > keep:
            cand_vectors = vectors[candidates]
            cand_quality = quality[candidates]

            first = int(np.argmax(cand_quality))
            selected = [first]
            min_distance = 1.0 - cand_vectors @ cand_vectors[first]

            for _ in range(keep - 1):
                score = min_distance * (0.5 + 0.5 * cand_quality)
                score[selected] = -1.0
                pick = int(np.argmax(score))
                selected.append(pick)
                min_distance = np.minimum(min_distance, 1.0 - cand_vectors @ cand_vectors[pick])

            candidates = candidates[selected]

        keep_ids = set(int(i) for i in ids[candidates])
        delete_ids = [int(i) for i in ids if int(i) not in keep_ids]

        names = _delete_crops_chunked(conn, delete_ids)
        _recompute_person_embedding(conn, person_id)
        conn.commit()
    finally:
        conn.close()
    _remove_files(names)
    return len(delete_ids)


def prune_all_persons(keep, min_similarity=0.45):
    conn = connect()
    try:
        person_ids = [r["person_id"] for r in conn.execute(
            "SELECT person_id FROM crops WHERE person_id IS NOT NULL "
            "GROUP BY person_id HAVING COUNT(*) > ?", (keep,)
        ).fetchall()]
    finally:
        conn.close()

    deleted = 0
    for person_id in person_ids:
        deleted += prune_person(person_id, keep, min_similarity)
    return deleted


def run_retention(unassigned_max_age_seconds, person_max_crops, person_min_similarity,
                  visit_max_age_days=30, snapshot_retention_days=14):
    """One full maintenance pass; returns a summary dict. Reclaims freed pages
    incrementally (no blocking VACUUM)."""

    from server import visits  # local import: visits depends on this module

    purged = purge_unassigned(unassigned_max_age_seconds)
    pruned = prune_all_persons(person_max_crops, person_min_similarity)
    visit_result = visits.purge_old(visit_max_age_days, snapshot_retention_days)

    conn = connect()
    try:
        conn.execute("PRAGMA incremental_vacuum")
        conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
    finally:
        conn.close()

    return {"unassigned_purged": purged, "person_pruned": pruned, **visit_result}


def list_all_crops():
    """Every crop's id, file name and owner, for tools/reembed.py."""
    conn = connect()
    try:
        return [dict(r) for r in conn.execute("SELECT id, filename, person_id FROM crops ORDER BY id")]
    finally:
        conn.close()


def set_crop_embeddings(updates):
    """updates: [(crop_id, vector)]. Then recomputes every person's mean from them."""
    conn = connect()
    try:
        conn.executemany("UPDATE crops SET embedding = ? WHERE id = ?",
                         [(_pack(v), cid) for cid, v in updates])
        for row in conn.execute("SELECT id FROM persons").fetchall():
            _recompute_person_embedding(conn, row["id"])
        conn.commit()
    finally:
        conn.close()


def delete_person(person_id):
    conn = connect()
    try:
        names = [r["filename"] for r in conn.execute(
            "SELECT filename FROM crops WHERE person_id = ?", (person_id,)
        ).fetchall()]

        conn.execute("DELETE FROM crops WHERE person_id = ?", (person_id,))
        conn.execute("UPDATE visits SET person_id = NULL WHERE person_id = ?", (person_id,))
        conn.execute("DELETE FROM persons WHERE id = ?", (person_id,))
        conn.commit()
    finally:
        conn.close()
    _remove_files(names)
    return len(names)
