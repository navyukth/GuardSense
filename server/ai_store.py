"""SQLite side of the AI features. The agent never opens the database; it reaches all of this
through the token-protected /internal API (server/internal.py)."""

import datetime
import json
import time

import numpy as np

from embedding.vectors import cosine
from server import identity_store as store
from server import visits as visits_mod


def _j(value):
    return None if value is None else json.dumps(value)


def _loads(value):
    return json.loads(value) if value else None


def add_description(visit_id, snapshot_id, model, vlm_json, latency_ms, ts=None):
    conn = store.connect()
    try:
        cur = conn.execute(
            "INSERT INTO visit_descriptions (visit_id, snapshot_id, ts, model, vlm_json, latency_ms) "
            "VALUES (?, ?, ?, ?, ?, ?)", (visit_id, snapshot_id, ts or time.time(), model, json.dumps(vlm_json), latency_ms))
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def list_descriptions(visit_id):
    conn = store.connect()
    try:
        return [{"id": r["id"], "snapshot_id": r["snapshot_id"], "ts": r["ts"], "model": r["model"],
                 "vlm": json.loads(r["vlm_json"]), "latency_ms": r["latency_ms"]}
                for r in conn.execute("SELECT * FROM visit_descriptions WHERE visit_id = ? ORDER BY ts", (visit_id,))]
    finally:
        conn.close()


def put_vector(visit_id, model, text, vector):
    conn = store.connect()
    try:
        conn.execute("INSERT OR REPLACE INTO description_vectors (visit_id, model, text, vector) VALUES (?, ?, ?, ?)",
                     (visit_id, model, text, np.asarray(vector, dtype=np.float32).tobytes()))
        conn.commit()
    finally:
        conn.close()


def search_vectors(vector, k=5, start=None, end=None, model=None):
    """Brute-force cosine over stored description vectors (fine at home scale)."""
    sql = ("SELECT d.visit_id, d.text, d.vector, v.camera_id, v.start_ts, v.label, v.category "
           "FROM description_vectors d JOIN visits v ON v.id = d.visit_id WHERE 1=1")
    params = []
    if start is not None:
        sql += " AND v.start_ts >= ?"
        params.append(start)
    if end is not None:
        sql += " AND v.start_ts < ?"
        params.append(end)
    if model:
        sql += " AND d.model = ?"
        params.append(model)
    conn = store.connect()
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()
    scored = [(cosine(vector, np.frombuffer(r["vector"], np.float32)), r) for r in rows]
    scored.sort(key=lambda t: -t[0])
    return [{"visit_id": r["visit_id"], "score": round(float(s), 4), "text": r["text"][:200],
             "camera_id": r["camera_id"], "start_ts": r["start_ts"], "label": r["label"], "category": r["category"]}
            for s, r in scored[:k]]


