"""Host commands."""

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.resources.official import register_official_commands
from opennebula_cli.cli.runtime import require_state

app = typer.Typer(no_args_is_help=True, help="Manage hosts.")


@app.command(
    "list",
    epilog=command_epilog("host", "list", "--output json"),
)
def list_hosts(ctx: typer.Context) -> None:
    """List hosts."""

    state = require_state(ctx)
    try:
        service = state.client().host
        result = (
            service.list_full() if state.full or state.official_schema else service.list()
        )
        state.render(result, resource="host")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "show",
    epilog=command_epilog("host", "show", "7", "7 --output yaml"),
)
def show_host(ctx: typer.Context, host_id: int) -> None:
    """Show a host."""

    state = require_state(ctx)
    try:
        service = state.client().host
        result = (
            service.show_full(host_id)
            if state.full or state.official_schema
            else service.show(host_id)
        )
        state.render(result, resource="host")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "flush",
    epilog=command_epilog(
        "host",
        "flush",
        "7",
        "7 --output json",
        caution="This command changes live resources.",
    ),
)
def flush_host(
    ctx: typer.Context,
    host_id: int,
    delete_recreate: bool = typer.Option(False, "--delete-recreate"),
) -> None:
    """Flush a host."""

    state = require_state(ctx)
    try:
        state.render(
            state.client().host.flush(host_id, delete_recreate=delete_recreate), resource="host"
        )
    except Exception as exc:
        raise_cli_error(exc)


register_official_commands(
    app,
    family="host",
    commands=[
        "create",
        "delete",
        "disable",
        "enable",
        "forceupdate",
        "monitoring",
        "offline",
        "rename",
        "sync",
        "top",
        "update",
    ],
)
