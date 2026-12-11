"""CLI entrypoint for `opennebula-mcp` (stdio shim + daemon management subcommands)."""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import socket
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from opennebula_cli.config.loader import resolve_runtime_config
from opennebula_cli.mcp.config import McpConfig, SessionSelector, can_use_uds
from opennebula_cli.mcp.orca_notify import detect_orca_context
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.versioning import app_version, git_hash

_REQUIRED_MCP_MODULES = ("mcp", "httpx", "uvicorn")
_SUBCOMMANDS = frozenset({"daemon", "status", "stop", "doctor", "version"})


def _require_mcp_extra() -> None:
    missing = [name for name in _REQUIRED_MCP_MODULES if importlib.util.find_spec(name) is None]
    if missing:
        print(
            "Install MCP support with: uv tool install 'opennebula-cli[mcp]'",
            file=sys.stderr,
        )
        raise SystemExit(2)


def _add_shared_config_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-dir", default=None, help="Override MCP state directory.")
    parser.add_argument("--cache-dir", default=None, help="Override MCP cache directory.")
    parser.add_argument(
        "--transport",
        default=None,
        choices=("auto", "uds", "tcp"),
        help="Daemon IPC transport mode (default: auto).",
    )
    parser.add_argument(
        "--idle-timeout",
        type=float,
        default=None,
        help="Daemon idle auto-exit timeout in seconds (default: 1800).",
    )
    parser.add_argument(
        "--poll-interval",
        type=float,
        default=None,
        help="Background op watcher poll interval in seconds (default: 2).",
    )
    parser.add_argument(
        "--cache-ttl",
        type=float,
        default=None,
        help="Read cache TTL in seconds (default: 10).",
    )


def _add_session_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--profile", default=None, help="Named OpenNebula CLI profile.")
    parser.add_argument("--context", default=None, help="Named OpenNebula context.")
    parser.add_argument(
        "--require-context",
        default=None,
        help="Fail closed unless resolved context matches this name.",
    )
    parser.add_argument(
        "--backend",
        default="auto",
        choices=("auto", "pyone", "raw"),
        help="OpenNebula XML-RPC backend.",
    )
    parser.add_argument("--config", dest="config_path", default=None, help="Config file path.")
    parser.add_argument("--endpoint", default=None, help="Override OpenNebula XML-RPC endpoint.")


def _config_from_ns(ns: argparse.Namespace) -> McpConfig:
    return McpConfig.from_env(
        state_dir=getattr(ns, "state_dir", None),
        cache_dir=getattr(ns, "cache_dir", None),
        transport=getattr(ns, "transport", None),
        idle_timeout=getattr(ns, "idle_timeout", None),
        poll_interval=getattr(ns, "poll_interval", None),
        cache_ttl=getattr(ns, "cache_ttl", None),
    )


def _session_from_ns(ns: argparse.Namespace) -> SessionSelector:
    return SessionSelector(
        profile=getattr(ns, "profile", None),
        context=getattr(ns, "context", None),
        require_context=getattr(ns, "require_context", None),
        backend=getattr(ns, "backend", "auto"),
        config_path=getattr(ns, "config_path", None),
        endpoint=getattr(ns, "endpoint", None),
    )


def _run_doctor(config: McpConfig, session: SessionSelector) -> dict[str, Any]:
    config.ensure_dirs()
    state_mode = oct(stat.S_IMODE(config.state_dir.stat().st_mode))
    cache_mode = oct(stat.S_IMODE(config.cache_dir.stat().st_mode))

    flock_ok = False
    flock_err: str | None = None
    try:
        from opennebula_cli.mcp.bootstrap import daemon_lock

        with daemon_lock(config.lock_path):
            flock_ok = True
    except Exception as exc:
        flock_err = str(exc)

    uds_len_ok, uds_reason = can_use_uds(config.socket_path)
    uds_bind_ok = False
    uds_bind_err: str | None = uds_reason
    if uds_len_ok:
        probe_sock = config.cache_dir / f"doctor-{os.getpid()}.sock"
        try:
            probe_sock.unlink(missing_ok=True)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                sock.bind(str(probe_sock))
                os.chmod(probe_sock, 0o600)
                uds_bind_ok = True
            finally:
                sock.close()
                probe_sock.unlink(missing_ok=True)
        except Exception as exc:
            uds_bind_err = str(exc)

    tcp_ok = False
    tcp_err: str | None = None
    try:
        tcp_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            tcp_sock.bind(("127.0.0.1", 0))
            tcp_ok = True
        finally:
            tcp_sock.close()
    except Exception as exc:
        tcp_err = str(exc)

    one_info: dict[str, Any] = {"configured": False, "authenticated": False}
    try:
        cfg_path = Path(session.config_path).expanduser() if session.config_path else None
        resolved = resolve_runtime_config(
            profile_name=session.profile,
            context_name=session.context,
            require_context=session.require_context,
            endpoint=session.endpoint,
            auth=None,
            user=None,
            password=None,
            output="json",
            no_pager=True,
            timeout=5.0,
            no_verify=False,
            cert_dir=None,
            verbose=0,
            debug=False,
            config_path=cfg_path,
            bind_required_context=session.require_context is not None,
        )
        one_info["configured"] = True
        one_info["context"] = resolved.context_name
        one_info["profile"] = resolved.profile
        one_info["mutation_policy"] = resolved.mutation_policy
        client = OneClient.from_config(resolved, backend=session.backend or "auto")
        info = client.server_info()
        one_info["authenticated"] = True
        one_info["server_version"] = info.version
        one_info["server_profile"] = info.profile
        one_info["endpoint"] = info.endpoint
        one_info["transport"] = info.transport
    except Exception as exc:
        one_info["error"] = str(exc)

    orca_info = detect_orca_context()
    healthy = bool(flock_ok and (uds_bind_ok or tcp_ok) and one_info.get("authenticated"))
    return {
        "healthy": healthy,
        "version": app_version(),
        "git_hash": git_hash(),
        "dirs": {
            "state_dir": str(config.state_dir),
            "state_mode": state_mode,
            "cache_dir": str(config.cache_dir),
            "cache_mode": cache_mode,
        },
        "flock": {"ok": flock_ok, "error": flock_err},
        "ipc": {
            "configured_transport": config.transport,
            "uds_path": str(config.socket_path),
            "uds_path_bytes": len(str(config.socket_path).encode("utf-8")),
            "uds_ready": uds_bind_ok,
            "uds_error": uds_bind_err,
            "tcp_fallback_ready": tcp_ok,
            "tcp_error": tcp_err,
        },
        "opennebula": one_info,
        "orca": orca_info,
    }