def add_step(visit_id, step, node, tool=None, input_json=None, output_json=None):
    conn = store.connect()
    try:
        conn.execute("INSERT INTO investigation_steps (visit_id, step, node, tool, input_json, output_json, ts) "
                     "VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (visit_id, step, node, tool, _j(input_json), _j(output_json), time.time()))
        conn.commit()
    finally:
        conn.close()


def list_steps(visit_id):
    conn = store.connect()
    try:
        return [{"id": r["id"], "step": r["step"], "node": r["node"], "tool": r["tool"],
                 "input": _loads(r["input_json"]), "output": _loads(r["output_json"]), "ts": r["ts"]}
                for r in conn.execute("SELECT * FROM investigation_steps WHERE visit_id = ? ORDER BY id", (visit_id,))]
    finally:
        conn.close()


def record_job(job):
    """Upsert one llm_jobs row (the agent's queue lives in memory; this is the audit/metrics copy)."""
    conn = store.connect()
    try:
        conn.execute(
            """INSERT INTO llm_jobs (id, kind, priority, model, visit_id, payload_json, status, created_at,
                                     started_at, finished_at, error, swap_ms)
               VALUES (:id, :kind, :priority, :model, :visit_id, :payload_json, :status, :created_at,
                       :started_at, :finished_at, :error, :swap_ms)
               ON CONFLICT(id) DO UPDATE SET status = excluded.status, started_at = excluded.started_at,
                   finished_at = excluded.finished_at, error = excluded.error, swap_ms = excluded.swap_ms,
                   model = excluded.model""",
            {"payload_json": None, "visit_id": None, "model": None, "started_at": None, "finished_at": None,
             "error": None, "swap_ms": None, **job})
        conn.commit()
    finally:
        conn.close()


def list_jobs(limit=50):
    conn = store.connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM llm_jobs ORDER BY created_at DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


def save_digest(date, stats, summary, model):
    conn = store.connect()
    try:
        conn.execute("INSERT OR REPLACE INTO digests (date, stats_json, summary, model, created_at) VALUES (?, ?, ?, ?, ?)",
                     (date, json.dumps(stats), summary, model, time.time()))
        conn.commit()
    finally:
        conn.close()


def list_digests(limit=30):
    conn = store.connect()
    try:
        return [{"date": r["date"], "stats": json.loads(r["stats_json"]), "summary": r["summary"],
                 "model": r["model"], "created_at": r["created_at"]}
                for r in conn.execute("SELECT * FROM digests ORDER BY date DESC LIMIT ?", (limit,))]
    finally:
        conn.close()


def work(now=None):
    now = now or time.time()
    conn = store.connect()
    try:
        base = """SELECT v.*, (SELECT COUNT(*) FROM visit_descriptions d WHERE d.visit_id = v.id) AS n_desc,
                         (SELECT MAX(ts) FROM visit_descriptions d WHERE d.visit_id = v.id) AS last_desc_ts,
                         (SELECT id FROM visit_snapshots s WHERE s.visit_id = v.id ORDER BY ts DESC LIMIT 1) AS snap_id,
                         (SELECT ts FROM visit_snapshots s WHERE s.visit_id = v.id ORDER BY ts DESC LIMIT 1) AS snap_ts
                  FROM visits v"""

        def pack(rows):
            return [{"id": r["id"], "camera_id": r["camera_id"], "status": r["status"], "start_ts": r["start_ts"],
                     "person_id": r["person_id"], "label": r["label"], "is_night": bool(r["is_night"]),
                     "category": r["category"], "n_desc": r["n_desc"], "last_desc_ts": r["last_desc_ts"],
                     "latest_snapshot_id": r["snap_id"], "latest_snapshot_ts": r["snap_ts"],
                     "investigation_state": r["investigation_state"], "static_suspect": bool(r["static_suspect"])}
                    for r in rows]

        describe = pack(conn.execute(
            base + " WHERE v.static_suspect = 0 AND (v.status = 'active' OR v.start_ts > ?) AND (v.person_id IS NULL OR v.is_night = 1 "
            "OR v.investigation_state = 'queued') ORDER BY v.start_ts DESC LIMIT 50", (now - 600,)).fetchall())
        summarize = pack(conn.execute(
            base + " WHERE v.status = 'ended' AND v.summary IS NULL AND v.static_suspect = 0 AND v.start_ts > ? "
            "AND (v.activity IS NOT NULL OR EXISTS (SELECT 1 FROM visit_descriptions d WHERE d.visit_id = v.id)) "
            "ORDER BY v.start_ts DESC LIMIT 20", (now - 86400,)).fetchall())
        investigate = pack(conn.execute(
            base + " WHERE v.investigation_state = 'queued' ORDER BY v.start_ts LIMIT 20").fetchall())
        return {"now": now, "describe": describe, "summarize": summarize, "investigate": investigate}
    finally:
        conn.close()


def tracks_near(visit_id, window_seconds=300):
    v = visits_mod.get_visit(visit_id)
    if v is None:
        return []
    end = v["end_ts"] or (v["start_ts"] + v["duration_s"])
    conn = store.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM visits WHERE id != ? AND camera_id != ? AND start_ts <= ? AND COALESCE(end_ts, start_ts + duration_s) >= ?",
            (visit_id, v["camera_id"], end + window_seconds, v["start_ts"] - window_seconds)).fetchall()
        return [_brief(r) for r in rows]
    finally:
        conn.close()


def _stood(row):
    try:
        return json.loads(row["movement_json"] or "{}").get("longest_stand_seconds")
    except (ValueError, TypeError):
        return None


def _brief(row, similarity=None):
    out = {"id": row["id"], "camera_id": row["camera_id"], "start_ts": row["start_ts"],
           "duration_s": round(row["duration_s"] or 0, 1), "label": row["label"], "category": row["category"],
           "activity": row["activity"], "severity": row["severity"], "reviewed_as": row["reviewed_by_user"]}
    if similarity is not None:
        out["similarity"] = round(float(similarity), 3)
    return out


