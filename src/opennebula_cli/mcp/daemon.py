"""Shared background daemon (UDS 0600 primary + 127.0.0.1:0 fallback + Bearer auth)."""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import os
import secrets
import socket
import time
from collections.abc import AsyncIterator, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio
import mcp.server.lowlevel as lowlevel
import mcp.types as types
import uvicorn
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import ASGIApp, Receive, Scope, Send

from opennebula_cli.mcp.bootstrap import daemon_lock
from opennebula_cli.mcp.config import (
    McpConfig,
    SessionSelector,
    atomic_write_private_json,
    can_use_uds,
)
from opennebula_cli.mcp.store import McpStateStore, redact_secrets
from opennebula_cli.mcp.tools import RESOURCE_SPECS, TOOL_SPECS, ClientFactory, McpToolExecutor
from opennebula_cli.sdk.exceptions import OpenNebulaError
from opennebula_cli.versioning import app_version, git_hash

logger = logging.getLogger("opennebula_cli.mcp.daemon")


@dataclass(slots=True)
class BoundSocket:
    """Bound listening socket and resolved IPC transport metadata."""

    sock: socket.socket
    transport: str
    uds_path: str | None
    url: str | None
    uds_inode: int | None = None


def _parse_http_bind(http_bind: str) -> tuple[str, int]:
    cleaned = http_bind.strip()
    if ":" not in cleaned:
        raise ValueError(f"Expected HOST:PORT for --http, got {http_bind!r}.")
    host, port_raw = cleaned.rsplit(":", 1)
    host = host.strip() or "127.0.0.1"
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    port = int(port_raw)
    if not 0 <= port <= 65535:
        raise ValueError(f"Port must be in 0..65535, got {port}.")
    return host, port


def _bind_tcp(host: str, port: int) -> BoundSocket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(128)
    bound_host, bound_port = sock.getsockname()[:2]
    return BoundSocket(
        sock=sock,
        transport="tcp",
        uds_path=None,
        url=f"http://{bound_host}:{bound_port}",
    )


def bind_daemon_socket(config: McpConfig, *, http_bind: str | None = None) -> BoundSocket:
    """Bind the daemon's primary UDS (0600) or fallback TCP loopback socket."""

    if http_bind is not None:
        host, port = _parse_http_bind(http_bind)
        return _bind_tcp(host, port)

    if config.transport == "tcp":
        return _bind_tcp("127.0.0.1", 0)

    uds_ok, reason = can_use_uds(config.socket_path)
    if not uds_ok:
        if config.transport == "uds":
            raise RuntimeError(reason or "UDS transport requested but unavailable.")
        logger.info("Falling back to 127.0.0.1:0 TCP transport: %s", reason)
        return _bind_tcp("127.0.0.1", 0)

    sock_path = config.socket_path
    sock: socket.socket | None = None
    bound_file = False
    try:
        sock_path.unlink(missing_ok=True)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(sock_path))
        bound_file = True
        os.chmod(sock_path, 0o600)
        uds_inode = sock_path.stat().st_ino
        sock.listen(128)
        return BoundSocket(
            sock=sock,
            transport="uds",
            uds_path=str(sock_path),
            url=None,
            uds_inode=uds_inode,
        )
    except OSError as exc:
        if sock is not None:
            with contextlib.suppress(OSError):
                sock.close()
        if bound_file:
            with contextlib.suppress(OSError):
                sock_path.unlink(missing_ok=True)
        if config.transport == "uds":
            raise RuntimeError(f"Failed to bind UDS socket {sock_path}: {exc}") from exc
        logger.warning("UDS bind failed (%s); falling back to 127.0.0.1:0 TCP.", exc)
        return _bind_tcp("127.0.0.1", 0)


