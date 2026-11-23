"""Local wire contracts for supported OpenNebula 7.4 patch versions.

These fixtures exercise real XML-RPC serialization through each backend. They
do not constitute validation against a running OpenNebula server.
"""

from __future__ import annotations

import json
from base64 import b64encode
from collections.abc import Iterator
from pathlib import Path
from threading import Thread
from xmlrpc.client import loads
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

import pytest
from typer.testing import CliRunner

from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.cli.app import app
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import ApiError, ApiFault, ConnectionError, PolicyError
from opennebula_cli.sdk.models.common import Ack
from tools.validate_readonly_context import _config, validate

VM_XML = """<VM><ID>7</ID><NAME>e2e-741-vm</NAME><STATE>3</STATE><LCM_STATE>3</LCM_STATE>
<TEMPLATE/><USER_TEMPLATE/></VM>"""
IMAGE_XML = "<IMAGE><ID>13</ID><NAME>e2e-empty-template</NAME><STATE>1</STATE><TEMPLATE/></IMAGE>"
RESTORE_OPTIONS = 'NO_NIC = "YES"\nNO_IP = "YES"\nNAME = "e2e-restored"\nDISK_ID = "1"\n'
VM_RESTORE_ERROR = "VM is not in POWEROFF state"
REST_AUTH = "Basic " + b64encode(b"oneadmin:test-only").decode("ascii")
REPLICATION_INDEX = str(1 << 42)


