"""Authenticated HTTPX clients (UDS primary + TCP fallback) for the shared daemon."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict

from opennebula_cli.mcp.config import SessionSelector


class DaemonMetadata(BaseModel):
    """Connection metadata written atomically to `daemon.json` (`0600`)."""

    model_config = ConfigDict(frozen=True)

    pid: int
    transport: str
    uds_path: str | None = None
    url: str | None = None
    token: str
    version: str
    git_hash: str
    started_at: float
    state_dir: str
    cache_dir: str

    @classmethod
    def from_file(cls, path: Path) -> DaemonMetadata:
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls.model_validate(data)


class DaemonRpcError(RuntimeError):
    """Structured error returned by the daemon `/rpc` or `/shutdown` endpoints."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int = 500,
        error_type: str = "daemon_error",
        detail: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.detail = detail or {}


def _build_sync_client(meta: DaemonMetadata, *, timeout: float) -> httpx.Client:
    headers = {"Authorization": f"Bearer {meta.token}"}
    if meta.transport == "uds":
        if not meta.uds_path:
            raise DaemonRpcError("Daemon metadata specifies transport='uds' without uds_path.")
        transport = httpx.HTTPTransport(uds=meta.uds_path)
        return httpx.Client(
            transport=transport,
            base_url="http://localhost",
            headers=headers,
            timeout=timeout,
        )
    if not meta.url:
        raise DaemonRpcError("Daemon metadata specifies transport='tcp' without url.")
    return httpx.Client(
        base_url=meta.url,
        headers=headers,
        timeout=timeout,
    )


def _build_async_client(meta: DaemonMetadata, *, timeout: float) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {meta.token}"}
    if meta.transport == "uds":
        if not meta.uds_path:
            raise DaemonRpcError("Daemon metadata specifies transport='uds' without uds_path.")
        transport = httpx.AsyncHTTPTransport(uds=meta.uds_path)
        return httpx.AsyncClient(
            transport=transport,
            base_url="http://localhost",
            headers=headers,
            timeout=timeout,
        )
    if not meta.url:
        raise DaemonRpcError("Daemon metadata specifies transport='tcp' without url.")
    return httpx.AsyncClient(
        base_url=meta.url,
        headers=headers,
        timeout=timeout,
    )


def _parse_response(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except Exception:
        payload = {"error": response.text or f"HTTP {response.status_code}"}
    if response.status_code >= 400:
        msg = str(payload.get("message") or payload.get("error") or f"HTTP {response.status_code}")
        err_type = str(payload.get("type") or "daemon_error")
        raise DaemonRpcError(
            msg,
            status_code=response.status_code,
            error_type=err_type,
            detail=payload if isinstance(payload, dict) else {},
        )
    return dict(payload) if isinstance(payload, dict) else {"result": payload}


class DaemonRpcClient:
    """Synchronous daemon RPC client."""

    def __init__(self, metadata: DaemonMetadata, *, timeout: float = 120.0) -> None:
        self.metadata = metadata
        self._client = _build_sync_client(metadata, timeout=timeout)

    def __enter__(self) -> DaemonRpcClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def health(self) -> dict[str, Any]:
        return _parse_response(self._client.get("/health"))

    def connect(self, client_id: str) -> dict[str, Any]:
        return _parse_response(
            self._client.post(
                "/clients/connect",
                json={"client_id": client_id, "pid": os.getpid()},
            )
        )

    def disconnect(self, client_id: str) -> dict[str, Any]:
        return _parse_response(
            self._client.post("/clients/disconnect", json={"client_id": client_id})
        )

    def list_tools(self) -> list[dict[str, Any]]:
        data = _parse_response(self._client.post("/rpc", json={"kind": "list_tools"}))
        return list(data.get("tools", []))

    def list_resources(self) -> list[dict[str, Any]]:
        data = _parse_response(self._client.post("/rpc", json={"kind": "list_resources"}))
        return list(data.get("resources", []))

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        session: SessionSelector | None = None,
    ) -> dict[str, Any]:
        data = _parse_response(
            self._client.post(
                "/rpc",
                json={
                    "kind": "tool",
                    "name": name,
                    "arguments": arguments or {},
                    "session": (session or SessionSelector()).model_dump(mode="json"),
                },
            )
        )
        return dict(data.get("result", {}))

    def read_resource(
        self,
        uri: str,
        *,
        session: SessionSelector | None = None,
    ) -> dict[str, Any]:
        data = _parse_response(
            self._client.post(
                "/rpc",
                json={
                    "kind": "resource",
                    "uri": uri,
                    "session": (session or SessionSelector()).model_dump(mode="json"),
                },
            )
        )
        return dict(data.get("result", {}))

    def shutdown(self, *, force: bool = False) -> dict[str, Any]:
        return _parse_response(
            self._client.post("/shutdown", json={"force": force})
        )


class AsyncDaemonRpcClient:
    """Asynchronous daemon RPC client used by the stdio MCP shim."""

    def __init__(self, metadata: DaemonMetadata, *, timeout: float = 120.0) -> None:
        self.metadata = metadata
        self._client = _build_async_client(metadata, timeout=timeout)

    async def __aenter__(self) -> AsyncDaemonRpcClient:
        return self

    async def __aexit__(self, *args: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def health(self) -> dict[str, Any]:
        return _parse_response(await self._client.get("/health"))

    async def connect(self, client_id: str) -> dict[str, Any]:
        return _parse_response(
            await self._client.post(
                "/clients/connect",
                json={"client_id": client_id, "pid": os.getpid()},
            )
        )

    async def disconnect(self, client_id: str) -> dict[str, Any]:
        return _parse_response(
            await self._client.post("/clients/disconnect", json={"client_id": client_id})
        )

    async def list_tools(self) -> list[dict[str, Any]]:
        data = _parse_response(await self._client.post("/rpc", json={"kind": "list_tools"}))
        return list(data.get("tools", []))

    async def list_resources(self) -> list[dict[str, Any]]:
        data = _parse_response(await self._client.post("/rpc", json={"kind": "list_resources"}))
        return list(data.get("resources", []))

    async def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        session: SessionSelector | None = None,
    ) -> dict[str, Any]:
        data = _parse_response(
            await self._client.post(
                "/rpc",
                json={
                    "kind": "tool",
                    "name": name,
                    "arguments": arguments or {},
                    "session": (session or SessionSelector()).model_dump(mode="json"),
                },
            )
        )
        return dict(data.get("result", {}))

    async def read_resource(
        self,
        uri: str,
        *,
        session: SessionSelector | None = None,
    ) -> dict[str, Any]:
        data = _parse_response(
            await self._client.post(
                "/rpc",
                json={
                    "kind": "resource",
                    "uri": uri,
                    "session": (session or SessionSelector()).model_dump(mode="json"),
                },
            )
        )
        return dict(data.get("result", {}))

    async def shutdown(self, *, force: bool = False) -> dict[str, Any]:
        return _parse_response(
            await self._client.post("/shutdown", json={"force": force})
        )
