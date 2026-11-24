from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from xmlrpc.server import SimpleXMLRPCServer

import pytest
from typer.testing import CliRunner

from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.cli.app import app
from opennebula_cli.compat.onevm import main as onevm
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import UnsupportedCapabilityError

VM_XML = """<VM><ID>7</ID><NAME>e2e-70-vm</NAME><STATE>3</STATE><LCM_STATE>3</LCM_STATE>
<TEMPLATE><NIC><IP>192.0.2.7</IP></NIC></TEMPLATE><USER_TEMPLATE/></VM>"""
POOL_XML = f"<VM_POOL>{VM_XML}</VM_POOL>"


@pytest.fixture
def opennebula_70_endpoint(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[tuple[str, list[tuple[object, ...]]]]:
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("ONEAPI_PROTOCOL", "xmlrpc")
    calls: list[tuple[object, ...]] = []

    class RecordingServer(SimpleXMLRPCServer):
        def _dispatch(self, method: str, params: tuple[object, ...]) -> object:
            calls.append((method, *params))
            return super()._dispatch(method, params)

    server = RecordingServer(("127.0.0.1", 0), logRequests=False, allow_none=True)
    server.register_function(lambda _session: [True, "7.0.2", 0], "one.system.version")
    server.register_function(
        lambda _session, vm_id, _image_id, _increment, _disk: [True, vm_id, 0], "one.vm.restore"
    )
    server.register_function(
        lambda _session, _filter, _start, _end, _state: [True, POOL_XML, 0],
        "one.vmpool.infoextended",
    )
    server.register_function(lambda _session, _vm_id: [True, VM_XML, 0], "one.vm.info")
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}", calls
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def config(endpoint: str) -> ResolvedConfig:
    return ResolvedConfig(
        context_name="local-7.0",
        connection=ConnectionSettings(endpoint=endpoint),
        auth=ResolvedAuth(
            username="oneadmin",
            secret="test-only",
            source="test",
            raw_session="oneadmin:test-only",
        ),
    )


@pytest.mark.parametrize("backend", ["pyone", "raw"])
def test_previous_server_line_works_with_both_backends(
    opennebula_70_endpoint: tuple[str, list[tuple[object, ...]]], backend: str
) -> None:
    url, _ = opennebula_70_endpoint
    client = OneClient.from_config(config(url), backend=backend)

    assert client.server_info().profile == "7.0"
    assert client.vm.list()[0].state == "ACTIVE"
    assert client.vm.show(7).lcm_state == "RUNNING"
    with pytest.raises(UnsupportedCapabilityError):
        client.require_capability("one.vm.exec")


@pytest.mark.parametrize("backend", ["pyone", "raw"])
def test_70_cli_negotiates_version_and_sends_whole_vm_restore_once(
    runner: CliRunner,
    opennebula_70_endpoint: tuple[str, list[tuple[object, ...]]],
    backend: str,
) -> None:
    url, calls = opennebula_70_endpoint
    result = runner.invoke(
        app,
        [
            "--endpoint",
            url,
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            backend,
            "--output",
            "json",
            "vm",
            "restore",
            "7",
            "18",
        ],
    )
    assert result.exit_code == 0, result.output
    ack = json.loads(result.output)
    assert (ack["resource"], ack["id"], ack["action"]) == ("vm", 7, "restore")
    assert calls == [
        ("one.system.version", "oneadmin:test-only"),
        ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1),
    ]


@pytest.mark.usefixtures("runner")
@pytest.mark.parametrize(
    "selector,error",
    [
        ("--increment=3", "explicit increment selection"),
        ("--disk_id=0", "individual disk selection"),
    ],
)
def test_70_compat_wrapper_refuses_restore_selectors_before_any_rpc(
    opennebula_70_endpoint: tuple[str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    selector: str,
    error: str,
) -> None:
    url, calls = opennebula_70_endpoint
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "onevm",
            "--endpoint",
            url,
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            "raw",
            "restore",
            "7",
            "18",
            selector,
        ],
    )
    with pytest.raises(SystemExit) as exit_info:
        onevm()
    assert exit_info.value.code != 0
    assert error in capsys.readouterr().err
    assert calls == []
