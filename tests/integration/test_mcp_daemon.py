"""Integration tests for the shared MCP daemon, UDS/TCP IPC, auth, and stdio shim."""

from __future__ import annotations

import asyncio
import json
import os
import socket
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import mcp.client.session as mcp_session
import mcp.client.stdio as mcp_stdio
import pytest

from opennebula_cli.mcp.bootstrap import (
    DaemonBusyError,
    daemon_status,
    ensure_daemon,
    stop_daemon,
)
from opennebula_cli.mcp.client import DaemonMetadata, DaemonRpcClient, DaemonRpcError
from opennebula_cli.mcp.config import McpConfig, SessionSelector
from opennebula_cli.mcp.daemon import serve_daemon


@pytest.fixture
def short_uds_dirs() -> Iterator[tuple[Path, Path]]:
    """Provide short `/tmp` state and cache dirs so `daemon.sock` stays <= 100 bytes on macOS."""

    base = Path(tempfile.mkdtemp(prefix="omcp-", dir="/tmp"))
    state_dir = base / "s"
    cache_dir = base / "c"
    state_dir.mkdir(mode=0o700)
    cache_dir.mkdir(mode=0o700)
    try:
        yield state_dir, cache_dir
    finally:
        import shutil

        shutil.rmtree(base, ignore_errors=True)


def test_uds_primary_permissions_bearer_auth_and_stale_recovery(
    short_uds_dirs: tuple[Path, Path],
) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="auto",
        idle_timeout=30.0,
        poll_interval=0.2,
    )
    assert len(str(config.socket_path).encode("utf-8")) <= 100

    # Plant a stale dead socket + metadata file to verify recovery under flock.
    config.socket_path.write_text("stale", encoding="utf-8")
    config.metadata_path.write_text(
        json.dumps(
            {
                "pid": 999999,
                "transport": "uds",
                "uds_path": str(config.socket_path),
                "url": None,
                "token": "dead",
                "version": "0.0.0",
                "git_hash": "deadbeef",
                "started_at": 1.0,
                "state_dir": str(state_dir),
                "cache_dir": str(cache_dir),
            }
        ),
        encoding="utf-8",
    )

    meta = ensure_daemon(config)
    try:
        assert meta.transport == "uds"
        assert meta.uds_path == str(config.socket_path)
        assert stat.S_IMODE(config.socket_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(config.metadata_path.stat().st_mode) == 0o600

        # Missing or wrong Bearer token MUST return 401 on /health and /rpc
        with httpx.Client(
            transport=httpx.HTTPTransport(uds=str(config.socket_path)),
            base_url="http://localhost",
        ) as unauth:
            assert unauth.get("/health").status_code == 401
            assert unauth.post("/rpc", json={"kind": "list_tools"}).status_code == 401
            assert (
                unauth.get(
                    "/health", headers={"Authorization": "Bearer wrong-token"}
                ).status_code
                == 401
            )

        with DaemonRpcClient(meta) as rpc:
            health = rpc.health()
            assert health["transport"] == "uds"
            assert len(rpc.list_tools()) == 18
            assert len(rpc.list_resources()) == 4
    finally:
        stop_daemon(config, force=True)


def test_tcp_fallback_modes(tmp_path: Path, short_uds_dirs: tuple[Path, Path]) -> None:
    state_dir, cache_dir = short_uds_dirs

    # 1. Explicit --transport tcp
    cfg_tcp = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="tcp",
        idle_timeout=30.0,
    )
    meta_tcp = ensure_daemon(cfg_tcp)
    try:
        assert meta_tcp.transport == "tcp"
        assert meta_tcp.url is not None and meta_tcp.url.startswith("http://127.0.0.1:")
        assert stat.S_IMODE(cfg_tcp.metadata_path.stat().st_mode) == 0o600
        with httpx.Client(base_url=meta_tcp.url) as unauth:
            assert unauth.get("/health").status_code == 401
        with DaemonRpcClient(meta_tcp) as rpc:
            assert rpc.health()["transport"] == "tcp"
    finally:
        stop_daemon(cfg_tcp, force=True)

    # 2. Automatic fallback when socket path > 100 bytes
    long_cache = tmp_path / ("very_long_segment_" * 7)
    cfg_long = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=long_cache,
        transport="auto",
        idle_timeout=30.0,
    )
    assert len(str(cfg_long.socket_path).encode("utf-8")) > 100
    meta_long = ensure_daemon(cfg_long)
    try:
        assert meta_long.transport == "tcp"
        assert meta_long.url is not None and meta_long.url.startswith("http://127.0.0.1:")
    finally:
        stop_daemon(cfg_long, force=True)


