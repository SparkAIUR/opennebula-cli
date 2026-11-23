"""PyONE-backed transport adapter."""

from __future__ import annotations

import builtins
import inspect
import re
import ssl
import xmlrpc.client
from typing import TYPE_CHECKING, Any

from opennebula_cli.sdk.exceptions import (
    ApiError,
    ApiFault,
    AuthError,
    ConnectionError,
    TimeoutError,
    TlsError,
)

if TYPE_CHECKING:
    from _typeshed import SizedBuffer


class _PinnedRequestsTransport(xmlrpc.client.Transport):
    def __init__(self, scheme: str, timeout: float, verify: bool | str) -> None:
        super().__init__()
        self._scheme = scheme
        self._timeout = timeout
        self._verify = verify

    def request(
        self,
        host: str | tuple[str, dict[str, str]],
        handler: str,
        request_body: SizedBuffer,
        verbose: bool = False,
    ) -> tuple[Any, ...]:
        import requests  # type: ignore[import-untyped]

        hostname, headers, _ = self.get_host_info(host)
        with requests.post(
            f"{self._scheme}://{hostname}{handler}",
            data=request_body,
            headers={"Content-Type": "text/xml", **dict(headers)},
            timeout=self._timeout,
            verify=self._verify,
            allow_redirects=False,
        ) as response:
            if response.status_code != 200:
                raise ConnectionError(
                    f"PyONE XML-RPC returned HTTP {response.status_code}.", transport="pyone"
                )
            parser, unmarshaller = self.getparser()
            parser.feed(response.content)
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
        follow_redirects: bool = True,
    ) -> None:
        try:
            import pyone
        except ImportError as exc:  # pragma: no cover - dependency error is environment-specific
            raise ConnectionError("pyone is not installed.") from exc

        kwargs: dict[str, object] = {"session": session, "timeout": timeout}
        parameters = inspect.signature(pyone.OneServer).parameters
        if "https_verify" in parameters:
            kwargs["https_verify"] = verify_ssl
        if cert_dir and "cert_dir" in parameters:
            kwargs["cert_dir"] = cert_dir
        self._client = pyone.OneServer(endpoint, **kwargs)
        if not follow_redirects:
            scheme = "https" if endpoint.startswith("https://") else "http"
            verify = (cert_dir or True) if verify_ssl else False
            transport = _PinnedRequestsTransport(scheme, timeout, verify)
            xmlrpc.client.ServerProxy.__init__(self._client, endpoint, transport=transport)

    @property
    def name(self) -> str:
        return "pyone"

    def supports(self, method: str) -> bool:
        """Check local binding availability without contacting OpenNebula."""

        try:
            target = self._resolve_method(method)
        except (AttributeError, TypeError):
            return False
        return callable(target)

    def call(self, method: str, *args: object) -> Any:
        """Resolve and invoke a dotted PyONE method."""

        try:
            target = self._resolve_method(method)
            return target(*args)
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
        except ConnectionError:
            raise
        except OSError as exc:
            raise ConnectionError(str(exc), method=method, transport=self.name) from exc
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

    def _resolve_method(self, method: str) -> Any:
        current: Any = self._client
        for part in method.split("."):
            if part == "one":
                continue
            current = getattr(current, part)
        return current
