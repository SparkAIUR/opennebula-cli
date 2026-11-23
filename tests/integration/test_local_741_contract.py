"""Local wire contracts for supported OpenNebula 7.4 patch versions.

These fixtures exercise real XML-RPC serialization through each backend. They
do not constitute validation against a running OpenNebula server.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from threading import Thread
from xmlrpc.server import SimpleXMLRPCServer

import pytest
from typer.testing import CliRunner

from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.cli.app import app
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import ApiError, ApiFault
from opennebula_cli.sdk.models.common import Ack

VM_XML = """<VM><ID>7</ID><NAME>e2e-741-vm</NAME><STATE>3</STATE><LCM_STATE>3</LCM_STATE>
<TEMPLATE/><USER_TEMPLATE/></VM>"""
IMAGE_XML = "<IMAGE><ID>13</ID><NAME>e2e-empty-template</NAME><STATE>1</STATE><TEMPLATE/></IMAGE>"
RESTORE_OPTIONS = (
    'NO_NIC = "YES"\nNO_IP = "YES"\nNAME = "e2e-restored"\nINCREMENT_ID = "0"\nDISK_ID = "1"\n'
)


@pytest.fixture(params=["7.4.0", "7.4.1", "7.4.2"])
def endpoint(request: pytest.FixtureRequest) -> Iterator[tuple[str, str, list[tuple[object, ...]]]]:
    server = SimpleXMLRPCServer(("127.0.0.1", 0), logRequests=False, allow_none=True)
    version = request.param
    calls: list[tuple[object, ...]] = []
    server.register_function(lambda _session: [True, version, 0], "one.system.version")
    server.register_function(lambda _session, _vm_id: [True, VM_XML, 0], "one.vm.info")
    server.register_function(
        lambda _session, _filter, _start, _end: [True, f"<IMAGE_POOL>{IMAGE_XML}</IMAGE_POOL>", 0],
        "one.imagepool.info",
    )
    server.register_function(lambda _session, _image_id: [True, IMAGE_XML, 0], "one.image.info")

    def restore(session: str, image_id: int, datastore_id: int, options: str) -> list[object]:
        calls.append(("one.image.restore", session, image_id, datastore_id, options))
        if image_id == 13:
            return [False, "Not authorized to restore image", 0x0200, image_id, 0]
        return [True, "42 51 52", 0]

    def vmgroup_add(session: str, vm_id: int, group_id: int, role: str) -> list[object]:
        calls.append(("one.vm.vmgroupadd", session, vm_id, group_id, role))
        return [False, "VM is already part of a VM Group", 0x0800, vm_id, 0]

    server.register_function(restore, "one.image.restore")
    server.register_function(vmgroup_add, "one.vm.vmgroupadd")
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}", version, calls
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.fixture(params=["pyone", "raw", "auto"])
def client(
    request: pytest.FixtureRequest, endpoint: tuple[str, str, list[tuple[object, ...]]]
) -> OneClient:
    url, _, _ = endpoint
    config = ResolvedConfig(
        context_name="local-7.4",
        connection=ConnectionSettings(endpoint=url),
        auth=ResolvedAuth(
            username="oneadmin",
            secret="test-only",
            source="test",
            raw_session="oneadmin:test-only",
        ),
    )
    return OneClient.from_config(config, backend=request.param)


def test_patch_versions_negotiate_the_74_profile_and_read_vm(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    assert client.server_info().profile == "7.4"
    assert client.server_info().version == endpoint[1]
    assert client.vm.show(7).state == "ACTIVE"
    assert client.vm.show(7).lcm_state == "RUNNING"


def test_images_with_empty_templates_can_be_listed_and_shown(client: OneClient) -> None:
    images = client.image.list()
    assert len(images) == 1
    image = images[0]
    assert image.id == 13
    assert image.template == {}
    assert client.image.show(13) == image


@pytest.mark.parametrize("datastore_option", ["--datastore", "-d"])
def test_restore_sends_required_datastore_and_escaped_options_once(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    datastore_option: str,
) -> None:
    result = client.image.run_official(
        "restore",
        [
            "7",
            datastore_option,
            "2",
            "--no-nic",
            "--no-ip",
            "--name",
            "e2e-restored",
            "--increment",
            "0",
            "--disk-id",
            "1",
        ],
    )
    assert result == Ack(resource="image", id=7, action="restore")
    assert endpoint[2] == [("one.image.restore", "oneadmin:test-only", 7, 2, RESTORE_OPTIONS)]


def test_restore_requires_a_datastore_before_mutation_contact(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    with pytest.raises(ApiError, match="datastore") as failure:
        client.image.run_official("restore", ["7"])
    assert type(failure.value) is ApiError
    assert endpoint[2] == []


def test_restore_authorization_failure_is_reported_without_replay(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    with pytest.raises(ApiFault) as failure:
        client.image.run_official("restore", ["13", "--datastore", "2"])
    assert failure.value.fault_code == 0x0200
    assert failure.value.method == "one.image.restore"
    assert endpoint[2] == [("one.image.restore", "oneadmin:test-only", 13, 2, "")]


def test_existing_vmgroup_membership_failure_is_reported_without_replay(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    with pytest.raises(ApiFault, match="already part of a VM Group") as failure:
        client.vm.vmgroup_add(7, 2, "worker")
    assert failure.value.fault_code == 0x0800
    assert endpoint[2] == [("one.vm.vmgroupadd", "oneadmin:test-only", 7, 2, "worker")]


def test_restore_cli_forwards_flags_before_the_resource_id(
    runner: CliRunner,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    result = runner.invoke(
        app,
        ["--backend", "raw", "--output", "json", "image", "restore", "--no-ip", "7", "-d", "2"],
        env={"ONE_XMLRPC": endpoint[0], "ONE_AUTH": "literal:oneadmin:test-only"},
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["action"] == "restore"
    assert endpoint[2] == [("one.image.restore", "oneadmin:test-only", 7, 2, 'NO_IP = "YES"\n')]
