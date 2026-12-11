"""VM commands."""

from __future__ import annotations

from collections.abc import Callable
from typing import Annotated, Literal, cast

import typer

from opennebula_cli.cli.error_handlers import raise_cli_error
from opennebula_cli.cli.help_examples import command_epilog
from opennebula_cli.cli.resources.official import register_official_commands
from opennebula_cli.cli.runtime import (
    parse_duration,
    read_template_input,
    require_state,
    resolve_pool_filter_flag,
    resolve_vm_list_state,
)
from opennebula_cli.config.models import CANONICAL_OUTPUT_MODE_HELP
from opennebula_cli.sdk.exceptions import ApiError, AuthError, PartialFailureError, PolicyError
from opennebula_cli.sdk.models.common import Ack, WaitResult
from opennebula_cli.sdk.models.vm import validate_vm_wait_states
from opennebula_cli.services.official import parse_id_list
from opennebula_cli.services.template_patch import render_one_template

app = typer.Typer(no_args_is_help=True, help="Manage virtual machines.")

_parse_duration = parse_duration


def _parse_vm_ids(vm_ids: str) -> list[int]:
    try:
        return parse_id_list(vm_ids)
    except (ValueError, ApiError) as exc:
        raise typer.BadParameter(str(exc), param_hint="'VM_IDS'") from exc


def _run_vm_batch(
    ids: list[int],
    action_name: str,
    fn: Callable[[int], Ack | WaitResult],
) -> list[Ack | WaitResult]:
    if len(ids) == 1:
        return [fn(ids[0])]
    results: list[Ack | WaitResult] = []
    failures: list[dict[str, object]] = []
    for vm_id in ids:
        try:
            results.append(fn(vm_id))
        except (PolicyError, AuthError):
            raise
        except Exception as exc:
            failures.append(
                {
                    "resource": "vm",
                    "id": vm_id,
                    "action": action_name,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                }
            )
    if failures:
        raise PartialFailureError(
            f"{len(failures)} of {len(ids)} vm {action_name} operations failed.",
            failures=failures,
        )
    return results


