"""PyONE-backed transport adapter."""

from __future__ import annotations

import builtins
import inspect
import os
import re
import ssl
import xmlrpc.client
from functools import cached_property, partial
from http.client import HTTPS_PORT, HTTPConnection, HTTPResponse, IncompleteRead
from typing import TYPE_CHECKING, Any, Literal
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request

from opennebula_cli.config.endpoints import split_endpoint
from opennebula_cli.sdk.exceptions import (
    ApiError,
    ApiFault,
    AuthError,
    ConnectionError,
    TimeoutError,
    TlsError,
)
from opennebula_cli.transports.rest import _direct_opener, _prepare_direct_url

if TYPE_CHECKING:
    from _typeshed import SizedBuffer


DirectPurpose = Literal["validation", "restore"]


class _AbsoluteDnsHTTPSConnection(HTTPConnection):
    default_port = HTTPS_PORT

    def __init__(self, host: str, *, timeout: float | None, context: ssl.SSLContext) -> None:
        super().__init__(host, timeout=timeout)
        self._tls_context = context

    def connect(self) -> None:
        super().connect()
        assert self.sock is not None
        self.sock = self._tls_context.wrap_socket(self.sock, server_hostname=self.host.rstrip("."))


class _AbsoluteDnsHTTPSHandler(HTTPSHandler):
    def __init__(self, context: ssl.SSLContext) -> None:
        super().__init__(context=context)
        self._tls_context = context

    def https_open(self, req: Request) -> HTTPResponse:
        connection = partial(_AbsoluteDnsHTTPSConnection, context=self._tls_context)
        return self.do_open(connection, req)


class _DirectXmlRpcTransport(xmlrpc.client.Transport):
    def __init__(
        self,
        endpoint: str,
        timeout: float,
        verify_ssl: bool,
        cert_dir: str | None,
        *,
        validation: bool,
    ) -> None:
        super().__init__()
        self._endpoint = endpoint
        self._scheme = split_endpoint(endpoint).scheme
        self._timeout = timeout
        self._verify_ssl = verify_ssl
        self._cert_dir = cert_dir
        self._validation = validation

    def _ssl_context(self) -> ssl.SSLContext | None:
        if self._scheme != "https":
            return None
        if not self._verify_ssl:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return context

        from requests.certs import where  # type: ignore[import-untyped]

        if self._validation:
            context = ssl.create_default_context()
            context.load_verify_locations(cafile=where(), capath=self._cert_dir)
        else:
            bundle = os.getenv("REQUESTS_CA_BUNDLE") or os.getenv("CURL_CA_BUNDLE")
            if not bundle:
                context = ssl.create_default_context(cafile=where(), capath=self._cert_dir)
            elif os.path.isdir(bundle):
                context = ssl.create_default_context(capath=bundle)
            else:
                context = ssl.create_default_context(cafile=bundle)
        context.hostname_checks_common_name = False
        return context

    def request(
        self,
        host: str | tuple[str, dict[str, str]],
        handler: str,
        request_body: SizedBuffer,
        verbose: bool = False,
    ) -> tuple[Any, ...]:
        url, authorization = _prepare_direct_url(
            self._endpoint, use_netrc=not self._validation, request_target=handler
        )
        request = Request(
            url,
            data=bytes(request_body),
            headers={"Content-Type": "text/xml"},
            method="POST",
        )
        if authorization is not None:
            request.add_header("Authorization", authorization)
        context = self._ssl_context()
        hostname = split_endpoint(url).hostname
        https_handler = (
            _AbsoluteDnsHTTPSHandler(context)
            if context is not None and hostname and hostname.endswith(".")
            else None
        )
        opener = _direct_opener(context, https_handler=https_handler)
        with opener.open(request, timeout=self._timeout) as response:
            parser, unmarshaller = self.getparser()
            parser.feed(response.read())
            parser.close()
            return unmarshaller.close()


