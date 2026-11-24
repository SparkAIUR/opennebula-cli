"""Local wire contracts for supported OpenNebula 7.4 patch versions.

These fixtures exercise real XML-RPC serialization through each backend. They
do not constitute validation against a running OpenNebula server.
"""

from __future__ import annotations

import shutil
import socket
import ssl
import subprocess
import sys
from base64 import b64encode
from collections.abc import Iterator
from pathlib import Path
from threading import Event, Thread
from traceback import format_exception
from urllib.parse import urlsplit
from xmlrpc.client import loads
from xmlrpc.server import SimpleXMLRPCRequestHandler, SimpleXMLRPCServer

import pytest
from typer.testing import CliRunner

from opennebula_cli.auth.models import ResolvedAuth
from opennebula_cli.cli.app import app
from opennebula_cli.compat.oneimage import main as oneimage
from opennebula_cli.compat.onevm import main as onevm
from opennebula_cli.config.models import ConnectionSettings, ResolvedConfig
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import (
    ApiError,
    ApiFault,
    AuthError,
    ConnectionError,
    PolicyError,
    TimeoutError,
    TlsError,
    UnsupportedCapabilityError,
)
from opennebula_cli.sdk.models.common import Ack
from opennebula_cli.transports.pyone_adapter import PyoneTransport
from tools.validate_readonly_context import _config, _validation_client, validate

