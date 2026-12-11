"""Stdio shim -> daemon discovery, flock serialization, and auto-spawn."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from opennebula_cli.mcp.client import DaemonMetadata, DaemonRpcClient, DaemonRpcError
from opennebula_cli.mcp.config import McpConfig, ensure_private_dir
from opennebula_cli.sdk.exceptions import OpenNebulaError
from opennebula_cli.versioning import app_version, git_hash

logger = logging.getLogger("opennebula_cli.mcp.bootstrap")


class DaemonBusyError(OpenNebulaError):
    """Raised when a version-mismatched daemon has active ops or leases."""

    error_type = "daemon_busy"


@contextmanager
def daemon_lock(lock_path: Path) -> Iterator[None]:
    """Acquire an exclusive file lock (`fcntl.flock` on POSIX) around daemon startup."""

    ensure_private_dir(lock_path.parent)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a+", encoding="utf-8") as handle:
        try:
            os.chmod(lock_path, 0o600)
        except OSError:
            pass
        try:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except ImportError:
            yield


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    waitpid = getattr(os, "waitpid", None)
    wnohang = getattr(os, "WNOHANG", 0)
    if waitpid is not None:
        try:
            waited_pid, _ = waitpid(pid, wnohang)
            if waited_pid == pid:
                return False
        except ChildProcessError:
            pass
        except OSError:
            pass
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _probe_existing(config: McpConfig) -> tuple[DaemonMetadata | None, dict[str, Any] | None]:
    if not config.metadata_path.exists():
        return None, None
    try:
        meta = DaemonMetadata.from_file(config.metadata_path)
    except Exception:
        return None, None
    if not _pid_alive(meta.pid):
        return meta, None
    try:
        with DaemonRpcClient(meta, timeout=2.0) as client:
            health = client.health()
        return meta, health
    except Exception:
        return meta, None


def _cleanup_stale_files(config: McpConfig) -> None:
    for path in (config.socket_path, config.metadata_path):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _wait_pid_exit(pid: int, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return
        time.sleep(0.05)


def _spawn_daemon_process(config: McpConfig) -> subprocess.Popen[bytes]:
    config.ensure_dirs()
    cmd = [
        sys.executable,
        "-m",
        "opennebula_cli.mcp",
        "daemon",
        "--skip-lock",
        "--transport",
        config.transport,
        "--state-dir",
        str(config.state_dir),
        "--cache-dir",
        str(config.cache_dir),
        "--idle-timeout",
        str(config.idle_timeout),
        "--poll-interval",
        str(config.poll_interval),
        "--cache-ttl",
        str(config.cache_ttl),
    ]
    log_fd = os.open(config.log_path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o600)
    with os.fdopen(log_fd, "ab") as log_file:
        try:
            os.chmod(config.log_path, 0o600)
        except OSError:
            pass
        return subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=log_file,
            start_new_session=True,
            close_fds=True,
        )


def ensure_daemon(
    config: McpConfig,
    *,
    force_restart: bool = False,
    startup_timeout: float = 15.0,
    expected_version: str | None = None,
    expected_git_hash: str | None = None,
) -> DaemonMetadata:
    """Ensure a compatible shared daemon is running and healthy; return its metadata."""

    config.ensure_dirs()
    want_version = expected_version or app_version()
    want_git_hash = expected_git_hash or git_hash()

    with daemon_lock(config.lock_path):
        meta, health = _probe_existing(config)
        if meta is not None and health is not None:
            running_ver = str(health.get("version", meta.version))
            running_hash = str(health.get("git_hash", meta.git_hash))
            version_match = running_ver == want_version and running_hash == want_git_hash
            if version_match and not force_restart:
                return meta

            active_ops = int(health.get("active_ops", 0))
            active_leases = int(health.get("active_leases", 0))
            if not force_restart and (active_ops > 0 or active_leases > 0):
                raise DaemonBusyError(
                    
                        f"Running opennebula-mcp daemon (pid={meta.pid}, version={running_ver} "
                        f"{running_hash}) differs from client ({want_version} {want_git_hash}) "
                        f"but is busy with active_ops={active_ops}, active_leases={active_leases}."
                    
                )

            with DaemonRpcClient(meta, timeout=3.0) as client:
                try:
                    client.shutdown(force=force_restart)
                except DaemonRpcError as exc:
                    if exc.status_code == 409:
                        raise DaemonBusyError(str(exc)) from exc
                    raise
            _wait_pid_exit(meta.pid, timeout=5.0)
            if _pid_alive(meta.pid):
                raise TimeoutError(
                    f"Timed out waiting for previous opennebula-mcp daemon "
                    f"(pid={meta.pid}) to exit."
                )

        _cleanup_stale_files(config)
        proc = _spawn_daemon_process(config)
        deadline = time.monotonic() + startup_timeout
        last_err: str | None = None
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(
                    f"opennebula-mcp daemon exited early with code {proc.returncode}; "
                    f"see {config.log_path}."
                )
            if config.metadata_path.exists():
                try:
                    new_meta = DaemonMetadata.from_file(config.metadata_path)
                    if new_meta.pid == proc.pid or _pid_alive(new_meta.pid):
                        with DaemonRpcClient(new_meta, timeout=1.5) as client:
                            client.health()
                        return new_meta
                except Exception as exc:
                    last_err = str(exc)
            time.sleep(0.05)

        try:
            proc.terminate()
        except OSError:
            pass
        raise TimeoutError(
            f"Timed out waiting for opennebula-mcp daemon readiness ({last_err or 'no health'})."
        )


def daemon_status(config: McpConfig) -> dict[str, Any]:
    """Inspect current daemon status without spawning one."""

    meta, health = _probe_existing(config)
    if meta is None:
        return {"running": False, "metadata_path": str(config.metadata_path)}
    if health is None:
        return {
            "running": False,
            "stale": True,
            "pid": meta.pid,
            "metadata_path": str(config.metadata_path),
        }
    return {
        "running": True,
        **health,
        "metadata_path": str(config.metadata_path),
    }


def stop_daemon(
    config: McpConfig,
    *,
    force: bool = False,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Stop the running daemon cleanly (or return not-running)."""

    with daemon_lock(config.lock_path):
        meta, health = _probe_existing(config)
        if meta is None or health is None:
            _cleanup_stale_files(config)
            return {"stopped": False, "reason": "not_running"}

        with DaemonRpcClient(meta, timeout=3.0) as client:
            try:
                client.shutdown(force=force)
            except DaemonRpcError as exc:
                if exc.status_code == 409:
                    raise DaemonBusyError(str(exc)) from exc
                raise
        _wait_pid_exit(meta.pid, timeout=timeout)
        return {
            "stopped": not _pid_alive(meta.pid),
            "pid": meta.pid,
            "force": force,
        }
