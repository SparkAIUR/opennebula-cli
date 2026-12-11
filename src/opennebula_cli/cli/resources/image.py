"""Image commands."""

from __future__ import annotations

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.resources.official import register_official_commands
from opennebula_cli.cli.runtime import require_state, resolve_pool_filter_flag

app = typer.Typer(no_args_is_help=True, help="Manage images.")


@app.command(
    "list",
    epilog=command_epilog("image", "list", "--output json", "--scope mine"),
)
def list_images(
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
        help="Filter images owned by a specific user ID.",
    ),
    start_id: int = typer.Option(-1, "--start-id", help="Minimum image ID for pagination."),
    end_id: int = typer.Option(-1, "--end-id", help="Maximum image ID for pagination."),
) -> None:
    """List images (defaults to all visible images, filter_flag=-2)."""

    resolved_filter = resolve_pool_filter_flag(scope, filter_flag, user_id)
    state = require_state(ctx)
    try:
        service = state.client().image
        result = (
            service.list_full(filter_flag=resolved_filter, start_id=start_id, end_id=end_id)
            if state.full or state.official_schema
            else service.list(filter_flag=resolved_filter, start_id=start_id, end_id=end_id)
        )
        state.render(result, resource="image")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "show",
    epilog=command_epilog("image", "show", "18", "18 --output yaml"),
)
def show_image(
    ctx: typer.Context,
    image_id: int,
    full: bool = typer.Option(False, "--full", help="Return lossless normalized backend data."),
) -> None:
    """Show an image."""

    state = require_state(ctx)
    try:
        result = (
            state.client().image.show_full(image_id)
            if full or state.full or state.official_schema
            else state.client().image.show(image_id)
        )
        state.render(result, resource="image")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "owner",
    epilog=command_epilog("image", "owner", "18 --output json"),
)
def image_owner(ctx: typer.Context, image_id: int) -> None:
    """Summarize image VM ownership for recovery triage."""

    state = require_state(ctx)
    try:
        state.render(state.client().image.owner(image_id), resource="image-owner")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "delete",
    epilog=command_epilog(
        "image",
        "delete",
        "18",
        "18 --output json",
        caution="This command changes live resources.",
    ),
)
def delete_image(ctx: typer.Context, image_id: int) -> None:
    """Delete an image."""

    state = require_state(ctx)
    try:
        state.render(state.client().image.delete(image_id), resource="image")
    except Exception as exc:
        raise_cli_error(exc)


register_official_commands(
    app,
    family="image",
    commands=[
        "chgrp",
        "chmod",
        "chown",
        "chtype",
        "clone",
        "create",
        "disable",
        "enable",
        "lock",
        "nonpersistent",
        "orphans",
        "persistent",
        "rename",
        "restore",
        "snapshot-delete",
        "snapshot-flatten",
        "snapshot-revert",
        "top",
        "unlock",
        "update",
    ],
)
