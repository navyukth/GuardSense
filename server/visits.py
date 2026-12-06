"""Visits: one row per person-presence on a camera. Consecutive tracks of the
same identity on the same camera within VISIT_MERGE_SECONDS are merged (R9), so
a loitering person whose ByteTrack ID splits raises one alert, not many.

`VisitBuilder` is the in-memory state machine fed by the capture's track_*
messages; the functions below are the SQLite side.
"""

import json
import os
import time
import uuid

import numpy as np

from embedding.vectors import cosine, l2_normalize
from server import identity_store as store
from server import movement

SNAPSHOT_DIR = os.environ.get("SNAPSHOT_DIR", os.path.join(store.DATA_DIR, "snapshots"))

_JSON_FIELDS = ("track_ids", "vlm_json", "verdict_json", "movement_json")


def _row(row):
    d = dict(row)
    for key in _JSON_FIELDS:
        if d.get(key):
            d[key] = json.loads(d[key])
    d.pop("embedding", None)  # raw bytes; internal use only (see get_visit_embedding)
    d["is_night"] = bool(d.get("is_night"))
    d["static_suspect"] = bool(d.get("static_suspect"))
    return d


def get_visit_embedding(visit_id):
    conn = store.connect()
    try:
        row = conn.execute("SELECT embedding FROM visits WHERE id = ?", (visit_id,)).fetchone()
        return None if row is None or row["embedding"] is None else np.frombuffer(row["embedding"], np.float32)
    finally:
        conn.close()


def insert_visit(visit):
    conn = store.connect()
    try:
        conn.execute(
            """INSERT INTO visits (id, camera_id, run_id, track_ids, session_key, person_id, label,
                                   identity_similarity, start_ts, end_ts, duration_s, status, is_night)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (visit["id"], visit["camera_id"], visit.get("run_id"), json.dumps(visit.get("track_ids", [])),
             visit.get("session_key"), visit.get("person_id"), visit.get("label"),
             visit.get("identity_similarity"), visit["start_ts"], visit.get("end_ts"),
             visit.get("duration_s", 0.0), visit.get("status", "active"), int(visit.get("is_night", False)))
        )
        conn.commit()
    finally:
        conn.close()


_UPDATABLE = {
    "track_ids", "person_id", "label", "identity_similarity", "end_ts", "duration_s", "status",
    "category", "activity", "description", "vlm_json", "vlm_model", "severity", "investigation_state",
    "verdict_json", "reviewed_by_user", "is_night", "static_suspect", "summary", "embedding", "movement_json",
}


def update_visit(visit_id, **fields):
    bad = set(fields) - _UPDATABLE
    if bad:
        raise ValueError(f"cannot update visit fields: {sorted(bad)}")
    if not fields:
        return
    values = [json.dumps(v) if k in _JSON_FIELDS else v for k, v in fields.items()]
    conn = store.connect()
    try:
        conn.execute(f"UPDATE visits SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     [*values, visit_id])
        conn.commit()
    finally:
        conn.close()


def get_visit(visit_id):
    conn = store.connect()
    try:
        row = conn.execute("SELECT * FROM visits WHERE id = ?", (visit_id,)).fetchone()
        if row is None:
            return None
        visit = _row(row)
        visit["snapshots"] = [snapshot_dict(s) for s in conn.execute(
            "SELECT * FROM visit_snapshots WHERE visit_id = ? ORDER BY ts ASC", (visit_id,))]
        return visit
    finally:
        conn.close()


def list_visits(since_ts=None, until_ts=None, camera_id=None, person_id=None, identity="any", limit=100):
    where, params = [], []
    if since_ts is not None:
        where.append("start_ts >= ?")
        params.append(since_ts)
    if until_ts is not None:
        where.append("start_ts < ?")
        params.append(until_ts)
    if camera_id:
        where.append("camera_id = ?")
        params.append(camera_id)
    if person_id is not None:
        where.append("person_id = ?")
        params.append(person_id)
    if identity == "known":
        where.append("person_id IS NOT NULL")
    elif identity == "unknown":
        where.append("person_id IS NULL")

    sql = "SELECT * FROM visits"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY start_ts DESC LIMIT ?"
    params.append(limit)

    conn = store.connect()
    try:
        return [_row(r) for r in conn.execute(sql, params).fetchall()]
    finally:
        conn.close()


def snapshot_dict(row):
    d = dict(row)
    d["bbox"] = json.loads(d["bbox"]) if d.get("bbox") else None
    d["objects"] = json.loads(d["objects"]) if d.get("objects") else []
    d["is_night"] = bool(d["is_night"])
    d["frame_url"] = f"/snapshot-image/{os.path.basename(d['frame_path'])}" if d.get("frame_path") else None
    d["crop_url"] = f"/snapshot-image/{os.path.basename(d['crop_path'])}" if d.get("crop_path") else None
    return d


def add_snapshot_part(visit_id, ts, kind, jpeg, bbox=None, objects=None, is_night=False, trigger="start"):
    """A snapshot is a full frame plus a padded crop sent as two messages with the
    same ts; the second one fills in the row the first one created."""
    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    name = f"{uuid.uuid4().hex}_{kind}.jpg"
    with open(os.path.join(SNAPSHOT_DIR, name), "wb") as f:
        f.write(jpeg)

    column = "frame_path" if kind == "frame" else "crop_path"
    conn = store.connect()
    try:
        row = conn.execute("SELECT id FROM visit_snapshots WHERE visit_id = ? AND ts = ?",
                           (visit_id, ts)).fetchone()
        if row:
            conn.execute(f"UPDATE visit_snapshots SET {column} = ? WHERE id = ?", (name, row["id"]))
            snapshot_id = row["id"]
        else:
            cur = conn.execute(
                f"""INSERT INTO visit_snapshots (visit_id, ts, {column}, bbox, objects, is_night, trigger)
                    VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (visit_id, ts, name, json.dumps(bbox), json.dumps(objects or []), int(is_night), trigger))
            snapshot_id = cur.lastrowid
        conn.commit()
        return snapshot_id
    finally:
        conn.close()


