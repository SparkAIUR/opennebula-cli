"""Run sanitized, read-only compatibility checks against a named context."""

from __future__ import annotations

import argparse
import json

from opennebula_cli.config.merge import merge_runtime_config
from opennebula_cli.config.models import ResolvedConfig
from opennebula_cli.sdk.client import OneClient


def _config(context: str) -> ResolvedConfig:
    return merge_runtime_config(
        profile_name=None,
        profile=None,
        context_name=context,
        require_context=context,
        cli_endpoint=None,
        cli_auth=None,
        cli_user=None,
        cli_password=None,
        cli_output="json",
        cli_no_pager=True,
        cli_timeout=15.0,
        cli_no_verify=False,
        cli_cert_dir=None,
        verbose=0,
        debug=False,
        allow_service_env_overrides=False,
    ).model_copy(update={"mutation_policy": "deny"})


def _validation_client(config: ResolvedConfig, backend: str) -> OneClient:
    connection = config.connection.model_copy(update={"verify_ssl": True})
    return OneClient._from_config(
        config.model_copy(update={"connection": connection}), backend=backend, direct=True
    )


def _check_family(
    client: OneClient,
    family: str,
    *,
    full_fields: tuple[str, ...] = (),
) -> dict[str, object]:
    service = getattr(client, family)
    items = service.list()
    result: dict[str, object] = {"count": len(items), "list": "pass", "show": "empty"}
    if items:
        identifier = items[0].id
        service.show(identifier)
        result["show"] = "pass"
        if full_fields and hasattr(service, "show_full"):
            full = service.show_full(identifier)
            result["full_fields"] = {field: field in full for field in full_fields}
    return result


def validate(context: str, *, expect_version: str | None = None) -> dict[str, object]:
    config = _config(context)
    summary: dict[str, object] = {
        "context": context,
        "mutation_policy": config.mutation_policy,
        "backends": {},
    }
    backends = summary["backends"]
    assert isinstance(backends, dict)
    pyone_client = _validation_client(config, "pyone")
    raw_client = _validation_client(config, "raw")
    for backend, client in (("pyone", pyone_client), ("raw", raw_client)):
        info = client.server_info()
        if expect_version is not None and info.version != expect_version:
            raise ValueError(f"{backend} returned an unexpected OpenNebula server version.")
        checks: dict[str, object] = {
            "server_version": info.version,
            "profile": info.profile,
            "transport": info.transport,
        }
        families: tuple[tuple[str, tuple[str, ...]], ...] = (
            ("vm", ("STATE", "LCM_STATE", "TEMPLATE", "USER_TEMPLATE")),
            ("host", ("STATE", "HOST_SHARE", "TEMPLATE")),
            ("image", ("STATE", "DATASTORE_ID", "TEMPLATE")),
            ("template", ("TEMPLATE",)),
            ("vnet", ("AR_POOL", "TEMPLATE")),
            ("datastore", ("TOTAL_MB", "FREE_MB", "USED_MB", "TEMPLATE")),
            ("cluster", ("HOSTS", "DATASTORES", "VNETS")),
        )
        for family, fields in families:
            checks[family] = _check_family(client, family, full_fields=fields)
        checks["acl"] = {"count": len(client.acl.list()), "list": "pass"}
        backends[backend] = checks

    rest_checks: dict[str, object] = {}
    try:
        flow_records = raw_client.flow.run_official("list", [])
        flow_roles = [role for record in flow_records for role in getattr(record, "roles", [])]
        rest_checks["oneflow"] = {
            "count": len(flow_records),
            "list": "pass",
            "service_state_pairs": all(
                getattr(record, "state", None) is not None
                and getattr(record, "state_id", None) is not None
                for record in flow_records
            ),
            "role_state_pairs": all(
                getattr(role, "state", None) is not None
                and getattr(role, "state_id", None) is not None
                for role in flow_roles
            ),
        }
    except Exception as exc:
        rest_checks["oneflow"] = {"list": "unavailable", "error_type": type(exc).__name__}
    if "oneform" in config.connection.service_endpoints:
        try:
            rest_checks["oneform"] = {
                "count": len(raw_client.form.list()),
                "list": "pass",
            }
        except Exception as exc:
            rest_checks["oneform"] = {
                "list": "unavailable",
                "error_type": type(exc).__name__,
            }
    else:
        rest_checks["oneform"] = {"list": "not_configured"}
    summary["rest"] = rest_checks
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--context", required=True)
    parser.add_argument("--expect-version", help="Require this authenticated server version.")
    args = parser.parse_args()
    print(
        json.dumps(
            validate(args.context, expect_version=args.expect_version), indent=2, sort_keys=True
        )
    )


if __name__ == "__main__":
    main()
