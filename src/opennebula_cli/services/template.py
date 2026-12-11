"""Template service."""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from typing import Any, Literal, overload

from opennebula_cli.sdk.models.common import (
    Ack,
    UpdatePreview,
    WaitResult,
    ensure_list,
    normalize_mapping,
    object_get,
)
from opennebula_cli.sdk.models.template import Template
from opennebula_cli.sdk.models.vm import Vm
from opennebula_cli.services.official import run_official_command
from opennebula_cli.services.template_patch import (
    build_update_plan,
    parse_set_expressions,
    preview_from_plan,
)
from opennebula_cli.transports.base import OpenNebulaTransport
from opennebula_cli.waiters.generic import wait_for
from opennebula_cli.waiters.vm import is_running, vm_failure_reason


class TemplateService:
    """Typed VM template operations."""

    def __init__(self, transport: OpenNebulaTransport) -> None:
        self._transport = transport

    def list(
        self,
        *,
        filter_flag: int = -2,
        start_id: int = -1,
        end_id: int = -1,
    ) -> list[Template]:
        raw = self._transport.call("one.templatepool.info", filter_flag, start_id, end_id)
        items = ensure_list(object_get(raw, "VMTEMPLATE"))
        return [Template.from_raw(item) for item in items]

    def list_full(
        self,
        *,
        filter_flag: int = -2,
        start_id: int = -1,
        end_id: int = -1,
    ) -> builtins.list[dict[str, Any]]:
        """Return normalized raw template pool entries without dropping OpenNebula fields."""

        raw = self._transport.call("one.templatepool.info", filter_flag, start_id, end_id)
        items = ensure_list(object_get(raw, "VMTEMPLATE"))
        return [normalize_mapping(item) for item in items]

    def show(self, template_id: int) -> Template:
        raw = self._transport.call("one.template.info", template_id)
        return Template.from_raw(raw)

    def show_full(self, template_id: int) -> dict[str, Any]:
        return normalize_mapping(self._transport.call("one.template.info", template_id))

    def delete(self, template_id: int) -> Ack:
        self._transport.call("one.template.delete", template_id, False)
        return Ack(resource="template", id=template_id, action="delete")

    def create(self, template_body: str) -> Ack:
        template_id = self._transport.call("one.template.allocate", template_body)
        return Ack(resource="template", id=int(template_id), action="create")

    @overload
    def instantiate(
        self,
        template_id: int,
        *,
        name: str | None = None,
        template_body: str | None = None,
        wait: Literal[False] = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack: ...

    @overload
    def instantiate(
        self,
        template_id: int,
        *,
        name: str | None = None,
        template_body: str | None = None,
        wait: Literal[True],
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> WaitResult: ...

    @overload
    def instantiate(
        self,
        template_id: int,
        *,
        name: str | None = None,
        template_body: str | None = None,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult: ...

    def instantiate(
        self,
        template_id: int,
        *,
        name: str | None = None,
        template_body: str | None = None,
        wait: bool = False,
        timeout: float = 300.0,
        poll_interval: float = 2.0,
        show_progress: bool = True,
    ) -> Ack | WaitResult:
        vm_id = int(
            self._transport.call(
                "one.template.instantiate",
                template_id,
                name or "",
                False,
                template_body or "",
                False,
            )
        )
        if not wait:
            return Ack(resource="vm", id=vm_id, action="instantiate")
        return wait_for(
            resource="vm",
            resource_id=vm_id,
            fetch=lambda: Vm.from_raw(self._transport.call("one.vm.info", vm_id)),
            predicate=is_running,
            fail_predicate=vm_failure_reason,
            state_label=lambda vm: f"{vm.state}/{vm.lcm_state or '-'}",
            timeout=timeout,
            poll_interval=poll_interval,
            show_progress=show_progress,
        )

    def update(
        self,
        template_id: int,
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
        """Update a template with client-side vector merging for `--patch` / `--set`."""

        _, vector_sets = parse_set_expressions(set_values)
        needs_current = (
            dry_run
            or diff
            or patch
            or merge
            or bool(vector_sets)
            or not (append or merge or patch or replace or set_values)
        )
        current_section: dict[str, Any] = {}
        if needs_current:
            full = self.show_full(template_id)
            raw_template = full.get("TEMPLATE", {})
            if isinstance(raw_template, dict):
                current_section = raw_template
        plan = build_update_plan(
            resource="template",
            resource_id=template_id,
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
                resource="template",
                resource_id=template_id,
                action="update",
                plan=plan,
                dry_run=dry_run or diff,
            )
        self._transport.call("one.template.update", template_id, plan.payload, plan.update_type)
        return Ack(resource="template", id=template_id, action="update")

    def run_official(self, verb: str, argv: builtins.list[str]) -> object:
        """Run a captured official template command not yet modeled by a typed method."""

        return run_official_command(self._transport, "template", verb, argv)
