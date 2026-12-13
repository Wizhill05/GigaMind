"""Environment configuration.

``settings`` is a frozen dataclass read once from the environment at import
time. ``load_env_file`` parses a simple ``KEY=VALUE`` file (the service uses
``~/.config/gigamind/env``) into ``os.environ``; call it before importing the
rest of the package if you want its values picked up by ``settings``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _expand(value: str) -> str:
    return os.path.expanduser(value) if value else value


def _gemini_keys() -> tuple[str, ...]:
    raw = os.environ.get("GEMINI_API_KEYS", "")
    keys = [part.strip() for part in raw.split(",") if part.strip()]
    if keys:
        return tuple(keys)
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        value = os.environ.get(name, "").strip()
        if value:
            return (value,)
    return ()


@dataclass(frozen=True)
class Settings:
    database_url: str = ""
    gemini_api_keys: tuple[str, ...] = ()
    llm_model: str = "gemini-flash-latest"
    embedding_model: str = "gemini-embedding-2"
    r2_endpoint_url: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = ""
    admin_passphrase: str = ""
    vault_key_file: str = "~/.config/gigamind/vault.key"
    vm_notifications_url: str = "http://127.0.0.1:10001"
    vm_notifications_token: str = ""
    public_url: str = "https://memory.aryansingh.space"
    t3_db_path: str = "~/.t3/userdata/statev2.sqlite"
    t3_attachments_dir: str = "~/.t3/userdata/attachments"

    def __post_init__(self) -> None:
        # Paths are stored expanded; the dataclass is frozen, so use object.__setattr__.
        object.__setattr__(self, "vault_key_file", _expand(self.vault_key_file))
        object.__setattr__(self, "t3_db_path", _expand(self.t3_db_path))
        object.__setattr__(self, "t3_attachments_dir", _expand(self.t3_attachments_dir))

    @property
    def gemini_api_key(self) -> str:
        """First Gemini key, for callers that only need a single key."""
        return self.gemini_api_keys[0] if self.gemini_api_keys else ""


def _load_from_env() -> Settings:
    env = os.environ
    return Settings(
        database_url=env.get("DATABASE_URL", ""),
        gemini_api_keys=_gemini_keys(),
        llm_model=env.get("GIGAMIND_LLM_MODEL") or "gemini-flash-latest",
        embedding_model=env.get("GEMINI_EMBEDDING_MODEL") or "gemini-embedding-2",
        r2_endpoint_url=env.get("R2_ENDPOINT_URL", ""),
        r2_access_key_id=env.get("R2_ACCESS_KEY_ID", ""),
        r2_secret_access_key=env.get("R2_SECRET_ACCESS_KEY", ""),
        r2_bucket_name=env.get("R2_BUCKET_NAME", ""),
        admin_passphrase=env.get("GIGAMIND_ADMIN_PASSPHRASE", ""),
        vault_key_file=env.get("GIGAMIND_VAULT_KEY_FILE") or "~/.config/gigamind/vault.key",
        vm_notifications_url=env.get("VM_NOTIFICATIONS_URL") or "http://127.0.0.1:10001",
        vm_notifications_token=env.get("VM_NOTIFICATIONS_TOKEN", ""),
        public_url=env.get("GIGAMIND_PUBLIC_URL") or "https://memory.aryansingh.space",
        t3_db_path=env.get("T3_DB_PATH") or "~/.t3/userdata/statev2.sqlite",
        t3_attachments_dir=env.get("T3_ATTACHMENTS_DIR") or "~/.t3/userdata/attachments",
    )


settings: Settings = _load_from_env()


def load_env_file(path: str | os.PathLike[str]) -> dict[str, str]:
    """Read a simple KEY=VALUE file into ``os.environ`` and return what was set.

    Blank lines and ``#`` comments are ignored, an optional leading
    ``export`` is stripped, and surrounding single/double quotes on values
    are removed. Missing files raise ``FileNotFoundError``.
    """
    parsed: dict[str, str] = {}
    text = Path(path).read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].strip()
        if "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            os.environ[key] = value
            parsed[key] = value
    return parsed