def _print_output(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")


def main(argv: Sequence[str] | None = None) -> int:
    """Entrypoint for `opennebula-mcp`."""

    raw_argv = list(sys.argv[1:] if argv is None else argv)

    # Check optional [mcp] dependencies cleanly unless merely asking for help/version.
    if not any(tok in {"-h", "--help"} for tok in raw_argv) and not (
        raw_argv and raw_argv[0] == "version"
    ):
        _require_mcp_extra()

    if raw_argv and raw_argv[0] in _SUBCOMMANDS:
        subcmd = raw_argv[0]
        rest = raw_argv[1:]
        parser = argparse.ArgumentParser(prog=f"opennebula-mcp {subcmd}")
        if subcmd == "daemon":
            _add_shared_config_args(parser)
            parser.add_argument(
                "--http",
                dest="http_bind",
                default=None,
                help="Bind TCP HTTP + Streamable MCP endpoint on HOST:PORT (e.g. 127.0.0.1:8765).",
            )
            parser.add_argument("--skip-lock", action="store_true", help=argparse.SUPPRESS)
            ns = parser.parse_args(rest)
            from opennebula_cli.mcp.daemon import serve_daemon

            return serve_daemon(
                _config_from_ns(ns),
                http_bind=ns.http_bind,
                skip_lock=bool(ns.skip_lock),
            )
        if subcmd == "status":
            _add_shared_config_args(parser)
            parser.add_argument("--json", action="store_true", dest="as_json")
            ns = parser.parse_args(rest)
            from opennebula_cli.mcp.bootstrap import daemon_status

            _print_output(daemon_status(_config_from_ns(ns)), as_json=bool(ns.as_json))
            return 0
        if subcmd == "stop":
            _add_shared_config_args(parser)
            parser.add_argument("--force", action="store_true")
            parser.add_argument("--json", action="store_true", dest="as_json")
            ns = parser.parse_args(rest)
            from opennebula_cli.mcp.bootstrap import DaemonBusyError, stop_daemon

            try:
                result = stop_daemon(_config_from_ns(ns), force=bool(ns.force))
            except DaemonBusyError as exc:
                if ns.as_json:
                    print(json.dumps(exc.error_detail(), indent=2))
                else:
                    print(str(exc), file=sys.stderr)
                return 1
            _print_output(result, as_json=bool(ns.as_json))
            return 0
        if subcmd == "doctor":
            _add_shared_config_args(parser)
            _add_session_args(parser)
            parser.add_argument("--json", action="store_true", dest="as_json")
            ns = parser.parse_args(rest)
            report = _run_doctor(_config_from_ns(ns), _session_from_ns(ns))
            _print_output(report, as_json=bool(ns.as_json))
            return 0 if report["healthy"] else 1
        if subcmd == "version":
            parser.add_argument("--json", action="store_true", dest="as_json")
            ns = parser.parse_args(rest)
            payload = {
                "name": "opennebula-mcp",
                "version": app_version(),
                "git_hash": git_hash(),
            }
            if ns.as_json:
                print(json.dumps(payload, indent=2, sort_keys=True))
            else:
                print(f"opennebula-mcp {payload['version']} ({payload['git_hash']})")
            return 0

    shim_parser = argparse.ArgumentParser(
        prog="opennebula-mcp",
        description=(
            "OpenNebula MCP stdio shim (auto-spawns shared local daemon) or management subcommand: "
            "daemon, status, stop, doctor, version."
        ),
    )
    _add_shared_config_args(shim_parser)
    _add_session_args(shim_parser)
    ns = shim_parser.parse_args(raw_argv)
    _require_mcp_extra()
    from opennebula_cli.mcp.server import run_stdio_shim

    return run_stdio_shim(_config_from_ns(ns), _session_from_ns(ns))


if __name__ == "__main__":
    raise SystemExit(main())