def compare_to_known(visit_id, top=3):
    emb = visits_mod.get_visit_embedding(visit_id)
    if emb is None:
        return []
    conn = store.connect()
    try:
        rows = conn.execute("SELECT id, name, embedding FROM persons WHERE embedding IS NOT NULL").fetchall()
    finally:
        conn.close()
    scored = [(cosine(emb, np.frombuffer(r["embedding"], np.float32)), r) for r in rows]
    scored.sort(key=lambda t: -t[0])
    return [{"person_id": r["id"], "name": r["name"], "similarity": round(float(s), 3)} for s, r in scored[:top]]


def _similar(visit_id, days=30, min_similarity=0.6):
    """[(score, row)] of earlier visits that look like this person, best first (any camera)."""
    emb = visits_mod.get_visit_embedding(visit_id)
    if emb is None:
        return []
    conn = store.connect()
    try:
        rows = conn.execute("SELECT * FROM visits WHERE id != ? AND embedding IS NOT NULL AND start_ts > ?",
                            (visit_id, time.time() - days * 86400)).fetchall()
    finally:
        conn.close()
    scored = [(cosine(emb, np.frombuffer(r["embedding"], np.float32)), r) for r in rows]
    return sorted((t for t in scored if t[0] >= min_similarity), key=lambda t: -t[0])


def similar_visits(visit_id, days=30, min_similarity=0.6, limit=5):
    return [_brief(r, s) for s, r in _similar(visit_id, days, min_similarity)[:limit]]


def visit_timeline(visit_id):
    v = visits_mod.get_visit(visit_id)
    if v is None:
        return None
    return {"id": v["id"], "camera_id": v["camera_id"], "start_ts": v["start_ts"], "end_ts": v["end_ts"],
            "duration_s": round(v["duration_s"], 1), "status": v["status"], "is_night": v["is_night"],
            "label": v["label"], "descriptions": [
                {"ts": d["ts"], "activity": d["vlm"].get("activity"), "category": d["vlm"].get("category")}
                for d in list_descriptions(visit_id)]}


def people_with_counts():
    conn = store.connect()
    try:
        return [{"id": r["id"], "name": r["name"], "crops": r["n"]} for r in conn.execute(
            "SELECT p.id, p.name, COUNT(c.id) AS n FROM persons p LEFT JOIN crops c ON c.person_id = p.id "
            "GROUP BY p.id ORDER BY p.name COLLATE NOCASE")]
    finally:
        conn.close()


def person_visits(name, start=None, end=None, limit=50):
    conn = store.connect()
    try:
        sql = ("SELECT v.* FROM visits v JOIN persons p ON p.id = v.person_id "
               "WHERE p.name = ? COLLATE NOCASE")
        params = [name]
        if start is not None:
            sql += " AND v.start_ts >= ?"
            params.append(start)
        if end is not None:
            sql += " AND v.start_ts < ?"
            params.append(end)
        sql += " ORDER BY v.start_ts DESC LIMIT ?"
        return [_brief(r) for r in conn.execute(sql, [*params, limit])]
    finally:
        conn.close()


def query_events(start=None, end=None, camera=None, person=None, identity="any", category=None, limit=20,
                 min_stood_seconds=None):
    sql, params = "SELECT v.* FROM visits v LEFT JOIN persons p ON p.id = v.person_id WHERE 1=1", []
    if start is not None:
        sql += " AND v.start_ts >= ?"
        params.append(start)
    if end is not None:
        sql += " AND v.start_ts < ?"
        params.append(end)
    if camera:
        sql += " AND v.camera_id = ?"
        params.append(camera)
    if person:
        sql += " AND p.name = ? COLLATE NOCASE"
        params.append(person)
    if identity == "known":
        sql += " AND v.person_id IS NOT NULL"
    elif identity == "unknown":
        sql += " AND v.person_id IS NULL"
    if category:
        sql += " AND v.category = ?"
        params.append(category)
    if min_stood_seconds:
        sql += " AND COALESCE(json_extract(v.movement_json, '$.longest_stand_seconds'), 0) >= ?"
        params.append(float(min_stood_seconds))
    sql += " ORDER BY v.start_ts DESC LIMIT ?"
    params.append(max(1, min(int(limit), 50)))
    conn = store.connect()
    try:
        return [{**_brief(r), "is_night": bool(r["is_night"]), "summary": r["summary"],
                 "stood_seconds": _stood(r)} for r in conn.execute(sql, params)]
    finally:
        conn.close()


