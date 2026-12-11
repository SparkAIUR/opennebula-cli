"""Datastore service."""

from __future__ import annotations

import builtins
from typing import Any

from opennebula_cli.sdk.models.common import ensure_list, normalize_mapping, object_get
from opennebula_cli.sdk.models.datastore import Datastore
from opennebula_cli.services.official import run_official_command
from opennebula_cli.transports.base import OpenNebulaTransport


class DatastoreService:
    """Typed OpenNebula datastore operations.

    Example:
        >>> service = DatastoreService(transport)
        >>> service.show(3)
        Datastore(id=3, name='default', ...)
    """

    def __init__(self, transport: OpenNebulaTransport) -> None:
        self._transport = transport

    def list(self) -> list[Datastore]:
        raw = self._transport.call("one.datastorepool.info")
        items = ensure_list(object_get(raw, "DATASTORE"))
        return [Datastore.from_raw(item) for item in items]

    def list_full(self) -> builtins.list[dict[str, Any]]:
        """Return normalized raw datastore pool entries without dropping OpenNebula fields."""

        raw = self._transport.call("one.datastorepool.info")
        items = ensure_list(object_get(raw, "DATASTORE"))
        return [normalize_mapping(item) for item in items]

    def show(self, datastore_id: int) -> Datastore:
        raw = self._transport.call("one.datastore.info", datastore_id)
        return Datastore.from_raw(raw)

    def show_full(self, datastore_id: int) -> dict[str, Any]:
        return normalize_mapping(self._transport.call("one.datastore.info", datastore_id))

    def run_official(self, verb: str, argv: builtins.list[str]) -> object:
        """Run a captured official datastore command not yet modeled by a typed method."""

        return run_official_command(self._transport, "datastore", verb, argv)
