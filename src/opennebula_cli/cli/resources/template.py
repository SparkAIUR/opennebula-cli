"""Template commands."""

from __future__ import annotations

from typing import Annotated

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.resources.official import register_official_commands
from opennebula_cli.cli.runtime import (
    parse_duration,
    read_template_input,
    require_state,
    resolve_pool_filter_flag,
)

app = typer.Typer(no_args_is_help=True, help="Manage VM templates.")


@app.command(
    "list",
    epilog=command_epilog("template", "list", "--output json", "--scope mine"),
)
def list_templates(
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
        help="Filter templates owned by a specific user ID.",
    ),
    start_id: int = typer.Option(-1, "--start-id", help="Minimum template ID for pagination."),
    end_id: int = typer.Option(-1, "--end-id", help="Maximum template ID for pagination."),
) -> None:
    """List templates (defaults to all visible templates, filter_flag=-2)."""

    resolved_filter = resolve_pool_filter_flag(scope, filter_flag, user_id)
    state = require_state(ctx)
    try:
        service = state.client().template
        result = (
            service.list_full(filter_flag=resolved_filter, start_id=start_id, end_id=end_id)
            if state.full or state.official_schema
            else service.list(filter_flag=resolved_filter, start_id=start_id, end_id=end_id)
        )
        state.render(result, resource="template")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "show",
    epilog=command_epilog("template", "show", "24", "24 --output yaml"),
)
def show_template(ctx: typer.Context, template_id: int) -> None:
    """Show a template."""

    state = require_state(ctx)
    try:
        service = state.client().template
        result = (
            service.show_full(template_id)
            if state.full or state.official_schema
            else service.show(template_id)
        )
        state.render(result, resource="template")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "delete",
    epilog=command_epilog(
        "template",
        "delete",
        "24",
        "24 --output json",
        caution="This command changes live resources.",
    ),
)
def delete_template(ctx: typer.Context, template_id: int) -> None:
    """Delete a template."""

    state = require_state(ctx)
    try:
        state.render(state.client().template.delete(template_id), resource="template")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "instantiate",
    epilog=command_epilog(
        "template",
        "instantiate",
        "24",
        '24 --name "build-vm" --wait --timeout 10m',
        caution="This command changes live resources.",
    ),
)
def instantiate_template(
    ctx: typer.Context,
    template_id: int,
    name: str | None = typer.Option(None, "--name", help="Override the VM name."),
    wait: bool = typer.Option(
        False, "--wait", help="Wait until the instantiated VM reaches ACTIVE/RUNNING."
    ),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Instantiate a template."""

    parsed_timeout = parse_duration(timeout)
    state = require_state(ctx)
    try:
        result = state.client().template.instantiate(
            template_id,
            name=name,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "update",
    epilog=command_epilog(
        "template",
        "update",
        "24 --set OS.MACHINE=pc-q35-8.2 --patch --dry-run",
        "24 template.one --append",
        caution="This command changes live resources unless --dry-run or --diff is used.",
    ),
)
def update_template(
    ctx: typer.Context,
    template_id: int = typer.Argument(..., help="Template ID."),
    file: str | None = typer.Argument(None, help="Template file path, or '-' for stdin."),
    file_opt: str | None = typer.Option(
        None, "--file", "-f", help="Template file path, or '-' for stdin."
    ),
    set_values: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            help="Set KEY=VALUE or SECTION.KEY=VALUE (repeatable; merges nested vectors safely).",
        ),
    ] = None,
    append: bool = typer.Option(False, "--append", help="Merge top-level attributes."),
    merge: bool = typer.Option(
        False, "--merge", help="Merge attributes and preserve sibling keys inside vector sections."
    ),
    patch: bool = typer.Option(
        False,
        "--patch",
        help="Read-merge-write touched vector sections (OS, FEATURES, GRAPHICS, CONTEXT, RAW).",
    ),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Explicitly replace template contents (deletes omitted attributes).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render payload and diff without mutating the template."
    ),
    diff: bool = typer.Option(
        False, "--diff", help="Show unified diff against current template without mutating."
    ),
) -> None:
    """Safely update a VM template with vector-preserving patch and diff preview support."""

    template_body = read_template_input(
        file,
        file_opt,
        allow_stdin_pipe=not bool(set_values),
    )
    state = require_state(ctx)
    try:
        result = state.client().template.update(
            template_id,
            template_body=template_body,
            set_values=set_values or (),
            append=append,
            merge=merge,
            patch=patch,
            replace=replace,
            dry_run=dry_run,
            diff=diff,
        )
        state.render(result, resource="template")
    except Exception as exc:
        raise_cli_error(exc)


register_official_commands(
    app,
    family="template",
    commands=[
        "chgrp",
        "chmod",
        "chown",
        "clone",
        "create",
        "lock",
        "rename",
        "top",
        "unlock",
    ],
)