class _BearerAuthMiddleware:
    """Require constant-time `Authorization: Bearer <token>` on every HTTP/WebSocket route."""

    def __init__(self, app: ASGIApp, *, token: str) -> None:
        self.app = app
        self._token = token

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope.get("type")
        if scope_type not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return

        auth_header = ""
        for key, value in scope.get("headers", ()):
            if key.lower() == b"authorization":
                auth_header = value.decode("latin-1")
                break
        scheme, _, presented = auth_header.partition(" ")
        authorized = (
            scheme.lower() == "bearer"
            and bool(presented)
            and hmac.compare_digest(presented.strip(), self._token)
        )
        if not authorized:
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 1008})
                return
            resp = JSONResponse({"error": "unauthorized"}, status_code=401)
            await resp(scope, receive, send)
            return

        await self.app(scope, receive, send)


class _SecretRedactingFilter(logging.Filter):
    """Scrub credentials from log messages written to `daemon.log`."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            redacted = redact_secrets(rendered)
            if redacted != rendered:
                record.msg = redacted
                record.args = ()
            if record.exc_info and record.exc_info[1] is not None:
                exc_val = record.exc_info[1]
                exc_str = str(exc_val)
                if redact_secrets(exc_str) != exc_str:
                    record.exc_info = None
                    record.exc_text = None
        except Exception:
            pass
        return True


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class DaemonState:
    """In-memory runtime state for connected clients and idle shutdown."""

    def __init__(
        self,
        *,
        config: McpConfig,
        executor: McpToolExecutor,
        token: str,
        transport: str,
        uds_path: str | None,
        url: str | None,
        version: str,
        git_hash_value: str,
    ) -> None:
        self.config = config
        self.executor = executor
        self.token = token
        self.transport = transport
        self.uds_path = uds_path
        self.url = url
        self.version = version
        self.git_hash = git_hash_value
        self.started_at = time.time()
        self.last_activity_mono = time.monotonic()
        self._clients: dict[str, int | None] = {}
        self._in_flight_rpcs = 0
        self.should_exit_callback: Any = None

    def touch(self) -> None:
        self.last_activity_mono = time.monotonic()

    @property
    def in_flight_rpcs(self) -> int:
        return self._in_flight_rpcs

    @contextlib.contextmanager
    def track_rpc(self) -> Iterator[None]:
        self._in_flight_rpcs += 1
        self.touch()
        try:
            yield
        finally:
            self._in_flight_rpcs = max(0, self._in_flight_rpcs - 1)
            self.touch()

    def connect_client(self, client_id: str, pid: int | None) -> int:
        self._clients[client_id] = pid
        self.touch()
        return len(self._clients)

    def disconnect_client(self, client_id: str) -> int:
        self._clients.pop(client_id, None)
        self.touch()
        return len(self._clients)

    def connected_count(self) -> int:
        dead = [
            cid
            for cid, pid in self._clients.items()
            if pid is not None and not _pid_is_alive(pid)
        ]
        for cid in dead:
            self._clients.pop(cid, None)
        return len(self._clients)

    def request_shutdown(self) -> None:
        cb = self.should_exit_callback
        if cb is not None:
            cb()

    def metadata_payload(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "transport": self.transport,
            "uds_path": self.uds_path,
            "url": self.url,
            "token": self.token,
            "version": self.version,
            "git_hash": self.git_hash,
            "started_at": self.started_at,
            "state_dir": str(self.config.state_dir),
            "cache_dir": str(self.config.cache_dir),
        }

    def health_payload(self) -> dict[str, Any]:
        return {
            "pid": os.getpid(),
            "transport": self.transport,
            "uds_path": self.uds_path,
            "url": self.url,
            "version": self.version,
            "git_hash": self.git_hash,
            "uptime_s": round(max(0.0, time.time() - self.started_at), 3),
            "connected_clients": self.connected_count(),
            "active_ops": self.executor.store.active_op_count(),
            "active_leases": self.executor.store.active_lease_count(),
            "state_dir": str(self.config.state_dir),
            "cache_dir": str(self.config.cache_dir),
        }


def _build_mcp_lowlevel_server(state: DaemonState) -> lowlevel.Server[Any]:
    executor = state.executor

    async def on_list_tools(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(
            tools=[
                types.Tool(
                    name=spec.name,
                    description=spec.description,
                    input_schema=spec.input_schema,
                    annotations=types.ToolAnnotations(
                        read_only_hint=spec.read_only,
                        destructive_hint=spec.destructive,
                        idempotent_hint=spec.idempotent,
                    ),
                )
                for spec in TOOL_SPECS
            ]
        )

    async def on_call_tool(
        _ctx: Any, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        arguments = dict(params.arguments or {})
        try:
            with state.track_rpc():
                result = await anyio.to_thread.run_sync(
                    lambda: executor.call_tool(params.name, arguments, session=SessionSelector())
                )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(result, indent=2, default=str),
                    )
                ],
                structured_content=result,
                is_error=False,
            )
        except Exception as exc:
            err_payload = (
                exc.error_detail()
                if isinstance(exc, OpenNebulaError)
                else {"type": type(exc).__name__, "message": str(exc)}
            )
            return types.CallToolResult(
                content=[
                    types.TextContent(
                        type="text",
                        text=json.dumps(err_payload, indent=2, default=str),
                    )
                ],
                structured_content=err_payload,
                is_error=True,
            )

    async def on_list_resources(
        _ctx: Any, _params: types.PaginatedRequestParams | None
    ) -> types.ListResourcesResult:
        return types.ListResourcesResult(
            resources=[
                types.Resource(
                    uri=spec.uri,
                    name=spec.name,
                    description=spec.description,
                    mime_type=spec.mime_type,
                )
                for spec in RESOURCE_SPECS
            ]
        )

    async def on_read_resource(
        _ctx: Any, params: types.ReadResourceRequestParams
    ) -> types.ReadResourceResult:
        uri = str(params.uri)
        with state.track_rpc():
            payload = await anyio.to_thread.run_sync(
                lambda: executor.read_resource(uri, session=SessionSelector())
            )
        return types.ReadResourceResult(
            contents=[
                types.TextResourceContents(
                    uri=uri,
                    mime_type="application/json",
                    text=json.dumps(payload, indent=2, default=str),
                )
            ]
        )

    return lowlevel.Server(
        "opennebula-mcp",
        version=executor_version(),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
        on_list_resources=on_list_resources,
        on_read_resource=on_read_resource,
    )


def executor_version() -> str:
    return app_version()


def create_daemon_app(
    state: DaemonState,
    *,
    enable_streamable_http: bool = False,
) -> Starlette:
    """Create the authenticated Starlette ASGI application for the MCP daemon."""

    session_manager: StreamableHTTPSessionManager | None = None
    if enable_streamable_http:
        mcp_server = _build_mcp_lowlevel_server(state)
        session_manager = StreamableHTTPSessionManager(app=mcp_server, stateless=True)

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(state.health_payload())

    async def clients_connect(request: Request) -> JSONResponse:
        body: Mapping[str, Any] = await request.json() if await request.body() else {}
        client_id = str(body.get("client_id", "")).strip()
        if not client_id:
            return JSONResponse({"error": "client_id is required"}, status_code=400)
        pid_raw = body.get("pid")
        pid = int(pid_raw) if pid_raw is not None else None
        count = state.connect_client(client_id, pid)
        return JSONResponse({"connected_clients": count})

    async def clients_disconnect(request: Request) -> JSONResponse:
        body: Mapping[str, Any] = await request.json() if await request.body() else {}
        client_id = str(body.get("client_id", "")).strip()
        if not client_id:
            return JSONResponse({"error": "client_id is required"}, status_code=400)
        count = state.disconnect_client(client_id)
        return JSONResponse({"connected_clients": count})

    async def rpc(request: Request) -> JSONResponse:
        state.touch()
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON request"}, status_code=400)
        kind = str(body.get("kind", "")).strip()
        session_raw = body.get("session") or {}
        try:
            session = SessionSelector.model_validate(session_raw)
        except Exception as exc:
            return JSONResponse({"error": f"invalid session selector: {exc}"}, status_code=400)

        try:
            if kind == "list_tools":
                return JSONResponse({"tools": state.executor.list_tools()})
            if kind == "list_resources":
                return JSONResponse({"resources": state.executor.list_resources()})
            if kind == "tool":
                name = str(body.get("name", "")).strip()
                arguments = body.get("arguments") or {}
                with state.track_rpc():
                    result = await anyio.to_thread.run_sync(
                        lambda: state.executor.call_tool(name, arguments, session=session)
                    )
                return JSONResponse({"result": result})
            if kind == "resource":
                uri = str(body.get("uri", "")).strip()
                with state.track_rpc():
                    result = await anyio.to_thread.run_sync(
                        lambda: state.executor.read_resource(uri, session=session)
                    )
                return JSONResponse({"result": result})
            return JSONResponse({"error": f"unknown rpc kind {kind!r}"}, status_code=400)
        except OpenNebulaError as exc:
            status_code = 409 if exc.error_type == "lease_conflict" else 400
            if exc.error_type == "policy_denied":
                status_code = 403
            return JSONResponse(exc.error_detail(), status_code=status_code)
        except KeyError as exc:
            return JSONResponse(
                {"type": "not_found", "message": str(exc)}, status_code=404
            )
        except ValueError as exc:
            return JSONResponse(
                {"type": "invalid_argument", "message": str(exc)}, status_code=400
            )
        except Exception as exc:
            logger.exception("Unhandled error in /rpc")
            return JSONResponse(
                {"type": type(exc).__name__, "message": str(exc)}, status_code=500
            )

    async def shutdown(request: Request) -> JSONResponse:
        body: Mapping[str, Any] = await request.json() if await request.body() else {}
        force = bool(body.get("force", False))
        active_ops = state.executor.store.active_op_count()
        active_leases = state.executor.store.active_lease_count()
        if not force and (active_ops > 0 or active_leases > 0):
            return JSONResponse(
                {
                    "error": "daemon_busy",
                    "message": (
                        f"Refusing shutdown with active_ops={active_ops} and "
                        f"active_leases={active_leases}. Pass force=true to override."
                    ),
                    "active_ops": active_ops,
                    "active_leases": active_leases,
                },
                status_code=409,
            )
        state.request_shutdown()
        return JSONResponse({"shutting_down": True, "force": force})

    async def _op_watcher_loop() -> None:
        while True:
            try:
                changed = await anyio.to_thread.run_sync(state.executor.poll_active_ops)
                if changed:
                    state.touch()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Op watcher iteration failed")
            await asyncio.sleep(state.config.poll_interval)

    async def _idle_exit_loop() -> None:
        check_interval = min(1.0, max(0.05, state.config.idle_timeout / 4.0))
        idle_since: float | None = None
        while True:
            await asyncio.sleep(check_interval)
            clients = state.connected_count()
            active_ops = state.executor.store.active_op_count()
            active_leases = state.executor.store.active_lease_count()
            if (
                clients == 0
                and state.in_flight_rpcs == 0
                and active_ops == 0
                and active_leases == 0
            ):
                now_mono = time.monotonic()
                if idle_since is None:
                    idle_since = max(state.last_activity_mono, now_mono - check_interval)
                else:
                    idle_since = max(idle_since, state.last_activity_mono)
                if now_mono - idle_since >= state.config.idle_timeout:
                    logger.info(
                        "Idle timeout %.2fs reached with 0 clients/ops/leases; exiting.",
                        state.config.idle_timeout,
                    )
                    state.request_shutdown()
                    return
            else:
                idle_since = None

    @asynccontextmanager
    async def lifespan(_app: Starlette) -> AsyncIterator[None]:
        async with contextlib.AsyncExitStack() as stack:
            if session_manager is not None:
                await stack.enter_async_context(session_manager.run())
            watcher_task = asyncio.create_task(_op_watcher_loop())
            idle_task = asyncio.create_task(_idle_exit_loop())
            try:
                yield
            finally:
                watcher_task.cancel()
                idle_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await watcher_task
                with contextlib.suppress(asyncio.CancelledError):
                    await idle_task

    routes: list[Route | Mount] = [
        Route("/health", endpoint=health, methods=["GET"]),
        Route("/clients/connect", endpoint=clients_connect, methods=["POST"]),
        Route("/clients/disconnect", endpoint=clients_disconnect, methods=["POST"]),
        Route("/rpc", endpoint=rpc, methods=["POST"]),
        Route("/shutdown", endpoint=shutdown, methods=["POST"]),
    ]
    if session_manager is not None:
        async def _mcp_asgi(scope: Scope, receive: Receive, send: Send) -> None:
            await session_manager.handle_request(scope, receive, send)

        routes.append(Mount("/mcp", app=_mcp_asgi))

    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(_BearerAuthMiddleware, token=state.token)
    return app


def _read_metadata_pid(metadata_path: Path) -> int | None:
    try:
        if not metadata_path.exists():
            return None
        existing = json.loads(metadata_path.read_text(encoding="utf-8"))
        return int(existing.get("pid", -1))
    except (OSError, ValueError, TypeError):
        return None


def _cleanup_daemon_files(config: McpConfig, bound: BoundSocket) -> None:
    def _do_cleanup() -> None:
        meta_pid = _read_metadata_pid(config.metadata_path)
        if bound.transport == "uds" and bound.uds_path and meta_pid in (None, os.getpid()):
            sock_path = Path(bound.uds_path)
            try:
                if bound.uds_inode is None or sock_path.stat().st_ino == bound.uds_inode:
                    sock_path.unlink(missing_ok=True)
            except OSError:
                pass
        if meta_pid == os.getpid():
            with contextlib.suppress(OSError):
                config.metadata_path.unlink(missing_ok=True)

    # Use non-blocking flock so daemon exit never deadlocks when ensure_daemon/stop_daemon
    # already holds daemon_lock while waiting for this PID to terminate.
    try:
        import fcntl

        with open(config.lock_path, "a+", encoding="utf-8") as handle:
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                _do_cleanup()
                return
            try:
                _do_cleanup()
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    except (ImportError, OSError):
        _do_cleanup()


def serve_daemon(
    config: McpConfig,
    *,
    http_bind: str | None = None,
    skip_lock: bool = False,
    client_factory: ClientFactory | None = None,
    version_override: str | None = None,
    git_hash_override: str | None = None,
) -> int:
    """Bind socket, publish 0600 `daemon.json`, and run the shared MCP daemon."""

    mcp_logger = logging.getLogger("opennebula_cli.mcp")
    if not any(isinstance(flt, _SecretRedactingFilter) for flt in mcp_logger.filters):
        mcp_logger.addFilter(_SecretRedactingFilter())

    config.ensure_dirs()
    store = McpStateStore(config.db_path, backups_dir=config.backups_dir)
    store.init()
    executor = McpToolExecutor(
        store,
        cache_ttl=config.cache_ttl,
        poll_interval=config.poll_interval,
        client_factory=client_factory,
    )
    token = secrets.token_hex(32)

    with contextlib.ExitStack() as lock_stack:
        if not skip_lock:
            lock_stack.enter_context(daemon_lock(config.lock_path))
        bound = bind_daemon_socket(config, http_bind=http_bind)
        state = DaemonState(
            config=config,
            executor=executor,
            token=token,
            transport=bound.transport,
            uds_path=bound.uds_path,
            url=bound.url,
            version=version_override or app_version(),
            git_hash_value=git_hash_override or git_hash(),
        )
        app = create_daemon_app(state, enable_streamable_http=http_bind is not None)
        uv_config = uvicorn.Config(
            app,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        server = uvicorn.Server(uv_config)
        state.should_exit_callback = lambda: setattr(server, "should_exit", True)
        atomic_write_private_json(config.metadata_path, state.metadata_payload())

    try:
        asyncio.run(server.serve(sockets=[bound.sock]))
    finally:
        with contextlib.suppress(OSError):
            bound.sock.close()
        _cleanup_daemon_files(config, bound)
    return 0
