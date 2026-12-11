"""Catalog search and safe execution bridge for Tier-2 MCP escape-hatch tools."""

from __future__ import annotations

from collections.abc import Sequence
from functools import lru_cache
from pathlib import Path
from typing import Any

from opennebula_cli.cli.official_help_texts import official_command_description
from opennebula_cli.cli.resources.official import (
    VERSIONED_CAPABILITIES,
    _command_spec,
)
from opennebula_cli.registry.catalog import load_catalogs, load_version_profile
from opennebula_cli.registry.schema import FamilyCatalog, VersionProfileCatalog
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.sdk.exceptions import ApiError, PolicyError
from opennebula_cli.sdk.models.common import normalize_value
from opennebula_cli.services.flow_template import OneFlowTemplateService
from opennebula_cli.services.official import (
    parse_id_list,
    parse_official_args,
    parse_vm_restore_args,
    reject_image_restore,
)
from opennebula_cli.transports.methods import is_read_only_method

_READ_ONLY_VERBS = frozenset(
    {
        "list",
        "show",
        "top",
        "monitoring",
        "disk-list",
        "wait",
        "version",
        "get",
        "get-service",
        "get-vm",
        "status",
        "validate",
        "diff",
        "logs",
        "orphans",
        "snapshot-list",
        "disk-snapshot-list",
        "service",
        "vm-show",
        "vnet-show",
        "vrouter-show",
        "service-show",
        "show-body",
        "show-history",
        "history",
    }
)

_NON_ID_FIRST_VERBS = frozenset(
    {
        "list",
        "top",
        "create",
        "orphans",
        "allocate",
        "login",
        "encode",
        "key",
        "passwdsearch",
        "version",
        "status",
        "validate",
        "diff",
        "generate",
        "init",
        "upgrade",
        "purge-done",
        "purge-history",
        "calculate",
        "sync",
    }
)


def _catalog_root() -> Path:
    return Path(__file__).resolve().parents[1] / "catalogs"


@lru_cache(maxsize=1)
def _base_catalogs() -> dict[str, FamilyCatalog]:
    base_dir = _catalog_root() / "v7_0" / "base"
    if not base_dir.is_dir():
        return {}
    return load_catalogs(base_dir)


@lru_cache(maxsize=1)
def _v74_profile() -> VersionProfileCatalog | None:
    profile_path = _catalog_root() / "profiles" / "v7_4.yaml"
    if not profile_path.is_file():
        return None
    return load_version_profile(profile_path)


def _is_command_read_only(
    family: str,
    verb: str,
    backend_method: str | None,
    profile: VersionProfileCatalog | None,
) -> bool:
    if (family, verb) in {("image", "orphans"), ("vnet", "orphans")}:
        return True
    if backend_method:
        if backend_method.startswith("GET ") or is_read_only_method(backend_method):
            return True
        if profile is not None and backend_method in profile.methods:
            return profile.methods[backend_method].safety == "read"
        return False
    return verb in _READ_ONLY_VERBS


def build_catalog_entries() -> list[dict[str, Any]]:
    """Build unified searchable catalog entries across base catalogs and the 7.4 profile."""

    base_catalogs = _base_catalogs()
    profile = _v74_profile()

    families: set[str] = set(base_catalogs.keys())
    if profile is not None:
        families.update(profile.commands.keys())

    entries: list[dict[str, Any]] = []
    for family in sorted(families):
        cat = base_catalogs.get(family)
        verbs: set[str] = set()
        if cat is not None:
            verbs.update(cat.commands.keys())
        if profile is not None:
            verbs.update(profile.commands.get(family, []))

        for verb in sorted(verbs):
            cmd_def = cat.commands.get(verb) if cat is not None else None
            usage_args, spec_opts = _command_spec(family, verb)
            backend_method = cmd_def.backend_method if cmd_def is not None else None
            description = official_command_description(family, verb) or ""
            read_only = _is_command_read_only(family, verb, backend_method, profile)
            entries.append(
                {
                    "family": family,
                    "verb": verb,
                    "command": f"one {family} {verb}",
                    "handler": cmd_def.handler if cmd_def is not None else "rpc",
                    "backend_method": backend_method,
                    "read_only": read_only,
                    "supports_wait": cmd_def.supports_wait if cmd_def is not None else False,
                    "args": list(usage_args),
                    "options": [{"flag": flag, "description": desc} for flag, desc in spec_opts],
                    "description": description,
                    "capability": VERSIONED_CAPABILITIES.get((family, verb)),
                }
            )
    return entries


def get_catalog_entry(family: str, verb: str) -> dict[str, Any] | None:
    """Return metadata for a specific `(family, verb)` command if cataloged."""

    fam = family.strip().lower()
    v = verb.strip().lower()
    for entry in build_catalog_entries():
        if entry["family"] == fam and entry["verb"] == v:
            return entry
    return None