def purge_old(visit_max_age_days, snapshot_retention_days):
    """Visits that were escalated (severity medium/high) or reviewed by the user are kept."""
    now = time.time()
    keep = "(severity IS NULL OR severity IN ('none', 'low')) AND reviewed_by_user IS NULL"
    keep_v = keep.replace("severity", "v.severity").replace("reviewed_by_user", "v.reviewed_by_user")
    conn = store.connect()
    try:
        old_snaps = conn.execute(
            f"""SELECT s.id, s.frame_path, s.crop_path FROM visit_snapshots s
                JOIN visits v ON v.id = s.visit_id WHERE {keep_v} AND s.ts < ?""",
            (now - snapshot_retention_days * 86400,)).fetchall()
        conn.executemany("DELETE FROM visit_snapshots WHERE id = ?", [(r["id"],) for r in old_snaps])
        visit_ids = [r["id"] for r in conn.execute(
            f"SELECT id FROM visits WHERE {keep} AND start_ts < ? AND status = 'ended'",
            (now - visit_max_age_days * 86400,))]
        files = [r[k] for r in old_snaps for k in ("frame_path", "crop_path") if r[k]]
        for vid in visit_ids:
            files += [r[k] for r in conn.execute(
                "SELECT frame_path, crop_path FROM visit_snapshots WHERE visit_id = ?", (vid,))
                for k in ("frame_path", "crop_path") if r[k]]
            conn.execute("DELETE FROM visits WHERE id = ?", (vid,))
        conn.commit()
    finally:
        conn.close()

    for name in files:
        try:
            os.remove(os.path.join(SNAPSHOT_DIR, name))
        except OSError:
            pass
    return {"snapshots_purged": len(old_snaps), "visits_purged": len(visit_ids)}


class _Live:
    def __init__(self, visit_id, msg):
        self.id = visit_id
        self.camera_id = msg["camera_id"]
        self.run_id = msg["run_id"]
        self.live_tracks = set()
        self.track_ids = []
        self.person_id = None
        self.label = None
        self.similarity = None
        self.start_ts = msg["ts"]
        self.last_seen = msg["ts"]
        self.is_night = bool(msg.get("is_night"))
        self.static_suspect = bool(msg.get("static_suspect"))
        self.emb_sum = None
        self.status = "active"
        self.trail = []

    def add_embedding(self, vector):
        v = l2_normalize(vector)
        self.emb_sum = v if self.emb_sum is None else self.emb_sum + v

    def public(self):
        return {
            "id": self.id, "camera_id": self.camera_id, "run_id": self.run_id,
            "track_ids": list(self.track_ids), "person_id": self.person_id, "label": self.label,
            "identity_similarity": self.similarity, "start_ts": self.start_ts,
            "end_ts": self.last_seen if self.status == "ended" else None,
            "duration_s": max(0.0, self.last_seen - self.start_ts), "status": self.status,
            "is_night": self.is_night, "static_suspect": self.static_suspect,
        }