def count_events(start=None, end=None, group_by="camera"):
    expr = {
        "camera": "v.camera_id",
        "person": "COALESCE(p.name, 'Unknown')",
        "hour": "strftime('%H', v.start_ts, 'unixepoch', 'localtime')",
        "category": "COALESCE(v.category, 'undescribed')",
    }.get(group_by)
    if expr is None:
        raise ValueError("group_by must be camera, person, hour or category")
    sql = f"SELECT {expr} AS k, COUNT(*) AS n FROM visits v LEFT JOIN persons p ON p.id = v.person_id WHERE 1=1"
    params = []
    if start is not None:
        sql += " AND v.start_ts >= ?"
        params.append(start)
    if end is not None:
        sql += " AND v.start_ts < ?"
        params.append(end)
    sql += " GROUP BY k ORDER BY n DESC"
    conn = store.connect()
    try:
        rows = conn.execute(sql, params).fetchall()
        return {"group_by": group_by, "counts": {r["k"]: r["n"] for r in rows}, "total": sum(r["n"] for r in rows)}
    finally:
        conn.close()


def day_stats(date_str, disk=None):
    """Deterministic numbers for the digest; the LLM may only rephrase these."""
    day = datetime.datetime.strptime(date_str, "%Y-%m-%d")
    start, end = day.timestamp(), (day + datetime.timedelta(days=1)).timestamp()
    conn = store.connect()
    try:
        rows = conn.execute("SELECT * FROM visits WHERE start_ts >= ? AND start_ts < ?", (start, end)).fetchall()
        downtime = {r["camera_id"]: round(r["seconds"] / 60, 1) for r in conn.execute(
            "SELECT camera_id, seconds FROM camera_downtime WHERE date = ? AND seconds > 0", (date_str,))}
    finally:
        conn.close()

    def tally(key):
        out = {}
        for r in rows:
            k = key(r)
            out[k] = out.get(k, 0) + 1
        return dict(sorted(out.items(), key=lambda kv: -kv[1]))

    verdicts = {}
    for r in rows:
        if r["severity"] and r["investigation_state"] in ("done", "needs_review"):
            verdicts[r["severity"]] = verdicts.get(r["severity"], 0) + 1
    return {
        "date": date_str,
        "total_visits": len(rows),
        "known_visits": sum(r["person_id"] is not None for r in rows),
        "unknown_visits": sum(r["person_id"] is None for r in rows),
        "night_visits": sum(bool(r["is_night"]) for r in rows),
        "visits_per_camera": tally(lambda r: r["camera_id"]),
        "categories": tally(lambda r: r["category"] or "undescribed"),
        "known_people_seen": tally(lambda r: r["label"]) if any(r["person_id"] for r in rows) else {},
        "investigations": sum(r["investigation_state"] in ("done", "needs_review", "failed") for r in rows),
        "investigation_verdicts": verdicts,
        "awaiting_review": sum(r["investigation_state"] == "needs_review" for r in rows),
        "camera_downtime_minutes": downtime,
        "disk": disk or {},
    }


def review_queue():
    conn = store.connect()
    try:
        return [{**_brief(r), "id": r["id"], "verdict": _loads(r["verdict_json"]), "summary": r["summary"],
                 "description": r["description"]}
                for r in conn.execute("SELECT * FROM visits WHERE investigation_state = 'needs_review' ORDER BY start_ts DESC")]
    finally:
        conn.close()


def zone_suggestions(min_marks=3, radius=0.08):
    """D4: groups 'not a person' marks by where the feet are; 3+ marks in one place suggest an exclude
    zone (a padded box around them). Suggestions only: the user applies them on /zones."""
    conn = store.connect()
    try:
        rows = conn.execute("SELECT camera_id, bbox FROM not_person_marks").fetchall()
    finally:
        conn.close()
    groups = []   # [camera_id, feet_x, feet_y, [boxes]]
    for camera_id, raw in rows:
        x1, y1, x2, y2 = json.loads(raw)
        fx, fy = (x1 + x2) / 2, y2
        for g in groups:
            if g[0] == camera_id and abs(g[1] - fx) <= radius and abs(g[2] - fy) <= radius:
                g[3].append((x1, y1, x2, y2))
                break
        else:
            groups.append([camera_id, fx, fy, [(x1, y1, x2, y2)]])
    out = []
    for camera_id, _, _, boxes in groups:
        if len(boxes) < min_marks:
            continue
        pad = 0.02
        x1 = max(min(b[0] for b in boxes) - pad, 0.0)
        y1 = max(min(b[1] for b in boxes) - pad, 0.0)
        x2 = min(max(b[2] for b in boxes) + pad, 1.0)
        y2 = min(max(b[3] for b in boxes) + pad, 1.0)
        out.append({"camera_id": camera_id, "marks": len(boxes),
                    "polygon": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]})
    return out