def test_af_unix_unavailable_triggers_tcp_fallback(
    monkeypatch: pytest.MonkeyPatch, short_uds_dirs: tuple[Path, Path]
) -> None:
    from opennebula_cli.mcp import config as mcp_config
    from opennebula_cli.mcp.daemon import bind_daemon_socket

    state_dir, cache_dir = short_uds_dirs
    cfg = McpConfig.from_env(state_dir=state_dir, cache_dir=cache_dir, transport="auto")
    monkeypatch.delattr(socket, "AF_UNIX", raising=False)
    ok, reason = mcp_config.can_use_uds(cfg.socket_path)
    assert ok is False
    assert reason is not None
    bound = bind_daemon_socket(cfg)
    try:
        assert bound.transport == "tcp"
        assert bound.url is not None and bound.url.startswith("http://127.0.0.1:")
    finally:
        bound.sock.close()


def test_thundering_herd_auto_spawn_yields_single_daemon(
    short_uds_dirs: tuple[Path, Path],
) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="auto",
        idle_timeout=30.0,
    )

    results: list[DaemonMetadata] = []
    errors: list[BaseException] = []
    barrier = threading.Barrier(4)
    lock = threading.Lock()

    def _spawn() -> None:
        barrier.wait()
        try:
            meta = ensure_daemon(config)
            with lock:
                results.append(meta)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=_spawn) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20.0)

    try:
        assert not errors
        assert len(results) == 4
        pids = {m.pid for m in results}
        assert len(pids) == 1
    finally:
        stop_daemon(config, force=True)


def test_version_mismatch_replacement_idle_and_busy(
    short_uds_dirs: tuple[Path, Path],
) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="auto",
        idle_timeout=30.0,
    )

    meta1 = ensure_daemon(config)
    try:
        # Expected version differs from running daemon while idle -> replaces cleanly
        meta2 = ensure_daemon(config, expected_version="9.9.9-test")
        assert meta2.pid != meta1.pid

        # Acquire a lease on meta2 -> makes daemon busy
        with DaemonRpcClient(meta2) as rpc:
            lease = rpc.call_tool(
                "lease_acquire",
                {"resource_key": "vm:999", "owner": "tester", "reason": "busy"},
            )
            with pytest.raises(DaemonRpcError) as exc_info:
                rpc.shutdown(force=False)
            assert exc_info.value.status_code == 409

        # Version mismatch while busy MUST refuse without killing active daemon
        with pytest.raises(DaemonBusyError):
            ensure_daemon(config, expected_version="9.9.9-test")
        assert daemon_status(config)["pid"] == meta2.pid

        with DaemonRpcClient(meta2) as rpc:
            rpc.call_tool("lease_release", {"lease_id": lease["lease_id"]})
    finally:
        stop_daemon(config, force=True)


def test_idle_auto_exit_respects_clients_and_leases(
    short_uds_dirs: tuple[Path, Path],
) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="auto",
        idle_timeout=0.35,
        poll_interval=0.1,
    )

    thread = threading.Thread(target=serve_daemon, args=(config,), daemon=True)
    thread.start()

    # Wait for metadata readiness
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not config.metadata_path.exists():
        time.sleep(0.05)
    assert config.metadata_path.exists()
    meta = DaemonMetadata.from_file(config.metadata_path)

    with DaemonRpcClient(meta) as rpc:
        rpc.connect("client-1")
        lease = rpc.call_tool(
            "lease_acquire",
            {"resource_key": "vm:123", "owner": "client-1", "reason": "hold"},
        )
        # Stays alive past idle_timeout while client connected + lease active
        time.sleep(0.55)
        assert rpc.health()["connected_clients"] == 1

        rpc.disconnect("client-1")
        # Still stays alive while lease is active
        time.sleep(0.55)
        assert rpc.health()["active_leases"] == 1

        rpc.call_tool("lease_release", {"lease_id": lease["lease_id"]})

    # Now connected_clients == 0, active_ops == 0, active_leases == 0 -> exits cleanly
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert not config.socket_path.exists()
    assert not config.metadata_path.exists()


