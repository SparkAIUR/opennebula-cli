"""Unit tests for MCP tools, catalog bridge, cache, PolicyTransport, and Orca notifier."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.mcp.catalog_bridge import get_catalog_entry
from opennebula_cli.mcp.config import McpConfig, SessionSelector
from opennebula_cli.mcp.orca_notify import NotifyTarget, OrcaNotifier, resolve_orca_cli
from opennebula_cli.mcp.store import LeaseConflictError, McpStateStore, canonical_hash
from opennebula_cli.mcp.tools import McpToolExecutor
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import ApiError, PolicyError, UnsupportedCapabilityError
from opennebula_cli.transports.base import OpenNebulaTransport


class FakeTransport(OpenNebulaTransport):
    """In-memory XML-RPC transport stub for deterministic MCP tool testing."""

    name = "fake"

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[object, ...]]] = []
        self.vm_state = 3  # ACTIVE
        self.vm_lcm_state = 3  # RUNNING
        self.vm_host_id = 7
        self.vm_template: dict[str, Any] = {
            "CPU": "2",
            "VCPU": "2",
            "MEMORY": "2048",
            "FEATURES": {"ACPI": "yes", "GUEST_AGENT": "no"},
            "OS": {"ARCH": "x86_64"},
        }
        self.template_body: dict[str, Any] = {
            "CPU": "2",
            "MEMORY": "2048",
            "CONTEXT": {"NETWORK": "YES", "SSH_PUBLIC_KEY": "$USER[SSH_PUBLIC_KEY]"},
        }
        self.hosts: list[dict[str, Any]] = [
            {
                "ID": 7,
                "NAME": "hv-01",
                "CLUSTER_ID": 0,
                "CLUSTER": "default",
                "STATE": 2,
                "HOST_SHARE": {
                    "MAX_CPU": 6400,
                    "CPU_USAGE": 3200,
                    "MAX_MEM": 67108864,  # 65536 MiB
                    "MEM_USAGE": 16777216,  # 16384 MiB
                    "RUNNING_VMS": 4,
                },
            },
            {
                "ID": 8,
                "NAME": "hv-full",
                "CLUSTER_ID": 1,
                "CLUSTER": "gpu",
                "STATE": 2,
                "HOST_SHARE": {
                    "MAX_CPU": 400,
                    "CPU_USAGE": 350,
                    "MAX_MEM": 4194304,  # 4096 MiB
                    "MEM_USAGE": 3670016,  # 3584 MiB -> 512 MiB free
                    "RUNNING_VMS": 2,
                },
            },
            {
                "ID": 9,
                "NAME": "hv-disabled",
                "CLUSTER_ID": 0,
                "CLUSTER": "default",
                "STATE": 4,  # DISABLED
                "HOST_SHARE": {
                    "MAX_CPU": 6400,
                    "CPU_USAGE": 0,
                    "MAX_MEM": 67108864,
                    "MEM_USAGE": 0,
                    "RUNNING_VMS": 0,
                },
            },
        ]

    def supports(self, method: str) -> bool:
        return True

    def _vm_payload(self, vm_id: int) -> dict[str, Any]:
        return {
            "ID": vm_id,
            "NAME": f"vm-{vm_id}",
            "STATE": self.vm_state,
            "LCM_STATE": self.vm_lcm_state,
            "HISTORY_RECORDS": {
                "HISTORY": {
                    "HID": self.vm_host_id,
                    "HOSTNAME": f"hv-{self.vm_host_id:02d}",
                }
            },
            "TEMPLATE": dict(self.vm_template),
            "USER_TEMPLATE": {"DESCRIPTION": "test"},
        }

    def call(self, method: str, *args: object) -> object:
        self.calls.append((method, args))
        if method == "one.system.version":
            return "7.4.2"
        if method == "one.hostpool.info":
            return {"HOST": list(self.hosts)}
        if method == "one.host.info":
            hid = int(args[0])  # type: ignore[arg-type]
            for host in self.hosts:
                if int(host["ID"]) == hid:
                    return dict(host)
            raise ApiError(f"Host {hid} not found")
        if method == "one.vmpool.infoextended":
            return {"VM": [self._vm_payload(574)]}
        if method == "one.vm.info":
            return self._vm_payload(int(args[0]))  # type: ignore[arg-type]
        if method == "one.template.info":
            return {
                "ID": int(args[0]),  # type: ignore[arg-type]
                "NAME": "tmpl-24",
                "TEMPLATE": dict(self.template_body),
            }
        if method == "one.vm.action":
            action = str(args[0])
            if action in {"poweroff", "poweroff-hard"}:
                self.vm_state = 8  # POWEROFF
                self.vm_lcm_state = 0
            elif action == "resume":
                self.vm_state = 3
                self.vm_lcm_state = 3
            return int(args[1])  # type: ignore[arg-type]
        if method == "one.vm.migrate":
            self.vm_host_id = int(args[1])  # type: ignore[arg-type]
            return int(args[0])  # type: ignore[arg-type]
        if method == "one.vm.resize":
            return int(args[0])  # type: ignore[arg-type]
        if method == "one.vm.updateconf":
            return int(args[0])  # type: ignore[arg-type]
        if method == "one.template.update":
            return int(args[0])  # type: ignore[arg-type]
        if method == "one.host.status":
            return int(args[0])  # type: ignore[arg-type]
        if method == "one.vm.rename":
            return int(args[0])  # type: ignore[arg-type]
        return 0


def _make_executor(
    tmp_path: Path,
    *,
    notifier: OrcaNotifier | None = None,
    cache_ttl: float = 10.0,
) -> tuple[McpToolExecutor, FakeTransport]:
    transport = FakeTransport()

    def client_factory(selector: SessionSelector) -> tuple[OneClient, str]:
        policy = "deny" if selector.context == "ro" else "allow"
        cfg = ResolvedConfig(
            profile=selector.profile,
            context_name=selector.context or "rw",
            mutation_policy=policy,
            connection=ConnectionSettings(endpoint="http://127.0.0.1:2633/RPC2"),
            auth=ResolvedAuth(
                source="test",
                username="oneadmin",
                secret="secret",
                raw_session="oneadmin:secret",
            ),
        )
        from opennebula_cli.transports.policy import PolicyTransport

        selected: OpenNebulaTransport = (
            PolicyTransport(transport, context=cfg.context_name) if policy == "deny" else transport
        )
        client = OneClient(
            config=cfg,
            transport=selected,
            cluster=OneClient.from_config(cfg).cluster,
            datastore=OneClient.from_config(cfg).datastore,
            vnet=OneClient.from_config(cfg).vnet,
            vm=OneClient.from_config(cfg).vm,
            host=OneClient.from_config(cfg).host,
            image=OneClient.from_config(cfg).image,
            template=OneClient.from_config(cfg).template,
            user=OneClient.from_config(cfg).user,
            group=OneClient.from_config(cfg).group,
            acl=OneClient.from_config(cfg).acl,
            flow=OneClient.from_config(cfg).flow,
            gate=OneClient.from_config(cfg).gate,
            marketapp=OneClient.from_config(cfg).marketapp,
            db=OneClient.from_config(cfg).db,
            vdc=OneClient.from_config(cfg).vdc,
            vrouter=OneClient.from_config(cfg).vrouter,
            vmgroup=OneClient.from_config(cfg).vmgroup,
            vntemplate=OneClient.from_config(cfg).vntemplate,
            zone=OneClient.from_config(cfg).zone,
            hook=OneClient.from_config(cfg).hook,
            market=OneClient.from_config(cfg).market,
            secgroup=OneClient.from_config(cfg).secgroup,
            cfg=OneClient.from_config(cfg).cfg,
            log=OneClient.from_config(cfg).log,
            swap=OneClient.from_config(cfg).swap,
            showback=OneClient.from_config(cfg).showback,
            acct=OneClient.from_config(cfg).acct,
            gather=OneClient.from_config(cfg).gather,
            raw=OneClient.from_config(cfg).raw,
            form=OneClient.from_config(cfg).form,
            provider=OneClient.from_config(cfg).provider,
            provider_template=OneClient.from_config(cfg).provider_template,
            provision=OneClient.from_config(cfg).provision,
            provision_template=OneClient.from_config(cfg).provision_template,
        )
        # Re-bind services to `selected` transport directly:
        from opennebula_cli.services import (
            AclService,
            ClusterService,
            DatastoreService,
            GroupService,
            HostService,
            ImageService,
            RawService,
            TemplateService,
            UserService,
            VmService,
            VnetService,
        )

        client.vm = VmService(selected)
        client.host = HostService(selected)
        client.template = TemplateService(selected)
        client.cluster = ClusterService(selected)
        client.datastore = DatastoreService(selected)
        client.vnet = VnetService(selected)
        client.image = ImageService(selected)
        client.user = UserService(selected)
        client.group = GroupService(selected)
        client.acl = AclService(selected)
        client.raw = RawService(selected)
        scope_key = f"{cfg.context_name}:{policy}"
        return client, scope_key

    store = McpStateStore(tmp_path / "state.db", backups_dir=tmp_path / "backups")
    executor = McpToolExecutor(
        store,
        cache_ttl=cache_ttl,
        poll_interval=0.05,
        client_factory=client_factory,
        notifier=notifier,
    )
    return executor, transport


def test_fleet_capacity_and_read_cache_invalidation(tmp_path: Path) -> None:
    ex, transport = _make_executor(tmp_path)

    cap_all = ex.call_tool("fleet_capacity", {})
    assert cap_all["host_count"] == 3
    assert cap_all["monitored_hosts"] == 2
    assert cap_all["total_cpu_cores"] == 132.0

    cap_cluster_1 = ex.call_tool("fleet_capacity", {"cluster_id": 1})
    assert cap_cluster_1["host_count"] == 1
    assert cap_cluster_1["hosts"][0]["name"] == "hv-full"
    assert cap_cluster_1["free_mem_mib"] == 512.0

    # Read cache hit then invalidation after mutation
    first = ex.call_tool("resource_show", {"family": "vm", "resource_id": 574})
    assert first["cached"] is False
    second = ex.call_tool("resource_show", {"family": "vm", "resource_id": 574})
    assert second["cached"] is True

    ex.call_tool("vm_lifecycle", {"vm_ids": 574, "action": "poweroff"})
    third = ex.call_tool("resource_show", {"family": "vm", "resource_id": 574})
    assert third["cached"] is False
    assert any(call[0] == "one.vm.action" for call in transport.calls)


def test_vm_migrate_capacity_and_host_lease_guard(tmp_path: Path) -> None:
    ex, _ = _make_executor(tmp_path)

    # Host 8 lacks CPU & RAM for VM 574 (needs 2 CPU, 2048 MiB; host 8 has 0.5 CPU, 512 MiB)
    with pytest.raises(ApiError, match="Insufficient CPU"):
        ex.call_tool("vm_migrate", {"vm_id": 574, "host_id": 8, "check_capacity": True})

    # Host 9 is DISABLED (not MONITORED)
    with pytest.raises(ApiError, match="not MONITORED"):
        ex.call_tool("vm_migrate", {"vm_id": 574, "host_id": 9, "check_capacity": True})

    # Host 7 leased by another owner blocks migration
    ex.call_tool(
        "lease_acquire",
        {"resource_key": "host:7", "owner": "other-operator", "reason": "draining"},
    )
    with pytest.raises(LeaseConflictError):
        ex.call_tool(
            "vm_migrate",
            {"vm_id": 574, "host_id": 7},
            session=SessionSelector(session_id="me"),
        )


def test_updateconf_template_update_snapshot_and_expected_hash(tmp_path: Path) -> None:
    ex, transport = _make_executor(tmp_path)

    preview = ex.call_tool(
        "vm_updateconf",
        {
            "vm_id": 574,
            "set": {"FEATURES.GUEST_AGENT": "yes"},
            "dry_run": True,
        },
    )
    expected_hash = preview["current_hash"]
    assert expected_hash == canonical_hash(transport.vm_template)
    assert preview["preview"]["dry_run"] is True
    assert not any(c[0] == "one.vm.updateconf" for c in transport.calls)

    # Hash mismatch rejects mutation cleanly
    with pytest.raises(ApiError, match="Optimistic concurrency mismatch"):
        ex.call_tool(
            "vm_updateconf",
            {
                "vm_id": 574,
                "set": {"FEATURES.GUEST_AGENT": "yes"},
                "expected_hash": "0" * 64,
            },
        )

    # Live update writes 0600 snapshot and updates
    live = ex.call_tool(
        "vm_updateconf",
        {
            "vm_id": 574,
            "set": {"FEATURES.GUEST_AGENT": "yes"},
            "expected_hash": expected_hash,
        },
    )
    assert live["previous_hash"] == expected_hash
    snap = ex.call_tool("snapshot_show", {"snapshot_id": live["snapshot_id"]})
    assert snap["resource_type"] == "vm"
    assert snap["resource_id"] == 574

    # Template update preserves sibling CONTEXT keys
    tmpl_preview = ex.call_tool(
        "template_update",
        {
            "template_id": 24,
            "set": {"CONTEXT.FOO": "bar"},
            "dry_run": True,
        },
    )
    assert "SSH_PUBLIC_KEY" in tmpl_preview["preview"]["payload"]
    assert "FOO" in tmpl_preview["preview"]["payload"]

    tmpl_live = ex.call_tool(
        "template_update",
        {
            "template_id": 24,
            "set": {"CONTEXT.FOO": "bar"},
            "expected_hash": tmpl_preview["current_hash"],
        },
    )
    assert tmpl_live["snapshot_id"].startswith("snap_")


def test_per_session_policy_isolation(tmp_path: Path) -> None:
    ex, _ = _make_executor(tmp_path)
    ro = SessionSelector(context="ro", session_id="ro-1")
    rw = SessionSelector(context="rw", session_id="rw-1")

    # Read-only session can read
    res = ex.call_tool("resource_list", {"family": "host"}, session=ro)
    assert res["count"] == 3

    # Read-only session is rejected on mutations (including catalog_run)
    with pytest.raises(PolicyError):
        ex.call_tool("vm_lifecycle", {"vm_ids": 574, "action": "poweroff"}, session=ro)
    with pytest.raises(PolicyError):
        ex.call_tool(
            "catalog_run",
            {"family": "vm", "verb": "rename", "args": ["574", "new-name"]},
            session=ro,
        )

    # Read-write session on the same executor succeeds cleanly
    ok = ex.call_tool("vm_lifecycle", {"vm_ids": 574, "action": "poweroff"}, session=rw)
    assert ok["count"] == 1


def test_catalog_search_run_and_lease_enforcement(tmp_path: Path) -> None:
    ex, _ = _make_executor(tmp_path)

    search = ex.call_tool("catalog_search", {"query": "migrate"})
    assert search["count"] >= 1
    assert any(m["family"] == "vm" and m["verb"] == "migrate" for m in search["matches"])

    # image restore stays rejected
    with pytest.raises(UnsupportedCapabilityError):
        ex.call_tool("catalog_run", {"family": "image", "verb": "restore", "args": ["1"]})

    # Mutating catalog_run refuses when auto_lease=False and no lease_id provided
    with pytest.raises(ApiError, match="requires lease_id or auto_lease=True"):
        ex.call_tool(
            "catalog_run",
            {"family": "vm", "verb": "rename", "args": ["574", "renamed"], "auto_lease": False},
        )

    # Dry-run succeeds without mutating
    dry = ex.call_tool(
        "catalog_run",
        {"family": "vm", "verb": "rename", "args": ["574", "renamed"], "dry_run": True},
    )
    assert dry["dry_run"] is True
    assert dry["target_ids"] == [574]

    # Live with auto_lease=True succeeds and releases lease afterwards
    done = ex.call_tool(
        "catalog_run",
        {"family": "vm", "verb": "rename", "args": ["574", "renamed"]},
    )
    assert done["result"]["id"] == 574
    assert ex.store.active_lease_count() == 0


def test_async_op_watcher_and_orca_notify(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []
    captured_bodies: list[tuple[str, int]] = []

    def fake_runner(cmd: list[str]) -> tuple[int, str]:
        recorded_cmds.append(list(cmd))
        idx = cmd.index("--body-file")
        body_path = Path(cmd[idx + 1])
        captured_bodies.append(
            (body_path.read_text(encoding="utf-8"), stat.S_IMODE(body_path.stat().st_mode))
        )
        return 0, '{"ok": true}'

    notifier = OrcaNotifier(runner=fake_runner, temp_dir=tmp_path)
    ex, transport = _make_executor(tmp_path, notifier=notifier)

    # Start async poweroff while VM transitions on second poll
    transport.vm_state = 3
    transport.vm_lcm_state = 16  # SHUTDOWN_POWEROFF
    original_call = transport.call

    def stepped_call(method: str, *args: object) -> object:
        if method == "one.vm.action" and args[0] == "poweroff":
            # Keep VM in SHUTDOWN_POWEROFF right after action
            transport.calls.append((method, args))
            return int(args[1])  # type: ignore[arg-type]
        return original_call(method, *args)

    transport.call = stepped_call  # type: ignore[method-assign]

    started = ex.call_tool(
        "vm_lifecycle",
        {
            "vm_ids": 574,
            "action": "poweroff",
            "async_op": True,
            "notify": {"to": "coordinator", "run_id": "run-42"},
        },
    )
    op_id = started["results"][0]["op_id"]
    assert ex.store.active_op_count() == 1
    assert ex.store.active_lease_count() == 1

    # First poll: still transitioning
    assert ex.poll_active_ops() == 0
    assert ex.store.get_op(op_id).status == "running"  # type: ignore[union-attr]

    # Transition to steady POWEROFF/LCM_INIT
    transport.vm_state = 8
    transport.vm_lcm_state = 0
    assert ex.poll_active_ops() == 1
    final_op = ex.store.get_op(op_id)
    assert final_op is not None
    assert final_op.status == "succeeded"
    assert ex.store.active_lease_count() == 0
    assert len(recorded_cmds) == 1
    assert "--body-file" in recorded_cmds[0]
    assert "--to" in recorded_cmds[0]
    assert captured_bodies[0][1] == 0o600
    assert "succeeded" in captured_bodies[0][0]
    # Temp body file must be cleaned up
    assert list(tmp_path.glob("opennebula-mcp-orca-*")) == []


def test_orca_cli_resolution() -> None:
    assert (
        resolve_orca_cli({"ORCA_CLI_COMMAND": "/custom/orca"}, platform_name="darwin")
        == "/custom/orca"
    )
    assert resolve_orca_cli({"ORCA_DEV_REPO_ROOT": "/repo"}, platform_name="darwin") == "orca-dev"
    assert resolve_orca_cli({}, platform_name="linux") == "orca-ide"
    assert resolve_orca_cli({"ORCA_TERMINAL_HANDLE": "term-1"}, platform_name="linux") == "orca"
    assert resolve_orca_cli({}, platform_name="darwin") == "orca"


def test_base_cli_and_sdk_isolate_optional_mcp_deps() -> None:
    code = (
        "import sys; "
        "import opennebula_cli; "
        "from opennebula_cli.sdk import OneClient; "
        "import opennebula_cli.cli.app; "
        "import opennebula_cli.mcp; "
        "mods = [m for m in ('mcp', 'httpx', 'uvicorn', 'starlette') if m in sys.modules]; "
        "assert not mods, f'Unexpected MCP imports: {mods}'"
    )
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


def test_missing_mcp_extra_exits_with_code_2(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from opennebula_cli.mcp import __main__ as mcp_main

    real_find_spec = importlib.util.find_spec

    def fake_find_spec(name: str, package: str | None = None) -> object:
        if name in {"mcp", "httpx", "uvicorn"}:
            return None
        return real_find_spec(name, package)

    monkeypatch.setattr(importlib.util, "find_spec", fake_find_spec)
    with pytest.raises(SystemExit) as exc_info:
        mcp_main.main(["status"])
    assert exc_info.value.code == 2
    err = capsys.readouterr().err
    assert "uv tool install 'opennebula-cli[mcp]'" in err
    assert os.getpid() > 0
    assert NotifyTarget.from_input("coord") is not None


def test_cache_ttl_zero_and_catalog_read_only_classification(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENNEBULA_MCP_CACHE_TTL", "0")
    cfg = McpConfig.from_env()
    assert cfg.cache_ttl == 0.0

    assert get_catalog_entry("user", "quota") is not None
    assert get_catalog_entry("user", "quota")["read_only"] is False  # type: ignore[index]
    assert get_catalog_entry("group", "quota")["read_only"] is False  # type: ignore[index]
    assert get_catalog_entry("user", "defaultquota")["read_only"] is False  # type: ignore[index]
    assert get_catalog_entry("db", "fsck")["read_only"] is False  # type: ignore[index]
    assert get_catalog_entry("image", "orphans")["read_only"] is True  # type: ignore[index]


def test_resource_list_and_show_on_run_official_family(tmp_path: Path) -> None:
    ex, transport = _make_executor(tmp_path)
    original_call = transport.call

    def custom_call(method: str, *args: object) -> object:
        if method == "one.vdcpool.info":
            transport.calls.append((method, args))
            return {"VDC": [{"ID": 0, "NAME": "default"}]}
        if method == "one.vdc.info":
            transport.calls.append((method, args))
            return {"ID": int(args[0]), "NAME": "default"}  # type: ignore[arg-type]
        return original_call(method, *args)

    transport.call = custom_call  # type: ignore[method-assign]
    listed = ex.call_tool("resource_list", {"family": "vdc"})
    assert listed["count"] == 1
    shown = ex.call_tool("resource_show", {"family": "vdc", "resource_id": 0})
    assert shown["resource_id"] == 0


def test_vm_lifecycle_batch_partial_error_and_lease_cleanup(tmp_path: Path) -> None:
    ex, transport = _make_executor(tmp_path)
    ex.call_tool(
        "lease_acquire",
        {"resource_key": "vm:575", "owner": "other-agent", "reason": "busy"},
    )
    res = ex.call_tool(
        "vm_lifecycle",
        {"vm_ids": [574, 575, 574], "action": "poweroff"},
        session=SessionSelector(session_id="batch-runner"),
    )
    assert res["action"] == "poweroff"
    assert res["count"] == 2
    assert res["succeeded"] == 1
    assert res["failed"] == 1
    assert len(res["errors"]) == 1
    assert res["errors"][0]["vm_id"] == 575
    assert any(c[0] == "one.vm.action" and c[1] == ("poweroff", 574) for c in transport.calls)
    # Only the external lease on vm:575 remains active
    assert ex.store.active_lease_count() == 1


def test_updateconf_ro_policy_no_snapshot_and_lease_before_show(tmp_path: Path) -> None:
    ex, transport = _make_executor(tmp_path)
    ro = SessionSelector(context="ro", session_id="ro-1")
    with pytest.raises(PolicyError):
        ex.call_tool(
            "vm_updateconf",
            {"vm_id": 574, "set": {"FEATURES.GUEST_AGENT": "yes"}},
            session=ro,
        )
    assert ex.store.list_snapshots() == []

    # Verify lease is acquired BEFORE reading current state on live updateconf
    observed_leases_during_show: list[int] = []
    original_call = transport.call

    def inspecting_call(method: str, *args: object) -> object:
        if method == "one.vm.info":
            observed_leases_during_show.append(ex.store.active_lease_count())
        return original_call(method, *args)

    transport.call = inspecting_call  # type: ignore[method-assign]
    ex.call_tool("vm_updateconf", {"vm_id": 574, "set": {"FEATURES.GUEST_AGENT": "yes"}})
    assert observed_leases_during_show == [1]
    assert ex.store.active_lease_count() == 0


def test_vm_migrate_rejects_host_with_none_state_id(tmp_path: Path) -> None:
    ex, transport = _make_executor(tmp_path)
    transport.hosts.append(
        {
            "ID": 10,
            "NAME": "hv-unknown-state",
            "CLUSTER_ID": 0,
            "CLUSTER": "default",
            "STATE": "",
            "HOST_SHARE": {
                "MAX_CPU": 6400,
                "CPU_USAGE": 0,
                "MAX_MEM": 67108864,
                "MEM_USAGE": 0,
                "RUNNING_VMS": 0,
            },
        }
    )
    with pytest.raises(ApiError, match="not MONITORED"):
        ex.call_tool("vm_migrate", {"vm_id": 574, "host_id": 10, "check_capacity": True})


def test_async_op_failure_and_timeout_release_leases_and_notify_once(tmp_path: Path) -> None:
    recorded_cmds: list[list[str]] = []

    def fake_runner(cmd: list[str]) -> tuple[int, str]:
        recorded_cmds.append(list(cmd))
        return 0, '{"ok": true}'

    notifier = OrcaNotifier(runner=fake_runner, temp_dir=tmp_path)
    ex, transport = _make_executor(tmp_path, notifier=notifier)
    original_call = transport.call

    def noop_action(method: str, *args: object) -> object:
        if method == "one.vm.action":
            transport.calls.append((method, args))
            return int(args[1])  # type: ignore[arg-type]
        return original_call(method, *args)

    transport.call = noop_action  # type: ignore[method-assign]

    # 1. Failure transitions op -> failed, releases lease, notifies once
    started_fail = ex.call_tool(
        "vm_lifecycle",
        {
            "vm_ids": 574,
            "action": "poweroff",
            "async_op": True,
            "notify": {"to": "coordinator"},
        },
    )
    op_fail_id = started_fail["results"][0]["op_id"]
    transport.vm_state = 7  # FAILED
    transport.vm_lcm_state = 0
    assert ex.poll_active_ops() == 1
    assert ex.poll_active_ops() == 0
    assert ex.store.get_op(op_fail_id).status == "failed"  # type: ignore[union-attr]
    assert ex.store.active_lease_count() == 0
    assert len(recorded_cmds) == 1

    # 2. Timeout transitions op -> timed_out, releases lease, notifies once
    transport.vm_state = 3
    transport.vm_lcm_state = 16
    started_to = ex.call_tool(
        "vm_lifecycle",
        {
            "vm_ids": 574,
            "action": "poweroff",
            "async_op": True,
            "timeout": 0.01,
            "notify": {"to": "coordinator"},
        },
    )
    op_to_id = started_to["results"][0]["op_id"]
    import time

    time.sleep(0.02)
    assert ex.poll_active_ops() == 1
    assert ex.store.get_op(op_to_id).status == "timed_out"  # type: ignore[union-attr]
    assert ex.store.active_lease_count() == 0
    assert len(recorded_cmds) == 2
