"""Cluster commands."""

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.resources.official import register_official_commands
from opennebula_cli.cli.runtime import require_state

app = typer.Typer(no_args_is_help=True, help="Manage clusters.")


@app.command(
    "list",
    epilog=command_epilog("cluster", "list", "--output json"),
)
def list_clusters(ctx: typer.Context) -> None:
    """List clusters."""

    state = require_state(ctx)
    try:
        service = state.client().cluster
        result = (
            service.list_full() if state.full or state.official_schema else service.list()
        )
        state.render(result, resource="cluster")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "show",
    epilog=command_epilog("cluster", "show", "0", "0 --output yaml"),
)
def show_cluster(ctx: typer.Context, cluster_id: int) -> None:
    """Show a cluster."""

    state = require_state(ctx)
    try:
        service = state.client().cluster
        result = (
            service.show_full(cluster_id)
            if state.full or state.official_schema
            else service.show(cluster_id)
        )
        state.render(result, resource="cluster")
    except Exception as exc:
        raise_cli_error(exc)


register_official_commands(
    app,
    family="cluster",
    commands=[
        "adddatastore",
        "addhost",
        "addvnet",
        "create",
        "deldatastore",
        "delete",
        "delhost",
        "delvnet",
        "optimize",
        "plandelete",
        "planexecute",
        "rename",
        "update",
    ],
)