def catalog_search(
    query: str,
    *,
    family: str | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Search OpenNebula command families and verbs by keyword."""

    needle = query.strip().lower()
    fam_filter = family.strip().lower() if family else None
    entries = build_catalog_entries()
    if fam_filter:
        entries = [entry for entry in entries if entry["family"] == fam_filter]

    if not needle:
        return entries[: max(1, min(limit, 100))]

    tokens = [tok for tok in needle.split() if tok]
    scored: list[tuple[int, dict[str, Any]]] = []
    for entry in entries:
        fam = str(entry["family"]).lower()
        verb = str(entry["verb"]).lower()
        desc = str(entry.get("description", "")).lower()
        method = str(entry.get("backend_method") or "").lower()
        opts_text = " ".join(
            f"{opt.get('flag', '')} {opt.get('description', '')}".lower()
            for opt in entry.get("options", [])
        )
        haystack = f"{fam} {verb} {method} {desc} {opts_text}"
        if not all(tok in haystack for tok in tokens):
            continue
        score = 0
        if verb == needle or f"{fam} {verb}" == needle:
            score += 100
        if any(tok in verb for tok in tokens):
            score += 30
        if any(tok in fam for tok in tokens):
            score += 20
        if any(tok in method for tok in tokens):
            score += 10
        if any(tok in desc for tok in tokens):
            score += 5
        scored.append((score, entry))

    scored.sort(key=lambda pair: (-pair[0], pair[1]["family"], pair[1]["verb"]))
    return [item for _, item in scored[: max(1, min(limit, 100))]]


def extract_target_ids(family: str, verb: str, args: Sequence[str]) -> list[int]:
    """Best-effort extraction of target resource IDs for mutating lease enforcement."""

    if verb in _NON_ID_FIRST_VERBS:
        return []
    parsed = parse_official_args(list(args))
    if not parsed.positionals:
        return []
    first = parsed.positionals[0].strip()
    if not first:
        return []
    try:
        return parse_id_list(first)
    except (ValueError, ApiError):
        return []


def run_catalog_command(
    client: OneClient,
    family: str,
    verb: str,
    args: Sequence[str] = (),
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Execute a cataloged OpenNebula command in-process using the caller's OneClient."""

    fam = family.strip().lower()
    v = verb.strip().lower()
    arg_list = [str(item) for item in args]

    entry = get_catalog_entry(fam, v)
    if entry is None:
        raise ApiError(f"Unknown OpenNebula catalog command '{fam} {v}'.")

    if (fam, v) == ("image", "restore"):
        reject_image_restore()
    if (fam, v) == ("vm", "restore"):
        parse_vm_restore_args(arg_list)

    capability = VERSIONED_CAPABILITIES.get((fam, v))
    if capability is not None:
        client.require_capability(capability)

    if dry_run:
        return {
            "dry_run": True,
            "family": fam,
            "verb": v,
            "args": arg_list,
            "read_only": bool(entry["read_only"]),
            "backend_method": entry.get("backend_method"),
            "target_ids": extract_target_ids(fam, v, arg_list),
        }

    if not dry_run and not bool(entry["read_only"]) and client.config.mutation_policy == "deny":
        raise PolicyError(
            f"Context '{client.config.context_name or '<none>'}' denies "
            f"mutating catalog command '{fam} {v}'.",
            context=client.config.context_name,
        )

    attr_name = fam.replace("-", "_")
    service: Any = (
        OneFlowTemplateService(client.config)
        if fam == "flow-template"
        else getattr(client, attr_name, None)
    )
    if service is None:
        raise ApiError(f"Resource family '{fam}' is not available on OneClient.")

    parsed = parse_official_args(arg_list)
    if v == "list" and hasattr(service, "list"):
        result = service.list()
    elif v == "show" and hasattr(service, "show"):
        if not parsed.positionals:
            raise ApiError(f"Usage: {fam} show <id>")
        target: int | str
        if fam == "form":
            target = parsed.positionals[0]
        else:
            try:
                target = int(parsed.positionals[0])
            except ValueError:
                target = parsed.positionals[0]
        result = service.show(target)
    elif (fam, v) == ("host", "flush"):
        if not parsed.positionals:
            raise ApiError("Usage: host flush <host_id>")
        result = service.flush(
            int(parsed.positionals[0]),
            delete_recreate="delete_recreate" in parsed.flags,
        )
    elif (fam, v) == ("template", "instantiate"):
        if not parsed.positionals:
            raise ApiError("Usage: template instantiate <template_id> [name]")
        tmpl_id = int(parsed.positionals[0])
        name = parsed.options.get("name") or (
            parsed.positionals[1] if len(parsed.positionals) > 1 else None
        )
        result = service.instantiate(tmpl_id, name=name)
    elif hasattr(service, "run_official"):
        result = service.run_official(v, arg_list)
    else:
        raise ApiError(f"Command '{fam} {v}' cannot be dispatched through the catalog runner.")

    return {
        "family": fam,
        "verb": v,
        "read_only": bool(entry["read_only"]),
        "result": normalize_value(result),
    }
