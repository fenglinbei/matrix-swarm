from __future__ import annotations

import os
from pathlib import Path
import re
from typing import Literal
from pydantic_settings import BaseSettings, SettingsConfigDict

AuthMode = Literal["local", "token", "proxy"]

_PROXY_HEADER_RE = re.compile(
    r"^\s*proxy_set_header\s+([A-Za-z0-9_-]+)\s+(.+?)\s*;?\s*$"
)


def parse_proxy_header_file(path_str: str) -> dict[str, str]:
    """Parse nginx `proxy_set_header <Name> "<Val>";` directives safely."""
    cleaned_path = (path_str or "").strip()
    if not cleaned_path:
        return {}
    path = Path(cleaned_path)
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return {}

    headers: dict[str, str] = {}
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        m = _PROXY_HEADER_RE.match(line)
        if not m:
            continue
        name, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and (
            (val.startswith('"') and val.endswith('"'))
            or (val.startswith("'") and val.endswith("'"))
        ):
            val = val[1:-1]
        headers[name] = val
    return headers


class Settings(BaseSettings):
    """Application settings loaded from MATRIX_* environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="MATRIX_",
        env_file=".env",
        extra="ignore",
    )

    data_dir: Path = Path.home() / ".matrix-swarm"
    db_path: Path = Path("")

    # 3-tier pluggable authentication: local (loopback + CSRF), token (LAN/Tailscale), proxy (Zero-Trust)
    auth_mode: AuthMode = "local"
    admin_token: str = ""
    login_url: str | None = None
    csrf_token: str = ""

    proxy_secret: str = ""
    allowed_emails: str = "local@matrix.localhost"
    dev_bypass_auth: bool = False
    dev_allow_testclient: bool = False
    enforce_csrf_in_tests: bool = False

    # Local quickstart auto-registration (disabled by default; enabled by `matrix-swarm up`)
    auto_bootstrap_local_node: bool = False
    local_node_id: str = "local"
    local_node_name: str = ""

    # Declarative model routing policy override (falls back to bundled models.yaml)
    models_config: str = ""

    static_dir: str = ""
    latest_agent_version: str = "0.1.0"
    public_url: str = "http://127.0.0.1:18770"
    default_auth_user: str = "local"

    def model_post_init(self, __context: object) -> None:
        if not str(self.db_path) or str(self.db_path) == ".":
            object.__setattr__(self, "db_path", self.data_dir / "swarm.db")

        # Legacy env compatibility: if MATRIX_AUTH_MODE / auth_mode was not explicitly set
        # and proxy_secret is non-empty, default to "proxy" mode seamlessly.
        if "auth_mode" not in self.model_fields_set and (self.proxy_secret or "").strip():
            object.__setattr__(self, "auth_mode", "proxy")

        if isinstance(self.login_url, str) and not self.login_url.strip():
            object.__setattr__(self, "login_url", None)

    @property
    def bootstrap_tokens_path(self) -> Path:
        return self.data_dir / "bootstrap-tokens.json"

    @property
    def local_node_token_path(self) -> Path:
        return self.data_dir / "local-node-token"

    @property
    def admin_token_path(self) -> Path:
        return self.data_dir / "admin-token"

    @property
    def models_yaml_path(self) -> Path:
        return self.data_dir / "models.yaml"

    def resolve_models_config_path(self) -> Path | None:
        """Resolve effective models.yaml path: explicit models_config / env > <data_dir>/models.yaml > bundled default."""
        explicit = (self.models_config or "").strip()
        if explicit:
            return Path(explicit).expanduser()
        env_override = os.environ.get("MATRIX_MODELS_CONFIG", "").strip()
        if env_override:
            return Path(env_override).expanduser()
        data_yaml = self.models_yaml_path
        if data_yaml.is_file():
            return data_yaml
        return None

    @property
    def allowed_email_set(self) -> set[str]:
        return {
            item.strip().lower()
            for item in self.allowed_emails.split(",")
            if item.strip()
        }

    @property
    def default_user_email(self) -> str:
        for item in self.allowed_emails.split(","):
            cleaned = item.strip().lower()
            if cleaned:
                return cleaned
        return "local@matrix.localhost"
