"""Virtual network commands."""

from __future__ import annotations

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.resources.official import register_official_commands
from opennebula_cli.cli.runtime import require_state, resolve_pool_filter_flag

app = typer.Typer(no_args_is_help=True, help="Manage virtual networks.")


@app.command(
    "list",
    epilog=command_epilog("vnet", "list", "--output json", "--scope mine"),
)
def list_vnets(
    ctx: typer.Context,
    scope: str | None = typer.Option(
        None,
        "--scope",
        help="Pool visibility scope: all (-2, default), group (-1), mine (-3), user-group (-4).",
    ),
    filter_flag: int | None = typer.Option(
        None,
        "--filter-flag",
        help="Explicit OpenNebula filter flag (-4..-1 or user ID >= 0; default -2 all visible).",
    ),
    user_id: int | None = typer.Option(
        None,
        "--user-id",
        help="Filter virtual networks owned by a specific user ID.",
    ),
    start_id: int = typer.Option(-1, "--start-id", help="Minimum VNET ID for pagination."),
    end_id: int = typer.Option(-1, "--end-id", help="Maximum VNET ID for pagination."),
) -> None:
    """List virtual networks (defaults to all visible VNETs, filter_flag=-2)."""

    resolved_filter = resolve_pool_filter_flag(scope, filter_flag, user_id)
    state = require_state(ctx)
    try:
        service = state.client().vnet
        result = (
            service.list_full(filter_flag=resolved_filter, start_id=start_id, end_id=end_id)
            if state.full or state.official_schema
            else service.list(filter_flag=resolved_filter, start_id=start_id, end_id=end_id)
        )
        state.render(result, resource="vnet")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "show",
    epilog=command_epilog("vnet", "show", "11", "11 --output yaml"),
)
def show_vnet(ctx: typer.Context, vnet_id: int) -> None:
    """Show a virtual network."""

    state = require_state(ctx)
    try:
        service = state.client().vnet
        result = (
            service.show_full(vnet_id)
            if state.full or state.official_schema
            else service.show(vnet_id)
        )
        state.render(result, resource="vnet")
    except Exception as exc:
        raise_cli_error(exc)


register_official_commands(
    app,
    family="vnet",
    commands=[
        "addar",
        "addleases",
        "chgrp",
        "chmod",
        "chown",
        "create",
        "delete",
        "free",
        "hold",
        "lock",
        "orphans",
        "recover",
        "release",
        "rename",
        "reserve",
        "rmar",
        "rmleases",
        "unlock",
        "update",
        "updatear",
    ],
)
