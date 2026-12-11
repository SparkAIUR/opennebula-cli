"""Optional MCP server and shared local daemon for opennebula-cli.

This package intentionally avoids importing optional ``[mcp]`` dependencies
(``mcp``, ``httpx``, ``uvicorn``, ``starlette``) at import time so base
``opennebula_cli`` CLI and SDK usage remains completely isolated.
"""

from __future__ import annotations

__all__: list[str] = []
