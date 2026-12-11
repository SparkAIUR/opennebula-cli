"""18 hybrid MCP tools, 4 MCP resources, read cache, and async op watcher."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from opennebula_cli.cli.runtime import resolve_pool_filter_flag, resolve_vm_list_state
from opennebula_cli.config.loader import resolve_runtime_config
from opennebula_cli.mcp.catalog_bridge import (
    catalog_search,
    extract_target_ids,
    get_catalog_entry,
    run_catalog_command,
)
from opennebula_cli.mcp.config import SessionSelector
from opennebula_cli.mcp.orca_notify import NotifyTarget, OrcaNotifier
from opennebula_cli.mcp.store import (
    LeaseConflictError,
    LeaseRecord,
    McpStateStore,
    OpRecord,
    canonical_hash,
    redact_secrets,
)
from opennebula_cli.renderers.selection import transform_output
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import ApiError, OpenNebulaError, PolicyError
from opennebula_cli.sdk.models.common import normalize_mapping, normalize_value
from opennebula_cli.sdk.models.vm import Vm
from opennebula_cli.services.flow_template import OneFlowTemplateService
from opennebula_cli.services.official import HOST_STATUS, parse_id_list
from opennebula_cli.services.template_patch import render_one_template
from opennebula_cli.waiters.vm import (
    is_migrated,
    is_powered_off,
    is_resize_settled,
    is_running,
    is_stopped,
    is_suspended,
    is_terminated,
    is_undeployed,
    vm_failure_reason,
)

ClientFactory = Callable[[SessionSelector], tuple[OneClient, str]]

_POOL_FAMILIES = frozenset(
    {
        "vm",
        "host",
        "image",
        "template",
        "vnet",
        "datastore",
        "cluster",
        "user",
        "group",
        "acl",
        "vdc",
        "vrouter",
        "vmgroup",
        "vntemplate",
        "marketapp",
        "flow",
        "flow-template",
        "form",
        "provider",
        "provider-template",
        "provision",
        "provision-template",
    }
)

_SHOW_FAMILIES = frozenset(
    _POOL_FAMILIES
    - {"acl"}
)

_VM_LIFECYCLE_ACTIONS = frozenset(
    {
        "poweroff",
        "poweroff-hard",
        "resume",
        "reboot",
        "reboot-hard",
        "suspend",
        "undeploy",
        "undeploy-hard",
        "terminate",
        "terminate-hard",
        "stop",
    }
)


@dataclass(slots=True, frozen=True)
class ToolSpec:
    """Metadata and JSON schema for a single MCP tool."""

    name: str
    description: str
    input_schema: dict[str, Any]
    read_only: bool
    destructive: bool = False
    idempotent: bool = False


@dataclass(slots=True, frozen=True)
class ResourceSpec:
    """Metadata for a single MCP resource."""

    uri: str
    name: str
    description: str
    mime_type: str = "application/json"


TOOL_SPECS: tuple[ToolSpec, ...] = (
    # --- Reads (3) ---
    ToolSpec(
        name="resource_list",
        description=(
            "List OpenNebula resources for a family (vm, host, image, template, vnet, "
            "datastore, cluster, user, group, acl, etc.) with optional pool scoping, "
            "filtering, field selection, sorting, and lossless full output."
        ),
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "family": {
                    "type": "string",
                    "description": "Resource family (e.g. vm, host, template).",
                },
                "scope": {"type": "string", "enum": ["all", "group", "mine", "user-group"]},
                "filter_flag": {"type": "integer"},
                "user_id": {"type": "integer"},
                "start_id": {"type": "integer", "default": -1},
                "end_id": {"type": "integer", "default": -1},
                "state": {"type": "string"},
                "include_done": {"type": "boolean", "default": False},
                "filter": {
                    "type": "string",
                    "description": "Optional path=value filter expression.",
                },
                "select": {
                    "type": "string",
                    "description": "Comma-separated field paths to return.",
                },
                "sort": {
                    "type": "string",
                    "description": "Field path to sort list items by.",
                },
                "full": {"type": "boolean", "default": False},
                "official_schema": {"type": "boolean", "default": False},
            },
            "required": ["family"],
        },
    ),
    ToolSpec(
        name="resource_show",
        description="Show a single OpenNebula resource by family and ID.",
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "family": {"type": "string"},
                "resource_id": {"type": ["integer", "string"]},
                "full": {"type": "boolean", "default": False},
                "official_schema": {"type": "boolean", "default": False},
            },
            "required": ["family", "resource_id"],
        },
    ),
    ToolSpec(
        name="fleet_capacity",
        description=(
            "Summarize CPU, memory, and VM running counts across hosts (optionally filtered by "
            "cluster_id), converting OpenNebula HOST_SHARE units to cores and MiB."
        ),
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "cluster_id": {"type": "integer"},
            },
        },
    ),
    # --- Leases & Snapshots (5) ---
    ToolSpec(
        name="lease_acquire",
        description=(
            "Acquire an exclusive short-lived lease for a resource key (e.g. vm:574, host:7, "
            "template:24) in the SQLite WAL store. Fails with conflict details if already held."
        ),
        read_only=False,
        input_schema={
            "type": "object",
            "properties": {
                "resource_key": {"type": "string"},
                "owner": {"type": "string"},
                "reason": {"type": "string", "default": ""},
                "ttl_seconds": {"type": "number", "default": 300.0},
            },
            "required": ["resource_key", "owner"],
        },
    ),
    ToolSpec(
        name="lease_release",
        description="Release an active resource lease by lease_id.",
        read_only=False,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["lease_id"],
        },
    ),
    ToolSpec(
        name="lease_list",
        description="List active (or all) resource leases in the SQLite WAL store.",
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "include_inactive": {"type": "boolean", "default": False},
                "resource_key": {"type": "string"},
            },
        },
    ),
    ToolSpec(
        name="snapshot_list",
        description="List pre-mutation XML/JSON configuration snapshots stored locally.",
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "resource_type": {"type": "string"},
                "resource_id": {"type": "integer"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    ),
    ToolSpec(
        name="snapshot_show",
        description=(
            "Inspect a stored pre-mutation snapshot including its payload and SHA-256 hash."
        ),
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "snapshot_id": {"type": "string"},
            },
            "required": ["snapshot_id"],
        },
    ),
    # --- Guarded Mutations & Async Lifecycle (6) ---
    ToolSpec(
        name="vm_lifecycle",
        description=(
            "Run a guarded VM lifecycle action (poweroff, poweroff-hard, resume, reboot, "
            "reboot-hard, suspend, undeploy, terminate, stop) on one or more VM IDs, with "
            "optional blocking wait or async op tracking + Orca notification."
        ),
        read_only=False,
        destructive=True,
        input_schema={
            "type": "object",
            "properties": {
                "vm_ids": {
                    "oneOf": [
                        {"type": "integer"},
                        {"type": "string"},
                        {"type": "array", "items": {"type": "integer"}},
                    ]
                },
                "action": {
                    "type": "string",
                    "enum": sorted(_VM_LIFECYCLE_ACTIONS),
                },
                "wait": {"type": "boolean", "default": False},
                "async_op": {"type": "boolean", "default": False},
                "timeout": {"type": "number", "default": 300.0},
                "notify": {"type": ["object", "string", "null"]},
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["vm_ids", "action"],
        },
    ),
    ToolSpec(
        name="vm_migrate",
        description=(
            "Migrate a VM to target host_id with optional capacity verification, mode "
            "(cold/live/poff/poff-hard), wait, or async op tracking."
        ),
        read_only=False,
        input_schema={
            "type": "object",
            "properties": {
                "vm_id": {"type": "integer"},
                "host_id": {"type": "integer"},
                "datastore_id": {"type": "integer", "default": -1},
                "mode": {
                    "type": "string",
                    "enum": ["cold", "live", "poff", "poff-hard"],
                    "default": "cold",
                },
                "enforce": {"type": "boolean", "default": False},
                "check_capacity": {"type": "boolean", "default": True},
                "wait": {"type": "boolean", "default": False},
                "async_op": {"type": "boolean", "default": False},
                "timeout": {"type": "number", "default": 300.0},
                "notify": {"type": ["object", "string", "null"]},
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["vm_id", "host_id"],
        },
    ),
    ToolSpec(
        name="vm_resize",
        description=(
            "Resize a VM's CPU, vCPU, or memory (in MiB), with optional capacity enforcement, "
            "wait, or async op tracking."
        ),
        read_only=False,
        input_schema={
            "type": "object",
            "properties": {
                "vm_id": {"type": "integer"},
                "cpu": {"type": "number"},
                "vcpu": {"type": "integer"},
                "memory": {"type": "integer"},
                "enforce": {"type": "boolean", "default": False},
                "wait": {"type": "boolean", "default": False},
                "async_op": {"type": "boolean", "default": False},
                "timeout": {"type": "number", "default": 300.0},
                "notify": {"type": ["object", "string", "null"]},
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["vm_id"],
        },
    ),
    ToolSpec(
        name="vm_updateconf",
        description=(
            "Safely preview or update VM configuration (OS, FEATURES, INPUT, GRAPHICS, VIDEO, "
            "RAW, CPU_MODEL, CONTEXT, BACKUP_CONFIG) with wipe guard, pre-mutation snapshot, "
            "and optimistic expected_hash verification."
        ),
        read_only=False,
        input_schema={
            "type": "object",
            "properties": {
                "vm_id": {"type": "integer"},
                "set": {"type": ["object", "array"]},
                "patch_text": {"type": "string"},
                "mode": {
                    "type": "string",
                    "enum": ["merge", "patch", "append", "replace"],
                    "default": "merge",
                },
                "dry_run": {"type": "boolean", "default": False},
                "expected_hash": {"type": "string"},
                "wait": {"type": "boolean", "default": False},
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["vm_id"],
        },
    ),
    ToolSpec(
        name="template_update",
        description=(
            "Safely preview or update a VM template with client-side vector merging, "
            "pre-mutation snapshot, and optimistic expected_hash verification."
        ),
        read_only=False,
        input_schema={
            "type": "object",
            "properties": {
                "template_id": {"type": "integer"},
                "set": {"type": ["object", "array"]},
                "patch_text": {"type": "string"},
                "mode": {
                    "type": "string",
                    "enum": ["merge", "patch", "append", "replace"],
                    "default": "patch",
                },
                "dry_run": {"type": "boolean", "default": False},
                "expected_hash": {"type": "string"},
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["template_id"],
        },
    ),
    ToolSpec(
        name="host_maintenance",
        description=(
            "Perform host maintenance actions (enable, disable, or flush) under lease guard."
        ),
        read_only=False,
        destructive=True,
        input_schema={
            "type": "object",
            "properties": {
                "host_id": {"type": "integer"},
                "action": {"type": "string", "enum": ["enable", "disable", "flush"]},
                "delete_recreate": {"type": "boolean", "default": False},
                "lease_id": {"type": "string"},
                "owner": {"type": "string"},
            },
            "required": ["host_id", "action"],
        },
    ),
    # --- Async Op Tracking (2) ---
    ToolSpec(
        name="op_status",
        description="Inspect one async operation by op_id, or list recent/active operations.",
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "op_id": {"type": "string"},
                "status": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
            },
        },
    ),
    ToolSpec(
        name="op_wait",
        description="Block until an async operation reaches a terminal state or times out.",
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "op_id": {"type": "string"},
                "timeout": {"type": "number", "default": 300.0},
            },
            "required": ["op_id"],
        },
    ),
    # --- Catalog Escape Hatch (2) ---
    ToolSpec(
        name="catalog_search",
        description=(
            "Search the shipped OpenNebula command catalog across all families and return "
            "signatures, options, and whether each command is read-only or mutating."
        ),
        read_only=True,
        idempotent=True,
        input_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "family": {"type": "string"},
                "limit": {"type": "integer", "default": 25},
            },
            "required": ["query"],
        },
    ),
    ToolSpec(
        name="catalog_run",
        description=(
            "Execute any cataloged OpenNebula command in-process against the caller's "
            "OneClient (PolicyTransport honored). Mutating commands targeting resource IDs "
            "require a valid lease_id or auto_lease=True."
        ),
        read_only=False,
        input_schema={
            "type": "object",
            "properties": {
                "family": {"type": "string"},
                "verb": {"type": "string"},
                "args": {"type": "array", "items": {"type": "string"}, "default": []},
                "lease_id": {"type": "string"},
                "auto_lease": {"type": "boolean", "default": True},
                "dry_run": {"type": "boolean", "default": False},
                "owner": {"type": "string"},
            },
            "required": ["family", "verb"],
        },
    ),
)

RESOURCE_SPECS: tuple[ResourceSpec, ...] = (
    ResourceSpec(
        uri="one://hosts",
        name="OpenNebula Hosts",
        description="Live OpenNebula host pool summary.",
    ),
    ResourceSpec(
        uri="one://vms",
        name="OpenNebula VMs",
        description="Live OpenNebula VM pool summary.",
    ),
    ResourceSpec(
        uri="one://leases",
        name="Active MCP Resource Leases",
        description="Currently active resource leases in the local SQLite WAL store.",
    ),
    ResourceSpec(
        uri="one://ops",
        name="MCP Async Operations",
        description="Recent and active async lifecycle operations tracked by the daemon.",
    ),
)

assert len(TOOL_SPECS) == 18
assert len(RESOURCE_SPECS) == 4


class ReadCache:
    """Short-TTL thread-safe read cache keyed by caller scope, family, and query."""

    def __init__(self, ttl_seconds: float = 10.0) -> None:
        self._ttl = max(0.0, float(ttl_seconds))
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, str, str], tuple[float, Any]] = {}

    def get(self, scope_key: str, family: str, query_key: str) -> tuple[bool, Any]:
        if self._ttl <= 0:
            return (False, None)
        now = time.monotonic()
        full_key = (scope_key, family, query_key)
        with self._lock:
            item = self._entries.get(full_key)
            if item is None:
                return (False, None)
            expires_at, value = item
            if expires_at <= now:
                self._entries.pop(full_key, None)
                return (False, None)
            return (True, value)

    def set(self, scope_key: str, family: str, query_key: str, value: Any) -> None:
        if self._ttl <= 0:
            return
        expires_at = time.monotonic() + self._ttl
        with self._lock:
            self._entries[(scope_key, family, query_key)] = (expires_at, value)

    def invalidate(
        self, *, family: str | None = None, resource_id: int | str | None = None
    ) -> int:
        with self._lock:
            if family is None:
                count = len(self._entries)
                self._entries.clear()
                return count
            fam = family.strip().lower()
            to_delete: list[tuple[str, str, str]] = []
            for key in self._entries:
                _, entry_family, query_key = key
                if entry_family != fam:
                    continue
                if resource_id is None:
                    to_delete.append(key)
                    continue
                if query_key.startswith("list:") or query_key.startswith(f"show:{resource_id}:"):
                    to_delete.append(key)
            for key in to_delete:
                self._entries.pop(key, None)
            return len(to_delete)


def default_client_factory(selector: SessionSelector) -> tuple[OneClient, str]:
    """Resolve an isolated OneClient and scope key for one caller session."""

    cfg_path = Path(selector.config_path).expanduser() if selector.config_path else None
    resolved = resolve_runtime_config(
        profile_name=selector.profile,
        context_name=selector.context,
        require_context=selector.require_context,
        endpoint=selector.endpoint,
        auth=selector.auth,
        user=None,
        password=None,
        output="json",
        no_pager=True,
        timeout=None,
        no_verify=False,
        cert_dir=None,
        verbose=0,
        debug=False,
        config_path=cfg_path,
        bind_required_context=selector.require_context is not None,
    )
    client = OneClient.from_config(resolved, backend=selector.backend or "auto")
    scope_key = "|".join(
        [
            resolved.connection.endpoint,
            resolved.auth.username,
            resolved.mutation_policy,
            resolved.context_name or "",
            resolved.profile or "",
            selector.backend or "auto",
        ]
    )
    return client, scope_key


def _parse_vm_ids_arg(raw: object) -> list[int]:
    if isinstance(raw, int) and not isinstance(raw, bool):
        return [raw]
    if isinstance(raw, str):
        ids = parse_id_list(raw)
        if not ids:
            raise ApiError("Provide at least one VM ID.")
        return ids
    if isinstance(raw, Sequence) and not isinstance(raw, (bytes, bytearray)):
        ids = [int(item) for item in raw]
        if not ids:
            raise ApiError("Provide at least one VM ID.")
        return ids
    raise ApiError("vm_ids must be an integer, range string (e.g. '1,2..4'), or list of ints.")


def _normalize_set_expressions(raw_set: object) -> list[str]:
    if raw_set is None:
        return []
    if isinstance(raw_set, Mapping):
        return [f"{key}={value}" for key, value in raw_set.items()]
    if isinstance(raw_set, Sequence) and not isinstance(raw_set, (str, bytes, bytearray)):
        return [str(item) for item in raw_set]
    raise ApiError("'set' must be a mapping (KEY -> VALUE) or list of KEY=VALUE strings.")


def _op_predicate(op: OpRecord) -> Callable[[Vm], bool]:
    kind = op.kind
    action = op.action.lower()
    if kind == "vm_migrate":
        expected_state = (
            "POWEROFF"
            if action in {"migrate-poff", "migrate-poff-hard"}
            else ("ACTIVE" if action == "migrate-live" else None)
        )
        return lambda vm: is_migrated(
            vm, target_host_id=op.target_host_id, expected_state=expected_state
        )
    if kind == "vm_resize":
        return is_resize_settled
    if action in {"poweroff", "poweroff-hard"}:
        return is_powered_off
    if action == "resume":
        return is_running
    if action in {"reboot", "reboot-hard"}:
        return is_running
    if action in {"undeploy", "undeploy-hard"}:
        return is_undeployed
    if action in {"terminate", "terminate-hard"}:
        return is_terminated
    if action == "suspend":
        return is_suspended
    if action == "stop":
        return is_stopped
    return is_running


def _op_failure_reason(op: OpRecord, vm: Vm) -> str | None:
    if op.action.lower() in {"terminate", "terminate-hard"}:
        return vm_failure_reason(vm, allow_done=True)
    if op.action.lower() in {"reboot", "reboot-hard"}:
        return vm_failure_reason(vm, reject_poweroff=True)
    return vm_failure_reason(vm)


class McpToolExecutor:
    """Executes the 18 MCP tools and 4 resources with per-session isolation."""

    def __init__(
        self,
        store: McpStateStore,
        *,
        cache_ttl: float = 10.0,
        poll_interval: float = 2.0,
        client_factory: ClientFactory | None = None,
        notifier: OrcaNotifier | None = None,
    ) -> None:
        self.store = store
        self.store.init()
        self.cache = ReadCache(ttl_seconds=cache_ttl)
        self.poll_interval = max(0.05, float(poll_interval))
        self._client_factory: ClientFactory = client_factory or default_client_factory
        self._notifier = notifier or OrcaNotifier()
        self._op_sessions: dict[str, SessionSelector] = {}
        self._op_lock = threading.Lock()
        self._poll_lock = threading.Lock()

    def _resolve_client(
        self, session: SessionSelector | None
    ) -> tuple[OneClient, str, SessionSelector]:
        sel = session or SessionSelector()
        client, scope_key = self._client_factory(sel)
        return client, scope_key, sel

    @staticmethod
    def _require_mutation_allowed(client: OneClient, action: str) -> None:
        if client.config.mutation_policy == "deny":
            raise PolicyError(
                f"Context '{client.config.context_name or '<none>'}' denies "
                f"mutating operation '{action}'.",
                context=client.config.context_name,
            )

    @staticmethod
    def _service_for_family(client: OneClient, family: str) -> Any:
        if family == "flow-template":
            return OneFlowTemplateService(client.config)
        return getattr(client, family.replace("-", "_"))

    def _owner_name(self, session: SessionSelector, explicit_owner: str | None) -> str:
        if explicit_owner and explicit_owner.strip():
            return explicit_owner.strip()
        if session.session_id and session.session_id.strip():
            return f"session:{session.session_id.strip()}"
        if session.context:
            return f"context:{session.context}"
        if session.profile:
            return f"profile:{session.profile}"
        return "mcp-auto"

    def _acquire_or_validate_lease(
        self,
        *,
        resource_key: str,
        owner: str,
        reason: str,
        lease_id: str | None,
        ttl_seconds: float = 300.0,
    ) -> tuple[LeaseRecord, bool]:
        """Validate caller lease_id or acquire a temporary exclusive lease."""

        if lease_id is not None and lease_id.strip():
            record = self.store.validate_lease(lease_id.strip(), resource_key=resource_key)
            return (record, False)
        record = self.store.acquire_lease(
            resource_key=resource_key,
            owner=owner,
            reason=reason,
            ttl_seconds=ttl_seconds,
        )
        return (record, True)

    def list_tools(self) -> list[dict[str, Any]]:
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "input_schema": spec.input_schema,
                "read_only": spec.read_only,
                "destructive": spec.destructive,
                "idempotent": spec.idempotent,
            }
            for spec in TOOL_SPECS
        ]

    def list_resources(self) -> list[dict[str, Any]]:
        return [
            {
                "uri": spec.uri,
                "name": spec.name,
                "description": spec.description,
                "mime_type": spec.mime_type,
            }
            for spec in RESOURCE_SPECS
        ]

    def call_tool(
        self,
        name: str,
        arguments: Mapping[str, Any] | None = None,
        *,
        session: SessionSelector | None = None,
    ) -> dict[str, Any]:
        """Dispatch a named MCP tool with audit logging."""

        args = dict(arguments or {})
        sel = session or SessionSelector()
        status = "succeeded"
        resource_label: str | None = None
        action_label: str | None = name
        summary = f"tool={name}"
        try:
            if name == "resource_list":
                resource_label = str(args.get("family", ""))
                action_label = "list"
                res = self._tool_resource_list(args, sel)
            elif name == "resource_show":
                resource_label = f"{args.get('family')}:{args.get('resource_id')}"
                action_label = "show"
                res = self._tool_resource_show(args, sel)
            elif name == "fleet_capacity":
                resource_label = "host"
                action_label = "fleet_capacity"
                res = self._tool_fleet_capacity(args, sel)
            elif name == "lease_acquire":
                resource_label = str(args.get("resource_key", ""))
                action_label = "lease_acquire"
                res = self._tool_lease_acquire(args, sel)
            elif name == "lease_release":
                resource_label = str(args.get("lease_id", ""))
                action_label = "lease_release"
                res = self._tool_lease_release(args)
            elif name == "lease_list":
                resource_label = "lease"
                action_label = "lease_list"
                res = self._tool_lease_list(args)
            elif name == "snapshot_list":
                resource_label = str(args.get("resource_type") or "snapshot")
                action_label = "snapshot_list"
                res = self._tool_snapshot_list(args)
            elif name == "snapshot_show":
                resource_label = str(args.get("snapshot_id", ""))
                action_label = "snapshot_show"
                res = self._tool_snapshot_show(args)
            elif name == "vm_lifecycle":
                resource_label = f"vm:{args.get('vm_ids')}"
                action_label = str(args.get("action", "lifecycle"))
                res = self._tool_vm_lifecycle(args, sel)
            elif name == "vm_migrate":
                resource_label = f"vm:{args.get('vm_id')}"
                action_label = f"migrate->host:{args.get('host_id')}"
                res = self._tool_vm_migrate(args, sel)
            elif name == "vm_resize":
                resource_label = f"vm:{args.get('vm_id')}"
                action_label = "resize"
                res = self._tool_vm_resize(args, sel)
            elif name == "vm_updateconf":
                resource_label = f"vm:{args.get('vm_id')}"
                action_label = "updateconf"
                res = self._tool_vm_updateconf(args, sel)
            elif name == "template_update":
                resource_label = f"template:{args.get('template_id')}"
                action_label = "update"
                res = self._tool_template_update(args, sel)
            elif name == "host_maintenance":
                resource_label = f"host:{args.get('host_id')}"
                action_label = str(args.get("action", "maintenance"))
                res = self._tool_host_maintenance(args, sel)
            elif name == "op_status":
                resource_label = str(args.get("op_id") or "ops")
                action_label = "op_status"
                res = self._tool_op_status(args)
            elif name == "op_wait":
                resource_label = str(args.get("op_id", ""))
                action_label = "op_wait"
                res = self._tool_op_wait(args)
            elif name == "catalog_search":
                resource_label = str(args.get("family") or "catalog")
                action_label = "catalog_search"
                res = self._tool_catalog_search(args)
            elif name == "catalog_run":
                resource_label = f"{args.get('family')}:{args.get('verb')}"
                action_label = str(args.get("verb", "catalog_run"))
                res = self._tool_catalog_run(args, sel)
            else:
                raise ApiError(f"Unknown MCP tool '{name}'.")
            summary = f"{name} ({resource_label or '-'}) ok"
            return res
        except Exception as exc:
            status = "failed"
            summary = f"{name} ({resource_label or '-'}) failed: {type(exc).__name__}: {exc}"
            raise
        finally:
            self.store.record_audit(
                session_id=sel.session_id,
                context=sel.context,
                profile=sel.profile,
                tool=name,
                resource=resource_label,
                action=action_label,
                status=status,
                summary=summary,
            )

    def read_resource(
        self,
        uri: str,
        *,
        session: SessionSelector | None = None,
    ) -> dict[str, Any]:
        """Read one of the 4 MCP resources (`one://hosts`, `one://vms`, `one://leases`, `one://ops`)."""

        sel = session or SessionSelector()
        if uri == "one://hosts":
            return self._tool_resource_list({"family": "host"}, sel)
        if uri == "one://vms":
            return self._tool_resource_list({"family": "vm"}, sel)
        if uri == "one://leases":
            return self._tool_lease_list({})
        if uri == "one://ops":
            return self._tool_op_status({})
        raise ApiError(f"Unknown MCP resource URI '{uri}'.")

    # ------------------------------------------------------------------
    # Reads (3)
    # ------------------------------------------------------------------

    def _tool_resource_list(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        family = str(args.get("family", "")).strip().lower()
        if family not in _POOL_FAMILIES:
            raise ApiError(
                f"Unsupported resource family '{family}' for resource_list. "
                f"Try catalog_search/catalog_run for other families."
            )
        client, scope_key, _ = self._resolve_client(sel)
        full = bool(args.get("full", False) or args.get("official_schema", False))
        scope = args.get("scope")
        filter_flag = args.get("filter_flag")
        user_id = args.get("user_id")
        start_id = int(args.get("start_id", -1))
        end_id = int(args.get("end_id", -1))
        state_arg = args.get("state")
        include_done = bool(args.get("include_done", False))

        resolved_filter = resolve_pool_filter_flag(
            str(scope) if scope is not None else None,
            int(filter_flag) if filter_flag is not None else None,
            int(user_id) if user_id is not None else None,
        )
        resolved_state = (
            resolve_vm_list_state(
                str(state_arg) if state_arg is not None else None,
                include_done,
            )
            if family == "vm"
            else -1
        )
        cache_key = (
            f"list:full={full}:ff={resolved_filter}:s={start_id}:e={end_id}:st={resolved_state}"
        )
        hit, cached = self.cache.get(scope_key, family, cache_key)
        if hit:
            items = cached
        else:
            service = self._service_for_family(client, family)
            if family == "vm":
                raw_items = (
                    service.list_full(
                        filter_flag=resolved_filter,
                        start_id=start_id,
                        end_id=end_id,
                        state=resolved_state,
                    )
                    if full
                    else service.list(
                        filter_flag=resolved_filter,
                        start_id=start_id,
                        end_id=end_id,
                        state=resolved_state,
                    )
                )
            elif family in {"image", "template", "vnet"}:
                raw_items = (
                    service.list_full(
                        filter_flag=resolved_filter,
                        start_id=start_id,
                        end_id=end_id,
                    )
                    if full
                    else service.list(
                        filter_flag=resolved_filter,
                        start_id=start_id,
                        end_id=end_id,
                    )
                )
            elif hasattr(service, "list"):
                raw_items = (
                    service.list_full()
                    if full and hasattr(service, "list_full")
                    else service.list()
                )
            elif hasattr(service, "run_official"):
                raw_items = service.run_official("list", [])
            else:
                raise ApiError(f"Resource family '{family}' does not support listing.")
            items = normalize_value(raw_items)
            self.cache.set(scope_key, family, cache_key, items)

        transformed = transform_output(
            items,
            value_path=None,
            select_fields=str(args["select"]) if args.get("select") else None,
            filter_expression=str(args["filter"]) if args.get("filter") else None,
            sort_field=str(args["sort"]) if args.get("sort") else None,
        )
        return {
            "family": family,
            "count": len(transformed) if isinstance(transformed, list) else 1,
            "cached": hit,
            "items": transformed,
        }

    def _tool_resource_show(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        family = str(args.get("family", "")).strip().lower()
        if family not in _SHOW_FAMILIES:
            raise ApiError(f"Unsupported resource family '{family}' for resource_show.")
        raw_id = args.get("resource_id")
        if raw_id is None:
            raise ApiError("resource_id is required.")
        resource_id: int | str
        if family == "form":
            resource_id = str(raw_id)
        else:
            resource_id = int(raw_id)

        full = bool(args.get("full", False) or args.get("official_schema", False))
        client, scope_key, _ = self._resolve_client(sel)
        cache_key = f"show:{resource_id}:full={full}"
        hit, cached = self.cache.get(scope_key, family, cache_key)
        if hit:
            item = cached
        else:
            service = self._service_for_family(client, family)
            if hasattr(service, "show"):
                raw_item = (
                    service.show_full(resource_id)
                    if full and hasattr(service, "show_full")
                    else service.show(resource_id)
                )
            elif hasattr(service, "run_official"):
                raw_item = service.run_official("show", [str(resource_id)])
            else:
                raise ApiError(f"Resource family '{family}' does not support show.")
            item = normalize_value(raw_item)
            self.cache.set(scope_key, family, cache_key, item)

        return {
            "family": family,
            "resource_id": resource_id,
            "cached": hit,
            "item": item,
        }

    def _tool_fleet_capacity(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        cluster_id_raw = args.get("cluster_id")
        cluster_id = int(cluster_id_raw) if cluster_id_raw is not None else None
        client, scope_key, _ = self._resolve_client(sel)
        cache_key = "list:full=True:fleet"
        hit, cached = self.cache.get(scope_key, "host", cache_key)
        if hit:
            hosts = cached
        else:
            hosts = client.host.list_full()
            self.cache.set(scope_key, "host", cache_key, hosts)

        rows: list[dict[str, Any]] = []
        total_cpu_cores = 0.0
        used_cpu_cores = 0.0
        total_mem_mib = 0.0
        used_mem_mib = 0.0
        total_running_vms = 0
        monitored_hosts = 0

        for host in hosts:
            hid = int(host.get("ID", 0))
            h_cluster_id_raw = host.get("CLUSTER_ID")
            h_cluster_id = int(h_cluster_id_raw) if h_cluster_id_raw not in (None, "") else None
            if cluster_id is not None and h_cluster_id != cluster_id:
                continue
            state_id_raw = host.get("STATE")
            state_id = int(state_id_raw) if state_id_raw not in (None, "") else None
            if state_id == 2:
                monitored_hosts += 1
            share = host.get("HOST_SHARE") or {}
            max_cpu_hundredths = float(share.get("MAX_CPU") or share.get("TOTAL_CPU") or 0)
            used_cpu_hundredths = float(share.get("CPU_USAGE") or 0)
            max_mem_kib = float(share.get("MAX_MEM") or share.get("TOTAL_MEM") or 0)
            used_mem_kib = float(share.get("MEM_USAGE") or 0)
            running_vms = int(share.get("RUNNING_VMS") or 0)

            h_total_cpu = round(max_cpu_hundredths / 100.0, 2)
            h_used_cpu = round(used_cpu_hundredths / 100.0, 2)
            h_free_cpu = round(max(0.0, max_cpu_hundredths - used_cpu_hundredths) / 100.0, 2)
            h_total_mem = round(max_mem_kib / 1024.0, 2)
            h_used_mem = round(used_mem_kib / 1024.0, 2)
            h_free_mem = round(max(0.0, max_mem_kib - used_mem_kib) / 1024.0, 2)

            total_cpu_cores += h_total_cpu
            used_cpu_cores += h_used_cpu
            total_mem_mib += h_total_mem
            used_mem_mib += h_used_mem
            total_running_vms += running_vms

            rows.append(
                {
                    "id": hid,
                    "name": str(host.get("NAME", "")),
                    "cluster_id": h_cluster_id,
                    "cluster": host.get("CLUSTER"),
                    "state_id": state_id,
                    "running_vms": running_vms,
                    "total_cpu_cores": h_total_cpu,
                    "used_cpu_cores": h_used_cpu,
                    "free_cpu_cores": h_free_cpu,
                    "total_mem_mib": h_total_mem,
                    "used_mem_mib": h_used_mem,
                    "free_mem_mib": h_free_mem,
                }
            )

        return {
            "cluster_id": cluster_id,
            "host_count": len(rows),
            "monitored_hosts": monitored_hosts,
            "running_vms": total_running_vms,
            "total_cpu_cores": round(total_cpu_cores, 2),
            "used_cpu_cores": round(used_cpu_cores, 2),
            "free_cpu_cores": round(max(0.0, total_cpu_cores - used_cpu_cores), 2),
            "total_mem_mib": round(total_mem_mib, 2),
            "used_mem_mib": round(used_mem_mib, 2),
            "free_mem_mib": round(max(0.0, total_mem_mib - used_mem_mib), 2),
            "hosts": rows,
        }

    # ------------------------------------------------------------------
    # Leases & Snapshots (5)
    # ------------------------------------------------------------------

    def _tool_lease_acquire(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        resource_key = str(args.get("resource_key", "")).strip()
        if not resource_key:
            raise ApiError("resource_key is required.")
        owner = self._owner_name(sel, str(args.get("owner", "")).strip() or None)
        reason = str(args.get("reason", ""))
        ttl_seconds = float(args.get("ttl_seconds", 300.0))
        record = self.store.acquire_lease(
            resource_key=resource_key,
            owner=owner,
            reason=reason,
            ttl_seconds=ttl_seconds,
        )
        return record.model_dump(mode="json")

    def _tool_lease_release(self, args: dict[str, Any]) -> dict[str, Any]:
        lease_id = str(args.get("lease_id", "")).strip()
        if not lease_id:
            raise ApiError("lease_id is required.")
        owner = str(args["owner"]).strip() if args.get("owner") else None
        record = self.store.release_lease(lease_id, owner=owner)
        return record.model_dump(mode="json")

    def _tool_lease_list(self, args: dict[str, Any]) -> dict[str, Any]:
        include_inactive = bool(args.get("include_inactive", False))
        resource_key = str(args["resource_key"]).strip() if args.get("resource_key") else None
        leases = self.store.list_leases(
            include_inactive=include_inactive,
            resource_key=resource_key,
        )
        return {
            "count": len(leases),
            "leases": [lease.model_dump(mode="json") for lease in leases],
        }

    def _tool_snapshot_list(self, args: dict[str, Any]) -> dict[str, Any]:
        resource_type = str(args["resource_type"]).strip() if args.get("resource_type") else None
        resource_id = int(args["resource_id"]) if args.get("resource_id") is not None else None
        limit = int(args.get("limit", 50))
        snaps = self.store.list_snapshots(
            resource_type=resource_type,
            resource_id=resource_id,
            limit=limit,
        )
        return {
            "count": len(snaps),
            "snapshots": [snap.model_dump(mode="json") for snap in snaps],
        }

    def _tool_snapshot_show(self, args: dict[str, Any]) -> dict[str, Any]:
        snapshot_id = str(args.get("snapshot_id", "")).strip()
        if not snapshot_id:
            raise ApiError("snapshot_id is required.")
        return self.store.get_snapshot(snapshot_id)

    # ------------------------------------------------------------------
    # Guarded Mutations & Async Lifecycle (6)
    # ------------------------------------------------------------------

    def _start_async_op(
        self,
        *,
        kind: str,
        resource_type: str,
        resource_id: int,
        action: str,
        target_host_id: int | None,
        lease_id: str | None,
        timeout: float,
        notify_target: NotifyTarget | None,
        sel: SessionSelector,
        initial_vm: Vm | None = None,
    ) -> OpRecord:
        op = self.store.create_op(
            kind=kind,
            resource_type=resource_type,
            resource_id=resource_id,
            action=action,
            target_host_id=target_host_id,
            status="running",
            lease_id=lease_id,
            notify_json=(
                json.dumps(notify_target.model_dump(mode="json")) if notify_target else None
            ),
            session_json=json.dumps(sel.non_secret_dict()),
            timeout_seconds=timeout,
            last_state=initial_vm.state if initial_vm else None,
            last_lcm_state=initial_vm.lcm_state if initial_vm else None,
        )
        if lease_id:
            self.store.attach_op_to_lease(lease_id, op.op_id)
        with self._op_lock:
            self._op_sessions[op.op_id] = sel
        return op

    def _tool_vm_lifecycle(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        vm_ids = list(dict.fromkeys(_parse_vm_ids_arg(args.get("vm_ids"))))
        action = str(args.get("action", "")).strip().lower()
        if action not in _VM_LIFECYCLE_ACTIONS:
            raise ApiError(f"Unsupported VM lifecycle action '{action}'.")
        wait = bool(args.get("wait", False))
        async_op = bool(args.get("async_op", False))
        if wait and async_op:
            raise ApiError("Specify either wait=True or async_op=True, not both.")
        timeout = float(args.get("timeout", 300.0))
        notify_target = NotifyTarget.from_input(args.get("notify"))
        if notify_target is not None and not async_op:
            raise ApiError("notify is supported with async_op=True.")
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None
        if lease_id_arg and len(vm_ids) > 1:
            raise ApiError("Explicit lease_id can only guard a single vm_id.")

        client, _, _ = self._resolve_client(sel)
        self._require_mutation_allowed(client, f"vm_lifecycle:{action}")
        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)
        results: list[dict[str, Any]] = []
        errors: list[dict[str, Any]] = []
        is_batch = len(vm_ids) > 1

        for vm_id in vm_ids:
            resource_key = f"vm:{vm_id}"
            lease: LeaseRecord | None = None
            auto_acquired = False
            transfer_lease = False
            try:
                lease, auto_acquired = self._acquire_or_validate_lease(
                    resource_key=resource_key,
                    owner=owner,
                    reason=f"vm_lifecycle:{action}",
                    lease_id=lease_id_arg,
                    ttl_seconds=max(timeout + 60.0, 300.0),
                )
                hard = action.endswith("-hard")
                base_action = action.removesuffix("-hard")
                method = getattr(client.vm, base_action)
                kwargs: dict[str, Any] = {
                    "wait": wait,
                    "timeout": timeout,
                    "poll_interval": self.poll_interval,
                    "show_progress": False,
                }
                if base_action in {"poweroff", "reboot", "undeploy", "terminate"}:
                    kwargs["hard"] = hard
                outcome = method(vm_id, **kwargs)
                self.cache.invalidate(family="vm", resource_id=vm_id)
                if async_op:
                    op = self._start_async_op(
                        kind="vm_lifecycle",
                        resource_type="vm",
                        resource_id=vm_id,
                        action=action,
                        target_host_id=None,
                        lease_id=lease.lease_id if auto_acquired else None,
                        timeout=timeout,
                        notify_target=notify_target,
                        sel=sel,
                    )
                    transfer_lease = auto_acquired
                    results.append(
                        {
                            "vm_id": vm_id,
                            "action": action,
                            "ok": True,
                            "op_id": op.op_id,
                            "status": op.status,
                            "lease_id": lease.lease_id,
                            "ack": normalize_value(outcome),
                        }
                    )
                else:
                    results.append(
                        {
                            "vm_id": vm_id,
                            "action": action,
                            "ok": True,
                            "result": normalize_value(outcome),
                        }
                    )
            except PolicyError:
                raise
            except Exception as exc:
                if not is_batch:
                    raise
                err_detail = (
                    exc.error_detail()
                    if isinstance(exc, OpenNebulaError)
                    else {"type": type(exc).__name__, "message": str(exc)}
                )
                err_entry = {
                    "vm_id": vm_id,
                    "action": action,
                    "ok": False,
                    "error_type": str(err_detail.get("type") or type(exc).__name__),
                    "error": str(err_detail.get("message") or exc),
                }
                results.append(err_entry)
                errors.append(err_entry)
            finally:
                if lease is not None and auto_acquired and not transfer_lease:
                    try:
                        self.store.release_lease(lease.lease_id)
                    except Exception:
                        pass

        succeeded = sum(1 for item in results if item.get("ok"))
        return {
            "action": action,
            "count": len(results),
            "succeeded": succeeded,
            "failed": len(errors),
            "errors": errors,
            "results": results,
        }

    def _tool_vm_migrate(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        vm_id = int(args["vm_id"])
        host_id = int(args["host_id"])
        datastore_id = int(args.get("datastore_id", -1))
        mode = str(args.get("mode", "cold")).strip().lower()
        if mode not in {"cold", "live", "poff", "poff-hard"}:
            raise ApiError(f"Unsupported migration mode '{mode}'.")
        enforce = bool(args.get("enforce", False))
        check_capacity = bool(args.get("check_capacity", True))
        wait = bool(args.get("wait", False))
        async_op = bool(args.get("async_op", False))
        if wait and async_op:
            raise ApiError("Specify either wait=True or async_op=True, not both.")
        timeout = float(args.get("timeout", 300.0))
        notify_target = NotifyTarget.from_input(args.get("notify"))
        if notify_target is not None and not async_op:
            raise ApiError("notify is supported with async_op=True.")
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None

        client, _, _ = self._resolve_client(sel)
        self._require_mutation_allowed(client, f"vm_migrate:{mode}")
        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)

        # Fail fast if target host is leased by another owner.
        host_lease = self.store.get_active_lease_for_resource(f"host:{host_id}")
        if host_lease is not None and host_lease.owner != owner:
            raise LeaseConflictError(
                (
                    f"Target host:{host_id} is leased by '{host_lease.owner}' "
                    f"(lease_id={host_lease.lease_id}, reason={host_lease.reason!r})."
                ),
                resource_key=f"host:{host_id}",
                lease_id=host_lease.lease_id,
                owner=host_lease.owner,
                reason=host_lease.reason,
                expires_at=host_lease.expires_at,
            )

        lease, auto_acquired = self._acquire_or_validate_lease(
            resource_key=f"vm:{vm_id}",
            owner=owner,
            reason=f"vm_migrate:host:{host_id}",
            lease_id=lease_id_arg,
            ttl_seconds=max(timeout + 60.0, 300.0),
        )
        transfer_lease = False
        try:
            vm = client.vm.show(vm_id)
            if check_capacity:
                host = client.host.show(host_id)
                is_monitored = host.state_id == 2 or (
                    host.state_id is None and str(host.state).upper() == "MONITORED"
                )
                if not is_monitored:
                    raise ApiError(
                        f"Target host {host_id} ({host.name}) is in state "
                        f"{host.state}, not MONITORED."
                    )
                share = host.host_share
                max_cpu = float(share.get("MAX_CPU") or share.get("TOTAL_CPU") or 0)
                used_cpu = float(share.get("CPU_USAGE") or 0)
                free_cpu = max(0.0, max_cpu - used_cpu)
                max_mem = float(share.get("MAX_MEM") or share.get("TOTAL_MEM") or 0)
                used_mem = float(share.get("MEM_USAGE") or 0)
                free_mem = max(0.0, max_mem - used_mem)

                vm_cpu_needed = float(vm.template.get("CPU") or 0) * 100.0
                vm_mem_needed = float(vm.template.get("MEMORY") or 0) * 1024.0
                if vm_cpu_needed > 0 and max_cpu > 0 and vm_cpu_needed > free_cpu:
                    raise ApiError(
                        f"Insufficient CPU on host {host_id}: "
                        f"needs {vm_cpu_needed / 100.0:.2f} cores, "
                        f"free {free_cpu / 100.0:.2f} cores."
                    )
                if vm_mem_needed > 0 and max_mem > 0 and vm_mem_needed > free_mem:
                    raise ApiError(
                        f"Insufficient memory on host {host_id}: "
                        f"needs {vm_mem_needed / 1024.0:.0f} MiB, "
                        f"free {free_mem / 1024.0:.0f} MiB."
                    )

            live = mode == "live"
            poff = mode == "poff"
            poff_hard = mode == "poff-hard"
            outcome = client.vm.migrate(
                vm_id,
                host_id,
                live=live,
                enforce=enforce,
                datastore_id=datastore_id,
                poff=poff,
                poff_hard=poff_hard,
                wait=wait,
                timeout=timeout,
                poll_interval=self.poll_interval,
                show_progress=False,
            )
            self.cache.invalidate(family="vm", resource_id=vm_id)
            self.cache.invalidate(family="host")
            if async_op:
                op = self._start_async_op(
                    kind="vm_migrate",
                    resource_type="vm",
                    resource_id=vm_id,
                    action=f"migrate-{mode}",
                    target_host_id=host_id,
                    lease_id=lease.lease_id if auto_acquired else None,
                    timeout=timeout,
                    notify_target=notify_target,
                    sel=sel,
                    initial_vm=vm,
                )
                transfer_lease = auto_acquired
                return {
                    "vm_id": vm_id,
                    "host_id": host_id,
                    "mode": mode,
                    "op_id": op.op_id,
                    "status": op.status,
                    "lease_id": lease.lease_id,
                    "ack": normalize_value(outcome),
                }
            return {
                "vm_id": vm_id,
                "host_id": host_id,
                "mode": mode,
                "result": normalize_value(outcome),
            }
        finally:
            if auto_acquired and not transfer_lease:
                try:
                    self.store.release_lease(lease.lease_id)
                except Exception:
                    pass

    def _tool_vm_resize(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        vm_id = int(args["vm_id"])
        cpu = args.get("cpu")
        vcpu = args.get("vcpu")
        memory = args.get("memory")
        if cpu is None and vcpu is None and memory is None:
            raise ApiError("Provide at least one of cpu, vcpu, or memory.")
        resize_map: dict[str, Any] = {}
        if cpu is not None:
            resize_map["CPU"] = cpu
        if vcpu is not None:
            resize_map["VCPU"] = int(vcpu)
        if memory is not None:
            resize_map["MEMORY"] = int(memory)
        template_body = render_one_template(resize_map)
        enforce = bool(args.get("enforce", False))
        wait = bool(args.get("wait", False))
        async_op = bool(args.get("async_op", False))
        if wait and async_op:
            raise ApiError("Specify either wait=True or async_op=True, not both.")
        timeout = float(args.get("timeout", 300.0))
        notify_target = NotifyTarget.from_input(args.get("notify"))
        if notify_target is not None and not async_op:
            raise ApiError("notify is supported with async_op=True.")
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None

        client, _, _ = self._resolve_client(sel)
        self._require_mutation_allowed(client, "vm_resize")
        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)
        lease, auto_acquired = self._acquire_or_validate_lease(
            resource_key=f"vm:{vm_id}",
            owner=owner,
            reason="vm_resize",
            lease_id=lease_id_arg,
            ttl_seconds=max(timeout + 60.0, 300.0),
        )
        transfer_lease = False
        try:
            outcome = client.vm.resize(
                vm_id,
                template_body,
                enforce=enforce,
                wait=wait,
                timeout=timeout,
                poll_interval=self.poll_interval,
                show_progress=False,
            )
            self.cache.invalidate(family="vm", resource_id=vm_id)
            if async_op:
                op = self._start_async_op(
                    kind="vm_resize",
                    resource_type="vm",
                    resource_id=vm_id,
                    action="resize",
                    target_host_id=None,
                    lease_id=lease.lease_id if auto_acquired else None,
                    timeout=timeout,
                    notify_target=notify_target,
                    sel=sel,
                )
                transfer_lease = auto_acquired
                return {
                    "vm_id": vm_id,
                    "op_id": op.op_id,
                    "status": op.status,
                    "lease_id": lease.lease_id,
                    "ack": normalize_value(outcome),
                }
            return {
                "vm_id": vm_id,
                "result": normalize_value(outcome),
            }
        finally:
            if auto_acquired and not transfer_lease:
                try:
                    self.store.release_lease(lease.lease_id)
                except Exception:
                    pass

    def _tool_vm_updateconf(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        vm_id = int(args["vm_id"])
        set_values = _normalize_set_expressions(args.get("set"))
        patch_text = str(args["patch_text"]) if args.get("patch_text") is not None else None
        mode = str(args.get("mode", "merge")).strip().lower()
        if mode not in {"merge", "patch", "append", "replace"}:
            raise ApiError(f"Unsupported update mode '{mode}'.")
        dry_run = bool(args.get("dry_run", False))
        expected_hash = str(args["expected_hash"]).strip() if args.get("expected_hash") else None
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None

        client, _, _ = self._resolve_client(sel)
        kwargs: dict[str, Any] = {
            "template_body": patch_text,
            "set_values": set_values,
            "append": mode == "append",
            "merge": mode == "merge",
            "patch": mode == "patch",
            "replace": mode == "replace",
            "dry_run": dry_run,
        }
        if dry_run:
            full_vm = normalize_mapping(client.vm.show_full(vm_id))
            current_template = full_vm.get("TEMPLATE", {})
            current_hash = canonical_hash(current_template)
            if expected_hash is not None and expected_hash != current_hash:
                raise ApiError(
                    f"Optimistic concurrency mismatch for vm {vm_id}: "
                    f"expected_hash={expected_hash}, current_hash={current_hash}."
                )
            preview = client.vm.updateconf(vm_id, **kwargs)
            return {
                "current_hash": current_hash,
                "preview": normalize_value(preview),
            }

        self._require_mutation_allowed(client, "vm_updateconf")
        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)
        lease, auto_acquired = self._acquire_or_validate_lease(
            resource_key=f"vm:{vm_id}",
            owner=owner,
            reason="vm_updateconf",
            lease_id=lease_id_arg,
        )
        try:
            full_vm = normalize_mapping(client.vm.show_full(vm_id))
            current_template = full_vm.get("TEMPLATE", {})
            current_hash = canonical_hash(current_template)
            if expected_hash is not None and expected_hash != current_hash:
                raise ApiError(
                    f"Optimistic concurrency mismatch for vm {vm_id}: "
                    f"expected_hash={expected_hash}, current_hash={current_hash}."
                )
            snap = self.store.create_snapshot(
                resource_type="vm",
                resource_id=vm_id,
                action="updateconf",
                payload=full_vm,
            )
            ack = client.vm.updateconf(vm_id, **kwargs)
            self.cache.invalidate(family="vm", resource_id=vm_id)
            return {
                "vm_id": vm_id,
                "snapshot_id": snap.snapshot_id,
                "previous_hash": current_hash,
                "result": normalize_value(ack),
            }
        finally:
            if auto_acquired:
                try:
                    self.store.release_lease(lease.lease_id)
                except Exception:
                    pass

    def _tool_template_update(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        template_id = int(args["template_id"])
        set_values = _normalize_set_expressions(args.get("set"))
        patch_text = str(args["patch_text"]) if args.get("patch_text") is not None else None
        mode = str(args.get("mode", "patch")).strip().lower()
        if mode not in {"merge", "patch", "append", "replace"}:
            raise ApiError(f"Unsupported update mode '{mode}'.")
        dry_run = bool(args.get("dry_run", False))
        expected_hash = str(args["expected_hash"]).strip() if args.get("expected_hash") else None
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None

        client, _, _ = self._resolve_client(sel)
        kwargs: dict[str, Any] = {
            "template_body": patch_text,
            "set_values": set_values,
            "append": mode == "append",
            "merge": mode == "merge",
            "patch": mode == "patch",
            "replace": mode == "replace",
            "dry_run": dry_run,
        }
        if dry_run:
            full_tmpl = normalize_mapping(client.template.show_full(template_id))
            current_template = full_tmpl.get("TEMPLATE", {})
            current_hash = canonical_hash(current_template)
            if expected_hash is not None and expected_hash != current_hash:
                raise ApiError(
                    f"Optimistic concurrency mismatch for template {template_id}: "
                    f"expected_hash={expected_hash}, current_hash={current_hash}."
                )
            preview = client.template.update(template_id, **kwargs)
            return {
                "current_hash": current_hash,
                "preview": normalize_value(preview),
            }

        self._require_mutation_allowed(client, "template_update")
        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)
        lease, auto_acquired = self._acquire_or_validate_lease(
            resource_key=f"template:{template_id}",
            owner=owner,
            reason="template_update",
            lease_id=lease_id_arg,
        )
        try:
            full_tmpl = normalize_mapping(client.template.show_full(template_id))
            current_template = full_tmpl.get("TEMPLATE", {})
            current_hash = canonical_hash(current_template)
            if expected_hash is not None and expected_hash != current_hash:
                raise ApiError(
                    f"Optimistic concurrency mismatch for template {template_id}: "
                    f"expected_hash={expected_hash}, current_hash={current_hash}."
                )
            snap = self.store.create_snapshot(
                resource_type="template",
                resource_id=template_id,
                action="update",
                payload=full_tmpl,
            )
            ack = client.template.update(template_id, **kwargs)
            self.cache.invalidate(family="template", resource_id=template_id)
            return {
                "template_id": template_id,
                "snapshot_id": snap.snapshot_id,
                "previous_hash": current_hash,
                "result": normalize_value(ack),
            }
        finally:
            if auto_acquired:
                try:
                    self.store.release_lease(lease.lease_id)
                except Exception:
                    pass

    def _tool_host_maintenance(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        host_id = int(args["host_id"])
        action = str(args.get("action", "")).strip().lower()
        if action not in {"enable", "disable", "flush"}:
            raise ApiError(f"Unsupported host maintenance action '{action}'.")
        delete_recreate = bool(args.get("delete_recreate", False))
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None

        client, _, _ = self._resolve_client(sel)
        self._require_mutation_allowed(client, f"host_maintenance:{action}")
        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)
        lease, auto_acquired = self._acquire_or_validate_lease(
            resource_key=f"host:{host_id}",
            owner=owner,
            reason=f"host_maintenance:{action}",
            lease_id=lease_id_arg,
        )
        try:
            if action == "flush":
                outcome: object = client.host.flush(host_id, delete_recreate=delete_recreate)
                self.cache.invalidate(family="vm")
            else:
                status_code = HOST_STATUS[action]
                client.transport.call("one.host.status", host_id, status_code)
                outcome = {"resource": "host", "id": host_id, "action": action}
            self.cache.invalidate(family="host", resource_id=host_id)
            return {
                "host_id": host_id,
                "action": action,
                "result": normalize_value(outcome),
            }
        finally:
            if auto_acquired:
                try:
                    self.store.release_lease(lease.lease_id)
                except Exception:
                    pass

    # ------------------------------------------------------------------
    # Async Op Tracking (2)
    # ------------------------------------------------------------------

    def _tool_op_status(self, args: dict[str, Any]) -> dict[str, Any]:
        op_id = str(args["op_id"]).strip() if args.get("op_id") else None
        if op_id:
            op = self.store.get_op(op_id)
            if op is None:
                raise ApiError(f"Operation '{op_id}' was not found.")
            return op.model_dump(mode="json")
        status = str(args["status"]).strip() if args.get("status") else None
        limit = int(args.get("limit", 50))
        ops = self.store.list_ops(status=status, limit=limit)
        return {
            "count": len(ops),
            "ops": [item.model_dump(mode="json") for item in ops],
        }

    def _tool_op_wait(self, args: dict[str, Any]) -> dict[str, Any]:
        op_id = str(args.get("op_id", "")).strip()
        if not op_id:
            raise ApiError("op_id is required.")
        timeout = float(args.get("timeout", 300.0))
        deadline = time.monotonic() + max(0.05, timeout)
        while True:
            self.poll_active_ops()
            op = self.store.get_op(op_id)
            if op is None:
                raise ApiError(f"Operation '{op_id}' was not found.")
            if op.status in {"succeeded", "failed", "timed_out"}:
                return op.model_dump(mode="json")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return op.model_dump(mode="json")
            time.sleep(min(self.poll_interval, remaining))

    # ------------------------------------------------------------------
    # Catalog Escape Hatch (2)
    # ------------------------------------------------------------------

    def _tool_catalog_search(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", ""))
        family = str(args["family"]).strip() if args.get("family") else None
        limit = int(args.get("limit", 25))
        matches = catalog_search(query, family=family, limit=limit)
        return {"count": len(matches), "matches": matches}

    def _tool_catalog_run(self, args: dict[str, Any], sel: SessionSelector) -> dict[str, Any]:
        family = str(args.get("family", "")).strip().lower()
        verb = str(args.get("verb", "")).strip().lower()
        raw_args = args.get("args") or []
        if not isinstance(raw_args, Sequence) or isinstance(raw_args, (str, bytes)):
            raise ApiError("args must be an array of strings.")
        cmd_args = [str(item) for item in raw_args]
        dry_run = bool(args.get("dry_run", False))
        auto_lease = bool(args.get("auto_lease", True))
        lease_id_arg = str(args["lease_id"]).strip() if args.get("lease_id") else None

        entry = get_catalog_entry(family, verb)
        if entry is None:
            raise ApiError(f"Unknown OpenNebula catalog command '{family} {verb}'.")

        client, _, _ = self._resolve_client(sel)
        if dry_run or bool(entry["read_only"]):
            return run_catalog_command(client, family, verb, cmd_args, dry_run=dry_run)

        self._require_mutation_allowed(client, f"catalog_run:{family}.{verb}")

        target_ids = extract_target_ids(family, verb, cmd_args)
        if lease_id_arg and len(target_ids) > 1:
            raise ApiError("Explicit lease_id can only guard a single target resource ID.")
        if target_ids and not lease_id_arg and not auto_lease:
            raise ApiError(
                f"Mutating catalog_run '{family} {verb}' on IDs {target_ids} requires lease_id "
                f"or auto_lease=True."
            )

        owner = self._owner_name(sel, str(args.get("owner") or "").strip() or None)
        acquired: list[tuple[LeaseRecord, bool]] = []
        try:
            for target_id in target_ids:
                acquired.append(
                    self._acquire_or_validate_lease(
                        resource_key=f"{family}:{target_id}",
                        owner=owner,
                        reason=f"catalog_run:{family}.{verb}",
                        lease_id=lease_id_arg,
                    )
                )
            result = run_catalog_command(client, family, verb, cmd_args, dry_run=False)
            self.cache.invalidate(family=family)
            return result
        finally:
            for lease, was_auto in acquired:
                if was_auto:
                    try:
                        self.store.release_lease(lease.lease_id)
                    except Exception:
                        pass

    # ------------------------------------------------------------------
    # Background Op Watcher
    # ------------------------------------------------------------------

    def poll_active_ops(self) -> int:
        """Poll all active async operations once; return number of ops transitioned."""

        with self._poll_lock:
            active = self.store.list_active_ops()
            if not active:
                return 0
            transitioned = 0
            now = time.time()
            for op in active:
                with self._op_lock:
                    sel = self._op_sessions.get(op.op_id)
                if sel is None and op.session_json:
                    try:
                        sel = SessionSelector.model_validate(json.loads(op.session_json))
                    except Exception:
                        sel = SessionSelector()
                sel = sel or SessionSelector()

                if now - op.created_at > op.timeout_seconds:
                    updated, did_transition = self.store.transition_op(
                        op.op_id,
                        status="timed_out",
                        error=(
                            f"Timed out waiting for {op.resource_type} "
                            f"{op.resource_id} ({op.action}); "
                            f"last state was {op.last_state or '-'}/{op.last_lcm_state or '-'}."
                        ),
                        completed_at=now,
                    )
                    if did_transition:
                        self._finalize_op(updated)
                        transitioned += 1
                    continue

                try:
                    client, _, _ = self._resolve_client(sel)
                    vm = client.vm.show(op.resource_id)
                except OpenNebulaError as exc:
                    self.store.transition_op(op.op_id, error=str(exc))
                    continue
                except Exception as exc:
                    self.store.transition_op(op.op_id, error=str(exc))
                    continue

                failure = _op_failure_reason(op, vm)
                if failure is not None:
                    updated, did_transition = self.store.transition_op(
                        op.op_id,
                        status="failed",
                        last_state=vm.state,
                        last_lcm_state=vm.lcm_state,
                        error=failure,
                        completed_at=now,
                    )
                    if did_transition:
                        self._finalize_op(updated)
                        transitioned += 1
                    continue

                predicate = _op_predicate(op)
                if predicate(vm):
                    result_payload = {
                        "vm_id": vm.id,
                        "state": vm.state,
                        "lcm_state": vm.lcm_state,
                        "host": vm.host,
                        "host_id": vm.host_id,
                    }
                    updated, did_transition = self.store.transition_op(
                        op.op_id,
                        status="succeeded",
                        last_state=vm.state,
                        last_lcm_state=vm.lcm_state,
                        result_json=json.dumps(result_payload),
                        completed_at=now,
                    )
                    if did_transition:
                        self._finalize_op(updated)
                        transitioned += 1
                else:
                    self.store.transition_op(
                        op.op_id,
                        last_state=vm.state,
                        last_lcm_state=vm.lcm_state,
                    )
            return transitioned

    def _finalize_op(self, op: OpRecord) -> None:
        self.cache.invalidate(family=op.resource_type, resource_id=op.resource_id)
        if op.resource_type == "vm" and op.kind == "vm_migrate":
            self.cache.invalidate(family="host")
        if op.lease_id:
            try:
                self.store.release_lease(op.lease_id)
            except Exception:
                pass
        with self._op_lock:
            self._op_sessions.pop(op.op_id, None)
        if op.notify_json:
            try:
                target = NotifyTarget.model_validate(json.loads(op.notify_json))
                body = (
                    f"Operation: {op.op_id}\n"
                    f"Kind: {op.kind}\n"
                    f"Resource: {op.resource_type} {op.resource_id}\n"
                    f"Action: {op.action}\n"
                    f"Status: {op.status}\n"
                    f"State: {op.last_state or '-'}/{op.last_lcm_state or '-'}\n"
                )
                if op.error:
                    body += f"Error: {redact_secrets(op.error)}\n"
                self._notifier.notify(
                    target,
                    op_id=op.op_id,
                    status=op.status,
                    resource_type=op.resource_type,
                    resource_id=op.resource_id,
                    action=op.action,
                    body=body,
                )
            except Exception:
                pass
