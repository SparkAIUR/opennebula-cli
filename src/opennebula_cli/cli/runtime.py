"""Shared CLI runtime helpers."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import cast

import typer

from opennebula_cli.cli.state import AppState
from opennebula_cli.sdk.exceptions import ApiError
from opennebula_cli.sdk.models.vm import VM_STATES

POOL_SCOPES: dict[str, int] = {
    "all": -2,
    "group": -1,
    "mine": -3,
    "user-group": -4,
}


def require_state(ctx: typer.Context) -> AppState:
    """Return the initialized application state from a Typer context."""

    state = ctx.obj
    if state is None:
        raise RuntimeError("CLI runtime state is not initialized.")
    return cast(AppState, state)


def parse_duration(value: str) -> float:
    """Parse a positive duration in seconds or with an `s`, `m`, or `h` suffix."""

    normalized = value.strip().lower()
    if not normalized:
        raise typer.BadParameter("Duration cannot be empty.")
    multiplier = 1.0
    if normalized[-1] in {"s", "m", "h"}:
        suffix = normalized[-1]
        normalized = normalized[:-1]
        multiplier = {"s": 1.0, "m": 60.0, "h": 3600.0}[suffix]
    try:
        seconds = float(normalized) * multiplier
    except ValueError as exc:
        raise typer.BadParameter("Duration must be seconds or use s, m, or h suffix.") from exc
    if seconds <= 0:
        raise typer.BadParameter("Duration must be greater than zero.")
    return seconds


def resolve_pool_filter_flag(
    scope: str | None = None,
    filter_flag: int | None = None,
    user_id: int | None = None,
) -> int:
    """Resolve OpenNebula XML-RPC pool `filter_flag` from scope, filter-flag, or user-id."""

    provided = sum(item is not None for item in (scope, filter_flag, user_id))
    if provided > 1:
        raise typer.BadParameter("Specify at most one of --scope, --filter-flag, or --user-id.")
    if user_id is not None:
        if user_id < 0:
            raise typer.BadParameter("--user-id must be >= 0.")
        return user_id
    if filter_flag is not None:
        return filter_flag
    if scope is not None:
        normalized = scope.strip().lower()
        if normalized not in POOL_SCOPES:
            valid = ", ".join(POOL_SCOPES)
            raise typer.BadParameter(f"Invalid --scope '{scope}'. Choose from: {valid}.")
        return POOL_SCOPES[normalized]
    return -2


def resolve_vm_list_state(vm_state: str | None, all_states: bool) -> int:
    """Resolve OpenNebula `one.vmpool.infoextended` state filter parameter."""

    if all_states and vm_state is not None:
        raise typer.BadParameter("Cannot combine --state with --all-states or --include-done.")
    if all_states:
        return -2
    if vm_state is None:
        return -1
    cleaned = vm_state.strip()
    if cleaned.lstrip("+-").isdigit():
        return int(cleaned)
    upper = cleaned.upper()
    if upper in VM_STATES:
        return VM_STATES.index(upper)
    raise typer.BadParameter(
        f"Invalid VM state '{vm_state}'. Use one of: {', '.join(VM_STATES)}, or an integer."
    )


def read_template_input(
    file_arg: str | None,
    file_opt: str | None,
    *,
    allow_stdin_pipe: bool = True,
) -> str | None:
    """Read template text from positional `[file]`, `--file/-f`, `'-'`, or piped stdin."""

    if file_arg is not None and file_opt is not None:
        raise typer.BadParameter("Specify either positional [file] or --file, not both.")
    source = file_opt if file_opt is not None else file_arg
    if source == "-":
        return sys.stdin.read()
    if source is not None:
        path = Path(source).expanduser()
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ApiError(f"Unable to read template file {path}: {exc}") from exc
    if allow_stdin_pipe and not sys.stdin.isatty():
        try:
            piped = sys.stdin.read()
        except OSError:
            return None
        return piped if piped else None
    return None
