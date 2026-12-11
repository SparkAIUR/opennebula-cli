"""Helpers for registering captured official commands."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import click
import typer
import typer.core

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.official_help_texts import official_command_description
from opennebula_cli.cli.runtime import require_state
from opennebula_cli.registry.catalog import load_catalogs
from opennebula_cli.registry.schema import FamilyCatalog
from opennebula_cli.services.official import parse_vm_restore_args, reject_image_restore

COMMAND_CONTEXT = {"allow_extra_args": True, "ignore_unknown_options": True}
VERSIONED_CAPABILITIES = {
    ("cluster", "optimize"): "one.cluster.optimize",
    ("cluster", "plandelete"): "one.cluster.plandelete",
    ("cluster", "planexecute"): "one.cluster.planexecute",
    ("group", "vlan"): "one.group.vlan",
    ("vnet", "addleases"): "official.onevnet.addleases",
    ("vnet", "rmleases"): "official.onevnet.rmleases",
    ("flow", "sched-delete"): "oneflow.sched_delete",
}

_GENERIC_VERB_SPECS: dict[str, tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {
    "chgrp": (("<range|id_list>", "<groupid>"), ()),
    "chmod": (("<range|id_list>", "<octet>"), ()),
    "chown": (("<range|id_list>", "<userid>", "[groupid]"), ()),
    "rename": (("<id>", "<name>"), ()),
    "delete": (("<range|id_list>",), ()),
    "unlock": (("<range|id_list>",), ()),
    "lock": (
        ("<range|id_list>",),
        (
            ("--use", "Lock at USE level (1)"),
            ("--manage", "Lock at MANAGE level (2)"),
            ("--admin", "Lock at ADMIN level (3)"),
            ("--level <n>", "Explicit numeric lock level (default: 4 / ALL)"),
        ),
    ),
    "update": (
        ("<id>", "[file]"),
        (
            ("--file, -f <path>", "Read template updates from file or '-' for stdin"),
            ("--append", "Merge attributes instead of replacing"),
            ("--raw <text>", "Inline OpenNebula template snippet"),
        ),
    ),
    "top": (("[filterflag]",), ()),
}

_TEMPLATE_BUILD_OPTIONS: tuple[tuple[str, str], ...] = (
    ("--file, -f <path>", "Read template from file or '-' for stdin"),
    ("--name <name>", "Resource name"),
    ("--memory <mb>", "Memory size in MB"),
    ("--cpu <amount>", "CPU allocation"),
    ("--vcpu <count>", "Virtual CPU count"),
    ("--arch <arch>", "CPU architecture"),
    ("--boot <dev>", "Boot device (OS/BOOT)"),
    ("--type <type>", "Resource or image type"),
    ("--size <mb>", "Size in MB"),
    ("--disk <images>", "Comma-separated disk image names or IDs"),
    ("--target <dev>", "Disk target device"),
    ("--prefix <prefix>", "Disk device prefix"),
    ("--nic, --network <nets>", "Comma-separated virtual network names or IDs"),
    ("--ip <address>", "Static IP address for NIC"),
    ("--raw <text>", "Inline OpenNebula template snippet"),
)

_FAMILY_VERB_SPECS: dict[tuple[str, str], tuple[tuple[str, ...], tuple[tuple[str, str], ...]]] = {
    ("vm", "create"): (
        ("[file]",),
        (*_TEMPLATE_BUILD_OPTIONS, ("--hold", "Create VM in HOLD state")),
    ),
    ("vm", "deploy"): (
        ("<range|vmid_list>", "<hostid>", "[datastoreid]"),
        (
            ("--enforce", "Enforce host capacity checks"),
            ("--datastore <id>", "Target system datastore ID"),
        ),
    ),
    ("vm", "backup"): (
        ("<vmid>",),
        (
            ("--datastore, -d <id>", "Backup datastore ID"),
            ("--reset", "Force a full backup reset"),
        ),
    ),
    ("vm", "backup-cancel"): (("<vmid>",), ()),
    ("vm", "backupmode"): (("<vmid>", "<mode>"), ()),
    ("vm", "restore"): (("<vmid>", "<imageid>"), ()),
    ("vm", "disk-resize"): (("<vmid>", "<diskid>", "<size>"), ()),
    ("vm", "disk-saveas"): (
        ("<vmid>", "<diskid>", "<img_name>"),
        (
            ("--type <type>", "Target image type (default: OS)"),
            ("--snapshot <id>", "Disk snapshot ID"),
            ("--persistent", "Save disk as persistent image"),
        ),
    ),
    ("vm", "nic-attach"): (
        ("<vmid>", "[file]"),
        (
            ("--file, -f <path>", "Read NIC template from file"),
            ("--network, -n <name>", "Virtual network name or ID"),
            ("--ip <address>", "Requested IP address"),
            ("--nic-name <name>", "NIC alias"),
        ),
    ),
    ("vm", "nic-detach"): (("<vmid>", "<nicid>"), ()),
    ("vm", "nic-update"): (("<vmid>", "<nicid>", "[file]"), _TEMPLATE_BUILD_OPTIONS[:2]),
    ("vm", "pci-attach"): (
        ("<vmid>", "[file]"),
        (
            ("--file, -f <path>", "Read PCI template from file"),
            ("--pci <addr>", "PCI short address"),
            ("--pci-vendor <id>", "PCI vendor ID"),
            ("--pci-device <id>", "PCI device ID"),
            ("--pci-class <id>", "PCI class ID"),
        ),
    ),
    ("vm", "pci-detach"): (("<vmid>", "<pciid>"), ()),
    ("vm", "snapshot-create"): (
        ("<range|vmid_list>", "[name]"),
        (("--name <name>", "Snapshot name"),),
    ),
    ("vm", "save"): (("<vmid>", "<name>"), ()),
    ("host", "create"): (
        ("<hostname>",),
        (
            ("--im-mad, -i <mad>", "Information manager driver (default: kvm)"),
            ("--vmm-mad, -v <mad>", "Virtual machine manager driver (default: kvm)"),
            ("--cluster, -c <id>", "Target cluster ID"),
        ),
    ),
    ("host", "monitoring"): (("<hostid>", "<attr>"), ()),
    ("host", "forceupdate"): (("[range|hostid_list]",), ()),
    ("host", "sync"): (("[range|hostid_list]",), ()),
    ("image", "create"): (
        ("[file]",),
        (*_TEMPLATE_BUILD_OPTIONS, ("--datastore, -d <id>", "Target datastore ID")),
    ),
    ("image", "clone"): (("<imageid>", "<name>"), ()),
    ("image", "chtype"): (("<range|imageid_list>", "<type>"), ()),
    ("template", "create"): (("[file]",), _TEMPLATE_BUILD_OPTIONS),
    ("template", "clone"): (("<templateid>", "<name>"), ()),
    ("vnet", "create"): (
        ("[file]",),
        (*_TEMPLATE_BUILD_OPTIONS, ("--cluster, -c <id>", "Cluster ID")),
    ),
    ("vnet", "addar"): (("<vnetid>", "[file]"), _TEMPLATE_BUILD_OPTIONS),
    ("vnet", "updatear"): (("<vnetid>", "<ar_id>", "[file]"), _TEMPLATE_BUILD_OPTIONS),
    ("vnet", "reserve"): (
        ("<vnetid>", "[target_vnetid]"),
        (
            ("--size <count>", "Number of addresses to reserve"),
            ("--name <name>", "Reservation VNET name"),
        ),
    ),
    ("datastore", "create"): (
        ("[file]",),
        (*_TEMPLATE_BUILD_OPTIONS, ("--cluster, -c <id>", "Cluster ID")),
    ),
    ("user", "create"): (
        ("<username>", "[password]"),
        (
            ("--password <pw>", "User password"),
            ("--driver <name>", "Authentication driver (default: core)"),
            ("--group <ids>", "Comma-separated secondary group IDs"),
        ),
    ),
    ("user", "passwd"): (("<userid>", "[password]"), (("--password <pw>", "New password"),)),
    ("user", "chauth"): (
        ("<userid>", "[driver]", "[password]"),
        (
            ("--driver <name>", "Authentication driver"),
            ("--password <pw>", "New password"),
        ),
    ),
    ("group", "vlan"): (
        ("<groupid>", "[file]"),
        (("--file, -f <path>", "Read VLAN rules from file or '-' for stdin"),),
    ),
    ("acl", "create"): (("<user|rulestr>", "[resource]", "[rights]"), ()),
}


@lru_cache(maxsize=1)
def _load_base_catalogs() -> dict[str, FamilyCatalog]:
    catalog_root = Path(__file__).resolve().parents[2] / "catalogs" / "v7_0" / "base"
    if not catalog_root.is_dir():
        return {}
    return load_catalogs(catalog_root)


def _format_catalog_arg(arg: dict[str, object]) -> str:
    name = str(arg.get("name", "arg")).strip()
    if name.startswith("range_or_"):
        name = f"range|{name.removeprefix('range_or_')}"
    if bool(arg.get("optional")):
        return f"[{name}]"
    return f"<{name}>"


def _command_spec(
    family: str, command_name: str
) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
    explicit = _FAMILY_VERB_SPECS.get((family, command_name))
    if explicit is not None:
        return explicit

    generic = _GENERIC_VERB_SPECS.get(command_name)
    catalog = _load_base_catalogs().get(family)
    catalog_args: tuple[str, ...] = ()
    catalog_opts: tuple[tuple[str, str], ...] = ()
    if catalog is not None and command_name in catalog.commands:
        definition = catalog.commands[command_name]
        catalog_args = tuple(_format_catalog_arg(arg) for arg in definition.args)
        catalog_opts = tuple(
            (str(opt.get("flag", "")), str(opt.get("description", "")))
            for opt in definition.options
            if opt.get("flag")
        )

    if generic is not None:
        args = catalog_args or generic[0]
        opts = catalog_opts or generic[1]
        return args, opts
    return catalog_args, catalog_opts


def _describe_official_command(family: str, command_name: str) -> str:
    """Build a descriptive help block for an official parity command (Rich-safe)."""

    official = official_command_description(family, command_name)
    if official:
        base = official.replace("[", r"\[").replace("]", r"\]")
    else:
        normalized = command_name.replace("-", " ")
        base = (
            f"Execute `{family} {command_name}` with official-style arguments and options. "
            f"This compatibility path forwards `{normalized}` through the parity service layer."
        )

    args, opts = _command_spec(family, command_name)
    blocks = [base]
    if args:
        arg_lines = ["Arguments:"]
        for arg in args:
            optional_note = " (optional)" if arg.startswith("[") else ""
            clean = arg.strip("<>[]")
            arg_lines.append(f"  <{clean}>{optional_note}")
        blocks.append("\n".join(arg_lines))
    if opts:
        opt_lines = ["Supported Options:"]
        for flag, desc in opts:
            safe_desc = desc.replace("[", r"\[").replace("]", r"\]")
            opt_lines.append(f"  {flag}  {safe_desc}")
        blocks.append("\n".join(opt_lines))
    return "\n\n".join(blocks)


def _make_official_command_cls(usage_args: tuple[str, ...]) -> type[typer.core.TyperCommand]:
    class _OfficialParityCommand(typer.core.TyperCommand):
        def collect_usage_pieces(self, ctx: click.Context) -> list[str]:
            pieces = super().collect_usage_pieces(ctx)
            pieces.extend(usage_args)
            return pieces

    return _OfficialParityCommand


def _example_suffix(family: str, command_name: str, usage_args: tuple[str, ...]) -> str:
    if usage_args:
        concrete_args = " ".join(arg.replace("[", "<").replace("]", ">") for arg in usage_args)
        return f"{concrete_args} --output json"
    if (family, command_name) == ("image", "orphans"):
        return "--output json"
    return "--output json"


def register_official_commands(app: typer.Typer, *, family: str, commands: list[str]) -> None:
    """Register loose-argument official parity commands for a resource family."""

    for command_name in commands:
        usage_args, _ = _command_spec(family, command_name)
        epilog = (
            None
            if (family, command_name) == ("image", "restore")
            else command_epilog(
                family,
                command_name,
                _example_suffix(family, command_name, usage_args),
                caution=(
                    "This command may change live resources depending on the official verb."
                ),
            )
        )
        app.command(
            command_name,
            cls=_make_official_command_cls(usage_args),
            help=_describe_official_command(family, command_name),
            context_settings=COMMAND_CONTEXT,
            epilog=epilog,
        )(_make_official_command(family, command_name))


def _make_official_command(family: str, command_name: str) -> Any:
    def official_command(ctx: typer.Context) -> None:
        """Execute a captured official command through the parity service layer."""

        state = require_state(ctx)
        try:
            operation = (family, command_name)
            if operation == ("image", "restore"):
                reject_image_restore()
            args = list(ctx.args)
            pin_xmlrpc = operation == ("vm", "restore")
            if pin_xmlrpc:
                parse_vm_restore_args(args)
            client = state.client(pin_xmlrpc=True) if pin_xmlrpc else state.client()
            capability = VERSIONED_CAPABILITIES.get(operation)
            if capability is not None:
                client.require_capability(capability)
            service: Any = getattr(client, family.replace("-", "_"))
            result = service.run_official(command_name, args)
            state.render(result, resource=family)
        except Exception as exc:
            raise_cli_error(exc)

    official_command.__name__ = f"{family}_{command_name.replace('-', '_')}"
    official_command.__doc__ = _describe_official_command(family, command_name)
    return official_command
