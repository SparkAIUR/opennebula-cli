"""Guarded raw XML-RPC commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated, Any

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.runtime import require_state
from opennebula_cli.sdk.client import OneClient
from opennebula_cli.transports.methods import is_whole_vm_restore
from opennebula_cli.transports.policy import is_read_only_method

app = typer.Typer(no_args_is_help=True, help="Run guarded raw XML-RPC calls.")


def _load_args(json_args: Path | None, json_args_text: str | None) -> list[Any]:
    sources = [source is not None for source in (json_args, json_args_text)]
    if sum(sources) != 1:
        raise typer.BadParameter("Provide exactly one of --json-args or --json-args-text.")
    try:
        if json_args is not None:
            payload = json.loads(json_args.read_text(encoding="utf-8"))
        else:
            payload = json.loads(str(json_args_text))
    except OSError as exc:
        raise typer.BadParameter(f"Unable to read JSON args file: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise typer.BadParameter(f"Invalid JSON args: {exc.msg}") from exc
    if not isinstance(payload, list):
        raise typer.BadParameter("JSON args must be an array of positional XML-RPC arguments.")
    return payload


@app.command(
    "call",
    epilog=(
        "Examples:\n"
        "  one --output json raw call one.vm.info --json-args-text '[42]' "
        "--i-understand-this-is-unsafe\n"
        "  one --output json raw call one.vm.info --json-args ./args.json "
        "--i-understand-this-is-unsafe"
    ),
)
def raw_call(
    ctx: typer.Context,
    method: str,
    json_args: Annotated[
        Path | None,
        typer.Option("--json-args", help="Path to a JSON array of positional XML-RPC arguments."),
    ] = None,
    json_args_text: Annotated[
        str | None,
        typer.Option("--json-args-text", help="Inline JSON array of positional XML-RPC arguments."),
    ] = None,
    unsafe: Annotated[
        bool,
        typer.Option(
            "--i-understand-this-is-unsafe",
            help="Required acknowledgement for raw XML-RPC calls.",
        ),
    ] = False,
) -> None:
    """Call an arbitrary XML-RPC method."""

    read_only = is_read_only_method(method)
    if not read_only and not unsafe:
        raise typer.BadParameter("Raw mutations require --i-understand-this-is-unsafe.")
    args = _load_args(json_args, json_args_text)
    state = require_state(ctx)
    try:
        bind_context = state.require_context is not None and is_whole_vm_restore(method, args)
        config = state.resolve_config(bind_required_context=bind_context)
        raw_client = OneClient._from_config(
            config, backend="raw", direct="context-restore" if bind_context else None
        )
        state.render(raw_client.raw.call(method, args), resource="raw")
    except Exception as exc:
        raise_cli_error(exc)
