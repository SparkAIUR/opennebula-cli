"""Configuration, private directory helpers, and session selectors for opennebula-mcp."""

from __future__ import annotations

import json
import os
import socket
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal, cast

from platformdirs import user_cache_dir, user_state_dir
from pydantic import BaseModel, ConfigDict

APP_NAME = "opennebula-mcp"
MAX_UDS_PATH_BYTES = 100  # Keep margin below macOS 104-byte sockaddr_un.sun_path limit.
TransportMode = Literal["auto", "uds", "tcp"]
VALID_TRANSPORTS: tuple[TransportMode, ...] = ("auto", "uds", "tcp")


def _env_float(name: str, default: float, *, allow_zero: bool = False) -> float:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a valid number, got {raw!r}.") from exc
    if allow_zero:
        if value < 0:
            raise ValueError(f"{name} must be >= 0, got {raw!r}.")
    elif value <= 0:
        raise ValueError(f"{name} must be greater than zero, got {raw!r}.")
    return value


def _normalize_transport(value: str | None) -> TransportMode:
    if value is None or not value.strip():
        return "auto"
    normalized = value.strip().lower()
    if normalized not in VALID_TRANSPORTS:
        valid = ", ".join(VALID_TRANSPORTS)
        raise ValueError(f"Invalid MCP transport {value!r}. Choose from: {valid}.")
    return cast(TransportMode, normalized)


def ensure_private_dir(path: Path) -> Path:
    """Create a directory and enforce 0700 permissions on POSIX systems."""

    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    return path


def can_use_uds(sock_path: Path) -> tuple[bool, str | None]:
    """Return whether AF_UNIX sockets are supported and `sock_path` fits `sun_path`."""

    if not hasattr(socket, "AF_UNIX"):
        return (False, "AF_UNIX sockets are not supported on this platform.")
    encoded_len = len(str(sock_path).encode("utf-8"))
    if encoded_len > MAX_UDS_PATH_BYTES:
        return (
            False,
            f"UDS socket path length ({encoded_len} B) exceeds {MAX_UDS_PATH_BYTES}-byte limit.",
        )
    return (True, None)


def atomic_write_private_json(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions inside an existing private directory."""

    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


class McpConfig(BaseModel):
    """Runtime directory, transport, and daemon tuning configuration."""

    model_config = ConfigDict(frozen=True)

    state_dir: Path
    cache_dir: Path
    transport: TransportMode = "auto"
    idle_timeout: float = 1800.0
    poll_interval: float = 2.0
    cache_ttl: float = 10.0

    @classmethod
    def from_env(
        cls,
        *,
        state_dir: Path | str | None = None,
        cache_dir: Path | str | None = None,
        transport: str | None = None,
        idle_timeout: float | None = None,
        poll_interval: float | None = None,
        cache_ttl: float | None = None,
    ) -> McpConfig:
        """Resolve MCP config from explicit overrides, environment variables, and platformdirs."""

        resolved_state = (
            Path(state_dir).expanduser()
            if state_dir is not None
            else Path(
                os.getenv("OPENNEBULA_MCP_STATE_DIR") or user_state_dir(APP_NAME)
            ).expanduser()
        )
        resolved_cache = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else Path(
                os.getenv("OPENNEBULA_MCP_CACHE_DIR") or user_cache_dir(APP_NAME)
            ).expanduser()
        )
        resolved_transport = _normalize_transport(
            transport if transport is not None else os.getenv("OPENNEBULA_MCP_TRANSPORT")
        )
        resolved_idle = (
            float(idle_timeout)
            if idle_timeout is not None
            else _env_float("OPENNEBULA_MCP_IDLE_TIMEOUT", 1800.0)
        )
        resolved_poll = (
            float(poll_interval)
            if poll_interval is not None
            else _env_float("OPENNEBULA_MCP_POLL_INTERVAL", 2.0)
        )
        resolved_cache_ttl = (
            float(cache_ttl)
            if cache_ttl is not None
            else _env_float("OPENNEBULA_MCP_CACHE_TTL", 10.0, allow_zero=True)
        )
        if resolved_idle <= 0:
            raise ValueError("idle_timeout must be greater than zero.")
        if resolved_poll <= 0:
            raise ValueError("poll_interval must be greater than zero.")
        if resolved_cache_ttl < 0:
            raise ValueError("cache_ttl must be >= 0.")
        return cls(
            state_dir=resolved_state,
            cache_dir=resolved_cache,
            transport=resolved_transport,
            idle_timeout=resolved_idle,
            poll_interval=resolved_poll,
            cache_ttl=resolved_cache_ttl,
        )

    def ensure_dirs(self) -> None:
        """Ensure state, cache, and backups directories exist with 0700 permissions."""

        ensure_private_dir(self.state_dir)
        ensure_private_dir(self.cache_dir)
        ensure_private_dir(self.backups_dir)

    @property
    def lock_path(self) -> Path:
        return self.cache_dir / "daemon.lock"

    @property
    def metadata_path(self) -> Path:
        return self.cache_dir / "daemon.json"

    @property
    def socket_path(self) -> Path:
        return self.cache_dir / "daemon.sock"

    @property
    def log_path(self) -> Path:
        return self.cache_dir / "daemon.log"

    @property
    def db_path(self) -> Path:
        return self.state_dir / "state.db"

    @property
    def backups_dir(self) -> Path:
        return self.state_dir / "backups"


class SessionSelector(BaseModel):
    """Per-caller OpenNebula context and client selection parameters."""

    model_config = ConfigDict(frozen=True)

    profile: str | None = None
    context: str | None = None
    require_context: str | None = None
    backend: str = "auto"
    config_path: str | None = None
    endpoint: str | None = None
    auth: str | None = None
    session_id: str | None = None

    def non_secret_dict(self) -> dict[str, Any]:
        """Return a JSON-safe selector dictionary with credentials stripped."""

        return {
            "profile": self.profile,
            "context": self.context,
            "require_context": self.require_context,
            "backend": self.backend,
            "config_path": self.config_path,
            "endpoint": self.endpoint,
            "session_id": self.session_id,
        }