VM_XML = """<VM><ID>7</ID><NAME>e2e-741-vm</NAME><STATE>3</STATE><LCM_STATE>3</LCM_STATE>
<TEMPLATE/><USER_TEMPLATE/></VM>"""
IMAGE_XML = "<IMAGE><ID>13</ID><NAME>e2e-empty-template</NAME><STATE>1</STATE><TEMPLATE/></IMAGE>"
VM_TEMPLATE_XML = (
    "<VMTEMPLATE><ID>18</ID><NAME>e2e-empty-vm-template</NAME><TEMPLATE/></VMTEMPLATE>"
)
VM_RESTORE_ERROR = "VM is not in POWEROFF state"
REST_AUTH = "Basic " + b64encode(b"oneadmin:test-only").decode("ascii")
MALFORMED_LOCATION = "https://[fixture-location-secret]/sink"
GATEWAY_AUTH = "Basic " + b64encode(b"gateway:netrc-test-only").decode("ascii")
PYONE_URL_AUTH = "Basic " + b64encode(b"url-user:p\xe9").decode("ascii")
RAW_URL_AUTH = "Basic " + b64encode(b"url-user:p\xc3\xa9").decode("ascii")
IDNA_HOST = "xn--fa-hia.test"
REPLICATION_INDEX = str(1 << 42)
DOCUMENTED_READ_CALLS = (
    ("one.vmpool.infoset", ["7", False]),
    ("one.vmpool.accounting", [-2, -1, -1]),
    ("one.vmpool.showback", [-2, -1, -1, -1, -1]),
    ("one.system.config", []),
    ("one.zone.raftstatus", []),
)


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
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[tuple[str, str, list[tuple[object, ...]]]]:
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))
    monkeypatch.setenv("ONEAPI_PROTOCOL", "xmlrpc")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    calls: list[tuple[object, ...]] = []

    class Handler(SimpleXMLRPCRequestHandler):
        def _redirect(self, status: int, *, location: str | None = None) -> None:
            self.send_response(status)
            target = location or f"http://localhost:{self.server.server_address[1]}/sink"
            self.send_header("Location", target)
            self.end_headers()

        def _proxy_request(self) -> bool:
            if not self.path.startswith(("http://", "https://")):
                return False
            calls.append(("proxy", self.command))
            if self.command == "POST" and urlsplit(self.path).path == "/legacy-proxy/RPC2":
                self.path = "/RPC2"
                super().do_POST()
            else:
                self.send_error(502)
            return True

        def do_POST(self) -> None:
            if self._proxy_request():
                return
            path = urlsplit(self.path).path
            if self.path == "/gateway/netrc" and self.requestline.split()[1] != self.path:
                self.send_error(404)
                return
            if path in {
                "/redirect/307",
                "/redirect/308",
                "/disconnect",
                "/sink",
                "/retry-read",
                "/truncated",
                "/gateway/302",
                "/gateway/401",
                "/gateway/500",
                "/gateway/netrc",
                "/gateway/origin",
                "/gateway/%6Frigin",
            }:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                args, method = loads(body)
                if self.path.startswith("/redirect/"):
                    calls.append(("redirect-source", method, *args))
                    self._redirect(int(self.path.rsplit("/", 1)[1]))
                elif self.path in {"/gateway/302", "/gateway/401", "/gateway/500"}:
                    calls.append((method, *args))
                    status = int(self.path.rsplit("/", 1)[1])
                    self.send_response(status, "fixture-reason-secret")
                    if status == 302:
                        self.send_header("Location", MALFORMED_LOCATION)
                    self.send_header("X-Fixture-Gateway", "fixture-response-secret")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                else:
                    authorization = self.headers.get("Authorization")
                    if self.path == "/gateway/netrc":
                        calls.append((method, authorization, *args))
                    elif path in {"/gateway/origin", "/gateway/%6Frigin"}:
                        request_target = self.requestline.split()[1]
                        calls.append(
                            ("origin", self.headers["Host"], authorization,
                             request_target, method, *args)
                        )
                    else:
                        calls.append((method, *args))
                    if self.path == "/gateway/netrc" and authorization != GATEWAY_AUTH:
                        self.send_error(401)
                    elif self.path == "/disconnect" or (
                        self.path == "/retry-read" and len(calls) == 1
                    ):
                        self.close_connection = True
                    elif self.path == "/truncated":
                        self.send_response(200)
                        self.send_header("Content-Length", "100")
                        self.end_headers()
                        self.wfile.write(b"<")
                        self.close_connection = True
                    else:
                        response = self.server._marshaled_dispatch(body)
                        self.send_response(200)
                        self.send_header("Content-Type", "text/xml")
                        self.send_header("Content-Length", str(len(response)))
                        self.end_headers()
                        self.wfile.write(response)
                return
            super().do_POST()

        def do_GET(self) -> None:
            if self._proxy_request():
                return
            if self.path == "/redirect/service":
                self._redirect(302, location=MALFORMED_LOCATION)
                return
            if urlsplit(self.path).path == "/sink":
                calls.append(("rest-redirect", self.headers.get("Authorization")))
            if self.path.startswith("/oneform/"):
                calls.append(("oneform-request", self.headers.get("Authorization")))
            if urlsplit(self.path).path in {
                "/gateway/%6Frigin/service", "/gateway/%6Frigin/Qu%C3%A9bec/service",
            }:
                calls.append(
                    (
                        "flow-origin", self.headers["Host"], self.headers.get("Authorization"),
                        self.requestline.split()[1],
                    )
                )
            if self.headers.get("Authorization") != REST_AUTH:
                self.send_error(401)
                return
            payloads = {
                "/service": b'{"DOCUMENT_POOL": {}}',
                "/gateway/%6Frigin/service": b'{"DOCUMENT_POOL": {}}',
                "/gateway/%6Frigin/service?": b'{"DOCUMENT_POOL": {}}',
                "/gateway/%6Frigin/service?route=blue/": b'{"DOCUMENT_POOL": {}}',
                "/gateway/%6Frigin/service?route=blue%2Dops&empty=": b'{"DOCUMENT_POOL": {}}',
                (
                    "/gateway/%6Frigin/Qu%C3%A9bec/service?region=Qu%C3%A9bec"
                    "&route=a%2fb/+&label=a%20b"
                ): b'{"DOCUMENT_POOL": {}}',
                "/sink": b'{"DOCUMENT_POOL": {}}',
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
    for method, _ in DOCUMENTED_READ_CALLS:
        server.register_function(lambda _session, *_args: [True, "read-result", 0], method)
    server.register_function(lambda _session, _vm_id: [True, VM_XML, 0], "one.vm.info")
    server.register_function(
        lambda _session, _filter, _start, _end: [True, f"<IMAGE_POOL>{IMAGE_XML}</IMAGE_POOL>", 0],
        "one.imagepool.info",
    )
    server.register_function(lambda _session, _image_id: [True, IMAGE_XML, 0], "one.image.info")
    server.register_function(
        lambda *_args: [True, f"<VMTEMPLATE_POOL>{VM_TEMPLATE_XML}</VMTEMPLATE_POOL>", 0],
        "one.templatepool.info",
    )
    server.register_function(lambda *_args: [True, VM_TEMPLATE_XML, 0], "one.template.info")

    def delete_image(session: str, image_id: int) -> list[object]:
        calls.append(("one.image.delete", session, image_id))
        return [True, image_id, 0]

    server.register_function(delete_image, "one.image.delete")
    for method, pool in (
        ("one.vmpool.infoextended", "VM_POOL"),
        ("one.hostpool.info", "HOST_POOL"),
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


@pytest.fixture
def rpc_capture_client(client: OneClient) -> OneClient:
    settings = client.config
    connection = settings.connection.model_copy(
        update={"endpoint": f"{settings.connection.endpoint}/disconnect"}
    )
    return OneClient.from_config(
        settings.model_copy(update={"connection": connection}), backend=client.transport.name
    )


def test_patch_versions_negotiate_the_74_profile_and_read_vm(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    assert client.server_info().profile == "7.4"
    assert client.server_info().version == endpoint[1]
    assert client.vm.show(7).state == "ACTIVE"
    assert client.vm.show(7).lcm_state == "RUNNING"


@pytest.mark.parametrize("backend", ["pyone", "auto"])
def test_ordinary_pyone_negotiates_over_xmlrpc_with_ambient_grpc(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    backend: str,
) -> None:
    url, version, calls = endpoint
    monkeypatch.setenv("ONEAPI_PROTOCOL", "grpc")
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=f"{url}/gateway/origin"),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    info = OneClient.from_config(config, backend=backend).server_info()
    assert (info.version, info.transport) == (version, "pyone")
    assert calls == [
        (
            "origin", urlsplit(url).netloc, None, "/gateway/origin", "one.system.version",
            "oneadmin:test-only",
        )
    ]


@pytest.mark.parametrize("backend", ["pyone", "auto"])
def test_sdk_rejects_schemeless_endpoint_before_constructing_pyone(
    backend: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import pyone

    def unexpected_client(*_args: object, **_kwargs: object) -> None:
        pytest.fail("PyONE must only be constructed for HTTP(S) endpoints")

    monkeypatch.setattr(pyone, "OneServer", unexpected_client)
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint="127.0.0.1:2634"),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    with pytest.raises(ConnectionError, match="XML-RPC endpoint must use HTTP or HTTPS"):
        OneClient.from_config(config, backend=backend)


def test_images_with_empty_templates_can_be_listed_and_shown(client: OneClient) -> None:
    images = client.image.list()
    assert len(images) == 1
    image = images[0]
    assert image.id == 13
    assert image.template == {}
    assert client.image.show(13) == image


def test_empty_vm_templates_can_be_listed_and_shown(client: OneClient) -> None:
    [template] = client.template.list()
    assert (template.id, template.name, template.template) == (18, "e2e-empty-vm-template", {})
    assert client.template.show(18) == template
    if client.transport.name == "raw":
        assert client.template.show_full(18)["TEMPLATE"] == ""
        assert client.raw.call("one.template.info", [18]).result == VM_TEMPLATE_XML


@pytest.mark.parametrize(
    "args",
    [
        ["7"],
        ["7", "--datastore=legacy-name", "--no-ip", "--disk-id", "1"],
        ["7", "-d", "2", "--no_ip", "--no_nic", "--disk_id=1"],
        ["7", "--name", "--disk-id", "--disk_id=1", "--no-nic=false"],
        ["7", "--increment=99"],
        ["7", "--name", "--increment"],
    ],
)
def test_sdk_image_restore_refuses_all_arguments_before_any_rpc(
    rpc_capture_client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    args: list[str],
) -> None:
    with pytest.raises(UnsupportedCapabilityError, match="cannot guarantee the recovery point"):
        rpc_capture_client.image.run_official("restore", args)
    assert endpoint[2] == []


@pytest.mark.parametrize("vm_id", [7, 8, 9], ids=["success", "short-fault", "extended-fault"])
def test_whole_vm_restore_sends_all_disks_and_reports_faults_without_replay(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    vm_id: int,
) -> None:
    args = [str(vm_id), "18"]
    if vm_id == 7:
        assert client.vm.run_official("restore", args) == Ack(
            resource="vm", id=vm_id, action="restore"
        )
    else:
        with pytest.raises(ApiFault, match=VM_RESTORE_ERROR) as failure:
            client.vm.run_official("restore", args)
        assert failure.value.fault_code == 0x0800
        assert failure.value.method == "one.vm.restore"
    assert endpoint[2] == [("one.vm.restore", "oneadmin:test-only", vm_id, 18, -1, -1)]


@pytest.mark.parametrize(
    "selector,error",
    [
        (["--disk-id", "0"], "individual disk selection"),
        (["--disk_id=1"], "individual disk selection"),
        (["--disk-id=-1"], "individual disk selection"),
        (["--increment", "3"], "explicit increment selection"),
        (["--increment=-1"], "explicit increment selection"),
    ],
)
def test_sdk_vm_restore_refuses_selectors_before_any_rpc(
    rpc_capture_client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    selector: list[str],
    error: str,
) -> None:
    with pytest.raises(UnsupportedCapabilityError, match=error):
        rpc_capture_client.vm.run_official("restore", ["7", "18", *selector])
    assert endpoint[2] == []


def test_literal_image_restore_authorization_failure_is_reported_without_replay(
    client: OneClient,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    with pytest.raises(ApiFault, match="Not authorized to restore image") as failure:
        client.raw.call("one.image.restore", [13, 2, ""])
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


@pytest.mark.parametrize(
    "family,args,error",
    [
        ("image", ["7"], "cannot guarantee the recovery point"),
        ("image", ["7", "--disk-id", "1"], "cannot guarantee the recovery point"),
        (
            "image",
            ["--no_ip", "--no_nic", "--disk_id=1", "7"],
            "cannot guarantee the recovery point",
        ),
        ("image", ["7", "--increment=99"], "cannot guarantee the recovery point"),
        ("image", ["7", "--name", "--increment"], "cannot guarantee the recovery point"),
        (
            "image",
            ["7", "--name", "--disk-id", "--disk_id=1", "--no-nic=false"],
            "cannot guarantee the recovery point",
        ),
        ("vm", ["7", "18", "--disk-id", "0"], "individual disk selection"),
        ("vm", ["--disk_id=0", "7", "18"], "individual disk selection"),
        ("vm", ["7", "18", "--increment=3"], "explicit increment selection"),
        ("vm", ["--increment", "-1", "7", "18"], "explicit increment selection"),
    ],
)
def test_cli_restore_refusals_before_any_rpc(
    runner: CliRunner,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    ambient_profile: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    family: str,
    args: list[str],
    error: str,
) -> None:
    url, _, calls = endpoint
    options = [
        "--endpoint",
        f"{url}/disconnect",
        "--auth",
        "literal:oneadmin:test-only",
        "--backend",
        "raw",
    ]
    result = runner.invoke(app, [*options, family, "restore", *args])
    assert result.exit_code == 15, result.output
    assert error in result.output
    if family == "image":
        monkeypatch.setattr(sys, "argv", ["oneimage", *options, "restore", *args])
        with pytest.raises(SystemExit) as wrapper_exit:
            oneimage()
        assert wrapper_exit.value.code == result.exit_code
        assert error in capsys.readouterr().err
    assert calls == []


def test_image_restore_help_explains_unavailability(
    runner: CliRunner, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    result = runner.invoke(app, ["image", "restore", "--help"])
    assert result.exit_code == 0, result.output
    monkeypatch.setattr(sys, "argv", ["oneimage", "restore", "--help"])
    with pytest.raises(SystemExit) as wrapper_exit:
        oneimage()
    assert wrapper_exit.value.code == 0
    for output in (result.output, capsys.readouterr().out):
        assert "Image restore is unavailable" in output
        assert "--disk_id" not in output
        assert "--disk-id" not in output
        assert "--datastore" not in output


@pytest.mark.parametrize(
    "args,label",
    [
        (["typo", "18"], "VM ID"),
        (["2147483648", "18"], "VM ID"),
        (["7", "1.8"], "image ID"),
        (["7", "2147483648"], "image ID"),
    ],
)
def test_vm_restore_validates_ids_before_negotiation(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    label: str,
) -> None:
    url, _, calls = endpoint
    gateway_url = f"{url}/disconnect"
    options = [
        "--endpoint", gateway_url, "--auth", "literal:oneadmin:test-only", "--backend", "raw",
    ]
    message = f"Restore {label} must be an integer from 0 to 2147483647."
    result = runner.invoke(app, [*options, "vm", "restore", *args])
    assert result.exit_code == 12, result.output
    assert message in result.output

    monkeypatch.setattr(sys, "argv", ["onevm", *options, "restore", *args])
    with pytest.raises(SystemExit) as exit_info:
        onevm()
    assert exit_info.value.code == 12
    assert message in capsys.readouterr().err

    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=gateway_url),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    with pytest.raises(ApiError, match=message):
        OneClient.from_config(config, backend="raw").vm.run_official("restore", args)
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
            client.vm.run_official("restore", ["7", "18"])
    expected = (
        ("one.image.restore", "oneadmin:test-only", 7, 2, "")
        if literal
        else ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    )
    assert calls == [expected]


@pytest.mark.parametrize("scheme", ["http", "https"])
def test_raw_mutations_use_fresh_connections_after_server_idle_close(
    scheme: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expire_connection = Event()
    first_connection_closed = Event()
    calls: list[tuple[object, ...]] = []

    class Handler(SimpleXMLRPCRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self) -> None:
            super().do_POST()
            self.wfile.flush()
            if len(calls) == 1:
                expire_connection.wait(timeout=5)
            self.close_connection = True

    class Server(SimpleXMLRPCServer):
        def shutdown_request(self, request: socket.socket) -> None:
            super().shutdown_request(request)
            if len(calls) == 1:
                first_connection_closed.set()

    def restore(session: str, vm_id: int, *args: object) -> list[object]:
        calls.append((session, vm_id, *args))
        return [True, vm_id, 0]

    with Server(("127.0.0.1", 0), Handler, logRequests=False) as server:
        if scheme == "https":
            cert, key = tmp_path / "gateway.pem", tmp_path / "gateway.key"
            _make_loopback_cert(cert, key, tmp_path)
            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.register_function(restore, "one.vm.restore")
        host, port = server.server_address
        config = ResolvedConfig(
            connection=ConnectionSettings(endpoint=f"{scheme}://{host}:{port}", timeout=2),
            auth=ResolvedAuth(
                username="oneadmin",
                secret="test-only",
                source="test",
                raw_session="oneadmin:test-only",
            ),
        )
        client = OneClient.from_config(config, backend="raw")
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            assert client.vm.run_official("restore", ["7", "18"]) == Ack(
                resource="vm", id=7, action="restore"
            )
            expire_connection.set()
            assert first_connection_closed.wait(timeout=5)
            assert client.raw.call("one.vm.restore", [8, 18, -1, -1]).result == 8
        finally:
            expire_connection.set()
            server.shutdown()
            thread.join(timeout=5)

    assert calls == [
        ("oneadmin:test-only", 7, 18, -1, -1),
        ("oneadmin:test-only", 8, 18, -1, -1),
    ]


@pytest.mark.parametrize("redirect_flow", [False, True], ids=["direct", "redirected-flow"])
@pytest.mark.parametrize("oneform_configured", [False, True], ids=["no-oneform", "oneform"])
def test_readonly_validation_uses_named_context_for_rpc_and_rest(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    ambient_profile: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    redirect_flow: bool,
    oneform_configured: bool,
) -> None:
    url, version, calls = endpoint
    oneform_url = url.replace("127.0.0.1", "localhost") + "/oneform"
    oneform_entry = f"      oneform: {oneform_url}\n" if oneform_configured else ""
    flow_suffix = "/redirect" if redirect_flow else "/gateway/%6Frigin/?route=blue/"
    auth = tmp_path / "auth.yaml"
    auth.write_text(
        f"""current_context: ambient
contexts:
  - name: named
    endpoint: {url}
    endpoints:
      oneflow: {url}{flow_suffix}
{oneform_entry}    auth:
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
    monkeypatch.setenv("ONEAPI_PROTOCOL", "grpc")
    for name in ("http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, url)
    monkeypatch.setenv("no_proxy", "")

    receipt = validate("named", expect_version=version)

    assert receipt["context"] == "named"
    assert receipt["mutation_policy"] == "deny"
    flow_call = (
        "flow-origin", urlsplit(url).netloc, REST_AUTH, "/gateway/%6Frigin/service?route=blue/"
    )
    assert calls == ([] if redirect_flow else [flow_call])
    calls.clear()
    for backend in ("pyone", "raw"):
        checks = receipt["backends"][backend]
        assert checks["transport"] == backend
        assert checks["server_version"] == version
        assert checks["profile"] == "7.4"
        config = _config("named")
        client = _validation_client(config, backend)
        with pytest.raises(PolicyError, match="denies mutating method one.vm.restore"):
            client.vm.run_official("restore", ["7", "18"])
        for status in (307, 308):
            pinned = config.model_copy(
                update={
                    "connection": config.connection.model_copy(
                        update={"endpoint": f"{url}/redirect/{status}"}
                    )
                }
            )
            with pytest.raises((ApiError, ConnectionError), match=str(status)):
                _validation_client(pinned, backend).server_info()
            assert calls == [("redirect-source", "one.system.version", "oneadmin:test-only")]
            calls.clear()
    assert receipt["rest"]["oneflow"]["list"] == ("unavailable" if redirect_flow else "pass")
    if redirect_flow:
        with pytest.raises(ApiError, match=r"^OneFlow request failed with HTTP 302\.$") as failure:
            _validation_client(_config("named"), "raw").flow.run_official("list", [])
        assert "fixture-location-secret" not in "".join(format_exception(failure.value))
        assert failure.value.__cause__ is None
    oneform_result = (
        {"list": "skipped", "reason": "credentials_not_authorized"}
        if oneform_configured
        else {"list": "not_configured"}
    )
    assert receipt["rest"]["oneform"] == oneform_result
    assert calls == []


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("backend", ["pyone", "auto"])
def test_pyone_restore_stops_at_the_configured_origin(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    backend: str,
    status: int,
) -> None:
    url, _, calls = endpoint
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=f"{url}/redirect/{status}", timeout=5),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    previous_timeout = socket.getdefaulttimeout()
    try:
        client = OneClient.from_config(config, backend=backend)
        second_connection = config.connection.model_copy(update={"timeout": 60})
        OneClient.from_config(config.model_copy(update={"connection": second_connection}))
        with pytest.raises(ConnectionError, match=str(status)):
            client.vm.run_official("restore", ["7", "18"])
        assert socket.getdefaulttimeout() == 60
    finally:
        socket.setdefaulttimeout(previous_timeout)
    assert calls == [("redirect-source", "one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)]


@pytest.mark.parametrize("entrypoint", ["one", "onevm", "literal"])
def test_required_context_binds_restore_endpoint_and_credentials(
    runner: CliRunner,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entrypoint: str,
) -> None:
    url, _, calls = endpoint
    authority = urlsplit(url).netloc
    context_url = f"http://url-user:p%C3%A9@{authority}/gateway/origin"
    other_url = f"http://gateway:other-url-secret@{authority}/disconnect"
    auth_config = tmp_path / "auth.yaml"
    auth_config.write_text(
        f"""current_context: staging
contexts:
  - name: staging
    endpoint: {context_url}
    auth:
      username: oneadmin
      password: test-only
  - name: readonly
    endpoint: {context_url}
    auth:
      username: oneadmin
      password: test-only
    config:
      mutation_policy: deny
""",
        encoding="utf-8",
    )
    profile = tmp_path / "config.toml"
    profile.write_text(
        'default_profile = "ambient"\n'
        f'[profiles.ambient]\nendpoint = "{other_url}"\n'
        'auth = "literal:other:other-session-secret"\n'
        '[profiles.other-auth]\nauth = "literal:other:other-session-secret"\n'
        f'[profiles.match]\nendpoint = "{context_url}"\nauth = "literal:oneadmin:test-only"\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENNEBULA_CLI_AUTH_CONFIG", str(auth_config))
    monkeypatch.setattr("opennebula_cli.config.loader.default_config_path", lambda: profile)
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login gateway password netrc-test-only\n", encoding="utf-8")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))

    def restore(options: list[str], context: str = "staging") -> tuple[int, str]:
        backend = "raw" if entrypoint == "onevm" else "pyone"
        args = ["--context", context, "--require-context", context, "--backend", backend, *options]
        if entrypoint == "onevm":
            monkeypatch.setattr(sys, "argv", ["onevm", *args, "restore", "7", "18"])
            with pytest.raises(SystemExit) as exit_info:
                onevm()
            captured = capsys.readouterr()
            return int(exit_info.value.code or 0), captured.err
        command = (
            [
                "raw", "call", "one.vm.restore", "--json-args-text", "[7,18,-1,-1]",
                "--i-understand-this-is-unsafe",
            ]
            if entrypoint == "literal"
            else ["vm", "restore", "7", "18"]
        )
        result = runner.invoke(app, [*args, *command])
        return result.exit_code, result.output

    for overrides, code, subject in (
        ([], 11, "endpoint does"),
        (["--profile", "match", "--endpoint", other_url], 11, "endpoint does"),
        (["--profile", "other-auth"], 10, "credentials do"),
        (
            ["--profile", "match", "--auth", "literal:other:other-session-secret"],
            10,
            "credentials do",
        ),
        (
            ["--profile", "match", "--user", "other", "--password", "other-session-secret"],
            10,
            "credentials do",
        ),
    ):
        exit_code, output = restore(overrides)
        assert exit_code == code, output
        assert f"XML-RPC {subject} not match the required context." in output
        assert "other-url-secret" not in output
        assert "other-session-secret" not in output
        assert calls == []

    exit_code, output = restore(["--profile", "match"])
    assert exit_code == 0, output
    gateway_auth = PYONE_URL_AUTH if entrypoint == "one" else RAW_URL_AUTH
    gateway = ("origin", authority, gateway_auth, "/gateway/origin")
    negotiation = (*gateway, "one.system.version", "oneadmin:test-only")
    reads = [] if entrypoint == "literal" else [negotiation]
    submission = ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    assert calls == [*reads, (*gateway, *submission), submission]
    calls.clear()

    exit_code, output = restore(["--profile", "match"], context="readonly")
    assert exit_code == 16, output
    assert "denies mutating method one.vm.restore" in output
    assert calls == reads

    if entrypoint == "literal":
        args = [
            "--context", "staging", "--require-context", "staging", "--profile", "match",
            "--endpoint", f"{url}/gateway/origin", "raw", "call", "one.vm.restore",
            "--json-args-text", "[7,18,0,-1]", "--i-understand-this-is-unsafe",
        ]
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.output
        other_submission = ("one.vm.restore", "oneadmin:test-only", 7, 18, 0, -1)
        assert calls == [
            ("origin", authority, None, "/gateway/origin", *other_submission),
            other_submission,
        ]


@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.parametrize("wrapper", [False, True], ids=["one", "onevm"])
def test_cli_vm_restore_rejects_version_redirect_before_the_mutation(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    wrapper: bool,
    status: int,
) -> None:
    url, _, calls = endpoint
    args = [
        "--endpoint",
        f"{url}/redirect/{status}",
        "--auth",
        "literal:oneadmin:test-only",
        "--backend",
        "pyone" if wrapper else "auto",
    ]
    if wrapper:
        monkeypatch.setattr(sys, "argv", ["onevm", *args, "restore", "7", "18"])
        with pytest.raises(SystemExit) as exit_info:
            onevm()
        assert exit_info.value.code != 0
        output = capsys.readouterr().err
    else:
        result = runner.invoke(app, [*args, "vm", "restore", "7", "18"])
        assert result.exit_code != 0
        output = result.output
    assert str(status) in output
    assert calls == [("redirect-source", "one.system.version", "oneadmin:test-only")]


@pytest.mark.parametrize(
    "status,error,exit_code",
    [(302, ConnectionError, 11), (401, AuthError, 10), (500, ApiError, 12)],
)
def test_pinned_pyone_reports_redacted_gateway_errors(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    status: int,
    error: type[Exception],
    exit_code: int,
) -> None:
    url, _, calls = endpoint
    gateway_url = f"{url}/gateway/{status}"
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=gateway_url),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    with pytest.raises(error, match=str(status)) as version_failure:
        _validation_client(config, "pyone").server_info()
    with pytest.raises(error, match=str(status)) as restore_failure:
        OneClient.from_config(config, backend="pyone").vm.run_official("restore", ["7", "18"])
    options = [
        "--endpoint", gateway_url, "--auth", "literal:oneadmin:test-only", "--backend", "auto",
    ]
    result = runner.invoke(app, [*options, "--output", "json", "vm", "restore", "7", "18"])
    assert result.exit_code == exit_code, result.output
    monkeypatch.setattr(sys, "argv", ["onevm", *options, "restore", "7", "18"])
    with pytest.raises(SystemExit) as wrapper_exit:
        onevm()
    assert wrapper_exit.value.code == exit_code

    output = [result.output, capsys.readouterr().err]
    for failure in (version_failure, restore_failure):
        assert failure.value.__cause__ is None
        output.append("".join(format_exception(failure.value)))
    for text in output:
        assert f"XML-RPC HTTP error {status}." in text
        for secret in (
            gateway_url,
            "fixture-reason-secret",
            "fixture-location-secret",
            "fixture-response-secret",
        ):
            assert secret not in text
    assert calls == [
        ("one.system.version", "oneadmin:test-only"),
        ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1),
        ("one.system.version", "oneadmin:test-only"),
        ("one.system.version", "oneadmin:test-only"),
    ]


@pytest.mark.parametrize(
    "backend,status,error,exit_code",
    [
        ("raw", 401, ApiError, 12),
        ("raw", 500, ApiError, 12),
        ("pyone", 401, AuthError, 10),
        ("pyone", 500, ApiError, 12),
    ],
)
def test_native_xmlrpc_gateway_errors_redact_credentials(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    backend: str,
    status: int,
    error: type[Exception],
    exit_code: int,
) -> None:
    url, _, calls = endpoint
    gateway = url.replace("://", "://fixture-user:fixture-password@", 1)
    gateway_url = f"{gateway}/gateway/{status}"
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=gateway_url),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    client = OneClient.from_config(config, backend=backend)
    with pytest.raises(error, match=str(status)) as read_failure:
        client.server_info()
    with pytest.raises(error, match=str(status)) as mutation_failure:
        client.raw.call("one.image.delete", [7])

    options = [
        "--endpoint", gateway_url, "--auth", "literal:oneadmin:test-only", "--backend", backend,
    ]
    output = []
    for mode in ("table", "json"):
        result = runner.invoke(app, [*options, "--output", mode, "vm", "show", "7"])
        assert result.exit_code == exit_code, result.output
        assert str(status) in result.output
        output.append(result.output)
    for failure in (read_failure, mutation_failure):
        assert failure.value.__cause__ is None
        output.append("".join(format_exception(failure.value)))
    for text in output:
        for secret in ("fixture-user", "fixture-password", "fixture-response-secret", "/gateway/"):
            assert secret not in text
    assert calls == [
        ("one.system.version", "oneadmin:test-only"),
        ("one.image.delete", "oneadmin:test-only", 7),
        ("one.system.version", "oneadmin:test-only"),
        ("one.system.version", "oneadmin:test-only"),
    ]


def test_pinned_pyone_uses_netrc_only_for_ordinary_requests(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    url, _, calls = endpoint
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login gateway password netrc-test-only\n", encoding="utf-8")
    netrc.chmod(0o600)
    monkeypatch.setenv("NETRC", str(netrc))
    monkeypatch.setenv("http_proxy", url)
    monkeypatch.setenv("no_proxy", "")
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=f"{url}//gateway/netrc"),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    with pytest.raises(AuthError, match="401"):
        _validation_client(config, "pyone").server_info()

    gateway_url = config.connection.endpoint.replace("://", "://url-user:other-password@", 1)
    ordinary = config.model_copy(
        update={"connection": config.connection.model_copy(update={"endpoint": gateway_url})}
    )
    client = OneClient.from_config(ordinary, backend="pyone")
    assert client.vm.run_official("restore", ["7", "18"]) == Ack(
        resource="vm", id=7, action="restore"
    )

    args = [
        "--endpoint", gateway_url, "--auth", "literal:oneadmin:test-only", "--backend", "auto",
    ]
    result = runner.invoke(app, [*args, "vm", "restore", "7", "18"])
    assert result.exit_code == 0, result.output
    monkeypatch.setattr(sys, "argv", ["onevm", *args, "restore", "7", "18"])
    with pytest.raises(SystemExit) as exit_info:
        onevm()
    assert exit_info.value.code == 0

    version = ("one.system.version", GATEWAY_AUTH, "oneadmin:test-only")
    restore = ("one.vm.restore", GATEWAY_AUTH, "oneadmin:test-only", 7, 18, -1, -1)
    restore_dispatch = ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    assert calls == [
        ("one.system.version", None, "oneadmin:test-only"),
        restore,
        restore_dispatch,
        version,
        restore,
        restore_dispatch,
        version,
        restore,
        restore_dispatch,
    ]


def test_forced_pyone_validation_uses_native_default_path_without_raw_transport(
    endpoint: tuple[str, str, list[tuple[object, ...]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    url, version, _ = endpoint
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=url),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )

    def raw_transport_unavailable(**_kwargs: object) -> None:
        pytest.fail("Forced PyONE validation must work independently of raw XML-RPC")

    def accepts_rpc2(handler: SimpleXMLRPCRequestHandler) -> bool:
        return handler.requestline.split()[1] == "/RPC2"

    monkeypatch.setattr("opennebula_cli.sdk.client.RawXmlRpcTransport", raw_transport_unavailable)
    monkeypatch.setattr(SimpleXMLRPCRequestHandler, "is_rpc_path_valid", accepts_rpc2)
    info = _validation_client(config, "pyone").server_info()
    assert (info.version, info.transport) == (version, "pyone")


@pytest.fixture
def loopback_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    getaddrinfo = socket.getaddrinfo

    def resolve(host: str, port: int, *args: int, **kwargs: int) -> object:
        if host == IDNA_HOST:
            host = "127.0.0.1"
        if host != "127.0.0.1":
            raise socket.gaierror(socket.EAI_NONAME, f"Unexpected test hostname: {host}")
        return getaddrinfo(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", resolve)


@pytest.mark.parametrize("route", ["raw", "auto", "literal"])
def test_required_context_raw_restore_uses_canonical_authority(
    runner: CliRunner,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    loopback_dns: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    route: str,
) -> None:
    url, _, calls = endpoint
    port = urlsplit(url).port
    raw_target = "/gateway/%6Frigin?route=blue%2Dops"
    auth_config = tmp_path / "auth.yaml"
    auth_config.write_text(
        f"""current_context: staging
contexts:
  - name: staging
    endpoint: http://url-user:p%C3%A9@faß.test:{port}{raw_target}
    auth:
      username: oneadmin
      password: test-only
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("OPENNEBULA_CLI_AUTH_CONFIG", str(auth_config))
    monkeypatch.setattr(
        "opennebula_cli.config.loader.default_config_path", lambda: tmp_path / "absent.toml"
    )
    if route == "auto":
        supports = PyoneTransport.supports

        def supports_without_restore(transport: PyoneTransport, method: str) -> bool:
            return method != "one.vm.restore" and supports(transport, method)

        monkeypatch.setattr(PyoneTransport, "supports", supports_without_restore)
    backend = "auto" if route == "auto" else "raw"
    options = ["--context", "staging", "--require-context", "staging", "--backend", backend]
    command = (
        [
            "raw", "call", "one.vm.restore", "--json-args-text", "[7,18,-1,-1]",
            "--i-understand-this-is-unsafe",
        ]
        if route == "literal"
        else ["vm", "restore", "7", "18"]
    )
    result = runner.invoke(app, [*options, *command])
    assert result.exit_code == 0, result.output

    authority = f"{IDNA_HOST}:{port}"
    raw_gateway = ("origin", authority, RAW_URL_AUTH, raw_target)
    versions = {
        "literal": [],
        "raw": [(*raw_gateway, "one.system.version", "oneadmin:test-only")],
        "auto": [(
            "origin", authority, PYONE_URL_AUTH, "/gateway/origin?route=blue-ops",
            "one.system.version", "oneadmin:test-only",
        )],
    }
    restore = ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    assert calls == [*versions[route], (*raw_gateway, *restore), restore]


@pytest.mark.parametrize(
    "flow_suffix,flow_target",
    [
        ("/gateway/%6Frigin", "/gateway/%6Frigin/service"),
        ("/gateway/%6Frigin?#operator-note", "/gateway/%6Frigin/service?"),
        (
            "/gateway/%6Frigin///?route=blue%2Dops&empty=#operator-note/",
            "/gateway/%6Frigin/service?route=blue%2Dops&empty=",
        ),
        (
            "/gateway/%6Frigin/Québec?region=Québec&route=a%2fb/+&label=a b#operator-note",
            "/gateway/%6Frigin/Qu%C3%A9bec/service?region=Qu%C3%A9bec&route=a%2fb/+&label=a%20b",
        ),
    ],
)
def test_pinned_clients_share_origin_with_backend_native_auth(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    loopback_dns: None,
    flow_suffix: str,
    flow_target: str,
) -> None:
    url, version, calls = endpoint
    port = urlsplit(url).port
    gateway = f"http://url-user:p%C3%A9@faß.test:{port}"
    native_target = "/gateway/%6Frigin?route=blue%2Dops"
    gateway_url = f"{gateway}{native_target}"
    config = ResolvedConfig(
        connection=ConnectionSettings(
            endpoint=gateway_url, service_endpoints={"oneflow": f"{gateway}{flow_suffix}"}
        ),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )

    ordinary = OneClient.from_config(config, backend="pyone")
    assert ordinary.vm.run_official("restore", ["7", "18"]) == Ack(
        resource="vm", id=7, action="restore"
    )
    for backend in ("pyone", "raw"):
        assert _validation_client(config, backend).server_info().version == version
    assert _validation_client(config, "raw").flow.run_official("list", []) == []

    authority = f"{IDNA_HOST}:{port}"
    pyone_target = "/gateway/origin?route=blue-ops"
    version_request = ("one.system.version", "oneadmin:test-only")
    restore = ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    assert calls == [
        ("origin", authority, PYONE_URL_AUTH, pyone_target, *restore),
        restore,
        ("origin", authority, PYONE_URL_AUTH, pyone_target, *version_request),
        ("origin", authority, RAW_URL_AUTH, native_target, *version_request),
        ("flow-origin", authority, REST_AUTH, flow_target),
    ]


@pytest.mark.parametrize("malformed", ["backslash", "port", "bracket"])
def test_pinned_endpoint_rejection_precedes_auth_and_omits_userinfo(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    loopback_dns: None,
    malformed: str,
) -> None:
    url, _, calls = endpoint
    authority = urlsplit(url).netloc
    password = "fixture-secret"
    bad_url = {
        "backslash": f"http://domain\\user:{password}@{authority}",
        "port": f"http://user:{password}@127.0.0.1:invalid-port",
        "bracket": f"http://user:{password}@[::1",
    }[malformed]

    def unexpected_netrc(_url: str) -> None:
        pytest.fail("NETRC lookup must follow endpoint validation")

    monkeypatch.setattr("requests.utils.get_netrc_auth", unexpected_netrc)
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=bad_url),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    with pytest.raises(ConnectionError, match="Invalid .*endpoint URL") as failure:
        OneClient.from_config(config, backend="pyone").vm.run_official("restore", ["7", "18"])
    assert password not in "".join(format_exception(failure.value))
    for backend in ("pyone", "raw"):
        with pytest.raises(ConnectionError, match="Invalid .*endpoint URL") as failure:
            _validation_client(config, backend).server_info()
        assert password not in "".join(format_exception(failure.value))

    flow_connection = ConnectionSettings(endpoint=url, service_endpoints={"oneflow": bad_url})
    flow_config = config.model_copy(update={"connection": flow_connection})
    with pytest.raises(ConnectionError, match="Invalid .*endpoint URL") as failure:
        _validation_client(flow_config, "raw").flow.run_official("list", [])
    assert password not in "".join(format_exception(failure.value))

    result = runner.invoke(
        app,
        [
            "--endpoint", bad_url, "--auth", "literal:oneadmin:test-only",
            "--backend", "pyone", "--output", "json", "vm", "restore", "7", "18",
        ],
    )
    assert result.exit_code == 11, result.output
    assert "connection_error" in result.output
    assert password not in result.output
    assert calls == []


def test_raw_restore_entrypoints_preserve_native_url_auth(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    url, _, calls = endpoint
    authority = urlsplit(url).netloc
    gateway_url = f"http://url-user:p%C3%A9@{authority}/gateway/origin"
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=gateway_url),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    client = OneClient.from_config(config, backend="raw")
    assert client.vm.run_official("restore", ["7", "18"]) == Ack(
        resource="vm", id=7, action="restore"
    )
    args = [
        "--endpoint", gateway_url, "--auth", "literal:oneadmin:test-only", "--backend", "raw",
    ]
    result = runner.invoke(app, [*args, "vm", "restore", "7", "18"])
    assert result.exit_code == 0, result.output
    monkeypatch.setattr(sys, "argv", ["onevm", *args, "restore", "7", "18"])
    with pytest.raises(SystemExit) as exit_info:
        onevm()
    assert exit_info.value.code == 0

    gateway_request = ("origin", authority, RAW_URL_AUTH, "/gateway/origin")
    version = (*gateway_request, "one.system.version", "oneadmin:test-only")
    restore = ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    submission = (*gateway_request, *restore)
    assert calls == [
        submission, restore,
        version, submission, restore,
        version, submission, restore,
    ]


def test_pinned_pyone_reports_truncation_without_replay(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
) -> None:
    url, _, calls = endpoint
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=f"{url}/truncated"),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    with pytest.raises(ConnectionError, match="Incomplete HTTP response"):
        _validation_client(config, "pyone").server_info()
    with pytest.raises(ConnectionError, match="Incomplete HTTP response"):
        OneClient.from_config(config).vm.run_official("restore", ["7", "18"])
    assert calls == [
        ("one.system.version", "oneadmin:test-only"),
        ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1),
    ]


def test_unrelated_pyone_mutations_keep_the_configured_proxy(
    runner: CliRunner,
    ambient_profile: None,
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    monkeypatch: pytest.MonkeyPatch,
    loopback_dns: None,
) -> None:
    url, _, calls = endpoint
    monkeypatch.setenv("http_proxy", url)
    monkeypatch.setenv("no_proxy", "")
    proxy_only = "http://proxy-only.test/legacy-proxy/RPC2"
    result = runner.invoke(
        app,
        [
            "--endpoint", proxy_only,
            "--auth", "literal:oneadmin:test-only",
            "--backend", "pyone", "image", "delete", "13",
        ],
    )
    assert result.exit_code == 0, result.output
    assert calls == [
        ("proxy", "POST"),
        ("proxy", "POST"),
        ("one.image.delete", "oneadmin:test-only", 13),
    ]
    config = ResolvedConfig(
        connection=ConnectionSettings(endpoint=proxy_only),
        auth=ResolvedAuth(
            username="oneadmin", secret="test-only", source="test", raw_session="oneadmin:test-only"
        ),
    )
    calls.clear()
    client = OneClient.from_config(config, backend="pyone")
    for increment, disk in ((0, -1), (-1, 0)):
        assert client.raw.call("one.vm.restore", [7, 18, increment, disk]).result == 7
    assert calls == [
        ("proxy", "POST"),
        ("one.vm.restore", "oneadmin:test-only", 7, 18, 0, -1),
        ("proxy", "POST"),
        ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, 0),
    ]


@pytest.mark.parametrize("method,args", DOCUMENTED_READ_CALLS)
def test_documented_reads_keep_transport_behavior_without_expanding_policy(
    endpoint: tuple[str, str, list[tuple[object, ...]]],
    method: str,
    args: list[object],
) -> None:
    url, _, calls = endpoint
    request = (method, "oneadmin:test-only", *args)
    for backend in ("pyone", "auto", "raw"):
        route = "retry-read" if backend == "raw" else "redirect/307"
        config = ResolvedConfig(
            connection=ConnectionSettings(endpoint=f"{url}/{route}"),
            auth=ResolvedAuth(
                username="oneadmin",
                secret="test-only",
                source="test",
                raw_session="oneadmin:test-only",
            ),
        )
        allowed = OneClient.from_config(config, backend=backend)
        assert allowed.raw.call(method, args).result == "read-result"
        if backend == "raw":
            assert calls == [request, request]
        else:
            assert calls == [("redirect-source", *request), request]
        calls.clear()

        denied = OneClient.from_config(
            config.model_copy(update={"mutation_policy": "deny"}), backend=backend
        )
        with pytest.raises(PolicyError, match="denies mutating method"):
            denied.raw.call(method, args)
        assert calls == []


def _make_loopback_cert(
    cert: Path, key: Path, tmp_path: Path, *, subject_alt_name: str | None = "IP:127.0.0.1"
) -> None:
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required to generate loopback test certificates")
    openssl_config = tmp_path / "openssl.cnf"
    openssl_config.write_text("[req]\ndistinguished_name = dn\n[dn]\n", encoding="utf-8")
    san_args = ["-addext", f"subjectAltName={subject_alt_name}"] if subject_alt_name else []
    subprocess.run(
        [
            openssl,
            "req",
            "-config",
            str(openssl_config),
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-subj",
            f"/CN={cert.stem}",
            *san_args,
            "-addext",
            "basicConstraints=critical,CA:TRUE",
            "-keyout",
            str(key),
            "-out",
            str(cert),
        ],
        check=True,
        capture_output=True,
    )


@pytest.mark.parametrize("dns_name", ["cloud.test", "cloud.test."], ids=["ordinary", "absolute"])
@pytest.mark.parametrize(
    "subject_alt_name", ["DNS:cloud.test", "DNS:other.test", None],
    ids=["matching-san", "mismatched-san", "cn-only"],
)
def test_direct_clients_preserve_dns_authority_and_verify_hostname(
    dns_name: str, subject_alt_name: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cert, key = tmp_path / "cloud.test.pem", tmp_path / "gateway.key"
    _make_loopback_cert(cert, key, tmp_path, subject_alt_name=subject_alt_name)
    monkeypatch.setenv("ONEAPI_PROTOCOL", "xmlrpc")
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))
    monkeypatch.setenv("SSL_CERT_FILE", str(cert))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert))
    lookups: list[str] = []
    tls_names: list[str | None] = []
    requests: list[tuple[str, str, str | None]] = []
    getaddrinfo = socket.getaddrinfo

    def resolve(host: str, port: int, *args: int, **kwargs: int) -> object:
        lookups.append(host)
        if host != dns_name:
            raise socket.gaierror(socket.EAI_NONAME, f"Unexpected test hostname: {host}")
        return getaddrinfo("127.0.0.1", port, *args, **kwargs)

    def record_sni(_socket: ssl.SSLSocket, name: str | None, _context: ssl.SSLContext) -> None:
        tls_names.append(name)

    class Handler(SimpleXMLRPCRequestHandler):
        def do_POST(self) -> None:
            assert isinstance(self.connection, ssl.SSLSocket)
            protocol = self.connection.selected_alpn_protocol()
            requests.append((self.headers["Host"], self.path, protocol))
            super().do_POST()

        def do_GET(self) -> None:
            assert isinstance(self.connection, ssl.SSLSocket)
            protocol = self.connection.selected_alpn_protocol()
            requests.append((self.headers["Host"], self.path, protocol))
            if self.path != "/service" or self.headers.get("Authorization") != REST_AUTH:
                self.send_error(400)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"DOCUMENT_POOL": {}}')

    with SimpleXMLRPCServer(("127.0.0.1", 0), Handler, logRequests=False) as server:
        server.register_function(lambda _session: [True, "7.4.2", 0], "one.system.version")
        server.register_function(lambda *_args: [True, 7, 0], "one.vm.restore")
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, key)
        tls.sni_callback = record_sni
        tls.set_alpn_protocols(["http/1.1"])
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        authority = f"{dns_name}:{server.server_address[1]}"
        config = ResolvedConfig(
            connection=ConnectionSettings(
                endpoint=f"https://{authority}/RPC2",
                service_endpoints={"oneflow": f"https://{authority}"},
            ),
            auth=ResolvedAuth(
                username="oneadmin",
                secret="test-only",
                source="test",
                raw_session="oneadmin:test-only",
            ),
        )
        validator = _validation_client(config, "pyone")
        client = OneClient.from_config(config, backend="pyone")
        monkeypatch.setattr(socket, "getaddrinfo", resolve)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        check_sibling_validators = dns_name.endswith(".") and subject_alt_name is not None
        try:
            if subject_alt_name == "DNS:cloud.test":
                assert validator.server_info().version == "7.4.2"
                assert client.vm.run_official("restore", ["7", "18"]) == Ack(
                    resource="vm", id=7, action="restore"
                )
            else:
                with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                    validator.server_info()
                with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                    client.vm.run_official("restore", ["7", "18"])
                assert requests == []
            if subject_alt_name == "DNS:other.test":
                unverified_connection = config.connection.model_copy(update={"verify_ssl": False})
                unverified = OneClient.from_config(
                    config.model_copy(update={"connection": unverified_connection}), backend="pyone"
                )
                assert unverified.vm.run_official("restore", ["7", "18"]) == Ack(
                    resource="vm", id=7, action="restore"
                )
            if check_sibling_validators:
                raw_validator = _validation_client(config, "raw")
                raw_restore = OneClient._from_config(
                    config, backend="raw", direct="context-restore"
                )
                if subject_alt_name == "DNS:cloud.test":
                    assert raw_validator.server_info().version == "7.4.2"
                    assert raw_validator.flow.run_official("list", []) == []
                    assert raw_restore.vm.run_official("restore", ["7", "18"]) == Ack(
                        resource="vm", id=7, action="restore"
                    )
                else:
                    with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                        raw_validator.server_info()
                    with pytest.raises(ApiError, match="CERTIFICATE_VERIFY_FAILED"):
                        raw_validator.flow.run_official("list", [])
                    with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                        raw_restore.vm.run_official("restore", ["7", "18"])
        finally:
            server.shutdown()
            thread.join(timeout=5)

    attempts = 3 if subject_alt_name == "DNS:other.test" else 2
    if check_sibling_validators:
        attempts += 3
    assert lookups == [dns_name] * attempts
    assert tls_names == ["cloud.test"] * attempts
    successful = {"DNS:cloud.test": 2, "DNS:other.test": 1, None: 0}
    expected_requests = [(authority, "/RPC2", "http/1.1")] * successful[subject_alt_name]
    if check_sibling_validators and subject_alt_name == "DNS:cloud.test":
        expected_requests.extend([
            (authority, "/RPC2", None), (authority, "/service", "http/1.1"),
            (authority, "/RPC2", None),
        ])
    assert requests == expected_requests


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("operation", ["version", "restore"])
@pytest.mark.parametrize("backend", ["raw", "pyone"])
def test_xmlrpc_response_timeout_without_global_socket_default(
    backend: str,
    scheme: str,
    operation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))
    calls: list[tuple[object, ...]] = []
    finished = Event()

    class Handler(SimpleXMLRPCRequestHandler):
        def do_POST(self) -> None:
            args, method = loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((method, *args))
            finished.wait(timeout=3)

    with SimpleXMLRPCServer(("127.0.0.1", 0), Handler, logRequests=False) as server:
        if scheme == "https":
            cert, key = tmp_path / "loopback.pem", tmp_path / "loopback.key"
            _make_loopback_cert(cert, key, tmp_path)
            monkeypatch.setenv("SSL_CERT_FILE", str(cert))
            monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(cert))
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        host, port = server.server_address
        config = ResolvedConfig(
            connection=ConnectionSettings(endpoint=f"{scheme}://{host}:{port}", timeout=0.25),
            auth=ResolvedAuth(
                username="oneadmin",
                secret="test-only",
                source="test",
                raw_session="oneadmin:test-only",
            ),
        )
        monkeypatch.setenv("ONEAPI_PROTOCOL", "xmlrpc")
        previous_timeout = socket.getdefaulttimeout()
        client = (
            _validation_client(config, backend)
            if operation == "version"
            else OneClient.from_config(config, backend=backend)
        )
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        socket.setdefaulttimeout(None)
        thread.start()
        try:
            with pytest.raises(TimeoutError):
                if operation == "version":
                    client.server_info()
                else:
                    client.vm.run_official("restore", ["7", "18"])
        finally:
            finished.set()
            server.shutdown()
            thread.join(timeout=5)
            socket.setdefaulttimeout(previous_timeout)
    expected = (
        ("one.system.version", "oneadmin:test-only")
        if operation == "version"
        else ("one.vm.restore", "oneadmin:test-only", 7, 18, -1, -1)
    )
    assert calls == [expected]


