"""Numbered schema migrations. Each runs once, in order, inside one transaction;
the applied version lives in meta.schema_version. Add new ones at the end only."""

import pickle

import numpy as np

from embedding.vectors import l2_normalize, mean_embedding


def _columns(conn, table):
    return {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}


def _m1_baseline(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS persons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        embedding BLOB,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS crops (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        person_id INTEGER REFERENCES persons(id) ON DELETE CASCADE,
        session_key TEXT NOT NULL,
        camera_id TEXT NOT NULL,
        track_id INTEGER NOT NULL,
        filename TEXT NOT NULL,
        embedding BLOB,
        created_at REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_crops_person ON crops(person_id);
    CREATE INDEX IF NOT EXISTS idx_crops_session ON crops(session_key);
    CREATE INDEX IF NOT EXISTS idx_crops_created ON crops(created_at);
    CREATE TABLE IF NOT EXISTS alerts (
        alert_id TEXT PRIMARY KEY,
        camera_id TEXT NOT NULL,
        track_id INTEGER,
        person_id INTEGER,
        label TEXT NOT NULL,
        ts REAL NOT NULL,
        timestamp TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_alerts_ts ON alerts(ts);
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        action TEXT NOT NULL,
        detail TEXT NOT NULL,
        remote TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_log(ts);
    """)
    cols = _columns(conn, "crops")
    for column, ddl in (
        ("quality", "REAL"),
        ("run_id", "TEXT"),
        ("suggested_person_id", "INTEGER"),
        ("suggested_similarity", "REAL"),
    ):
        if column not in cols:
            conn.execute(f"ALTER TABLE crops ADD COLUMN {column} {ddl}")


def _is_pickle(blob):
    # raw float32 blobs can also start with 0x80, so check for numpy's pickle payload too
    return blob[:1] == b"\x80" and len(blob) > 1 and 2 <= blob[1] <= 5 and b"numpy" in blob[:300]


def _m2_raw_embeddings(conn):
    """S5: replace pickled embeddings with raw float32 bytes (the last place pickle.loads runs).
    Also adds the running-sum columns used for incremental person means (R7)."""
    if "emb_sum" not in _columns(conn, "persons"):
        conn.execute("ALTER TABLE persons ADD COLUMN emb_sum BLOB")
        conn.execute("ALTER TABLE persons ADD COLUMN emb_count INTEGER NOT NULL DEFAULT 0")

    for table in ("crops", "persons"):
        rows = conn.execute(f"SELECT id, embedding FROM {table} WHERE embedding IS NOT NULL").fetchall()
        for row_id, blob in rows:
            if _is_pickle(blob):
                vec = l2_normalize(np.asarray(pickle.loads(blob), dtype=np.float32))
                conn.execute(f"UPDATE {table} SET embedding = ? WHERE id = ?", (vec.tobytes(), row_id))

    for (person_id,) in conn.execute("SELECT id FROM persons").fetchall():
        vectors = [np.frombuffer(b, dtype=np.float32) for (b,) in conn.execute(
            "SELECT embedding FROM crops WHERE person_id = ? AND embedding IS NOT NULL", (person_id,))]
        if vectors:
            mean = mean_embedding(vectors)
            total = l2_normalize(np.stack(vectors)).sum(axis=0).astype(np.float32)
            conn.execute("UPDATE persons SET embedding = ?, emb_sum = ?, emb_count = ? WHERE id = ?",
                         (mean.tobytes(), total.tobytes(), len(vectors), person_id))


def _m3_auth(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        created_at REAL NOT NULL,
        last_seen_at REAL NOT NULL,
        expires_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS login_attempts (
        ip TEXT NOT NULL,
        ts REAL NOT NULL,
        success INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_login_attempts_ip ON login_attempts(ip, ts);
    """)


def _m4_visits(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS visits (
        id TEXT PRIMARY KEY,
        camera_id TEXT NOT NULL,
        run_id TEXT,
        track_ids TEXT NOT NULL DEFAULT '[]',
        session_key TEXT,
        person_id INTEGER,
        label TEXT,
        identity_similarity REAL,
        start_ts REAL NOT NULL,
        end_ts REAL,
        duration_s REAL NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'active',
        category TEXT,
        activity TEXT,
        description TEXT,
        vlm_json TEXT,
        vlm_model TEXT,
        severity TEXT,
        investigation_state TEXT NOT NULL DEFAULT 'none',
        verdict_json TEXT,
        reviewed_by_user TEXT,
        is_night INTEGER NOT NULL DEFAULT 0,
        static_suspect INTEGER NOT NULL DEFAULT 0,
        summary TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_visits_start ON visits(start_ts);
    CREATE INDEX IF NOT EXISTS idx_visits_camera ON visits(camera_id, start_ts);
    CREATE INDEX IF NOT EXISTS idx_visits_person ON visits(person_id);

    CREATE TABLE IF NOT EXISTS visit_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        visit_id TEXT NOT NULL REFERENCES visits(id) ON DELETE CASCADE,
        ts REAL NOT NULL,
        frame_path TEXT,
        crop_path TEXT,
        bbox TEXT,
        objects TEXT,
        is_night INTEGER NOT NULL DEFAULT 0,
        trigger TEXT NOT NULL DEFAULT 'start'
    );
    CREATE INDEX IF NOT EXISTS idx_snapshots_visit ON visit_snapshots(visit_id);
    """)
    # existing alert rows become one ended visit each
    conn.execute("""
        INSERT OR IGNORE INTO visits (id, camera_id, track_ids, session_key, person_id, label,
                                      start_ts, end_ts, status)
        SELECT alert_id, camera_id, json_array(track_id), NULL, person_id, label, ts, ts, 'ended'
        FROM alerts
    """)


def _m7_movement(conn):
    if "movement_json" not in _columns(conn, "visits"):
        conn.execute("ALTER TABLE visits ADD COLUMN movement_json TEXT")


def _m5_rules_and_notifications(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        json TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        source_text TEXT
    );
    CREATE TABLE IF NOT EXISTS rule_firings (
        rule_id INTEGER NOT NULL,
        visit_id TEXT NOT NULL,
        ts REAL NOT NULL,
        PRIMARY KEY (rule_id, visit_id, ts)
    );
    CREATE INDEX IF NOT EXISTS idx_firings_rule ON rule_firings(rule_id, ts);
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL,
        level TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        visit_id TEXT,
        delivered TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX IF NOT EXISTS idx_notifications_ts ON notifications(ts);
    CREATE TABLE IF NOT EXISTS muted_cameras (
        camera_id TEXT PRIMARY KEY
    );
    """)


def _m6_ai(conn):
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS visit_descriptions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        visit_id TEXT NOT NULL REFERENCES visits(id) ON DELETE CASCADE,
        snapshot_id INTEGER,
        ts REAL NOT NULL,
        model TEXT NOT NULL,
        vlm_json TEXT NOT NULL,
        latency_ms INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_desc_visit ON visit_descriptions(visit_id, ts);
    CREATE TABLE IF NOT EXISTS description_vectors (
        visit_id TEXT PRIMARY KEY REFERENCES visits(id) ON DELETE CASCADE,
        model TEXT NOT NULL,
        text TEXT NOT NULL,
        vector BLOB NOT NULL
    );
    CREATE TABLE IF NOT EXISTS investigation_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        visit_id TEXT NOT NULL,
        step INTEGER NOT NULL,
        node TEXT NOT NULL,
        tool TEXT,
        input_json TEXT,
        output_json TEXT,
        ts REAL NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_steps_visit ON investigation_steps(visit_id, id);
    CREATE TABLE IF NOT EXISTS digests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        date TEXT NOT NULL UNIQUE,
        stats_json TEXT NOT NULL,
        summary TEXT NOT NULL,
        model TEXT NOT NULL,
        created_at REAL NOT NULL
    );
    CREATE TABLE IF NOT EXISTS llm_jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        priority INTEGER NOT NULL,
        model TEXT,
        visit_id TEXT,
        payload_json TEXT,
        status TEXT NOT NULL,
        created_at REAL NOT NULL,
        started_at REAL,
        finished_at REAL,
        error TEXT,
        swap_ms INTEGER
    );
    CREATE INDEX IF NOT EXISTS idx_jobs_created ON llm_jobs(created_at);
    CREATE TABLE IF NOT EXISTS camera_downtime (
        date TEXT NOT NULL,
        camera_id TEXT NOT NULL,
        seconds REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (date, camera_id)
    );
    CREATE TABLE IF NOT EXISTS not_person_marks (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        camera_id TEXT NOT NULL,
        bbox TEXT NOT NULL,
        ts REAL NOT NULL
    );
    """)
    if "embedding" not in _columns(conn, "visits"):
        conn.execute("ALTER TABLE visits ADD COLUMN embedding BLOB")


MIGRATIONS = [
    (1, _m1_baseline),
    (2, _m2_raw_embeddings),
    (3, _m3_auth),
    (4, _m4_visits),
    (5, _m5_rules_and_notifications),
    (6, _m6_ai),
    (7, _m7_movement),
]


def current_version(conn):
    conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
    return int(row[0]) if row else 0


def migrate(conn):
    """Applies pending migrations; returns the version before and after."""
    start = current_version(conn)
    version = start
    for number, fn in MIGRATIONS:
        if number <= version:
            continue
        fn(conn)
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)", (str(number),))
        conn.commit()
        version = number
    return start, version