def mark_not_person(camera_id, bbox):
    conn = store.connect()
    try:
        conn.execute("INSERT INTO not_person_marks (camera_id, bbox, ts) VALUES (?, ?, ?)",
                     (camera_id, json.dumps(bbox), time.time()))
        conn.commit()
    finally:
        conn.close()




def trigger_reasons(visit_id, odd_hours, crowd_threshold):
    """Why this visit deserves an automatic investigation (empty list = no reason)."""
    from server.notifier import in_quiet_hours
    conn = store.connect()
    try:
        row = conn.execute("SELECT * FROM visits WHERE id = ?", (visit_id,)).fetchone()
        if row is None or row["investigation_state"] != "none" or row["static_suspect"]:
            return []
        reasons = []
        if row["person_id"] is None and odd_hours and in_quiet_hours(odd_hours, datetime.datetime.fromtimestamp(row["start_ts"])):
            reasons.append("unknown person at an odd hour")
        if crowd_threshold:
            present = conn.execute("SELECT COUNT(*) FROM visits WHERE status = 'active' AND static_suspect = 0").fetchone()[0]
            if present >= crowd_threshold:
                reasons.append(f"crowd: {present} people present at once")
        return reasons
    finally:
        conn.close()


def crowd(visit_id, margin=60.0, days=30):
    """Everyone present around this visit (any camera): who they are, and whether they were seen before."""
    v = visits_mod.get_visit(visit_id)
    if v is None:
        return None
    end = v["end_ts"] or (v["start_ts"] + (v["duration_s"] or 0))
    conn = store.connect()
    try:
        rows = conn.execute(
            "SELECT * FROM visits WHERE static_suspect = 0 AND start_ts <= ? AND COALESCE(end_ts, ?) >= ?",
            (end + margin, time.time(), v["start_ts"] - margin)).fetchall()
    finally:
        conn.close()
    people = []
    for r in rows:
        known = compare_to_known(r["id"], top=1)
        before = similar_visits(r["id"], days=days)
        people.append({"id": r["id"], "camera_id": r["camera_id"], "label": r["label"],
                       "closest_known": known[0] if known else None,
                       "seen_before": len(before), "first_seen": min((b["start_ts"] for b in before), default=None),
                       "cameras_before": sorted({b["camera_id"] for b in before}),
                       "description": r["description"]})
    return {"count": len(people), "people": people[:12]}


_CARRY = ("parcel", "package", "box", "delivery", "bag", "envelope")
_TOOLS = ("crowbar", "hammer", "tool", "ladder", "backpack", "bag", "mask", "hood")


def _hour_gap(a, b):
    d = abs(a - b) % 24
    return min(d, 24 - d)


def _movement(row):
    try:
        return json.loads(row["movement_json"] or "{}")
    except (ValueError, TypeError):
        return {}


def return_pattern(visit_id, days=30):
    """Has this person come before, and at the same hour on several days?"""
    v = visits_mod.get_visit(visit_id)
    hour = datetime.datetime.fromtimestamp(v["start_ts"]).hour
    similar = _similar(visit_id, days)
    day_of = lambda r: datetime.date.fromtimestamp(r["start_ts"])  # noqa: E731
    same_hour = {day_of(r) for _, r in similar if _hour_gap(datetime.datetime.fromtimestamp(r["start_ts"]).hour, hour) <= 1}
    hours = {}
    for _, r in similar:
        h = datetime.datetime.fromtimestamp(r["start_ts"]).hour
        hours[h] = hours.get(h, 0) + 1
    return {"visits_before": len(similar), "days_seen": len({day_of(r) for _, r in similar}),
            "days_at_this_hour": len(same_hour), "this_hour": hour,
            "usual_hours": [h for h, _ in sorted(hours.items(), key=lambda t: -t[1])[:3]]}


def camera_sequence(visit_id, window=900):
    """The route this person took between cameras around this visit (matched by appearance)."""
    v = visits_mod.get_visit(visit_id)
    close = [(v["start_ts"], v["camera_id"], v["duration_s"] or 0)]
    for _, r in _similar(visit_id, days=1, min_similarity=0.6):
        if abs(r["start_ts"] - v["start_ts"]) <= window:
            close.append((r["start_ts"], r["camera_id"], r["duration_s"] or 0))
    close.sort()
    legs = [{"camera": c, "at": datetime.datetime.fromtimestamp(t).strftime("%H:%M:%S"), "seconds": round(d)}
            for t, c, d in close]
    cams = [c for _, c, _ in close]
    return {"route": " -> ".join(cams), "legs": legs, "cameras": len(set(cams)),
            "revisited_a_camera": len(cams) != len(set(cams)),
            "minutes_spanned": round((close[-1][0] - close[0][0]) / 60, 1)}


