from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import secrets
from typing import Tuple


PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent


def _load_dotenv_once(dotenv_path: Path) -> None:
    """Load key=value pairs from .env if not already present in os.environ."""
    if not dotenv_path.is_file():
        return
    try:
        lines = dotenv_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


if os.environ.get("AGENTOPS_IGNORE_DOTENV") != "1":
    _load_dotenv_once(PROJECT_ROOT / ".env")


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


def _resolve_jwt_secret(data_dir: Path, env_name: str) -> str:
    configured = os.getenv("AGENTOPS_JWT_SECRET", "").strip()
    if configured:
        return configured
    if env_name.lower() == "production":
        raise RuntimeError("AGENTOPS_JWT_SECRET must be set explicitly in production")
    secret_file = data_dir / ".jwt_secret"
    data_dir.mkdir(parents=True, exist_ok=True)
    if secret_file.is_file():
        existing = secret_file.read_text(encoding="utf-8").strip()
        if len(existing) >= 32:
            return existing
    generated = secrets.token_urlsafe(48)
    secret_file.write_text(generated, encoding="utf-8")
    try:
        secret_file.chmod(0o600)
    except OSError:
        pass
    return generated


@dataclass(frozen=True)
class Settings:
    """Central runtime configuration supporting zero-dep local mode and Docker PG+Redis mode."""

    app_name: str = "AgentOpsLab"
    version: str = "3.0.0"
    env: str = os.getenv("AGENTOPS_ENV", "development").strip()
    host: str = os.getenv("AGENTOPS_HOST", "127.0.0.1").strip()
    port: int = _env_int("AGENTOPS_PORT", 8765)

    # Storage & Queue dual backends
    db_backend: str = os.getenv("AGENTOPS_DB_BACKEND", "sqlite").strip().lower()
    db_path: Path = Path(os.getenv("AGENTOPS_DB_PATH", str(PROJECT_ROOT / "data" / "agentops.db")))
    database_url: str = os.getenv("AGENTOPS_DATABASE_URL", "").strip()

    queue_backend: str = os.getenv("AGENTOPS_QUEUE_BACKEND", "memory").strip().lower()
    redis_url: str = os.getenv("AGENTOPS_REDIS_URL", "redis://127.0.0.1:6379/0").strip()

    # Directories
    artifact_dir: Path = Path(os.getenv("AGENTOPS_ARTIFACT_DIR", str(PROJECT_ROOT / "artifacts")))
    knowledge_dir: Path = Path(os.getenv("AGENTOPS_KNOWLEDGE_DIR", str(PROJECT_ROOT / "knowledge")))
    telemetry_dir: Path = Path(os.getenv("AGENTOPS_TELEMETRY_DIR", str(PROJECT_ROOT / "telemetry")))

    # Auth & Governance
    jwt_secret: str = ""
    jwt_expire_minutes: int = _env_int("AGENTOPS_JWT_EXPIRE_MINUTES", 480)
    enable_demo_auth: bool = _env_bool("AGENTOPS_ENABLE_DEMO_AUTH", True)
    rate_limit_rpm: int = _env_int("AGENTOPS_RATE_LIMIT_RPM", 180)
    cors_origins: Tuple[str, ...] = tuple(
        item.strip()
        for item in os.getenv("AGENTOPS_CORS_ORIGINS", "http://127.0.0.1:8765,http://localhost:8765").split(",")
        if item.strip()
    )

    # LLM & Embeddings
    llm_provider: str = os.getenv(
        "AGENTOPS_LLM_PROVIDER",
        os.getenv("AGENTOPS_GENERATOR", "rules"),
    ).strip().lower()
    llm_model: str = os.getenv("AGENTOPS_LLM_MODEL", "deepseek-chat").strip()
    llm_api_key: str = os.getenv("AGENTOPS_LLM_API_KEY", "").strip()
    llm_base_url: str = os.getenv("AGENTOPS_LLM_BASE_URL", "https://api.deepseek.com/v1").strip()

    embedding_model: str = os.getenv("AGENTOPS_EMBEDDING_MODEL", "").strip()
    embedding_api_key: str = os.getenv("AGENTOPS_EMBEDDING_API_KEY", "").strip()
    embedding_base_url: str = os.getenv("AGENTOPS_EMBEDDING_BASE_URL", "https://api.openai.com/v1").strip()

    # Agent Runtime Budgets & Guardrails
    default_max_steps: int = _env_int("AGENTOPS_MAX_STEPS", 8)
    run_warning_tokens: int = _env_int("AGENTOPS_RUN_WARNING_TOKENS", 24000)
    run_finalization_tokens: int = _env_int("AGENTOPS_RUN_FINALIZATION_TOKENS", 32000)
    run_hard_tokens: int = _env_int("AGENTOPS_RUN_HARD_TOKENS", 40000)
    tool_result_max_chars: int = _env_int("AGENTOPS_TOOL_RESULT_MAX_CHARS", 8000)

    # Worker settings
    embedded_worker: bool = _env_bool("AGENTOPS_EMBEDDED_WORKER", True)
    worker_concurrency: int = _env_int("AGENTOPS_WORKER_CONCURRENCY", 4)
    worker_lease_seconds: int = _env_int("AGENTOPS_WORKER_LEASE_SECONDS", 30)
    worker_heartbeat_seconds: int = _env_int("AGENTOPS_WORKER_HEARTBEAT_SECONDS", 8)

    # Optional MCP servers JSON config
    mcp_servers_json: str = os.getenv("AGENTOPS_MCP_SERVERS", "").strip()

    # Probe allowlist
    allowed_probe_hosts: Tuple[str, ...] = ("127.0.0.1", "localhost", "::1")
    allowed_probe_paths: Tuple[str, ...] = ("/health", "/healthz", "/api/health", "/ready")

    def __post_init__(self) -> None:
        if not self.jwt_secret:
            object.__setattr__(self, "jwt_secret", _resolve_jwt_secret(self.db_path.parent, self.env))
        if self.db_backend == "postgres" and not self.database_url:
            raise ValueError("AGENTOPS_DATABASE_URL is required when AGENTOPS_DB_BACKEND=postgres")
        if self.db_backend not in {"sqlite", "postgres"}:
            raise ValueError("AGENTOPS_DB_BACKEND must be sqlite or postgres")
        if self.queue_backend not in {"memory", "redis"}:
            raise ValueError("AGENTOPS_QUEUE_BACKEND must be memory or redis")

    def ensure_dirs(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        self.knowledge_dir.mkdir(parents=True, exist_ok=True)
        self.telemetry_dir.mkdir(parents=True, exist_ok=True)


def load_settings() -> Settings:
    return Settings()


settings = load_settings()