class VisitBuilder:
    """Feed it track_started/updated/ended dicts and crop embeddings; each call
    returns events [("start"|"update"|"end", visit_dict)] for the caller to run
    rules/notifications on. Not thread-safe: use from one thread at a time."""

    def __init__(self, merge_seconds=60.0, merge_similarity=0.8):
        self.merge_seconds = merge_seconds
        self.merge_similarity = merge_similarity
        self.live = {}      # visit_id -> _Live (active visits only)
        self.by_track = {}  # (camera_id, run_id, track_id) -> visit_id
        self._pending_embeddings = {}  # crops that arrive before their visit exists

    @staticmethod
    def _add_trail(visit, msg):
        trail = msg.get("trail")
        if isinstance(trail, list):
            visit.trail.extend(p for p in trail if isinstance(p, (list, tuple)) and len(p) == 4)
            del visit.trail[:-movement.MAX_TRAIL]

    def _key(self, msg):
        return (msg["camera_id"], msg["run_id"], msg["track_id"])

    def visit_for_track(self, camera_id, run_id, track_id):
        return self.by_track.get((camera_id, run_id, track_id))

    def _compatible(self, visit, msg):
        person_id = msg.get("person_id")
        if visit.person_id is not None or person_id is not None:
            return visit.person_id == person_id
        # both unknown: only merge when we have embeddings that look alike
        pending = self._pending_embeddings.get(self._key(msg))
        if visit.emb_sum is None or pending is None:
            return False
        return cosine(visit.emb_sum, pending) >= self.merge_similarity

    def track_started(self, msg):
        key = self._key(msg)
        ts = msg["ts"]

        target = None
        for visit in self.live.values():
            if (visit.camera_id == msg["camera_id"] and not visit.live_tracks
                    and ts - visit.last_seen <= self.merge_seconds and self._compatible(visit, msg)):
                target = visit
                break

        events = []
        if target is None:
            target = _Live(uuid.uuid4().hex, msg)
            self.live[target.id] = target
            kind = "start"
        else:
            kind = "update"

        pending = self._pending_embeddings.pop(key, None)
        if pending is not None:
            target.add_embedding(pending)

        target.live_tracks.add(key[2])
        if key[2] not in target.track_ids:
            target.track_ids.append(key[2])
        target.last_seen = ts
        self._add_trail(target, msg)
        target.is_night = target.is_night or bool(msg.get("is_night"))
        self.by_track[key] = target.id
        self._apply_identity(target, msg)

        public = target.public()
        public["session_key"] = f"{msg['camera_id']}:{msg['run_id']}:{msg['track_id']}"
        if kind == "start":
            insert_visit(public)
            if target.static_suspect:
                update_visit(target.id, static_suspect=1)
        else:
            update_visit(target.id, track_ids=public["track_ids"], duration_s=public["duration_s"],
                         person_id=target.person_id, label=target.label,
                         identity_similarity=target.similarity)
        events.append((kind, public))
        return events

    @staticmethod
    def _embedding_field(visit):
        if visit.emb_sum is None:
            return {}
        return {"embedding": l2_normalize(visit.emb_sum).astype(np.float32).tobytes()}

    @staticmethod
    def _apply_identity(visit, msg):
        if msg.get("person_id") is not None:
            visit.person_id = msg["person_id"]
            visit.label = msg.get("label")
            visit.similarity = msg.get("similarity")

    def track_updated(self, msg):
        visit_id = self.by_track.get(self._key(msg))
        visit = self.live.get(visit_id)
        if visit is None:
            return []
        visit.last_seen = max(visit.last_seen, msg["ts"])
        self._add_trail(visit, msg)
        visit.is_night = visit.is_night or bool(msg.get("is_night"))
        was_static = visit.static_suspect
        visit.static_suspect = bool(msg.get("static_suspect"))   # it moved: it is real after all
        self._apply_identity(visit, msg)
        public = visit.public()
        public["became_real"] = was_static and not visit.static_suspect
        update_visit(visit.id, duration_s=public["duration_s"], person_id=visit.person_id,
                     label=visit.label, identity_similarity=visit.similarity, is_night=int(visit.is_night),
                     static_suspect=int(visit.static_suspect),
                     **self._embedding_field(visit))
        return [("update", public)]

    def track_ended(self, msg):
        visit = self.live.get(self.by_track.get(self._key(msg)))
        if visit is None:
            return []
        visit.live_tracks.discard(msg["track_id"])
        visit.last_seen = max(visit.last_seen, msg["ts"])
        self._add_trail(visit, msg)
        return []

    def crop_embedding(self, camera_id, run_id, track_id, vector):
        visit = self.live.get(self.by_track.get((camera_id, run_id, track_id)))
        if visit is not None:
            visit.add_embedding(vector)
        else:
            self._pending_embeddings[(camera_id, run_id, track_id)] = np.asarray(vector, dtype=np.float32)

    def tick(self, now):
        """Closes visits whose last track ended more than merge_seconds ago."""
        events = []
        for visit in list(self.live.values()):
            if not visit.live_tracks and now - visit.last_seen > self.merge_seconds:
                events.append(("end", self._finish(visit)))
        return events

    def close_all(self, now):
        """Capture disconnected: its tracks are gone, so wind everything down."""
        events = []
        for visit in list(self.live.values()):
            visit.live_tracks.clear()
            visit.last_seen = max(visit.last_seen, now)
            events.append(("end", self._finish(visit)))
        return events

    def _finish(self, visit):
        visit.status = "ended"
        public = visit.public()
        fields = {}
        try:
            found = movement.summarise(visit.trail)
        except Exception:      # a bad trail must never stop a visit from closing
            found = None
        if found:
            fields = {"movement_json": found, "activity": found["summary"]}
        update_visit(visit.id, status="ended", end_ts=public["end_ts"], duration_s=public["duration_s"],
                     **fields, **self._embedding_field(visit))
        del self.live[visit.id]
        for key in [k for k, v in self.by_track.items() if v == visit.id]:
            del self.by_track[key]
        return public
