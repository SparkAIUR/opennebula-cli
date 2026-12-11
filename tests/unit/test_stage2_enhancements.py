from __future__ import annotations

import io
import json
import sys
import xmlrpc.client
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any
from xml.etree import ElementTree

import click
import pytest
import yaml
from rich.console import Console
from typer.testing import CliRunner

from opennebula_cli.__main__ import _normalize_root_output_argv
from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.cli.app import app
from opennebula_cli.cli.argv import hoist_global_options
from opennebula_cli.cli.globals import MACHINE_OUTPUTS, OutputMode
from opennebula_cli.compat.common import run_compat
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.renderers import render_output
from opennebula_cli.renderers.base import RenderContext
from opennebula_cli.renderers.selection import transform_output
from opennebula_cli.sdk.exceptions import ApiError, PolicyError, TimeoutError
from opennebula_cli.sdk.models import (
    DATASTORE_STATES,
    DATASTORE_TYPES,
    HOST_STATES,
    IMAGE_STATES,
    IMAGE_TYPES,
    MARKETPLACEAPP_STATES,
    MARKETPLACEAPP_TYPES,
    VNET_STATES,
    Datastore,
    Host,
    Image,
    Vm,
    Vnet,
    validate_vm_wait_states,
)
from opennebula_cli.sdk.models.common import Ack, UpdatePreview, normalize_value
from opennebula_cli.services.cluster import ClusterService
from opennebula_cli.services.datastore import DatastoreService
from opennebula_cli.services.host import HostService
from opennebula_cli.services.image import ImageService
from opennebula_cli.services.official import run_official_command
from opennebula_cli.services.template import TemplateService
from opennebula_cli.services.template_patch import (
    VM_UPDATECONF_SECTIONS,
    build_update_plan,
    merge_template_dicts,
    parse_one_template,
    render_one_template,
)
from opennebula_cli.services.vm import VmService
from opennebula_cli.services.vnet import VnetService
from opennebula_cli.transports.policy import PolicyTransport
from opennebula_cli.waiters.generic import wait_for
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


class _StubTransport:
    def __init__(self, responses: dict[str, object]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, tuple[object, ...]]] = []

    def supports(self, _method: str) -> bool:
        return True

    def call(self, method: str, *args: object) -> Any:
        self.calls.append((method, args))
        response = self._responses.get(method, {})
        if isinstance(response, list):
            if not response:
                return {}
            next_value = response.pop(0)
            if isinstance(next_value, Exception):
                raise next_value
            return next_value
        if isinstance(response, Exception):
            raise response
        return response


# ---------------------------------------------------------------------------
# Item 1: --version / -V and compat --version
# ---------------------------------------------------------------------------


