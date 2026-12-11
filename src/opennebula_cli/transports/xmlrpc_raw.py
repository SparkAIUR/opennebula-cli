"""Fallback raw XML-RPC transport."""

from __future__ import annotations

import builtins
import re
import ssl
import xmlrpc.client
from http.client import HTTPConnection, HTTPSConnection
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

from opennebula_cli.config.endpoints import split_endpoint
from opennebula_cli.sdk.exceptions import (
    ApiError,
    ApiFault,
    ConnectionError,
    TimeoutError,
    TlsError,
)
from opennebula_cli.transports.methods import uses_read_transport
from opennebula_cli.transports.rest import _AbsoluteDnsHTTPSConnection, _prepare_direct_url

if TYPE_CHECKING:
    from _typeshed import SizedBuffer

METHOD_PATTERN = re.compile(r"^one(?:\.[a-z][a-z0-9_]*){2,3}$")


class _TimedTransport(xmlrpc.client.Transport):
    def __init__(self, timeout: float, headers: tuple[tuple[str, str], ...]) -> None:
        super().__init__(headers=headers)
        self._timeout = timeout

    def make_connection(self, host: str | tuple[str, dict[str, str]]) -> HTTPConnection:
        connection = super().make_connection(host)
        connection.timeout = self._timeout
        return connection


class _TimedSafeTransport(xmlrpc.client.SafeTransport):
    context: ssl.SSLContext

    def __init__(
        self,
        timeout: float,
        context: ssl.SSLContext,
        headers: tuple[tuple[str, str], ...],
        *,
        absolute_dns: bool,
    ) -> None:
        super().__init__(context=context, headers=headers)
        self._timeout = timeout
        self._absolute_dns = absolute_dns

    def make_connection(self, host: str | tuple[str, dict[str, str]]) -> HTTPSConnection:
        if self._absolute_dns:
            cached_host, cached_connection = self._connection
            if host == cached_host and isinstance(cached_connection, HTTPSConnection):
                return cached_connection
            authority, self._extra_headers, _ = self.get_host_info(host)
            absolute_connection = _AbsoluteDnsHTTPSConnection(
                authority, timeout=self._timeout, context=self.context
            )
            self._connection = host, absolute_connection
            return absolute_connection
        connection = super().make_connection(host)
        connection.timeout = self._timeout
        return connection


def _single_request_and_close(
    self: xmlrpc.client.Transport,
    host: str | tuple[str, dict[str, str]],
    handler: str,
    request_body: SizedBuffer,
    verbose: bool = False,
) -> tuple[Any, ...]:
    try:
        return self.single_request(host, handler, request_body, verbose)
    finally:
        self.close()


class _SingleRequestTransport(_TimedTransport):
    request = _single_request_and_close


class _SingleRequestSafeTransport(_TimedSafeTransport):
    request = _single_request_and_close


class RawXmlRpcTransport:
    """Minimal raw XML-RPC escape hatch for unsupported PyONE cases."""

    def __init__(
        self,
        endpoint: str,
        session: str,
        *,
        timeout: float,
        verify_ssl: bool,
        cert_dir: str | None = None,
        _canonical: bool = False,
    ) -> None:
        self._session = session
        headers: tuple[tuple[str, str], ...] = ()
        if _canonical:
            canonical_endpoint, _ = _prepare_direct_url(endpoint, use_url_auth=False)
            original = split_endpoint(endpoint)
            try:
                _, native_headers, _ = xmlrpc.client.Transport().get_host_info(
                    original.netloc
                )
            except UnicodeError:
                raise ConnectionError("Invalid direct endpoint URL.") from None
            headers = tuple(native_headers)
            endpoint = split_endpoint(canonical_endpoint)._replace(
                path=original.path, query=original.query
            ).geturl()
        parsed_endpoint = split_endpoint(endpoint)
        if parsed_endpoint.scheme == "https":
            context = ssl.create_default_context()
            if cert_dir:
                context.load_verify_locations(capath=cert_dir)
            if not verify_ssl:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            absolute_dns = _canonical and (parsed_endpoint.hostname or "").endswith(".")
            transport: xmlrpc.client.Transport = _TimedSafeTransport(
                timeout, context, headers, absolute_dns=absolute_dns
            )
            single: xmlrpc.client.Transport = _SingleRequestSafeTransport(
                timeout, context, headers, absolute_dns=absolute_dns
            )
        else:
            transport = _TimedTransport(timeout, headers)
            single = _SingleRequestTransport(timeout, headers)
        self._server = xmlrpc.client.ServerProxy(endpoint, transport=transport, allow_none=True)
        self._single_server = xmlrpc.client.ServerProxy(endpoint, transport=single, allow_none=True)

    @property
    def name(self) -> str:
        return "raw"

    @staticmethod
    def validate_method(method: str) -> None:
        """Reject malformed or private XML-RPC method names before contact."""

        if not METHOD_PATTERN.fullmatch(method) or "__" in method:
            raise ApiError(
                "Raw XML-RPC method must be a complete public one.* method name.",
                method=method,
                transport="raw",
            )

    def supports(self, method: str) -> bool:
        return bool(METHOD_PATTERN.fullmatch(method)) and "__" not in method

    def _invoke(self, method: str, *args: object) -> Any:
        self.validate_method(method)
        try:
            server = self._server if uses_read_transport(method) else self._single_server
            target: Any = getattr(server, method)
            response = target(self._session, *args)
            if (
                isinstance(response, (list, tuple))
                and response
                and isinstance(response[0], bool)
            ):
                if len(response) != 3 and (len(response) != 5 or response[0]):
                    raise ApiError(
                        "Unexpected OpenNebula XML-RPC response envelope.",
                        method=method,
                        transport=self.name,
                    )
                success, payload, code = response[:3]
                if not success:
                    raise ApiFault(
                        str(payload),
                        fault_code=int(code),
                        fault_string=str(payload),
                        method=method,
                        transport=self.name,
                    )
                return payload
            return response
        except ApiError:
            raise
        except xmlrpc.client.ProtocolError as exc:
            raise ApiError(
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
        except ssl.SSLError as exc:
            raise TlsError(str(exc), method=method, transport=self.name) from exc
        except builtins.TimeoutError as exc:
            raise TimeoutError(str(exc), method=method, transport=self.name) from exc
        except OSError as exc:
            raise ConnectionError(str(exc), method=method, transport=self.name) from exc
        except Exception as exc:  # pragma: no cover - depends on live backend
            raise ApiError(str(exc), method=method, transport=self.name) from exc

    @classmethod
    def _xml_value(cls, element: ElementTree.Element) -> object:
        children = list(element)
        if not children:
            return element.text or ""
        result: dict[str, object] = {}
        for child in children:
            value = cls._xml_value(child)
            if child.tag not in result:
                result[child.tag] = value
            elif isinstance(result[child.tag], list):
                existing = result[child.tag]
                assert isinstance(existing, list)
                existing.append(value)
            else:
                result[child.tag] = [result[child.tag], value]
        return result

    @classmethod
    def _materialize(cls, payload: object) -> object:
        if not isinstance(payload, str) or not payload.lstrip().startswith("<"):
            return payload
        try:
            root = ElementTree.fromstring(payload)
        except ElementTree.ParseError:
            return payload
        return cls._xml_value(root)

    def call(self, method: str, *args: object) -> Any:
        """Invoke a method and materialize upstream XML into stable mappings."""

        return self._materialize(self._invoke(method, *args))

    def call_raw(self, method: str, *args: object) -> Any:
        """Invoke a method while preserving its literal server payload."""

        return self._invoke(method, *args)
