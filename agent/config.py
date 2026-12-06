"""Agent settings from the environment (and .env)."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv


def _b(v):
    return str(v).lower() in ("1", "true", "yes", "on")


@dataclass
class AgentSettings:
    server_url: str = "http://127.0.0.1:8080"
    internal_api_token: str = ""
    host: str = "127.0.0.1"          # never 0.0.0.0 by default: the agent trusts its callers
    port: int = 8090
    ollama_url: str = "http://127.0.0.1:11434"
    llm_provider: str = "ollama"
    llm_model: str = "qwen3.5:2b"
    vlm_model: str = "qwen3.5:2b"
    embed_model: str = "nomic-embed-text"
    model_profile: str = "single"     # single | swap | cpu
    num_ctx: int = 4096               # one fixed value per model: a change makes Ollama reload
    keep_alive: str = "-1"
    llm_timeout: float = 120
    vlm_redescribe_seconds: float = 45
    vlm_min_gap_seconds: float = 15
    vlm_max_per_visit: int = 12
    vlm_max_per_minute: int = 6
    vlm_max_image_side: int = 768
    ask_max_steps: int = 6
    investigate_max_steps: int = 6
    investigate_max_age_minutes: float = 120
    investigate_night_window: str = "22:00-06:00"
    health_max_steps: int = 8
    digest_time: str = "21:00"
    data_dir: str = "./data"
    poll_seconds: float = 3.0
    tz: str = "Asia/Kolkata"

    @classmethod
    def from_env(cls):
        load_dotenv()
        e = os.environ
        profile = e.get("MODEL_PROFILE", "single")
        keep = e.get("OLLAMA_KEEP_ALIVE", "-1")
        return cls(
            server_url=e.get("SERVER_URL", cls.server_url),
            internal_api_token=e.get("INTERNAL_API_TOKEN", ""),
            host=e.get("AGENT_HOST", cls.host), port=int(e.get("AGENT_PORT", cls.port)),
            ollama_url=e.get("OLLAMA_URL", cls.ollama_url),
            llm_provider=e.get("LLM_PROVIDER", "ollama"),
            llm_model=e.get("LLM_MODEL", cls.llm_model), vlm_model=e.get("VLM_MODEL", cls.vlm_model),
            embed_model=e.get("EMBED_MODEL", cls.embed_model), model_profile=profile,
            num_ctx=int(e.get("OLLAMA_NUM_CTX", cls.num_ctx)), keep_alive=keep,
            llm_timeout=float(e.get("LLM_TIMEOUT_SECONDS", cls.llm_timeout)),
            vlm_redescribe_seconds=float(e.get("VLM_REDESCRIBE_SECONDS", cls.vlm_redescribe_seconds)),
            vlm_min_gap_seconds=float(e.get("VLM_MIN_GAP_SECONDS", cls.vlm_min_gap_seconds)),
            vlm_max_per_visit=int(e.get("VLM_MAX_PER_VISIT", cls.vlm_max_per_visit)),
            vlm_max_per_minute=int(e.get("VLM_MAX_PER_MINUTE", cls.vlm_max_per_minute)),
            vlm_max_image_side=int(e.get("VLM_MAX_IMAGE_SIDE", cls.vlm_max_image_side)),
            ask_max_steps=int(e.get("ASK_MAX_STEPS", cls.ask_max_steps)),
            investigate_max_steps=int(e.get("INVESTIGATE_MAX_STEPS", cls.investigate_max_steps)),
            investigate_max_age_minutes=float(e.get("INVESTIGATE_MAX_AGE_MINUTES", cls.investigate_max_age_minutes)),
            investigate_night_window=e.get("INVESTIGATE_NIGHT_WINDOW", cls.investigate_night_window),
            health_max_steps=int(e.get("HEALTH_MAX_STEPS", cls.health_max_steps)),
            digest_time=e.get("DIGEST_TIME", cls.digest_time), data_dir=e.get("DATA_DIR", cls.data_dir),
            tz=e.get("TZ", cls.tz),
        )

    def validate(self):
        if self.llm_provider != "ollama":
            raise RuntimeError("LLM_PROVIDER must be 'ollama' in v2 (no cloud provider is implemented)")
        if self.model_profile not in ("single", "swap", "cpu"):
            raise RuntimeError("MODEL_PROFILE must be single, swap or cpu")
        if not self.ollama_url.startswith(("http://127.0.0.1", "http://localhost")):
            raise RuntimeError("OLLAMA_URL must be local (127.0.0.1); GuardSense never calls a remote LLM")
        if len(self.internal_api_token) < 16:
            raise RuntimeError("INTERNAL_API_TOKEN must be set (16+ chars), same value as the server's")

    @property
    def models(self):
        return {self.llm_model, self.vlm_model}