def delivery_like(visit_id):
    """Short stay at a door/gate with a parcel-like sign: probably a delivery (never identifies anyone)."""
    v = visits_mod.get_visit(visit_id)
    text = (v.get("description") or "").lower()
    objects = {o if isinstance(o, str) else o[0] for sn in v["snapshots"] for o in (sn.get("objects") or [])}
    signals = []
    if (v["duration_s"] or 0) <= 30:
        signals.append("stayed 30 s or less")
    if any(w in text for w in _CARRY) or objects & {"backpack", "handbag", "suitcase"}:
        signals.append("carrying a parcel or bag")
    if "door" in v["camera_id"] or "gate" in v["camera_id"]:
        signals.append("came to a door or gate")
    if _movement(v).get("exited") and _movement(v).get("entered"):
        signals.append("left the way they came")
    return {"likely_delivery": len(signals) >= 3 and "carrying a parcel or bag" in signals, "signals": signals}


def household_presence(visit_id, margin=300):
    """Known (named) people seen around the time of this visit: is someone home?"""
    v = visits_mod.get_visit(visit_id)
    end = v["end_ts"] or time.time()
    conn = store.connect()
    try:
        rows = conn.execute(
            "SELECT DISTINCT label FROM visits WHERE label IS NOT NULL AND id != ? AND start_ts <= ? "
            "AND COALESCE(end_ts, ?) >= ?", (visit_id, end + margin, time.time(), v["start_ts"] - margin)).fetchall()
    finally:
        conn.close()
    names = sorted(r["label"] for r in rows)
    return {"known_people_around": names, "someone_known_is_home": bool(names)}


def repeat_history(visit_id, days=30):
    """What the owner decided about earlier visits that look like this person."""
    rows = [r for _, r in _similar(visit_id, days)]
    decided = [r["reviewed_by_user"] for r in rows if r["reviewed_by_user"]]
    return {"earlier_visits": len(rows), "reviewed_by_owner": len(decided),
            "marked_suspicious": decided.count("suspicious"), "marked_expected": decided.count("expected"),
            "earlier_high_severity": sum(1 for r in rows if r["severity"] == "high")}


def loiter_check(visit_id):
    """How long they stood still, and what they carried (movement facts + detected objects + descriptions)."""
    v = visits_mod.get_visit(visit_id)
    m = v.get("movement_json") or {}
    text = " ".join([(v.get("description") or "")] + [d["vlm"].get("description") or "" for d in list_descriptions(visit_id)]).lower()
    objects = sorted({o if isinstance(o, str) else o[0] for sn in v["snapshots"] for o in (sn.get("objects") or [])})
    return {"stood_seconds": m.get("stood_seconds"), "longest_stand_seconds": m.get("longest_stand_seconds"),
            "loitered": m.get("loitered"), "appeared": m.get("entered"), "left": m.get("exited"),
            "objects_seen": objects, "carrying_words": sorted({w for w in _TOOLS if w in text})}


def time_context(visit_id, odd_hours, delivery_hours):
    """Is this a normal hour for a visitor? (No weather lookup: GuardSense makes no outside connections.)"""
    from server.notifier import in_quiet_hours
    t = datetime.datetime.fromtimestamp(visits_mod.get_visit(visit_id)["start_ts"])
    return {"time": t.strftime("%H:%M"), "weekday": t.strftime("%A"),
            "in_odd_hours": bool(odd_hours) and in_quiet_hours(odd_hours, t),
            "normal_delivery_hours": bool(delivery_hours) and not in_quiet_hours(
                "-".join(reversed(delivery_hours.split("-"))), t)}


def investigation_context(visit_id, odd_hours="", delivery_hours=""):
    return {"return_pattern": return_pattern(visit_id), "camera_sequence": camera_sequence(visit_id),
            "delivery_like": delivery_like(visit_id), "household_presence": household_presence(visit_id),
            "repeat_history": repeat_history(visit_id), "loiter_check": loiter_check(visit_id),
            "time_context": time_context(visit_id, odd_hours, delivery_hours)}
