"""VM service."""

from __future__ import annotations

import base64
import builtins
from collections.abc import Callable, Sequence
from typing import Any, Literal

from opennebula_cli.sdk.models.common import (
    Ack,
    UpdatePreview,
    WaitResult,
    ensure_list,
    normalize_mapping,
    object_get,
)
from opennebula_cli.sdk.models.vm import Vm, VmDisk, validate_vm_wait_states
from opennebula_cli.services.official import run_official_command
from opennebula_cli.services.template_patch import (
    VM_UPDATECONF_SECTIONS,
    build_update_plan,
    parse_set_expressions,
    preview_from_plan,
)
from opennebula_cli.transports.base import OpenNebulaTransport
from opennebula_cli.waiters.generic import wait_for
from opennebula_cli.waiters.vm import (
    is_migrated,
    is_powered_off,
    is_resize_settled,
    is_running,
    is_stopped,
    is_suspended,
    is_terminated,
    is_undeployed,
    vm_failure_reason,
)


class VmService:
    """Typed VM operations."""

    def __init__(self, transport: OpenNebulaTransport) -> None:
        self._transport = transport

    def list(
        self,
        *,
        filter_flag: int = -2,
        start_id: int = -1,
        end_id: int = -1,
        state: int = -1,
    ) -> list[Vm]:
        raw = self._transport.call("one.vmpool.infoextended", filter_flag, start_id, end_id, state)
        items = ensure_list(object_get(raw, "VM"))
        return [Vm.from_raw(item) for item in items]

    def list_full(
        self,
        *,
        filter_flag: int = -2,
        start_id: int = -1,
        end_id: int = -1,
        state: int = -1,
    ) -> builtins.list[dict[str, Any]]:
        """Return normalized raw VM pool entries without dropping OpenNebula fields."""

        raw = self._transport.call("one.vmpool.infoextended", filter_flag, start_id, end_id, state)
        items = ensure_list(object_get(raw, "VM"))
        return [normalize_mapping(item) for item in items]

    def show(self, vm_id: int) -> Vm:
        raw = self._transport.call("one.vm.info", vm_id)
        return Vm.from_raw(raw)

    def show_full(self, vm_id: int) -> dict[str, Any]:
        """Return normalized raw VM data without dropping OpenNebula fields."""

        raw = self._transport.call("one.vm.info", vm_id)
        return normalize_mapping(raw)

    @staticmethod
    def _int_or_none(value: object) -> int | None:
        if value in (None, ""):
            return None
        try:
            return int(str(value))
        except (TypeError, ValueError):
            return None

    @classmethod
    def _disk_from_raw(cls, raw: object) -> VmDisk:
        normalized = normalize_mapping(raw)
        image = normalized.get("IMAGE")
        target = normalized.get("TARGET")
        source = normalized.get("SOURCE")
        serial = normalized.get("SERIAL")
        return VmDisk(
            disk_id=cls._int_or_none(normalized.get("DISK_ID")),
            image_id=cls._int_or_none(normalized.get("IMAGE_ID")),
            image=str(image) if image not in (None, "") else None,
            target=str(target) if target not in (None, "") else None,
            dev_prefix=(
                str(normalized["DEV_PREFIX"])
                if normalized.get("DEV_PREFIX") not in (None, "")
                else None
            ),
            datastore_id=cls._int_or_none(normalized.get("DATASTORE_ID")),
            source=str(source) if source not in (None, "") else None,
            serial=str(serial) if serial not in (None, "") else None,
            raw=normalized,
        )

    def disk_list(self, vm_id: int) -> builtins.list[VmDisk]:
        """List VM disks with IDs and target details needed for recovery."""

        full = self.show_full(vm_id)
        template = full.get("TEMPLATE", {})
        disks: object = None
        if isinstance(template, dict):
            disks = template.get("DISK")
        return [self._disk_from_raw(disk) for disk in ensure_list(disks)]

    @staticmethod
    def _quote_template_value(value: str) -> str:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'

    def disk_attach(
        self,
        vm_id: int,
        *,
        image_id: int,
        dev_prefix: str | None = None,
        target: str | None = None,
        driver: str | None = None,
        cache: str | None = None,
        readonly: bool = False,
    ) -> Ack:
        """Attach an image as a disk."""

        attrs = [("IMAGE_ID", str(image_id))]
        if dev_prefix:
            attrs.append(("DEV_PREFIX", dev_prefix))
        if target:
            attrs.append(("TARGET", target))
        if driver:
            attrs.append(("DRIVER", driver))
        if cache:
            attrs.append(("CACHE", cache))
        if readonly:
            attrs.append(("READONLY", "YES"))
        body = ", ".join(f"{key} = {self._quote_template_value(value)}" for key, value in attrs)
        self._transport.call("one.vm.attach", vm_id, f"DISK = [ {body} ]")
        return Ack(resource="vm", id=vm_id, action="disk-attach")

    def disk_detach(self, vm_id: int, *, disk_id: int) -> Ack:
        """Detach a disk from a VM."""

        self._transport.call("one.vm.detach", vm_id, disk_id)
        return Ack(resource="vm", id=vm_id, action="disk-detach")

    def action(self, vm_id: int, action: str) -> Ack:
        """Run a VM lifecycle action."""

        self._transport.call("one.vm.action", action, vm_id)
        return Ack(resource="vm", id=vm_id, action=action)

    def _wait_vm(
        self,
        vm_id: int,
        *,
        predicate: Callable[[Vm], bool],
        fail_predicate: Callable[[Vm], str | None] | None,
        timeout: float,
        poll_interval: float,
        show_progress: bool,
    ) -> WaitResult:
        return wait_for(
            resource="vm",
            resource_id=vm_id,
            fetch=lambda: self.show(vm_id),
            predicate=predicate,
            fail_predicate=fail_predicate,
            state_label=lambda vm: f"{vm.state}/{vm.lcm_state or '-'}",
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def exec(self, vm_id: int, command: str, *, stdin: str = "") -> Ack:
        """Execute a command through the OpenNebula 7.4 guest operation API."""

        encoded_stdin = base64.b64encode(stdin.encode("utf-8")).decode("ascii")
        self._transport.call("one.vm.exec", vm_id, command, encoded_stdin)
        return Ack(resource="vm", id=vm_id, action="exec")

    def exec_retry(self, vm_id: int) -> Ack:
        """Retry the last OpenNebula 7.4 guest command."""

        self._transport.call("one.vm.retryexec", vm_id)
        return Ack(resource="vm", id=vm_id, action="exec-retry")

    def exec_cancel(self, vm_id: int) -> Ack:
        """Cancel the active OpenNebula 7.4 guest command."""

        self._transport.call("one.vm.cancelexec", vm_id)
        return Ack(resource="vm", id=vm_id, action="exec-cancel")

    def vmgroup_add(self, vm_id: int, vmgroup_id: int, role: str) -> Ack:
        """Add a VM to a VM group using the OpenNebula 7.4 API."""

        self._transport.call("one.vm.vmgroupadd", vm_id, vmgroup_id, role)
        return Ack(resource="vm", id=vm_id, action="vmgroup-add")

    def vmgroup_del(self, vm_id: int) -> Ack:
        """Remove a VM from its VM group using the OpenNebula 7.4 API."""

        self._transport.call("one.vm.vmgroupdel", vm_id)
        return Ack(resource="vm", id=vm_id, action="vmgroup-del")

    def recover(
        self,
        vm_id: int,
        operation: Literal["failure", "success", "retry", "delete"],
    ) -> Ack:
        """Recover a VM with the selected OpenNebula recovery operation."""

        operations = {
            "failure": 0,
            "success": 1,
            "retry": 2,
            "delete": 3,
        }
        self._transport.call("one.vm.recover", vm_id, operations[operation])
        return Ack(resource="vm", id=vm_id, action=f"recover-{operation}")

    def wait_state(
        self,
        vm_id: int,
        *,
        state: str | None = None,
        lcm_state: str | None = None,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> WaitResult:
        """Wait for a VM state and optional LCM state."""

        expected_state, expected_lcm_state = validate_vm_wait_states(state, lcm_state)

        def predicate(vm: Vm) -> bool:
            actual_state = vm.state.upper()
            actual_lcm_state = vm.lcm_state.upper() if vm.lcm_state else None
            return actual_state == expected_state and (
                expected_lcm_state is None or actual_lcm_state == expected_lcm_state
            )

        return self._wait_vm(
            vm_id,
            predicate=predicate,
            fail_predicate=None,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def poweroff(
        self,
        vm_id: int,
        *,
        hard: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        action = "poweroff-hard" if hard else "poweroff"
        self._transport.call("one.vm.action", action, vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action=action)
        return self._wait_vm(
            vm_id,
            predicate=is_powered_off,
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def resume(
        self,
        vm_id: int,
        *,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        self._transport.call("one.vm.action", "resume", vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action="resume")
        return self._wait_vm(
            vm_id,
            predicate=is_running,
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def reboot(
        self,
        vm_id: int,
        *,
        hard: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        action = "reboot-hard" if hard else "reboot"
        self._transport.call("one.vm.action", action, vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action=action)
        return self._wait_vm(
            vm_id,
            predicate=is_running,
            fail_predicate=lambda vm: vm_failure_reason(vm, reject_poweroff=True),
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def undeploy(
        self,
        vm_id: int,
        *,
        hard: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        action = "undeploy-hard" if hard else "undeploy"
        self._transport.call("one.vm.action", action, vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action=action)
        return self._wait_vm(
            vm_id,
            predicate=is_undeployed,
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def terminate(
        self,
        vm_id: int,
        *,
        hard: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        action = "terminate-hard" if hard else "terminate"
        self._transport.call("one.vm.action", action, vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action=action)
        return self._wait_vm(
            vm_id,
            predicate=is_terminated,
            fail_predicate=lambda vm: vm_failure_reason(vm, allow_done=True),
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def suspend(
        self,
        vm_id: int,
        *,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        self._transport.call("one.vm.action", "suspend", vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action="suspend")
        return self._wait_vm(
            vm_id,
            predicate=is_suspended,
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def stop(
        self,
        vm_id: int,
        *,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        self._transport.call("one.vm.action", "stop", vm_id)
        if not wait:
            return Ack(resource="vm", id=vm_id, action="stop")
        return self._wait_vm(
            vm_id,
            predicate=is_stopped,
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def migrate(
        self,
        vm_id: int,
        host_id: int,
        *,
        live: bool = False,
        enforce: bool = False,
        datastore_id: int = -1,
        poff: bool = False,
        poff_hard: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        if poff and poff_hard:
            raise ValueError("Cannot combine --poff and --poff-hard.")
        if live and (poff or poff_hard):
            raise ValueError("Cannot combine --live with --poff or --poff-hard.")
        migrate_type = 2 if poff_hard else (1 if poff else 0)
        self._transport.call(
            "one.vm.migrate",
            vm_id,
            host_id,
            live,
            enforce,
            datastore_id,
            migrate_type,
        )
        if not wait:
            return Ack(resource="vm", id=vm_id, action="migrate")
        expected_state = "POWEROFF" if (poff or poff_hard) else ("ACTIVE" if live else None)
        return self._wait_vm(
            vm_id,
            predicate=lambda vm: is_migrated(
                vm, target_host_id=host_id, expected_state=expected_state
            ),
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def resize(
        self,
        vm_id: int,
        template_body: str,
        *,
        enforce: bool = False,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        self._transport.call("one.vm.resize", vm_id, template_body, enforce)
        if not wait:
            return Ack(resource="vm", id=vm_id, action="resize")
        return self._wait_vm(
            vm_id,
            predicate=is_resize_settled,
            fail_predicate=vm_failure_reason,
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def updateconf(
        self,
        vm_id: int,
        *,
        template_body: str | None = None,
        set_values: Sequence[str] = (),
        append: bool = False,
        merge: bool = False,
        patch: bool = False,
        replace: bool = False,
        dry_run: bool = False,
        diff: bool = False,
    ) -> Ack | UpdatePreview:
        """Update VM configuration with explicit merge/replace semantics and wipe guard."""

        needs_current = dry_run or diff or not (append or merge or patch or replace or set_values)
        current_section: dict[str, Any] = {}
        if needs_current:
            full = self.show_full(vm_id)
            raw_template = full.get("TEMPLATE", {})
            if isinstance(raw_template, dict):
                current_section = raw_template
        plan = build_update_plan(
            resource="vm",
            resource_id=vm_id,
            action="updateconf",
            current_section=current_section,
            managed_sections=VM_UPDATECONF_SECTIONS,
            raw_text=template_body,
            set_items=set_values,
            append=append,
            merge=merge,
            patch=patch,
            replace=replace,
            merge_vectors_on_patch=False,
        )
        if dry_run or diff:
            return preview_from_plan(
                resource="vm",
                resource_id=vm_id,
                action="updateconf",
                plan=plan,
                dry_run=dry_run or diff,
            )
        self._transport.call("one.vm.updateconf", vm_id, plan.payload, plan.update_type)
        return Ack(resource="vm", id=vm_id, action="updateconf")

    def update(
        self,
        vm_id: int,
        *,
        template_body: str | None = None,
        set_values: Sequence[str] = (),
        append: bool = False,
        merge: bool = False,
        patch: bool = False,
        replace: bool = False,
        dry_run: bool = False,
        diff: bool = False,
    ) -> Ack | UpdatePreview:
        """Update VM user template with explicit merge/replace semantics and dry-run support."""

        _, vector_sets = parse_set_expressions(set_values)
        needs_current = (
            dry_run
            or diff
            or bool(vector_sets)
            or patch
            or merge
            or not (append or merge or patch or replace or set_values)
        )
        current_section: dict[str, Any] = {}
        if needs_current:
            full = self.show_full(vm_id)
            raw_user_template = full.get("USER_TEMPLATE", {})
            if isinstance(raw_user_template, dict):
                current_section = raw_user_template
        plan = build_update_plan(
            resource="vm",
            resource_id=vm_id,
            action="update",
            current_section=current_section,
            managed_sections=None,
            raw_text=template_body,
            set_items=set_values,
            append=append,
            merge=merge,
            patch=patch,
            replace=replace,
            merge_vectors_on_patch=True,
        )
        if dry_run or diff:
            return preview_from_plan(
                resource="vm",
                resource_id=vm_id,
                action="update",
                plan=plan,
                dry_run=dry_run or diff,
            )
        self._transport.call("one.vm.update", vm_id, plan.payload, plan.update_type)
        return Ack(resource="vm", id=vm_id, action="update")

    def run_official(self, verb: str, argv: builtins.list[str]) -> object:
        """Run a captured official vm command not yet modeled by a typed method."""

        return run_official_command(self._transport, "vm", verb, argv)