@pytest.fixture
def ambient_profile(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    profile = tmp_path / "config.toml"
    profile.write_text(
        'default_profile = "ambient"\n[profiles.ambient]\n'
        'endpoint = "http://127.0.0.1:1"\nauth = "literal:ambient:unused"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr("opennebula_cli.config.loader.default_config_path", lambda: profile)


@pytest.fixture(params=["7.4.0", "7.4.1", "7.4.2"])
def endpoint(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[str, str, list[tuple[object, ...]]]]:
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    calls: list[tuple[object, ...]] = []

    class Handler(SimpleXMLRPCRequestHandler):
        def _redirect(self, status: int) -> None:
            self.send_response(status)
            self.send_header("Location", f"http://localhost:{self.server.server_address[1]}/sink")
            self.end_headers()

        def do_POST(self) -> None:
            if self.path in {"/redirect/307", "/redirect/308", "/disconnect", "/sink"}:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.path.startswith("/redirect/"):
                    self._redirect(int(self.path.rsplit("/", 1)[1]))
                else:
                    args, method = loads(body)
                    calls.append((method, *args))
                    self.close_connection = True
                return
            super().do_POST()

        def do_GET(self) -> None:
            if self.path == "/redirect/service":
                self._redirect(302)
                return
            if self.path == "/sink":
                calls.append(("rest-redirect", self.headers.get("Authorization")))
            if self.headers.get("Authorization") != REST_AUTH:
                self.send_error(401)
                return
            payloads = {
                "/service": b'{"DOCUMENT_POOL": {}}',
                "/sink": b'{"DOCUMENT_POOL": {}}',
                "/api/v1/drivers?enabled=false": b"[]",
            }
            payload = payloads.get(self.path)
            if payload is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(payload)

    class Server(SimpleXMLRPCServer):
        def _marshaled_dispatch(self, data, dispatch_method=None, path=None):
            response = super()._marshaled_dispatch(data, dispatch_method, path)
            return response.replace(
                f"<string>{REPLICATION_INDEX}</string>".encode(),
                f"<i8>{REPLICATION_INDEX}</i8>".encode(),
            )

    server = Server(("127.0.0.1", 0), Handler, logRequests=False, allow_none=True)
    version = request.param

    def server_version(session: str) -> list[object]:
        if session != "oneadmin:test-only":
            return [False, "Unexpected credentials", 0x0100]
        return [True, version, 0]

    server.register_function(server_version, "one.system.version")
    server.register_function(lambda _session, _vm_id: [True, VM_XML, 0], "one.vm.info")
    server.register_function(
        lambda _session, _filter, _start, _end: [True, f"<IMAGE_POOL>{IMAGE_XML}</IMAGE_POOL>", 0],
        "one.imagepool.info",
    )
    server.register_function(lambda _session, _image_id: [True, IMAGE_XML, 0], "one.image.info")
    for method, pool in (
        ("one.vmpool.infoextended", "VM_POOL"),
        ("one.hostpool.info", "HOST_POOL"),
        ("one.templatepool.info", "VMTEMPLATE_POOL"),
        ("one.vnpool.info", "VNET_POOL"),
        ("one.datastorepool.info", "DATASTORE_POOL"),
        ("one.clusterpool.info", "CLUSTER_POOL"),
        ("one.acl.info", "ACL_POOL"),
    ):
        server.register_function(lambda *_args, tag=pool: [True, f"<{tag}/>", 0], method)

    def restore(session: str, image_id: int, datastore_id: int, options: str) -> list[object]:
        calls.append(("one.image.restore", session, image_id, datastore_id, options))
        if image_id == 13:
            return [False, "Not authorized to restore image", 0x0200, image_id, REPLICATION_INDEX]
        return [True, "42 51 52", 0]

    def vm_restore(
        session: str, vm_id: int, image_id: int, increment_id: int, disk_id: int
    ) -> list[object]:
        calls.append(("one.vm.restore", session, vm_id, image_id, increment_id, disk_id))
        if vm_id == 8:
            return [False, VM_RESTORE_ERROR, 0x0800]
        if vm_id == 9:
            return [False, VM_RESTORE_ERROR, 0x0800, vm_id, REPLICATION_INDEX]
        return [True, vm_id, 0]

    def vmgroup_add(session: str, vm_id: int, group_id: int, role: str) -> list[object]:
        calls.append(("one.vm.vmgroupadd", session, vm_id, group_id, role))
        return [False, "VM is already part of a VM Group", 0x0800, vm_id, REPLICATION_INDEX]

    server.register_function(restore, "one.image.restore")
    server.register_function(vm_restore, "one.vm.restore")
    server.register_function(vmgroup_add, "one.vm.vmgroupadd")
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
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


@pytest.mark.parametrize("datastore_args", [["--datastore", "2"], ["--datastore=2"], ["-d", "2"]])
def test_image_restore_sends_datastore_and_latest_increment_options_once(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    datastore_args: list[str],
) -> None:
    result = client.image.run_official(
        "restore",
        [
            "7",
            *datastore_args,
            "--no-nic",
            "--no-ip",
            "--name",
            "e2e-restored",
            "--disk-id",
            "+01",
        ],
    )
    assert result == Ack(resource="image", id=7, action="restore")
    assert endpoint[2] == [("one.image.restore", "oneadmin:test-only", 7, 2, RESTORE_OPTIONS)]


@pytest.mark.parametrize("vm_id", [7, 8, 9], ids=["success", "short-fault", "extended-fault"])
def test_vm_restore_sends_disk_zero_and_reports_faults_without_replay(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    vm_id: int,
) -> None:
    args = [str(vm_id), "18", "--increment", "3", "--disk-id", "0"]
    if vm_id == 7:
        assert client.vm.run_official("restore", args) == Ack(
            resource="vm", id=vm_id, action="restore"
        )
    else:
        with pytest.raises(ApiFault, match=VM_RESTORE_ERROR) as failure:
            client.vm.run_official("restore", args)
        assert failure.value.fault_code == 0x0800
        assert failure.value.method == "one.vm.restore"
    assert endpoint[2] == [("one.vm.restore", "oneadmin:test-only", vm_id, 18, 3, 0)]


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
    with pytest.raises(ApiFault, match="Not authorized to restore image") as failure:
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
    ambient_profile: None,
) -> None:
    result = runner.invoke(
        app,
        [
            "--endpoint",
            endpoint[0],
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            "raw",
            "--output",
            "json",
            "image",
            "restore",
            "--no_ip",
            "--no_nic",
            "7",
            "-d",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["action"] == "restore"
    assert endpoint[2] == [
        ("one.image.restore", "oneadmin:test-only", 7, 2, 'NO_NIC = "YES"\nNO_IP = "YES"\n')
    ]


def test_image_restore_cli_rejects_increment_before_any_rpc(
    runner: CliRunner,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    ambient_profile: None,
) -> None:
    url, _, calls = endpoint
    result = runner.invoke(
        app,
        [
            "--endpoint",
            f"{url}/disconnect",
            "--auth",
            "literal:oneadmin:test-only",
            "--backend",
            "raw",
            "image",
            "restore",
            "7",
            "-d",
            "2",
            "--increment=99",
        ],
    )
    assert result.exit_code != 0
    assert "uses the latest increment" in result.output
    assert calls == []


@pytest.mark.parametrize("literal", [False, True], ids=["typed", "literal"])
def test_raw_restore_is_submitted_once_after_response_connection_closes(
    endpoint: tuple[str, str, list[tuple[object, ...]]], literal: bool
) -> None:
    url, _, calls = endpoint
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=f"{url}/disconnect"),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    client = OneClient.from_config(config, backend="raw")
    with pytest.raises(ConnectionError):
        if literal:
            client.raw.call("one.image.restore", [7, 2, ""])
        else:
            client.image.run_official("restore", ["7", "-d", "2"])
    assert calls == [("one.image.restore", "oneadmin:test-only", 7, 2, "")]


@pytest.mark.parametrize("redirect_flow", [False, True], ids=["direct", "redirected-flow"])
def test_readonly_validation_uses_named_context_for_rpc_and_rest(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    ambient_profile: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    redirect_flow: bool,
) -> None:
    url, version, calls = endpoint
    auth = tmp_path / "auth.yaml"
    auth.write_text(
        f"""current_context: ambient
contexts:
  - name: named
    endpoint: {url}
    endpoints:
      oneflow: {url}{'/redirect' if redirect_flow else ''}
      oneform: {url}
    auth:
      username: oneadmin
      password: test-only
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENNEBULA_CLI_AUTH_CONFIG", str(auth))
    monkeypatch.setenv("ONE_XMLRPC", "http://127.0.0.1:1")
    monkeypatch.setenv("ONE_AUTH", "literal:ambient:unused")
    monkeypatch.setenv("ONEFORM_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("ONEFORM_USER", "ambient")
    monkeypatch.setenv("ONEFORM_PASSWORD", "unused")

    receipt = validate("named", expect_version=version)

    assert receipt["context"] == "named"
    assert receipt["mutation_policy"] == "deny"
    for backend in ("pyone", "raw"):
        checks = receipt["backends"][backend]
        assert checks["transport"] == backend
        assert checks["server_version"] == version
        assert checks["profile"] == "7.4"
        config = _config("named")
        client = OneClient.from_config(config, backend=backend)
        with pytest.raises(PolicyError, match="denies mutating method one.image.restore"):
            client.image.run_official("restore", ["7", "-d", "2"])
        for status in (307, 308):
            pinned = config.model_copy(
                update={
                    "connection": config.connection.model_copy(
                        update={"endpoint": f"{url}/redirect/{status}"}
                    )
                }
            )
            with pytest.raises((ApiError, ConnectionError), match=str(status)):
                OneClient.from_config(pinned, backend=backend).server_info()
    assert receipt["rest"]["oneflow"]["list"] == ("unavailable" if redirect_flow else "pass")
    assert receipt["rest"]["oneform"]["list"] == "pass"
    assert calls == []