def test_stdio_mcp_client_end_to_end(short_uds_dirs: tuple[Path, Path]) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="auto",
        idle_timeout=30.0,
    )

    async def _run_client() -> tuple[list[str], list[str], dict[str, Any], dict[str, Any]]:
        env = dict(os.environ)
        env["OPENNEBULA_MCP_STATE_DIR"] = str(state_dir)
        env["OPENNEBULA_MCP_CACHE_DIR"] = str(cache_dir)
        env["OPENNEBULA_MCP_TRANSPORT"] = "auto"
        params = mcp_stdio.StdioServerParameters(
            command=sys.executable,
            args=[
                "-m",
                "opennebula_cli.mcp",
                "--state-dir",
                str(state_dir),
                "--cache-dir",
                str(cache_dir),
            ],
            env=env,
        )
        async with mcp_stdio.stdio_client(params) as (read_stream, write_stream):
            async with mcp_session.ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                tools_res = await session.list_tools()
                resources_res = await session.list_resources()
                search_res = await session.call_tool("catalog_search", {"query": "migrate"})
                lease_res = await session.call_tool("lease_list", {})
                leases_resource = await session.read_resource("one://leases")
                assert len(leases_resource.contents) == 1
                return (
                    [t.name for t in tools_res.tools],
                    [str(r.uri) for r in resources_res.resources],
                    dict(search_res.structured_content or {}),
                    dict(lease_res.structured_content or {}),
                )

    try:
        tool_names, resource_uris, search_payload, lease_payload = asyncio.run(_run_client())
        assert len(tool_names) == 18
        assert "vm_lifecycle" in tool_names
        assert "catalog_run" in tool_names
        assert resource_uris == ["one://hosts", "one://vms", "one://leases", "one://ops"]
        assert search_payload["count"] >= 1
        assert lease_payload["count"] == 0
        # Daemon remains shared and healthy after stdio client exits
        st = daemon_status(config)
        assert st["running"] is True
        assert st["transport"] == "uds"
        assert SessionSelector().backend == "auto"
    finally:
        stop_daemon(config, force=True)


def test_streamable_http_mcp_requires_bearer_auth(short_uds_dirs: tuple[Path, Path]) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="tcp",
        idle_timeout=30.0,
    )
    thread = threading.Thread(
        target=serve_daemon,
        args=(config,),
        kwargs={"http_bind": "127.0.0.1:0"},
        daemon=True,
    )
    thread.start()
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline and not config.metadata_path.exists():
            time.sleep(0.05)
        assert config.metadata_path.exists()
        meta = DaemonMetadata.from_file(config.metadata_path)
        assert meta.url is not None

        with httpx.Client(base_url=meta.url) as unauth:
            assert unauth.get("/health").status_code == 401
            assert (
                unauth.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                ).status_code
                == 401
            )
            assert (
                unauth.post(
                    "/mcp",
                    headers={"Authorization": "Bearer invalid-token"},
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                ).status_code
                == 401
            )

        with DaemonRpcClient(meta) as rpc:
            assert rpc.health()["transport"] == "tcp"
            rpc.shutdown(force=True)
        thread.join(timeout=5.0)
        assert not thread.is_alive()
    finally:
        if thread.is_alive():
            stop_daemon(config, force=True)


def test_cleanup_daemon_files_respects_newer_pid_and_inode(
    short_uds_dirs: tuple[Path, Path],
) -> None:
    from opennebula_cli.mcp.daemon import BoundSocket, _cleanup_daemon_files

    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(state_dir=state_dir, cache_dir=cache_dir)
    config.ensure_dirs()
    sock_file = config.socket_path
    sock_file.write_text("active-sock", encoding="utf-8")
    config.metadata_path.write_text(json.dumps({"pid": os.getpid() + 10000}), encoding="utf-8")

    dummy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        bound = BoundSocket(
            sock=dummy_sock,
            transport="uds",
            uds_path=str(sock_file),
            url=None,
            uds_inode=sock_file.stat().st_ino,
        )
        _cleanup_daemon_files(config, bound)
        assert sock_file.exists()
        assert config.metadata_path.exists()
    finally:
        dummy_sock.close()


def test_idle_exit_resets_on_unattached_rpc_activity(
    short_uds_dirs: tuple[Path, Path],
) -> None:
    state_dir, cache_dir = short_uds_dirs
    config = McpConfig.from_env(
        state_dir=state_dir,
        cache_dir=cache_dir,
        transport="auto",
        idle_timeout=0.30,
        poll_interval=0.1,
    )
    thread = threading.Thread(target=serve_daemon, args=(config,), daemon=True)
    thread.start()

    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not config.metadata_path.exists():
        time.sleep(0.05)
    assert config.metadata_path.exists()
    meta = DaemonMetadata.from_file(config.metadata_path)

    with DaemonRpcClient(meta) as rpc:
        for _ in range(4):
            time.sleep(0.15)
            assert rpc.list_tools()
        assert rpc.health()["connected_clients"] == 0

    thread.join(timeout=5.0)
    assert not thread.is_alive()