class PyoneTransport:
    """Primary XML-RPC transport backed by PyONE."""

    def __init__(
        self,
        endpoint: str,
        session: str,
        *,
        timeout: float,
        verify_ssl: bool,
        cert_dir: str | None = None,
        _direct: DirectPurpose | None = None,
    ) -> None:
        try:
            import pyone
        except ImportError as exc:  # pragma: no cover - dependency error is environment-specific
            raise ConnectionError("pyone is not installed.") from exc

        kwargs: dict[str, object] = {"session": session, "protocol": "xmlrpc"}
        parameters = inspect.signature(pyone.OneServer).parameters
        if "https_verify" in parameters:
            kwargs["https_verify"] = verify_ssl
        if cert_dir and "cert_dir" in parameters:
            kwargs["cert_dir"] = cert_dir
        configured_endpoint = endpoint
        parsed = split_endpoint(endpoint)
        if parsed.scheme in {"http", "https"}:
            endpoint = parsed.geturl()

        def direct_client() -> Any:
            client = pyone.OneServer(endpoint, **kwargs)
            validation = _direct == "validation"
            transport = _DirectXmlRpcTransport(
                configured_endpoint,
                timeout,
                validation or verify_ssl,
                cert_dir,
                validation=validation,
            )
            xmlrpc.client.ServerProxy.__init__(client, endpoint, transport=transport)
            return client

        self._client = (
            direct_client() if _direct else pyone.OneServer(endpoint, timeout=timeout, **kwargs)
        )
        self._restore_client_factory = (
            direct_client if not _direct and parsed.scheme in {"http", "https"} else None
        )

    @cached_property
    def _restore_client(self) -> Any:
        if self._restore_client_factory is None:
            return self._client
        return self._restore_client_factory()

    @property
    def name(self) -> str:
        return "pyone"

    def supports(self, method: str) -> bool:
        """Check local binding availability without contacting OpenNebula."""

        try:
            target = self._resolve_method(self._client, method)
        except (AttributeError, TypeError):
            return False
        return callable(target)

    def call(self, method: str, *args: object) -> Any:
        """Resolve and invoke a dotted PyONE method."""

        try:
            whole_vm_restore = (
                method == "one.vm.restore"
                and len(args) == 4
                and all(type(selector) is int and selector == -1 for selector in args[2:])
            )
            client = self._restore_client if whole_vm_restore else self._client
            target = self._resolve_method(client, method)
            return target(*args)
        except xmlrpc.client.ProtocolError as exc:
            error_type = AuthError if exc.errcode in {401, 407} else ApiError
            raise error_type(
                f"XML-RPC HTTP error {exc.errcode}.", method=method, transport=self.name
            ) from None
        except xmlrpc.client.Fault as exc:
            raise ApiFault(
                str(exc),
                fault_code=int(exc.faultCode),
                fault_string=str(exc.faultString),
                method=method,
                transport=self.name,
            ) from exc
        except HTTPError as exc:
            exc.close()
            message = f"XML-RPC HTTP error {exc.code}."
            if exc.code == 401:
                raise AuthError(message, method=method, transport=self.name) from None
            if 300 <= exc.code < 400:
                raise ConnectionError(message, method=method, transport=self.name) from None
            raise ApiError(message, method=method, transport=self.name) from None
        except ConnectionError:
            raise
        except IncompleteRead:
            raise ConnectionError(
                "Incomplete HTTP response.", method=method, transport=self.name
            ) from None
        except OSError as exc:
            cause = exc.reason if isinstance(exc, URLError) else exc
            network_error: type[ConnectionError] = ConnectionError
            if isinstance(cause, ssl.SSLError):
                network_error = TlsError
            elif isinstance(cause, builtins.TimeoutError):
                network_error = TimeoutError
            raise network_error(str(exc), method=method, transport=self.name) from exc
        except Exception as exc:  # pragma: no cover - depends on live backend
            message = str(exc)
            lowered = message.lower()
            exception_name = type(exc).__name__
            known_fault_codes = {
                "OneAuthenticationException": 0x0100,
                "OneAuthorizationException": 0x0200,
                "OneNoExistsException": 0x0400,
                "OneActionException": 0x0800,
                "OneApiException": 0x1000,
                "OneInternalException": 0x2000,
            }
            parsed_fault = re.search(r"<Fault\s+(-?\d+):", message)
            fault_code = known_fault_codes.get(exception_name)
            if parsed_fault is not None:
                fault_code = int(parsed_fault.group(1))
            if fault_code is not None:
                raise ApiFault(
                    message,
                    fault_code=fault_code,
                    fault_string=message,
                    method=method,
                    transport=self.name,
                ) from exc
            if "auth" in lowered or "login" in lowered:
                raise AuthError(message, method=method, transport=self.name) from exc
            raise ApiError(message, method=method, transport=self.name) from exc

    @staticmethod
    def _resolve_method(client: Any, method: str) -> Any:
        current = client
        for part in method.split("."):
            if part == "one":
                continue
            current = getattr(current, part)
        return current
