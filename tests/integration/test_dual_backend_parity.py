from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from xml.etree import ElementTree
from xmlrpc.server import SimpleXMLRPCServer

import pytest
import yaml
from typer.testing import CliRunner

from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.cli.app import app
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.sdk.client import OneClient

VM_574_XML = """<VM>
  <ID>574</ID>
  <NAME>e2e-742-vm</NAME>
  <STATE>3</STATE>
  <LCM_STATE>3</LCM_STATE>
  <HISTORY_RECORDS>
    <HISTORY><HID>1</HID><HOSTNAME>hv-old</HOSTNAME></HISTORY>
    <HISTORY><HID>5</HID><HOSTNAME>hv-5</HOSTNAME></HISTORY>
  </HISTORY_RECORDS>
  <MONITORING>
    <CPU>35.07</CPU>
    <CPU_FORECAST>55.97</CPU_FORECAST>
    <DISKRDBYTES>2613162088</DISKRDBYTES>
    <MEMORY_FORECAST>5643728.0</MEMORY_FORECAST>
    <NETRX_BW>364935.03</NETRX_BW>
  </MONITORING>
  <TEMPLATE>
    <NIC><IP>10.10.0.5</IP></NIC>
    <FEATURES><ACPI>yes</ACPI></FEATURES>
  </TEMPLATE>
  <USER_TEMPLATE/>
</VM>"""
VM_POOL_XML = f"<VM_POOL>{VM_574_XML}</VM_POOL>"
HOST_POOL_XML = """<HOST_POOL>
  <HOST>
    <ID>5</ID><NAME>hv-5</NAME><STATE>2</STATE><CLUSTER>default</CLUSTER>
    <HOST_SHARE><FREE_CPU_FORECAST>6370.22</FREE_CPU_FORECAST></HOST_SHARE>
    <TEMPLATE><FREE_MEMORY_FORECAST>1.54864E+8</FREE_MEMORY_FORECAST></TEMPLATE>
  </HOST>
</HOST_POOL>"""
IMAGE_POOL_XML = """<IMAGE_POOL>
  <IMAGE><ID>18</ID><NAME>data-vol</NAME><STATE>8</STATE><TYPE>2</TYPE><TEMPLATE/></IMAGE>
</IMAGE_POOL>"""
DATASTORE_POOL_XML = """<DATASTORE_POOL>
  <DATASTORE><ID>101</ID><NAME>VeeamDS</NAME><STATE>0</STATE><TYPE>3</TYPE><TEMPLATE/></DATASTORE>
</DATASTORE_POOL>"""


@pytest.fixture
def opennebula_742_parity_endpoint(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[str]:
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("ONEAPI_PROTOCOL", "xmlrpc")

    server = SimpleXMLRPCServer(("127.0.0.1", 0), logRequests=False, allow_none=True)
    server.register_function(lambda _session: [True, "7.4.2", 0], "one.system.version")
    server.register_function(
        lambda _session, _filter, _start, _end, _state: [True, VM_POOL_XML, 0],
        "one.vmpool.infoextended",
    )
    server.register_function(lambda _session, _vm_id: [True, VM_574_XML, 0], "one.vm.info")
    server.register_function(lambda _session: [True, HOST_POOL_XML, 0], "one.hostpool.info")
    server.register_function(
        lambda _session, _filter, _start, _end: [True, IMAGE_POOL_XML, 0],
        "one.imagepool.info",
    )
    server.register_function(
        lambda _session: [True, DATASTORE_POOL_XML, 0], "one.datastorepool.info"
    )
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    try:
        yield f"http://{host}:{port}"
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


def _config(endpoint: str) -> ResolvedConfig:
    return ResolvedConfig(
        context_name="local-7.4.2",
        connection=ConnectionSettings(endpoint=endpoint),
        auth=ResolvedAuth(
            username="oneadmin",
            secret="test-only",
            source="test",
            raw_session="oneadmin:test-only",
        ),
    )


@pytest.mark.parametrize("backend", ["pyone", "raw"])
def test_dual_backend_parity_for_models_enums_decimals_and_xml(
    runner: CliRunner, opennebula_742_parity_endpoint: str, backend: str
) -> None:
    client = OneClient.from_config(_config(opennebula_742_parity_endpoint), backend=backend)

    vms = client.vm.list()
    assert len(vms) == 1
    assert vms[0].host == "hv-5"
    assert vms[0].host_id == 5
    assert vms[0].state == "ACTIVE"
    assert vms[0].lcm_state == "RUNNING"

    hosts = client.host.list()
    assert (hosts[0].state, hosts[0].state_id) == ("MONITORED", 2)

    images = client.image.list()
    assert (images[0].state, images[0].state_id, images[0].type) == ("USED_PERS", 8, "DATABLOCK")

    datastores = client.datastore.list()
    assert (datastores[0].state, datastores[0].state_id, datastores[0].type) == (
        "READY",
        0,
        "BACKUP",
    )

    # Full VM JSON and YAML render cleanly on BOTH pyone (Decimal) and raw (str)
    json_res = runner.invoke(
        app,
        [
            "--endpoint",
            opennebula_742_parity_endpoint,
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            backend,
            "--output",
            "json",
            "--full",
            "vm",
            "show",
            "574",
        ],
    )
    assert json_res.exit_code == 0, json_res.output
    parsed_json = json.loads(json_res.stdout)
    assert float(parsed_json["MONITORING"]["CPU"]) == 35.07

    yaml_res = runner.invoke(
        app,
        [
            "--endpoint",
            opennebula_742_parity_endpoint,
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            backend,
            "--output",
            "yaml",
            "--full",
            "vm",
            "show",
            "574",
        ],
    )
    assert yaml_res.exit_code == 0, yaml_res.output
    parsed_yaml = yaml.safe_load(yaml_res.stdout)
    assert float(parsed_yaml["MONITORING"]["CPU_FORECAST"]) == 55.97

    xml_res = runner.invoke(
        app,
        [
            "--endpoint",
            opennebula_742_parity_endpoint,
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            backend,
            "--official-schema",
            "--output",
            "xml",
            "vm",
            "list",
        ],
    )
    assert xml_res.exit_code == 0, xml_res.output
    xml_root = ElementTree.fromstring(xml_res.stdout)
    assert xml_root.tag == "VM_POOL"
    assert len(xml_root.findall("./VM")) == 1
    assert "<item>" not in xml_res.stdout