@app.command(
    "list",
    epilog=command_epilog("vm", "list", "--output json", "--scope mine --all-states"),
)
def list_vms(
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
        help="Filter VMs owned by a specific user ID.",
    ),
    start_id: int = typer.Option(-1, "--start-id", help="Minimum VM ID for pool pagination."),
    end_id: int = typer.Option(-1, "--end-id", help="Maximum VM ID for pool pagination."),
    vm_state: str | None = typer.Option(
        None,
        "--state",
        help="Filter by VM state name (e.g. ACTIVE, POWEROFF, DONE) or numeric ID.",
    ),
    all_states: bool = typer.Option(
        False,
        "--all-states",
        "--include-done",
        help="Include DONE VMs (state=-2) instead of default non-DONE (-1).",
    ),
) -> None:
    """List VMs (defaults to all visible non-DONE VMs, filter_flag=-2)."""

    resolved_filter = resolve_pool_filter_flag(scope, filter_flag, user_id)
    resolved_state = resolve_vm_list_state(vm_state, all_states)
    state = require_state(ctx)
    try:
        service = state.client().vm
        result = (
            service.list_full(
                filter_flag=resolved_filter,
                start_id=start_id,
                end_id=end_id,
                state=resolved_state,
            )
            if state.full or state.official_schema
            else service.list(
                filter_flag=resolved_filter,
                start_id=start_id,
                end_id=end_id,
                state=resolved_state,
            )
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "show",
    epilog=command_epilog("vm", "show", "42", "42 --output yaml"),
)
def show_vm(
    ctx: typer.Context,
    vm_id: int,
    full: bool = typer.Option(False, "--full", help="Return lossless normalized backend data."),
    output: str | None = typer.Option(
        None,
        "--output",
        help=f"Override output format for this command: {CANONICAL_OUTPUT_MODE_HELP}",
    ),
) -> None:
    """Show a VM."""

    state = require_state(ctx)
    try:
        result = (
            state.client().vm.show_full(vm_id)
            if full or state.full or state.official_schema
            else state.client().vm.show(vm_id)
        )
        state.render(result, resource="vm", output_override=output)
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "disk-list",
    epilog=command_epilog("vm", "disk-list", "42 --output json"),
)
def disk_list_vm(ctx: typer.Context, vm_id: int) -> None:
    """List disks attached to a VM."""

    state = require_state(ctx)
    try:
        state.render(state.client().vm.disk_list(vm_id), resource="vm-disk")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "disk-attach",
    epilog=command_epilog(
        "vm",
        "disk-attach",
        "42 --image-id 18",
        "42 --image-id 18 --dev-prefix vd --target vdb --output json",
        caution="This command changes live resources.",
    ),
)
def disk_attach_vm(
    ctx: typer.Context,
    vm_id: int,
    image_id: int = typer.Option(..., "--image-id", help="Image ID to attach."),
    dev_prefix: str | None = typer.Option(
        None,
        "--dev-prefix",
        "--prefix",
        help="Override the image DEV_PREFIX.",
    ),
    target: str | None = typer.Option(None, "--target", help="Target device name."),
    driver: str | None = typer.Option(None, "--driver", help="Disk driver."),
    cache: str | None = typer.Option(None, "--cache", help="Hypervisor cache mode."),
    readonly: bool = typer.Option(False, "--readonly", help="Attach disk as read-only."),
) -> None:
    """Attach an image as a VM disk."""

    state = require_state(ctx)
    try:
        result = state.client().vm.disk_attach(
            vm_id,
            image_id=image_id,
            dev_prefix=dev_prefix,
            target=target,
            driver=driver,
            cache=cache,
            readonly=readonly,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "disk-detach",
    epilog=command_epilog(
        "vm",
        "disk-detach",
        "42 --disk-id 1",
        caution="This command changes live resources.",
    ),
)
def disk_detach_vm(
    ctx: typer.Context,
    vm_id: int,
    disk_id: int = typer.Option(..., "--disk-id", help="Disk ID to detach."),
) -> None:
    """Detach a disk from a VM."""

    state = require_state(ctx)
    try:
        state.render(state.client().vm.disk_detach(vm_id, disk_id=disk_id), resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "recover",
    epilog=command_epilog(
        "vm",
        "recover",
        "42 --retry",
        "42 --success --output json",
        caution="This command changes live resources.",
    ),
)
def recover_vm(
    ctx: typer.Context,
    vm_id: int,
    success: bool = typer.Option(False, "--success", help="Succeed the pending action."),
    failure: bool = typer.Option(False, "--failure", help="Fail the pending action."),
    retry: bool = typer.Option(False, "--retry", help="Retry the last failed action."),
    delete: bool = typer.Option(
        False,
        "--delete",
        help="Delete the VM when no recovery is possible.",
    ),
) -> None:
    """Recover a VM stuck in a driver operation."""

    selected = [
        name
        for name, enabled in (
            ("success", success),
            ("failure", failure),
            ("retry", retry),
            ("delete", delete),
        )
        if enabled
    ]
    if len(selected) != 1:
        raise typer.BadParameter(
            "Select exactly one of --success, --failure, --retry, or --delete."
        )
    state = require_state(ctx)
    try:
        operation = cast(Literal["success", "failure", "retry", "delete"], selected[0])
        result = state.client().vm.recover(vm_id, operation)
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "reboot",
    epilog=command_epilog(
        "vm",
        "reboot",
        "42",
        "42 --wait --timeout 5m",
        caution="This command changes live resources.",
    ),
)
def reboot_vm(
    ctx: typer.Context,
    vm_id: int,
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Wait for ACTIVE/RUNNING steady state (rejects failure/POWEROFF states).",
    ),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Reboot a VM."""

    parsed_timeout = parse_duration(timeout)
    state = require_state(ctx)
    try:
        result = state.client().vm.reboot(
            vm_id,
            hard=False,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "reboot-hard",
    epilog=command_epilog(
        "vm",
        "reboot-hard",
        "42",
        "42 --wait --timeout 5m",
        caution="This command changes live resources.",
    ),
)
def reboot_hard_vm(
    ctx: typer.Context,
    vm_id: int,
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Wait for ACTIVE/RUNNING steady state (rejects failure/POWEROFF states).",
    ),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Hard reboot a VM."""

    parsed_timeout = parse_duration(timeout)
    state = require_state(ctx)
    try:
        result = state.client().vm.reboot(
            vm_id,
            hard=True,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "resume",
    epilog=command_epilog(
        "vm",
        "resume",
        "42",
        "42 --wait --timeout 5m",
        caution="This command changes live resources.",
    ),
)
def resume_vm(
    ctx: typer.Context,
    vm_id: int,
    wait: bool = typer.Option(False, "--wait", help="Wait for ACTIVE/RUNNING state."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Resume a VM."""

    parsed_timeout = parse_duration(timeout)
    state = require_state(ctx)
    try:
        result = state.client().vm.resume(
            vm_id,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "undeploy",
    epilog=command_epilog(
        "vm",
        "undeploy",
        "42 --wait",
        "42,43 --hard",
        caution="This command changes live resources.",
    ),
)
def undeploy_vm(
    ctx: typer.Context,
    vm_ids: str = typer.Argument(
        ..., help="VM ID, comma-separated IDs, or range (e.g. 42 or 1,2..4)."
    ),
    hard: bool = typer.Option(False, "--hard", help="Use undeploy-hard semantics."),
    wait: bool = typer.Option(False, "--wait", help="Wait for UNDEPLOYED state."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Shut down and undeploy one or more VMs."""

    parsed_timeout = parse_duration(timeout)
    ids = _parse_vm_ids(vm_ids)
    state = require_state(ctx)
    try:
        service = state.client().vm
        action_name = "undeploy-hard" if hard else "undeploy"
        results = _run_vm_batch(
            ids,
            action_name,
            lambda vm_id: service.undeploy(
                vm_id,
                hard=hard,
                wait=wait,
                timeout=parsed_timeout,
                poll_interval=poll_interval,
                show_progress=not no_progress,
            ),
        )
        state.render(results, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "terminate",
    epilog=command_epilog(
        "vm",
        "terminate",
        "42 --wait",
        "42 --hard --wait",
        caution="This command changes live resources.",
    ),
)
def terminate_vm(
    ctx: typer.Context,
    vm_ids: str = typer.Argument(
        ..., help="VM ID, comma-separated IDs, or range (e.g. 42 or 1,2..4)."
    ),
    hard: bool = typer.Option(False, "--hard", help="Use terminate-hard semantics."),
    wait: bool = typer.Option(False, "--wait", help="Wait for DONE state."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Terminate one or more VMs."""

    parsed_timeout = parse_duration(timeout)
    ids = _parse_vm_ids(vm_ids)
    state = require_state(ctx)
    try:
        service = state.client().vm
        action_name = "terminate-hard" if hard else "terminate"
        results = _run_vm_batch(
            ids,
            action_name,
            lambda vm_id: service.terminate(
                vm_id,
                hard=hard,
                wait=wait,
                timeout=parsed_timeout,
                poll_interval=poll_interval,
                show_progress=not no_progress,
            ),
        )
        state.render(results, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "suspend",
    epilog=command_epilog(
        "vm",
        "suspend",
        "42 --wait",
        caution="This command changes live resources.",
    ),
)
def suspend_vm(
    ctx: typer.Context,
    vm_ids: str = typer.Argument(
        ..., help="VM ID, comma-separated IDs, or range (e.g. 42 or 1,2..4)."
    ),
    wait: bool = typer.Option(False, "--wait", help="Wait for SUSPENDED state."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Suspend one or more running VMs."""

    parsed_timeout = parse_duration(timeout)
    ids = _parse_vm_ids(vm_ids)
    state = require_state(ctx)
    try:
        service = state.client().vm
        results = _run_vm_batch(
            ids,
            "suspend",
            lambda vm_id: service.suspend(
                vm_id,
                wait=wait,
                timeout=parsed_timeout,
                poll_interval=poll_interval,
                show_progress=not no_progress,
            ),
        )
        state.render(results, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "stop",
    epilog=command_epilog(
        "vm",
        "stop",
        "42 --wait",
        caution="This command changes live resources.",
    ),
)
def stop_vm(
    ctx: typer.Context,
    vm_ids: str = typer.Argument(
        ..., help="VM ID, comma-separated IDs, or range (e.g. 42 or 1,2..4)."
    ),
    wait: bool = typer.Option(False, "--wait", help="Wait for STOPPED state."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Stop one or more running VMs."""

    parsed_timeout = parse_duration(timeout)
    ids = _parse_vm_ids(vm_ids)
    state = require_state(ctx)
    try:
        service = state.client().vm
        results = _run_vm_batch(
            ids,
            "stop",
            lambda vm_id: service.stop(
                vm_id,
                wait=wait,
                timeout=parsed_timeout,
                poll_interval=poll_interval,
                show_progress=not no_progress,
            ),
        )
        state.render(results, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "migrate",
    epilog=command_epilog(
        "vm",
        "migrate",
        "42 3 --live --wait",
        "42 3 --poff --wait --timeout 10m",
        caution="This command changes live resources.",
    ),
)
def migrate_vm(
    ctx: typer.Context,
    vm_ids: str = typer.Argument(..., help="VM ID, comma-separated IDs, or range."),
    host_id: int = typer.Argument(..., help="Target host ID."),
    datastore_arg: int | None = typer.Argument(None, help="Optional target system datastore ID."),
    datastore: int | None = typer.Option(
        None, "--datastore", "-d", help="Target system datastore ID."
    ),
    live: bool = typer.Option(False, "--live", help="Live-migrate running VMs."),
    enforce: bool = typer.Option(False, "--enforce", help="Enforce host capacity checks."),
    poff: bool = typer.Option(False, "--poff", help="Power off VM before cold migration."),
    poff_hard: bool = typer.Option(
        False, "--poff-hard", help="Hard power off VM before cold migration."
    ),
    wait: bool = typer.Option(
        False,
        "--wait",
        help="Wait until the VM reaches the target host and settles.",
    ),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Migrate one or more VMs to another host."""

    if datastore_arg is not None and datastore is not None:
        raise typer.BadParameter(
            "Specify datastore either positionally or via --datastore, not both."
        )
    if poff and poff_hard:
        raise typer.BadParameter("Cannot combine --poff and --poff-hard.")
    if live and (poff or poff_hard):
        raise typer.BadParameter("Cannot combine --live with --poff or --poff-hard.")
    resolved_datastore = (
        datastore if datastore is not None else (datastore_arg if datastore_arg is not None else -1)
    )
    parsed_timeout = parse_duration(timeout)
    ids = _parse_vm_ids(vm_ids)
    state = require_state(ctx)
    try:
        service = state.client().vm
        results = _run_vm_batch(
            ids,
            "migrate",
            lambda vm_id: service.migrate(
                vm_id,
                host_id,
                live=live,
                enforce=enforce,
                datastore_id=resolved_datastore,
                poff=poff,
                poff_hard=poff_hard,
                wait=wait,
                timeout=parsed_timeout,
                poll_interval=poll_interval,
                show_progress=not no_progress,
            ),
        )
        state.render(results, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "resize",
    epilog=command_epilog(
        "vm",
        "resize",
        "42 --cpu 2 --vcpu 4 --memory 8192 --wait",
        "42 resize.one --enforce",
        caution="This command changes live resources.",
    ),
)
def resize_vm(
    ctx: typer.Context,
    vm_id: int = typer.Argument(..., help="VM ID."),
    file: str | None = typer.Argument(None, help="Template file path, or '-' for stdin."),
    file_opt: str | None = typer.Option(
        None, "--file", "-f", help="Template file path, or '-' for stdin."
    ),
    cpu: str | None = typer.Option(None, "--cpu", help="Target CPU capacity."),
    vcpu: str | None = typer.Option(None, "--vcpu", help="Target VCPU count."),
    memory: str | None = typer.Option(None, "--memory", help="Target memory size in MB."),
    enforce: bool = typer.Option(False, "--enforce", help="Enforce host capacity checks."),
    wait: bool = typer.Option(False, "--wait", help="Wait for resize operation to settle."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0, "--poll-interval", help="Polling interval in seconds."
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Resize VM CPU, VCPU, or memory capacity."""

    parsed_timeout = parse_duration(timeout)
    template_body = read_template_input(
        file,
        file_opt,
        allow_stdin_pipe=not any(v is not None for v in (cpu, vcpu, memory)),
    )
    inline_attrs: dict[str, str] = {}
    if cpu is not None:
        inline_attrs["CPU"] = cpu
    if vcpu is not None:
        inline_attrs["VCPU"] = vcpu
    if memory is not None:
        inline_attrs["MEMORY"] = memory
    if inline_attrs:
        inline_text = render_one_template(inline_attrs)
        template_body = f"{template_body.rstrip()}\n{inline_text}" if template_body else inline_text
    if not template_body or not template_body.strip():
        raise typer.BadParameter(
            "Provide a template file/stdin or at least one of --cpu, --vcpu, or --memory."
        )
    state = require_state(ctx)
    try:
        result = state.client().vm.resize(
            vm_id,
            template_body,
            enforce=enforce,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "updateconf",
    epilog=command_epilog(
        "vm",
        "updateconf",
        "42 --set FEATURES.GUEST_AGENT=yes --dry-run",
        "42 conf.one --append",
        caution="This command changes live resources unless --dry-run or --diff is used.",
    ),
)
def updateconf_vm(
    ctx: typer.Context,
    vm_id: int = typer.Argument(..., help="VM ID."),
    file: str | None = typer.Argument(None, help="Template file path, or '-' for stdin."),
    file_opt: str | None = typer.Option(
        None, "--file", "-f", help="Template file path, or '-' for stdin."
    ),
    set_values: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            help="Set KEY=VALUE or SECTION.KEY=VALUE (repeatable; defaults to safe merge).",
        ),
    ] = None,
    append: bool = typer.Option(
        False, "--append", help="Merge configuration into existing VM conf."
    ),
    merge: bool = typer.Option(False, "--merge", help="Alias for --append."),
    patch: bool = typer.Option(False, "--patch", help="Alias for --append."),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Explicitly replace VM configuration (deletes omitted sections).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render payload and diff without mutating the VM."
    ),
    diff: bool = typer.Option(
        False, "--diff", help="Show unified diff against current VM configuration without mutating."
    ),
) -> None:
    """Safely update VM configuration (`OS`, `FEATURES`, `GRAPHICS`, `CONTEXT`, etc.)."""

    template_body = read_template_input(
        file,
        file_opt,
        allow_stdin_pipe=not bool(set_values),
    )
    state = require_state(ctx)
    try:
        result = state.client().vm.updateconf(
            vm_id,
            template_body=template_body,
            set_values=set_values or (),
            append=append,
            merge=merge,
            patch=patch,
            replace=replace,
            dry_run=dry_run,
            diff=diff,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "update",
    epilog=command_epilog(
        "vm",
        "update",
        "42 --set OWNER_NOTE=ops --dry-run",
        "42 user_template.one --append",
        caution="This command changes live resources unless --dry-run or --diff is used.",
    ),
)
def update_vm(
    ctx: typer.Context,
    vm_id: int = typer.Argument(..., help="VM ID."),
    file: str | None = typer.Argument(None, help="Template file path, or '-' for stdin."),
    file_opt: str | None = typer.Option(
        None, "--file", "-f", help="Template file path, or '-' for stdin."
    ),
    set_values: Annotated[
        list[str] | None,
        typer.Option(
            "--set",
            help="Set KEY=VALUE or SECTION.KEY=VALUE (repeatable; defaults to safe merge).",
        ),
    ] = None,
    append: bool = typer.Option(False, "--append", help="Merge into existing USER_TEMPLATE."),
    merge: bool = typer.Option(False, "--merge", help="Alias for --append."),
    patch: bool = typer.Option(False, "--patch", help="Merge nested vector attributes safely."),
    replace: bool = typer.Option(
        False,
        "--replace",
        help="Explicitly replace USER_TEMPLATE (deletes omitted keys).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Render payload and diff without mutating the VM."
    ),
    diff: bool = typer.Option(
        False, "--diff", help="Show unified diff against current USER_TEMPLATE without mutating."
    ),
) -> None:
    """Safely update VM user template attributes."""

    template_body = read_template_input(
        file,
        file_opt,
        allow_stdin_pipe=not bool(set_values),
    )
    state = require_state(ctx)
    try:
        result = state.client().vm.update(
            vm_id,
            template_body=template_body,
            set_values=set_values or (),
            append=append,
            merge=merge,
            patch=patch,
            replace=replace,
            dry_run=dry_run,
            diff=diff,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command("exec")
def exec_vm(
    ctx: typer.Context,
    vm_ids: str,
    command: str,
    stdin: str = typer.Option("", "--stdin", help="Text passed to command stdin."),
) -> None:
    """Execute a command in one or more running VMs (OpenNebula 7.4)."""

    state = require_state(ctx)
    try:
        client = state.client()
        client.require_capability("one.vm.exec")
        state.render(
            [client.vm.exec(vm_id, command, stdin=stdin) for vm_id in parse_id_list(vm_ids)]
        )
    except Exception as exc:
        raise_cli_error(exc)


@app.command("exec-retry")
def exec_retry_vm(ctx: typer.Context, vm_ids: str) -> None:
    """Retry the last guest command (OpenNebula 7.4)."""

    state = require_state(ctx)
    try:
        client = state.client()
        client.require_capability("one.vm.retryexec")
        state.render([client.vm.exec_retry(vm_id) for vm_id in parse_id_list(vm_ids)])
    except Exception as exc:
        raise_cli_error(exc)


@app.command("exec-cancel")
def exec_cancel_vm(ctx: typer.Context, vm_ids: str) -> None:
    """Cancel an active guest command (OpenNebula 7.4)."""

    state = require_state(ctx)
    try:
        client = state.client()
        client.require_capability("one.vm.cancelexec")
        state.render([client.vm.exec_cancel(vm_id) for vm_id in parse_id_list(vm_ids)])
    except Exception as exc:
        raise_cli_error(exc)


@app.command("vmgroup-add")
def vmgroup_add_vm(ctx: typer.Context, vm_id: int, vmgroup_id: int, role: str) -> None:
    """Add a VM to a VM group (OpenNebula 7.4)."""

    state = require_state(ctx)
    try:
        client = state.client()
        client.require_capability("one.vm.vmgroupadd")
        state.render(client.vm.vmgroup_add(vm_id, vmgroup_id, role), resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command("vmgroup-del")
def vmgroup_del_vm(ctx: typer.Context, vm_id: int) -> None:
    """Remove a VM from its VM group (OpenNebula 7.4)."""

    state = require_state(ctx)
    try:
        client = state.client()
        client.require_capability("one.vm.vmgroupdel")
        state.render(client.vm.vmgroup_del(vm_id), resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "wait",
    epilog=command_epilog("vm", "wait", "42 --state ACTIVE --lcm-state RUNNING --timeout 10m"),
)
def wait_vm(
    ctx: typer.Context,
    vm_id: int,
    expected_state: str | None = typer.Option(
        None,
        "--state",
        help="Expected VM state label (defaults to ACTIVE when --lcm-state is set).",
    ),
    lcm_state: str | None = typer.Option(None, "--lcm-state", help="Expected LCM state label."),
    timeout: str = typer.Option("300", "--timeout", help="Timeout in seconds, or s/m/h suffix."),
    poll_interval: float = typer.Option(
        2.0,
        "--poll-interval",
        help="Polling interval in seconds.",
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Wait for a VM state."""

    parsed_timeout = parse_duration(timeout)
    try:
        validated_state, validated_lcm = validate_vm_wait_states(expected_state, lcm_state)
    except ValueError as exc:
        raise typer.BadParameter(str(exc), param_hint="'--state' / '--lcm-state'") from exc

    state = require_state(ctx)
    try:
        result = state.client().vm.wait_state(
            vm_id,
            state=validated_state,
            lcm_state=validated_lcm,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "poweroff",
    epilog=command_epilog(
        "vm",
        "poweroff",
        "42 --wait",
        "42 --hard --timeout 600",
        caution="This command changes live resources.",
    ),
)
def poweroff_vm(
    ctx: typer.Context,
    vm_id: int,
    hard: bool = typer.Option(False, "--hard", help="Use hard poweroff semantics."),
    wait: bool = typer.Option(False, "--wait", help="Wait for completion."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0,
        "--poll-interval",
        help="Polling interval in seconds.",
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Power off a VM."""

    parsed_timeout = parse_duration(timeout)
    state = require_state(ctx)
    try:
        result = state.client().vm.poweroff(
            vm_id,
            hard=hard,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


@app.command(
    "poweroff-hard",
    epilog=command_epilog(
        "vm",
        "poweroff-hard",
        "42 --wait",
        caution="This command changes live resources.",
    ),
)
def poweroff_hard_vm(
    ctx: typer.Context,
    vm_id: int,
    wait: bool = typer.Option(False, "--wait", help="Wait for completion."),
    timeout: str = typer.Option(
        "300", "--timeout", help="Wait timeout in seconds, or s/m/h suffix."
    ),
    poll_interval: float = typer.Option(
        2.0,
        "--poll-interval",
        help="Polling interval in seconds.",
    ),
    no_progress: bool = typer.Option(False, "--no-progress", help="Disable progress display."),
) -> None:
    """Hard power off a VM."""

    parsed_timeout = parse_duration(timeout)
    state = require_state(ctx)
    try:
        result = state.client().vm.poweroff(
            vm_id,
            hard=True,
            wait=wait,
            timeout=parsed_timeout,
            poll_interval=poll_interval,
            show_progress=not no_progress,
        )
        state.render(result, resource="vm")
    except Exception as exc:
        raise_cli_error(exc)


register_official_commands(
    app,
    family="vm",
    commands=[
        "backup",
        "backup-cancel",
        "backupmode",
        "chgrp",
        "chmod",
        "chown",
        "create",
        "create-chart",
        "delete-chart",
        "deploy",
        "disk-resize",
        "disk-saveas",
        "disk-snapshot-create",
        "disk-snapshot-delete",
        "disk-snapshot-list",
        "disk-snapshot-rename",
        "disk-snapshot-revert",
        "hold",
        "lock",
        "nic-attach",
        "nic-detach",
        "nic-update",
        "pci-attach",
        "pci-detach",
        "port-forward",
        "release",
        "rename",
        "resched",
        "restore",
        "save",
        "sched-delete",
        "sched-update",
        "sg-attach",
        "sg-detach",
        "snapshot-create",
        "snapshot-delete",
        "snapshot-list",
        "snapshot-revert",
        "ssh",
        "top",
        "unlock",
        "unresched",
        "update-chart",
        "vnc",
    ],
)
