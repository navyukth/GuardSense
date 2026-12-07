"""Server settings, read from the environment (and .env) once at startup."""
import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


def _bool(value):
    return str(value).lower() in ("1", "true", "yes", "on")


@dataclass
class Settings:
    admin_password_hash: str = ""
    ingest_token: str = ""
    internal_api_token: str = ""
    camera_ids: list = field(default_factory=lambda: ["front_door", "front_gate", "side_gate", "top"])
    host: str = "0.0.0.0"
    port: int = 8080
    cookie_secure: bool = False
    trust_proxy: bool = False
    session_ttl_hours: float = 24
    session_idle_minutes: float = 120
    stream_max_fps: float = 10
    frame_stale_seconds: float = 5
    max_streams_per_client: int = 8
    visit_merge_seconds: float = 60
    visit_merge_similarity: float = 0.8
    unassigned_retention_hours: float = 48
    person_max_crops: int = 300
    person_min_similarity: float = 0.45
    snapshot_retention_days: float = 14
    visit_retention_days: float = 30
    retention_interval_seconds: float = 3600
    notify_backends: list = field(default_factory=lambda: ["browser", "log"])
    ntfy_url: str = ""
    ntfy_topic: str = ""
    quiet_hours: str = ""
    odd_hours: str = "22:00-06:00"     # an unknown person in this window is investigated
    delivery_hours: str = "08:00-20:00"  # visits in this window look like normal deliveries
    crowd_threshold: int = 3          # this many people present at once is investigated (0 = off)
    model_names: dict = field(default_factory=dict)
    zones_path: str = "config/zones.json"
    agent_url: str = ""          # e.g. http://127.0.0.1:8090 ; empty = no agent

    @classmethod
    def from_env(cls):
        load_dotenv()
        e = os.environ
        cams = [c.strip() for c in e.get("CAMERA_IDS", "front_door,front_gate,side_gate,top").split(",") if c.strip()]
        return cls(
            admin_password_hash=e.get("ADMIN_PASSWORD_HASH", ""),
            ingest_token=e.get("INGEST_TOKEN", ""),
            internal_api_token=e.get("INTERNAL_API_TOKEN", ""),
            camera_ids=cams,
            host=e.get("SERVER_HOST", "0.0.0.0"),
            port=int(e.get("SERVER_PORT", "8080")),
            cookie_secure=_bool(e.get("COOKIE_SECURE", "false")),
            trust_proxy=_bool(e.get("TRUST_PROXY", "false")),
            session_ttl_hours=float(e.get("SESSION_TTL_HOURS", "24")),
            session_idle_minutes=float(e.get("SESSION_IDLE_MINUTES", "120")),
            stream_max_fps=float(e.get("STREAM_MAX_FPS", "10")),
            frame_stale_seconds=float(e.get("FRAME_STALE_SECONDS", "5")),
            max_streams_per_client=int(e.get("MAX_STREAMS_PER_CLIENT", "8")),
            visit_merge_seconds=float(e.get("VISIT_MERGE_SECONDS", "60")),
            unassigned_retention_hours=float(e.get("UNASSIGNED_RETENTION_HOURS", "48")),
            person_max_crops=int(e.get("PERSON_MAX_CROPS", "300")),
            snapshot_retention_days=float(e.get("SNAPSHOT_RETENTION_DAYS", "14")),
            notify_backends=[b.strip() for b in e.get("NOTIFY_BACKENDS", "browser,log").split(",") if b.strip()],
            ntfy_url=e.get("NTFY_URL", ""),
            ntfy_topic=e.get("NTFY_TOPIC", ""),
            quiet_hours=e.get("QUIET_HOURS", ""),
            odd_hours=e.get("ODD_HOURS", "22:00-06:00"),
            delivery_hours=e.get("DELIVERY_HOURS", "08:00-20:00"),
            crowd_threshold=int(e.get("CROWD_THRESHOLD", "3")),
            zones_path=e.get("ZONES_PATH", "config/zones.json"),
            agent_url=e.get("AGENT_URL", "http://127.0.0.1:8090" if e.get("INTERNAL_API_TOKEN") else ""),
            model_names={k: e.get(k, "") for k in
                         ("YOLO_MODEL", "REID_MODEL_NAME", "LLM_MODEL", "VLM_MODEL", "EMBED_MODEL")},
        )

    def validate(self):
        from server.auth import validate_admin_hash
        validate_admin_hash(self.admin_password_hash)
        if len(self.ingest_token) < 16:
            raise RuntimeError("INGEST_TOKEN must be a long random string (16+ chars)")
        if self.internal_api_token and len(self.internal_api_token) < 16:
            raise RuntimeError("INTERNAL_API_TOKEN must be a long random string (16+ chars)")