def test_validator_preserves_additive_trust_and_rejects_untrusted_https(
    runner: CliRunner,
    ambient_profile: None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("NETRC", str(tmp_path / "absent-netrc"))
    openssl = shutil.which("openssl")
    if openssl is None:
        pytest.skip("openssl is required to hash loopback test certificates")
    cert_dir = tmp_path / "additional"
    cert_dir.mkdir()
    requests_only_cert = tmp_path / "requests-only.pem"
    system_only_cert = tmp_path / "system-only.pem"
    extra_cert = cert_dir / "extra.pem"
    untrusted_cert = tmp_path / "untrusted.pem"
    certs = [
        (requests_only_cert, tmp_path / "requests-only.key"),
        (extra_cert, tmp_path / "extra.key"),
        (system_only_cert, tmp_path / "system-only.key"),
        (untrusted_cert, tmp_path / "untrusted.key"),
    ]
    for cert, key in certs:
        _make_loopback_cert(cert, key, tmp_path)
    subject_hash = subprocess.check_output(
        [openssl, "x509", "-in", str(extra_cert), "-noout", "-subject_hash"], text=True
    ).strip()
    (cert_dir / f"{subject_hash}.0").symlink_to(extra_cert.name)
    monkeypatch.setattr("requests.certs.where", lambda: str(requests_only_cert))
    monkeypatch.setenv("SSL_CERT_FILE", str(system_only_cert))
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(untrusted_cert))
    monkeypatch.setenv("ONE_CERT_DIR", str(cert_dir))
    monkeypatch.setenv("ONE_DISABLE_SSL_VERIFY", "1")
    monkeypatch.setenv("ONEAPI_PROTOCOL", "xmlrpc")
    monkeypatch.setenv("https_proxy", "http://127.0.0.1:1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    auth_file = tmp_path / "auth.yaml"
    monkeypatch.setenv("OPENNEBULA_CLI_AUTH_CONFIG", str(auth_file))
    flow_alpn: list[str | None] = []

    class Handler(SimpleXMLRPCRequestHandler):
        def do_GET(self) -> None:
            assert isinstance(self.connection, ssl.SSLSocket)
            flow_alpn.append(self.connection.selected_alpn_protocol())
            if self.path != "/service":
                self.send_error(404)
                return
            if self.headers.get("Authorization") != REST_AUTH:
                self.send_error(401)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"DOCUMENT_POOL": {}}')

    def version(session: str) -> list[object]:
        if session != "oneadmin:test-only":
            return [False, "Unexpected credentials", 0x0100]
        return [True, "7.4.2", 0]

    restore_calls: list[tuple[object, ...]] = []

    def restore(*args: object) -> list[object]:
        restore_calls.append(args)
        return [True, 7, 0]

    for cert, key in certs:
        with SimpleXMLRPCServer(("127.0.0.1", 0), Handler, logRequests=False) as server:
            server.register_function(version, "one.system.version")
            server.register_function(restore, "one.vm.restore")
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key)
            tls.set_alpn_protocols(["http/1.1"])
            server.socket = tls.wrap_socket(server.socket, server_side=True)
            host, port = server.server_address
            url = f"HtTpS://{host}:{port}"
            auth_file.write_text(
                f"""current_context: named
contexts:
  - name: named
    endpoint: {url}
    endpoints:
      oneflow: {url}
    auth:
      username: oneadmin
      password: test-only
""",
                encoding="utf-8",
            )
            config = _config("named")
            thread = Thread(
                target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
            )
            thread.start()
            try:
                pyone = _validation_client(config, "pyone")
                raw = _validation_client(config, "raw")
                flow_config = config.model_copy(
                    update={
                        "connection": config.connection.model_copy(
                            update={"endpoint": f"http://{host}:{port}"}
                        )
                    }
                )
                flow = _validation_client(flow_config, "raw").flow
                flow_alpn.clear()
                if cert == untrusted_cert:
                    with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                        pyone.server_info()
                else:
                    info = pyone.server_info()
                    assert (info.version, info.transport) == ("7.4.2", "pyone")
                if cert in (requests_only_cert, untrusted_cert):
                    with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                        raw.server_info()
                    with pytest.raises(ApiError, match="CERTIFICATE_VERIFY_FAILED"):
                        flow.run_official("list", [])
                    assert flow_alpn == []
                else:
                    info = raw.server_info()
                    assert (info.version, info.transport) == ("7.4.2", "raw")
                    assert flow.run_official("list", []) == []
                    assert flow_alpn == ["http/1.1"]
                if cert == system_only_cert:
                    with monkeypatch.context() as env:
                        env.delenv("REQUESTS_CA_BUNDLE")
                        env.delenv("CURL_CA_BUNDLE", raising=False)
                        ordinary = OneClient.from_config(
                            raw.config.model_copy(update={"mutation_policy": "allow"}),
                            backend="pyone",
                        )
                        with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                            ordinary.vm.run_official("restore", ["7", "18"])
                if cert == extra_cert:
                    ordinary_connection = raw.config.connection.model_copy(
                        update={"cert_dir": None}
                    )
                    ordinary_config = raw.config.model_copy(
                        update={"connection": ordinary_connection, "mutation_policy": "allow"}
                    )
                    with monkeypatch.context() as env:
                        env.setenv("REQUESTS_CA_BUNDLE", str(requests_only_cert))
                        env.setenv("CURL_CA_BUNDLE", str(extra_cert))
                        ordinary = OneClient.from_config(ordinary_config, backend="pyone")
                        with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                            ordinary.vm.run_official("restore", ["7", "18"])

                        rotating_bundle = tmp_path / "rotating-bundle.pem"
                        rotating_bundle.write_bytes(extra_cert.read_bytes())
                        env.setenv("REQUESTS_CA_BUNDLE", str(rotating_bundle))
                        env.setenv("CURL_CA_BUNDLE", str(requests_only_cert))
                        ordinary = OneClient.from_config(ordinary_config, backend="pyone")
                        assert ordinary.vm.run_official("restore", ["7", "18"]) == Ack(
                            resource="vm", id=7, action="restore"
                        )
                        rotating_bundle.write_bytes(requests_only_cert.read_bytes())
                        with pytest.raises(TlsError, match="CERTIFICATE_VERIFY_FAILED"):
                            ordinary.vm.run_official("restore", ["7", "18"])
                        env.delenv("REQUESTS_CA_BUNDLE")
                        env.setenv("CURL_CA_BUNDLE", str(cert_dir))
                        env.delenv("ONE_DISABLE_SSL_VERIFY")
                        env.delenv("ONE_CERT_DIR")
                        result = runner.invoke(
                            app,
                            [
                                "--endpoint",
                                url,
                                "--auth",
                                "literal:oneadmin:test-only",
                                "--backend",
                                "auto",
                                "vm",
                                "restore",
                                "7",
                                "18",
                            ],
                        )
                        assert result.exit_code == 0, result.output

                        env.delenv("CURL_CA_BUNDLE")
                        ordinary = OneClient.from_config(
                            raw.config.model_copy(update={"mutation_policy": "allow"}),
                            backend="pyone",
                        )
                        assert ordinary.vm.run_official("restore", ["7", "18"]) == Ack(
                            resource="vm", id=7, action="restore"
                        )
            finally:
                server.shutdown()
                thread.join(timeout=5)
    assert restore_calls == [("oneadmin:test-only", 7, 18, -1, -1)] * 3
