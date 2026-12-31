"""Settings read from the environment."""
import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Config:
    emby_url: str
    emby_api_key: str
    data_dir: Path
    allowed_hosts: frozenset[str] = frozenset()


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise SystemExit(f"Set {name}")
    return value


def _url(name: str) -> str:
    value = _required(name).rstrip("/")
    parts = urlsplit(value)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise SystemExit(f"{name} must be an http or https address")
    return value


def load() -> Config:
    return Config(
        emby_url=_url("EMBY_URL"),
        emby_api_key=_required("EMBY_API_KEY"),
        data_dir=Path(os.environ.get("DATA_DIR", "/data")),
        allowed_hosts=frozenset(
            h.strip().lower() for h in os.environ.get("ALLOWED_HOSTS", "").split(",") if h.strip()),
    )