def test_root_version_flags_and_unknown_git_hash(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("opennebula_cli.cli.app.app_version", lambda: "7.4.2")
    monkeypatch.setattr("opennebula_cli.cli.app.git_hash", lambda: "abc1234")

    res_long = runner.invoke(app, ["--version"])
    res_short = runner.invoke(app, ["-V"])
    assert res_long.exit_code == 0
    assert res_short.exit_code == 0
    assert res_long.stdout.strip() == "opennebula-cli 7.4.2 (abc1234)"
    assert res_short.stdout.strip() == "opennebula-cli 7.4.2 (abc1234)"

    monkeypatch.setattr("opennebula_cli.cli.app.git_hash", lambda: "unknown")
    res_unknown = runner.invoke(app, ["--version"])
    assert res_unknown.exit_code == 0
    assert res_unknown.stdout.strip() == "opennebula-cli 7.4.2"


def test_compat_version_flag_rewrites_and_exits_zero(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("opennebula_cli.cli.app.app_version", lambda: "7.4.2")
    monkeypatch.setattr("opennebula_cli.cli.app.git_hash", lambda: "abc1234")
    monkeypatch.setattr(sys, "argv", ["onevm", "--version"])

    with pytest.raises(SystemExit) as exc_info:
        run_compat("vm")

    assert exc_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out.strip() == "opennebula-cli 7.4.2 (abc1234)"


# ---------------------------------------------------------------------------
# Item 2: Decimal & non-JSON type normalization across renderers
# ---------------------------------------------------------------------------


class _SampleStrEnum(StrEnum):
    ALPHA = "alpha"


@dataclass
class _SampleDataclass:
    cpu: Decimal
    when: date


def test_normalize_value_handles_decimals_enums_dates_bytes_xmlrpc_and_dataclasses() -> None:
    payload = {
        "int_dec": Decimal("2613162088"),
        "sci_int": Decimal("1.54864E+8"),
        "frac_dec": Decimal("35.07"),
        "nan_dec": Decimal("NaN"),
        "inf_dec": Decimal("Infinity"),
        "enum": _SampleStrEnum.ALPHA,
        "dt": datetime(2026, 12, 11, 10, 0, tzinfo=UTC),
        "d": date(2026, 12, 11),
        "path": Path("/tmp/test.one"),
        "raw_bytes": b"hello",
        "tag_set": {"z"},
        "xml_dt": xmlrpc.client.DateTime("20261211T10:00:00"),
        "xml_bin": xmlrpc.client.Binary(b"abc"),
        "dc": _SampleDataclass(cpu=Decimal("4.5"), when=date(2026, 1, 1)),
    }
    normalized = normalize_value(payload)
    assert normalized["int_dec"] == 2613162088
    assert isinstance(normalized["int_dec"], int)
    assert normalized["sci_int"] == 154864000
    assert isinstance(normalized["sci_int"], int)
    assert normalized["frac_dec"] == 35.07
    assert isinstance(normalized["frac_dec"], float)
    assert normalized["nan_dec"] == "NaN"
    assert normalized["inf_dec"] == "Infinity"
    assert normalized["enum"] == "alpha" and type(normalized["enum"]) is str
    assert normalized["dt"] == "2026-12-11T10:00:00+00:00"
    assert normalized["d"] == "2026-12-11"
    assert normalized["path"] == "/tmp/test.one"
    assert normalized["raw_bytes"] == "hello"
    assert normalized["tag_set"] == ["z"]
    assert normalized["xml_dt"] == "20261211T10:00:00"
    assert normalized["xml_bin"] == "YWJj"
    assert normalized["dc"] == {"cpu": 4.5, "when": "2026-01-01"}


@pytest.mark.parametrize("output", ["json", "jsonl", "yaml", "xml", "csv", "raw", "table"])
def test_all_renderers_and_selection_handle_decimal_without_crashing(output: str) -> None:
    data = [{"ID": 574, "MONITORING": {"CPU": Decimal("35.07"), "MEM": Decimal("5643728.0")}}]
    stream = io.StringIO()
    render_output(
        data,
        ctx=RenderContext(
            console=Console(file=stream, force_terminal=False, color_system=None),
            output=output,
            interactive=output == "table",
            no_pager=True,
            resource="vm",
        ),
    )
    text = stream.getvalue()
    if output in {"json", "raw"}:
        assert json.loads(text)[0]["MONITORING"]["CPU"] == 35.07
    elif output == "yaml":
        assert yaml.safe_load(text)[0]["MONITORING"]["CPU"] == 35.07

    assert (
        transform_output(
            data[0],
            value_path="MONITORING.CPU",
            select_fields=None,
            filter_expression=None,
            sort_field=None,
        )
        == 35.07
    )
    assert transform_output(
        data[0],
        value_path=None,
        select_fields="ID,MONITORING.CPU",
        filter_expression=None,
        sort_field=None,
    ) == {"ID": 574, "MONITORING.CPU": 35.07}


# ---------------------------------------------------------------------------
# Item 3: poweroff --wait fix, fail_predicate, TimeoutError, lifecycle --wait
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("state", "lcm_state", "expected"),
    [
        ("ACTIVE", "SHUTDOWN_POWEROFF", False),
        ("ACTIVE", "BOOT_POWEROFF", False),
        ("ACTIVE", "HOTPLUG_PROLOG_POWEROFF", False),
        ("ACTIVE", "BACKUP_POWEROFF", False),
        ("ACTIVE", "DISK_RESIZE_POWEROFF", False),
        ("FAILED", "LCM_INIT", False),
        ("DONE", "LCM_INIT", False),
        ("POWEROFF", "LCM_INIT", True),
        ("POWEROFF", None, True),
    ],
)
def test_is_powered_off_rejects_transitional_and_failure_states(
    state: str, lcm_state: str | None, expected: bool
) -> None:
    vm = Vm(id=574, name="test", state=state, lcm_state=lcm_state)
    assert is_powered_off(vm) is expected


def test_wait_for_aborts_immediately_on_fail_predicate_and_reports_last_state_on_timeout() -> None:
    states = iter(
        [
            Vm(id=9, name="vm", state="ACTIVE", lcm_state="SHUTDOWN_POWEROFF"),
            Vm(id=9, name="vm", state="FAILED", lcm_state="LCM_INIT"),
        ]
    )
    with pytest.raises(ApiError, match="FAILED"):
        wait_for(
            resource="vm",
            resource_id=9,
            fetch=lambda: next(states),
            predicate=is_powered_off,
            fail_predicate=vm_failure_reason,
            state_label=lambda vm: f"{vm.state}/{vm.lcm_state or '-'}",
            timeout=10.0,
            poll_interval=0.0,
            show_progress=False,
        )

    with pytest.raises(TimeoutError, match=r"Timed out after 0s .* \(last state: ACTIVE/RUNNING\)"):
        wait_for(
            resource="vm",
            resource_id=9,
            fetch=lambda: Vm(id=9, name="vm", state="ACTIVE", lcm_state="RUNNING"),
            predicate=is_powered_off,
            fail_predicate=vm_failure_reason,
            state_label=lambda vm: f"{vm.state}/{vm.lcm_state or '-'}",
            timeout=0.0,
            poll_interval=0.0,
            show_progress=False,
        )


def test_vm_lifecycle_predicates_and_service_wait_methods() -> None:
    assert is_running(Vm(id=1, name="v", state="ACTIVE", lcm_state="RUNNING"))
    assert is_undeployed(Vm(id=1, name="v", state="UNDEPLOYED", lcm_state="LCM_INIT"))
    assert is_terminated(Vm(id=1, name="v", state="DONE", lcm_state="LCM_INIT"))
    assert is_suspended(Vm(id=1, name="v", state="SUSPENDED", lcm_state="LCM_INIT"))
    assert is_stopped(Vm(id=1, name="v", state="STOPPED", lcm_state="LCM_INIT"))
    assert is_migrated(
        Vm(id=1, name="v", state="POWEROFF", lcm_state="LCM_INIT", host_id=4),
        target_host_id=4,
        expected_state="POWEROFF",
    )
    assert not is_resize_settled(
        Vm(id=1, name="v", state="ACTIVE", lcm_state="HOTPLUG_RESIZE")
    )
    assert is_resize_settled(Vm(id=1, name="v", state="ACTIVE", lcm_state="RUNNING"))

    transport = _StubTransport(
        {
            "one.vm.action": True,
            "one.vm.migrate": True,
            "one.vm.resize": True,
            "one.vm.info": [
                {"ID": 9, "NAME": "v", "STATE": 3, "LCM_STATE": 18},  # SHUTDOWN_POWEROFF
                {"ID": 9, "NAME": "v", "STATE": 8, "LCM_STATE": 0},   # POWEROFF
                {"ID": 9, "NAME": "v", "STATE": 3, "LCM_STATE": 3},   # resume -> RUNNING
                {"ID": 9, "NAME": "v", "STATE": 3, "LCM_STATE": 3},   # reboot -> RUNNING
                {"ID": 9, "NAME": "v", "STATE": 9, "LCM_STATE": 0},   # UNDEPLOYED
                {"ID": 9, "NAME": "v", "STATE": 6, "LCM_STATE": 0},   # DONE
                {"ID": 9, "NAME": "v", "STATE": 5, "LCM_STATE": 0},   # SUSPENDED
                {"ID": 9, "NAME": "v", "STATE": 4, "LCM_STATE": 0},   # STOPPED
                {
                    "ID": 9,
                    "NAME": "v",
                    "STATE": 8,
                    "LCM_STATE": 0,
                    "HISTORY_RECORDS": {"HISTORY": {"HID": "4", "HOSTNAME": "hv4"}},
                },  # migrate --poff -> host 4 POWEROFF
                {"ID": 9, "NAME": "v", "STATE": 3, "LCM_STATE": 3},   # resize settled
            ],
        }
    )
    vm = VmService(transport)
    assert (
        vm.poweroff(9, wait=True, poll_interval=0, show_progress=False).state
        == "POWEROFF/LCM_INIT"
    )
    assert vm.resume(9, wait=True, poll_interval=0, show_progress=False).state == "ACTIVE/RUNNING"
    assert vm.reboot(9, wait=True, poll_interval=0, show_progress=False).state == "ACTIVE/RUNNING"
    assert (
        vm.undeploy(9, hard=True, wait=True, poll_interval=0, show_progress=False).state
        == "UNDEPLOYED/LCM_INIT"
    )
    assert vm.terminate(9, wait=True, poll_interval=0, show_progress=False).state == "DONE/LCM_INIT"
    assert (
        vm.suspend(9, wait=True, poll_interval=0, show_progress=False).state
        == "SUSPENDED/LCM_INIT"
    )
    assert vm.stop(9, wait=True, poll_interval=0, show_progress=False).state == "STOPPED/LCM_INIT"
    assert (
        vm.migrate(9, 4, poff=True, wait=True, poll_interval=0, show_progress=False).state
        == "POWEROFF/LCM_INIT"
    )
    assert (
        vm.resize(9, 'CPU = "4"', wait=True, poll_interval=0, show_progress=False).state
        == "ACTIVE/RUNNING"
    )
    assert ("one.vm.migrate", (9, 4, False, False, -1, 1)) in transport.calls
    assert ("one.vm.action", ("undeploy-hard", 9)) in transport.calls


def test_template_instantiate_wait_and_batch_duration_flags(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _StubTransport(
        {
            "one.template.instantiate": 77,
            "one.vm.info": [
                {"ID": 77, "NAME": "inst", "STATE": 3, "LCM_STATE": 2},
                {"ID": 77, "NAME": "inst", "STATE": 3, "LCM_STATE": 3},
            ],
        }
    )
    res = TemplateService(transport).instantiate(
        24, name="inst", wait=True, timeout=5, poll_interval=0, show_progress=False
    )
    assert res.id == 77
    assert res.state == "ACTIVE/RUNNING"

    seen: list[tuple[int, float]] = []
    vm_stub = SimpleNamespace(
        poweroff=lambda vm_id, **kw: seen.append((vm_id, kw["timeout"]))
        or Ack(resource="vm", id=vm_id, action="poweroff")
    )
    monkeypatch.setattr(
        "opennebula_cli.cli.state.AppState.client", lambda _self: SimpleNamespace(vm=vm_stub)
    )
    cli_res = runner.invoke(app, ["vm", "poweroff", "42", "--timeout", "5m"])
    assert cli_res.exit_code == 0, cli_res.output
    assert seen == [(42, 300.0)]


# ---------------------------------------------------------------------------
# Item 4: Fail-fast validation on vm wait
# ---------------------------------------------------------------------------


def _flat_cli_text(raw: str) -> str:
    cleaned = click.unstyle(raw)
    for ch in "│╭╮╰╯─":
        cleaned = cleaned.replace(ch, " ")
    return " ".join(cleaned.split())


def test_vm_wait_fail_fast_state_validation(runner: CliRunner) -> None:
    res = runner.invoke(app, ["vm", "wait", "574", "--state", "RUNNING", "--timeout", "5"])
    assert res.exit_code == 2
    flat = _flat_cli_text(res.output)
    assert "LCM state, not a VM state" in flat
    assert "--state ACTIVE --lcm-state RUNNING" in flat

    res_swap = runner.invoke(
        app, ["vm", "wait", "574", "--state", "ACTIVE", "--lcm-state", "POWEROFF"]
    )
    assert res_swap.exit_code == 2
    assert "Try '--state POWEROFF'" in _flat_cli_text(res_swap.output)

    res_typo = runner.invoke(app, ["vm", "wait", "574", "--state", "POWROFF"])
    assert res_typo.exit_code == 2
    assert "POWEROFF" in _flat_cli_text(res_typo.output)

    assert validate_vm_wait_states(None, "running") == ("ACTIVE", "RUNNING")
    with pytest.raises(ValueError, match="LCM state"):
        VmService(_StubTransport({})).wait_state(574, state="RUNNING")


# ---------------------------------------------------------------------------
# Item 5 + Bonus 1 & 2: 7.4.2 state/type enums and Vm.host extraction
# ---------------------------------------------------------------------------


def test_742_enums_and_vm_latest_history_host_extraction() -> None:
    assert HOST_STATES[2] == "MONITORED"
    assert IMAGE_STATES[8] == "USED_PERS"
    assert IMAGE_TYPES[2] == "DATABLOCK"
    assert IMAGE_TYPES[6] == "BACKUP"
    assert IMAGE_TYPES[7] == "FILESYSTEM"
    assert DATASTORE_STATES[0] == "READY"
    assert DATASTORE_TYPES[3] == "BACKUP"
    assert VNET_STATES[1] == "READY"
    assert MARKETPLACEAPP_STATES[1] == "READY"
    assert MARKETPLACEAPP_TYPES[3] == "SERVICE_TEMPLATE"

    host = Host.from_raw({"ID": "0", "NAME": "hv-0", "STATE": "2"})
    assert (host.state, host.state_id) == ("MONITORED", 2)

    img = Image.from_raw({"ID": "1", "NAME": "disk", "STATE": "8", "TYPE": "2"})
    assert (img.state, img.state_id, img.type) == ("USED_PERS", 8, "DATABLOCK")

    ds = Datastore.from_raw({"ID": "9", "NAME": "VeeamDS", "STATE": "0", "TYPE": "3"})
    assert (ds.state, ds.state_id, ds.type) == ("READY", 0, "BACKUP")

    vnet = Vnet.from_raw({"ID": "11", "NAME": "lan", "STATE": "1", "VN_MAD": "bridge"})
    assert (vnet.state, vnet.state_id) == ("READY", 1)

    vm_multi = Vm.from_raw(
        {
            "ID": "574",
            "NAME": "app",
            "STATE": "3",
            "LCM_STATE": "3",
            "HISTORY_RECORDS": {
                "HISTORY": [
                    {"HID": "1", "HOSTNAME": "hv-old"},
                    {"HID": "5", "HOSTNAME": "hv-new"},
                ]
            },
        }
    )
    assert vm_multi.host == "hv-new"
    assert vm_multi.host_id == 5

    vm_single = Vm.from_raw(
        {
            "ID": "575",
            "NAME": "app2",
            "STATE": "3",
            "LCM_STATE": "3",
            "HISTORY_RECORDS": {"HOSTNAME": "hv-fixture"},
        }
    )
    assert vm_single.host == "hv-fixture"


# ---------------------------------------------------------------------------
# Item 6: list_full, list scoping, official XML root tags, --filter safety
# ---------------------------------------------------------------------------


def test_list_scoping_and_list_full_across_services(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    transport = _StubTransport(
        {
            "one.vmpool.infoextended": {
                "VM": [{"ID": "1", "NAME": "a", "STATE": "3", "LCM_STATE": "3"}]
            },
            "one.hostpool.info": {"HOST": [{"ID": "0", "NAME": "hv", "STATE": "2"}]},
            "one.imagepool.info": {"IMAGE": [{"ID": "2", "NAME": "im", "STATE": "1", "TYPE": "0"}]},
            "one.templatepool.info": {"VMTEMPLATE": [{"ID": "3", "NAME": "tpl"}]},
            "one.vnpool.info": {"VNET": [{"ID": "4", "NAME": "net", "STATE": "1"}]},
            "one.datastorepool.info": {
                "DATASTORE": [{"ID": "5", "NAME": "ds", "STATE": "0", "TYPE": "3"}]
            },
            "one.clusterpool.info": {"CLUSTER": [{"ID": "0", "NAME": "default"}]},
        }
    )
    assert VmService(transport).list_full(filter_flag=-3, state=-2)[0]["ID"] == "1"
    assert HostService(transport).list_full()[0]["STATE"] == "2"
    assert ImageService(transport).list_full(filter_flag=-1)[0]["TYPE"] == "0"
    assert TemplateService(transport).list_full(filter_flag=-3)[0]["NAME"] == "tpl"
    assert VnetService(transport).list_full(filter_flag=-4)[0]["STATE"] == "1"
    assert DatastoreService(transport).list_full()[0]["TYPE"] == "3"
    assert ClusterService(transport).list_full()[0]["NAME"] == "default"

    client_stub = SimpleNamespace(
        vm=VmService(transport),
        template=TemplateService(transport),
        image=ImageService(transport),
        vnet=VnetService(transport),
    )
    monkeypatch.setattr("opennebula_cli.cli.state.AppState.client", lambda _self: client_stub)
    transport.calls.clear()
    res = runner.invoke(
        app,
        [
            "--official-schema",
            "--output",
            "xml",
            "vm",
            "list",
            "--scope",
            "mine",
            "--all-states",
        ],
    )
    assert res.exit_code == 0, res.output
    assert ("one.vmpool.infoextended", (-3, -1, -1, -2)) in transport.calls
    root = ElementTree.fromstring(res.output)
    assert root.tag == "VM_POOL"
    assert len(root.findall("./VM")) == 1
    assert "<item>" not in res.output


def test_xml_renderer_skips_text_and_attribute_pseudo_keys() -> None:
    stream = io.StringIO()
    render_output(
        [{"ID": "574", "TEMPLATE": {"#text": "\n  \n", "@mode": "v1", "CPU": "4"}}],
        ctx=RenderContext(
            console=Console(file=stream, force_terminal=False, color_system=None),
            output="xml",
            interactive=False,
            no_pager=True,
            resource="vm",
            official_schema=True,
        ),
    )
    root = ElementTree.fromstring(stream.getvalue())
    assert root.tag == "VM_POOL"
    assert root.find("./VM/TEMPLATE").attrib["mode"] == "v1"
    assert root.findtext("./VM/TEMPLATE/CPU") == "4"
    assert "<#text>" not in stream.getvalue()


def test_filter_skips_items_missing_nested_keys() -> None:
    items = [
        {"id": 1, "template": {"CONTEXT": {"ROLE": "db"}}},
        {"id": 2, "template": {}},
        {"id": 3},
    ]
    filtered = transform_output(
        items,
        value_path=None,
        select_fields=None,
        filter_expression="template.context.role=db",
        sort_field=None,
    )
    assert filtered == [items[0]]


# ---------------------------------------------------------------------------
# Item 8 + Bonus 4: Safe vm updateconf, vm update, template update
# ---------------------------------------------------------------------------


def test_vm_updateconf_and_template_update_safety_merge_and_dry_run(tmp_path: Path) -> None:
    current_vm = {
        "ID": "574",
        "NAME": "app",
        "STATE": "8",
        "LCM_STATE": "0",
        "TEMPLATE": {
            "OS": {"ARCH": "x86_64", "BOOT": "disk0"},
            "FEATURES": {"ACPI": "yes"},
            "CONTEXT": {"NETWORK": "YES"},
        },
        "USER_TEMPLATE": {"NOTE": "keep"},
    }
    current_tpl = {
        "ID": "24",
        "NAME": "base",
        "TEMPLATE": {
            "OS": {"ARCH": "x86_64", "BOOT": "disk0"},
            "FEATURES": {"ACPI": "yes"},
        },
    }
    transport = _StubTransport(
        {
            "one.vm.info": current_vm,
            "one.vm.updateconf": True,
            "one.vm.update": True,
            "one.template.info": current_tpl,
            "one.template.update": True,
        }
    )

    # 1. Explicit 3rd arg = 1 via --set
    vm_svc = VmService(transport)
    ack = vm_svc.updateconf(574, set_values=["FEATURES.GUEST_AGENT=yes"])
    assert ack == Ack(resource="vm", id=574, action="updateconf")
    assert transport.calls[-1][0] == "one.vm.updateconf"
    assert transport.calls[-1][1][2] == 1  # explicit append mode!
    assert 'GUEST_AGENT = "yes"' in str(transport.calls[-1][1][1])

    # 2. Official runner also passes explicit 3rd arg
    run_official_command(transport, "vm", "updateconf", ["574", "--raw", "CPU = 2", "--append"])
    assert transport.calls[-1] == ("one.vm.updateconf", (574, "CPU = 2\n", 1))

    # 3. Unguarded file replace fails fast listing omitted managed sections
    partial_file = tmp_path / "partial.one"
    partial_file.write_text('FEATURES = [ GUEST_AGENT = "yes" ]\n', encoding="utf-8")
    with pytest.raises(ApiError, match="OS, CONTEXT"):
        vm_svc.updateconf(574, template_body=partial_file.read_text(encoding="utf-8"))

    # 4. --replace explicitly sends 0
    vm_svc.updateconf(574, template_body=partial_file.read_text(encoding="utf-8"), replace=True)
    assert transport.calls[-1][1][2] == 0

    # 5. template update --patch / --set preserves sibling vector keys via read-merge-write
    tpl_svc = TemplateService(transport)
    tpl_svc.update(24, set_values=["OS.MACHINE=pc-q35-8.2"], patch=True)
    method, args = transport.calls[-1]
    assert method == "one.template.update"
    assert args[2] == 1
    assert 'ARCH = "x86_64"' in str(args[1])
    assert 'BOOT = "disk0"' in str(args[1])
    assert 'MACHINE = "pc-q35-8.2"' in str(args[1])

    # 6. --dry-run works under PolicyTransport without calling mutating RPCs
    policy = PolicyTransport(
        _StubTransport({"one.vm.info": current_vm, "one.system.version": "7.4.2"}),
        context="spark-prod",
    )
    preview = VmService(policy).updateconf(
        574, set_values=["FEATURES.GUEST_AGENT=yes"], dry_run=True
    )
    assert isinstance(preview, UpdatePreview)
    assert preview.dry_run is True
    assert preview.mode == "merge"
    assert "+FEATURES" in preview.diff or "GUEST_AGENT" in preview.diff
    with pytest.raises(PolicyError):
        VmService(policy).updateconf(574, set_values=["FEATURES.GUEST_AGENT=yes"])


# ---------------------------------------------------------------------------
# Item 9: Global option hoisting, NoSuchOption hint, debug traceback, doctor
# ---------------------------------------------------------------------------


def test_hoist_global_options_stops_at_double_dash_and_preserves_display_flags() -> None:
    assert hoist_global_options(["vm", "list", "--full", "--output", "json"]) == [
        "--output",
        "json",
        "--full",
        "vm",
        "list",
    ]
    assert hoist_global_options(["vm", "exec", "42", "--", "--output", "json"]) == [
        "vm",
        "exec",
        "42",
        "--",
        "--output",
        "json",
    ]
    assert _normalize_root_output_argv(["vm", "list", "--compact"]) == ["--compact", "vm", "list"]


def test_misplaced_global_option_emits_placement_hint(runner: CliRunner) -> None:
    res = runner.invoke(app, ["vm", "list", "--context", "prod"])
    assert res.exit_code == 2
    assert "global option" in click.unstyle(res.output)
    assert "one --context <resource> <verb>" in click.unstyle(res.output)


def test_output_mode_enum_alignment_and_debug_traceback(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert OutputMode.JSONL in MACHINE_OUTPUTS
    assert OutputMode.PLAIN in MACHINE_OUTPUTS
    assert OutputMode.HUMAN not in MACHINE_OUTPUTS

    def _boom(_self: Any) -> Any:
        raise ApiError("simulated boom")

    monkeypatch.setattr("opennebula_cli.cli.state.AppState.client", _boom)
    res = runner.invoke(app, ["--debug", "vm", "list"])
    assert res.exit_code == 12
    assert "Traceback (most recent call last)" in res.output
    assert "simulated boom" in res.output


def test_doctor_reports_cli_version_git_hash_and_check_services(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    class _OkHandler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            self.send_response(204)
            self.end_headers()

        def log_message(self, _format: str, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), _OkHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        cfg = ResolvedConfig(
            context_name="test-ctx",
            connection=ConnectionSettings(
                endpoint="http://127.0.0.1:2633/RPC2",
                service_endpoints={"oneflow": f"http://{host}:{port}/service"},
            ),
            auth=ResolvedAuth(
                username="oneadmin",
                secret="secret",
                source="test",
                raw_session="oneadmin:secret",
            ),
        )
        client_stub = SimpleNamespace(
            server_info=lambda: SimpleNamespace(
                endpoint="http://127.0.0.1:2633/RPC2",
                version="7.4.2",
                profile="7.4",
                transport="pyone",
            )
        )
        monkeypatch.setattr("opennebula_cli.cli.state.AppState.client", lambda _self: client_stub)
        monkeypatch.setattr("opennebula_cli.cli.state.AppState.resolve_config", lambda _self: cfg)

        res = runner.invoke(app, ["--output", "json", "doctor", "--check-services"])
        assert res.exit_code == 0, res.output
        payload = json.loads(res.stdout)
        assert "cli_version" in payload
        assert "git_hash" in payload
        assert payload["services"]["oneflow"]["reachable"] is True
        assert payload["services"]["oneflow"]["status_code"] == 204
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


# ---------------------------------------------------------------------------
# Stage 3 Review Regression Tests
# ---------------------------------------------------------------------------


def test_template_patch_multiline_quotes_escaped_backslashes_and_repeated_vectors() -> None:
    raw = (
        "# top comment\n"
        'START_SCRIPT = "#!/bin/sh\n'
        "# keep comment inside script\n"
        'echo \\"hi\\\\there\\""\n'
        'PCI = [ VENDOR = "10de", DEVICE = "2204" ]\n'
        'PCI = [ VENDOR = "8086", DEVICE = "1521" ]\n'
        'RAW = [ TYPE = "kvm", DATA = "<devices/>" ]\n'
    )
    parsed = parse_one_template(raw)
    assert parsed["START_SCRIPT"] == '#!/bin/sh\n# keep comment inside script\necho "hi\\there"'
    assert isinstance(parsed["PCI"], list) and len(parsed["PCI"]) == 2
    assert parsed["RAW"] == {"TYPE": "kvm", "DATA": "<devices/>"}

    rendered = render_one_template(parsed)
    assert rendered.count("PCI = [") == 2
    reparsed = parse_one_template(rendered)
    assert reparsed["START_SCRIPT"] == parsed["START_SCRIPT"]
    assert reparsed["PCI"] == parsed["PCI"]

    with pytest.raises(ApiError, match="repeated section"):
        merge_template_dicts(parsed, {"PCI": {"VENDOR": "1234"}}, merge_vectors=True)

    single_list_merged = merge_template_dicts(
        {"PCI": [{"VENDOR": "10de", "DEVICE": "2204"}]},
        {"PCI": {"DEVICE": "2208"}},
        merge_vectors=True,
    )
    assert single_list_merged["PCI"] == {"VENDOR": "10de", "DEVICE": "2208"}


def test_update_plan_scopes_vm_updateconf_diff_and_template_append_vector_replace() -> None:
    full_vm_template = {
        "VMID": "574",
        "MEMORY": "8192",
        "DISK": [{"DISK_ID": "0", "CEPH_SECRET": "super-secret"}],
        "FEATURES": {"ACPI": "yes", "GUEST_AGENT": "NO"},
        "OS": {"ARCH": "x86_64", "BOOT": "disk0"},
    }
    merge_plan = build_update_plan(
        resource="vm",
        resource_id=574,
        action="updateconf",
        current_section=full_vm_template,
        managed_sections=VM_UPDATECONF_SECTIONS,
        raw_text=None,
        set_items=["FEATURES.GUEST_AGENT=yes"],
    )
    assert "DISK" not in merge_plan.diff
    assert "super-secret" not in merge_plan.diff
    assert "MEMORY" not in merge_plan.diff
    assert merge_plan.changes == {"added": [], "updated": ["FEATURES.GUEST_AGENT"], "removed": []}

    replace_plan = build_update_plan(
        resource="vm",
        resource_id=574,
        action="updateconf",
        current_section=full_vm_template,
        managed_sections=VM_UPDATECONF_SECTIONS,
        raw_text='FEATURES = [ ACPI = "yes" ]\n',
        set_items=(),
        replace=True,
    )
    assert "DISK" not in replace_plan.changes["removed"]
    assert "MEMORY" not in replace_plan.changes["removed"]
    assert replace_plan.changes["removed"] == ["FEATURES.GUEST_AGENT", "OS.ARCH", "OS.BOOT"]

    tpl_append_plan = build_update_plan(
        resource="template",
        resource_id=24,
        action="update",
        current_section={"OS": {"ARCH": "x86_64", "BOOT": "disk0"}},
        managed_sections=None,
        raw_text='OS = [ MACHINE = "pc-q35-8.2" ]\n',
        set_items=(),
        append=True,
        merge_vectors_on_patch=True,
    )
    assert tpl_append_plan.changes == {
        "added": ["OS.MACHINE"],
        "updated": [],
        "removed": ["OS.ARCH", "OS.BOOT"],
    }


def test_piped_stdin_ignored_when_set_or_inline_resize_flags_used(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []
    vm_stub = SimpleNamespace(
        updateconf=lambda vm_id, **kw: calls.append(("updateconf", kw))
        or Ack(resource="vm", id=vm_id, action="updateconf"),
        resize=lambda vm_id, body, **kw: calls.append(("resize", {"body": body, **kw}))
        or Ack(resource="vm", id=vm_id, action="resize"),
    )
    tpl_stub = SimpleNamespace(
        update=lambda tpl_id, **kw: calls.append(("tpl_update", kw))
        or Ack(resource="template", id=tpl_id, action="update"),
    )
    monkeypatch.setattr(
        "opennebula_cli.cli.state.AppState.client",
        lambda _self: SimpleNamespace(vm=vm_stub, template=tpl_stub),
    )

    res_conf = runner.invoke(
        app,
        ["vm", "updateconf", "574", "--set", "FEATURES.GUEST_AGENT=yes"],
        input="GARBAGE_FROM_PIPED_STDIN = 1\n",
    )
    assert res_conf.exit_code == 0, res_conf.output
    assert calls[-1][1]["template_body"] is None

    res_tpl = runner.invoke(
        app,
        ["template", "update", "24", "--set", "OS.MACHINE=pc-q35-8.2"],
        input="GARBAGE_FROM_PIPED_STDIN = 1\n",
    )
    assert res_tpl.exit_code == 0, res_tpl.output
    assert calls[-1][1]["template_body"] is None

    res_resize = runner.invoke(
        app,
        ["vm", "resize", "574", "--cpu", "4"],
        input="GARBAGE_FROM_PIPED_STDIN = 1\n",
    )
    assert res_resize.exit_code == 0, res_resize.output
    assert "GARBAGE" not in calls[-1][1]["body"]
    assert 'CPU = "4"' in calls[-1][1]["body"]

    res_explicit = runner.invoke(
        app,
        ["vm", "updateconf", "574", "-", "--append"],
        input='FEATURES = [ GUEST_AGENT = "yes" ]\n',
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    assert calls[-1][1]["template_body"] == 'FEATURES = [ GUEST_AGENT = "yes" ]\n'


@pytest.mark.parametrize(
    "cli_args",
    [
        ["vm", "resize", "574", "--cpu", "4"],
        ["vm", "updateconf", "574", "--set", "FEATURES.GUEST_AGENT=yes"],
        ["vm", "migrate", "574", "3"],
        ["vm", "update", "574", "--set", "NOTE=test"],
        ["vm", "undeploy", "574"],
        ["vm", "terminate", "574"],
        ["vm", "suspend", "574"],
        ["vm", "stop", "574"],
        ["template", "update", "24", "--set", "OS.MACHINE=pc-q35-8.2"],
    ],
)
def test_promoted_mutations_enforce_mutation_policy_deny_with_exit_16(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, cli_args: list[str]
) -> None:
    policy = PolicyTransport(
        _StubTransport({"one.vm.info": {}, "one.template.info": {}, "one.system.version": "7.4.2"}),
        context="spark-prod",
    )
    client_stub = SimpleNamespace(vm=VmService(policy), template=TemplateService(policy))
    monkeypatch.setattr("opennebula_cli.cli.state.AppState.client", lambda _self: client_stub)

    res = runner.invoke(app, cli_args)
    assert res.exit_code == 16, res.output
    assert "denies mutating method" in res.output


def test_invalid_vm_id_batch_exits_cleanly_with_code_2(runner: CliRunner) -> None:
    res = runner.invoke(app, ["vm", "stop", "abc"])
    assert res.exit_code == 2
    assert "Traceback" not in res.output


def test_hoist_global_options_skips_non_hoisted_values_and_compat_wrappers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert hoist_global_options(["--password", "--full", "vm", "list"]) == [
        "--password",
        "--full",
        "vm",
        "list",
    ]
    assert hoist_global_options(["--filter", "--output", "vm", "list", "--compact"]) == [
        "--compact",
        "--filter",
        "--output",
        "vm",
        "list",
    ]

    monkeypatch.setattr("opennebula_cli.cli.app.app_version", lambda: "7.4.2")
    monkeypatch.setattr("opennebula_cli.cli.app.git_hash", lambda: "abc1234")
    for bin_name, resource in (
        ("onehost", "host"),
        ("oneimage", "image"),
        ("onetemplate", "template"),
    ):
        monkeypatch.setattr(sys, "argv", [bin_name, "-V"])
        with pytest.raises(SystemExit) as exc_info:
            run_compat(resource)
        assert exc_info.value.code == 0
        assert capsys.readouterr().out.strip() == "opennebula-cli 7.4.2 (abc1234)"

    host_stub = SimpleNamespace(list=lambda: [Host(id=0, name="hv0", state="MONITORED")])
    monkeypatch.setattr(
        "opennebula_cli.cli.state.AppState.client", lambda _self: SimpleNamespace(host=host_stub)
    )
    monkeypatch.setattr(sys, "argv", ["onehost", "list", "--output", "json"])
    with pytest.raises(SystemExit) as list_exc:
        run_compat("host")
    assert list_exc.value.code == 0
    assert json.loads(capsys.readouterr().out)[0]["name"] == "hv0"


def test_xml_official_schema_single_object_and_repeated_lists() -> None:
    stream = io.StringIO()
    render_output(
        {
            "ID": "574",
            "TEMPLATE": {
                "DISK": [{"DISK_ID": "0"}, {"DISK_ID": "1"}],
                "PCI": [{"VENDOR": "10de"}, {"VENDOR": "8086"}],
                "RAW": [{"TYPE": "kvm"}, {"TYPE": "kvm"}],
            },
            "HISTORY_RECORDS": {"HISTORY": [{"HID": "1"}, {"HID": "5"}]},
        },
        ctx=RenderContext(
            console=Console(file=stream, force_terminal=False, color_system=None),
            output="xml",
            interactive=False,
            no_pager=True,
            resource="vm",
            official_schema=True,
        ),
    )
    xml_text = stream.getvalue()
    root = ElementTree.fromstring(xml_text)
    assert root.tag == "VM"
    assert "<item>" not in xml_text
    assert [n.text for n in root.findall("./TEMPLATE/DISK/DISK_ID")] == ["0", "1"]
    assert [n.text for n in root.findall("./TEMPLATE/PCI/VENDOR")] == ["10de", "8086"]
    assert len(root.findall("./TEMPLATE/RAW")) == 2
    assert [n.text for n in root.findall("./HISTORY_RECORDS/HISTORY/HID")] == ["1", "5"]


def test_normalize_decimal_overflow_falls_back_to_string() -> None:
    huge = Decimal("1" + "0" * 400 + ".5")
    assert normalize_value(huge) == str(huge)
    assert isinstance(normalize_value(huge), str)
