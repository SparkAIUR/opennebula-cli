"""VM models."""

from __future__ import annotations

import difflib
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from opennebula_cli.sdk.models.common import ensure_list, int_or_none, normalize_value, object_get

VM_STATES = (
    "INIT",
    "PENDING",
    "HOLD",
    "ACTIVE",
    "STOPPED",
    "SUSPENDED",
    "DONE",
    "FAILED",
    "POWEROFF",
    "UNDEPLOYED",
    "CLONING",
    "CLONING_FAILURE",
)

LCM_STATES = (
    "LCM_INIT",
    "PROLOG",
    "BOOT",
    "RUNNING",
    "MIGRATE",
    "SAVE_STOP",
    "SAVE_SUSPEND",
    "SAVE_MIGRATE",
    "PROLOG_MIGRATE",
    "PROLOG_RESUME",
    "EPILOG_STOP",
    "EPILOG",
    "SHUTDOWN",
    "CANCEL",
    "FAILURE",
    "CLEANUP_RESUBMIT",
    "UNKNOWN",
    "HOTPLUG",
    "SHUTDOWN_POWEROFF",
    "BOOT_UNKNOWN",
    "BOOT_POWEROFF",
    "BOOT_SUSPENDED",
    "BOOT_STOPPED",
    "CLEANUP_DELETE",
    "HOTPLUG_SNAPSHOT",
    "HOTPLUG_NIC",
    "HOTPLUG_SAVEAS",
    "HOTPLUG_SAVEAS_POWEROFF",
    "HOTPLUG_SAVEAS_SUSPENDED",
    "SHUTDOWN_UNDEPLOY",
    "EPILOG_UNDEPLOY",
    "PROLOG_UNDEPLOY",
    "BOOT_UNDEPLOY",
    "HOTPLUG_PROLOG_POWEROFF",
    "HOTPLUG_EPILOG_POWEROFF",
    "BOOT_MIGRATE",
    "BOOT_FAILURE",
    "BOOT_MIGRATE_FAILURE",
    "PROLOG_MIGRATE_FAILURE",
    "PROLOG_FAILURE",
    "EPILOG_FAILURE",
    "EPILOG_STOP_FAILURE",
    "EPILOG_UNDEPLOY_FAILURE",
    "PROLOG_MIGRATE_POWEROFF",
    "PROLOG_MIGRATE_POWEROFF_FAILURE",
    "PROLOG_MIGRATE_SUSPEND",
    "PROLOG_MIGRATE_SUSPEND_FAILURE",
    "BOOT_UNDEPLOY_FAILURE",
    "BOOT_STOPPED_FAILURE",
    "PROLOG_RESUME_FAILURE",
    "PROLOG_UNDEPLOY_FAILURE",
    "DISK_SNAPSHOT_POWEROFF",
    "DISK_SNAPSHOT_REVERT_POWEROFF",
    "DISK_SNAPSHOT_DELETE_POWEROFF",
    "DISK_SNAPSHOT_SUSPENDED",
    "DISK_SNAPSHOT_REVERT_SUSPENDED",
    "DISK_SNAPSHOT_DELETE_SUSPENDED",
    "DISK_SNAPSHOT",
    "DISK_SNAPSHOT_REVERT",
    "DISK_SNAPSHOT_DELETE",
    "PROLOG_MIGRATE_UNKNOWN",
    "PROLOG_MIGRATE_UNKNOWN_FAILURE",
    "DISK_RESIZE",
    "DISK_RESIZE_POWEROFF",
    "DISK_RESIZE_UNDEPLOYED",
    "HOTPLUG_NIC_POWEROFF",
    "HOTPLUG_RESIZE",
    "HOTPLUG_SAVEAS_UNDEPLOYED",
    "HOTPLUG_SAVEAS_STOPPED",
    "BACKUP",
    "BACKUP_POWEROFF",
    "RESTORE",
)


def validate_vm_wait_states(state: str | None, lcm_state: str | None) -> tuple[str, str | None]:
    """Validate and normalize VM wait target states, failing fast on invalid or swapped names."""

    normalized_state = state.strip().upper() if state is not None and state.strip() else None
    normalized_lcm = (
        lcm_state.strip().upper() if lcm_state is not None and lcm_state.strip() else None
    )

    if normalized_state is None and normalized_lcm is None:
        raise ValueError(
            "Provide --state or --lcm-state. "
            f"Valid VM states: {', '.join(VM_STATES)}."
        )

    if normalized_state is None:
        normalized_state = "ACTIVE"

    if normalized_state in LCM_STATES:
        raise ValueError(
            f"Invalid VM state '{normalized_state}': '{normalized_state}' is an LCM state, "
            f"not a VM state. Try '--state ACTIVE --lcm-state {normalized_state}'. "
            f"Valid VM states: {', '.join(VM_STATES)}."
        )

    if normalized_state not in VM_STATES:
        matches = difflib.get_close_matches(normalized_state, VM_STATES, n=3, cutoff=0.5)
        hint = f" Did you mean: {', '.join(matches)}?" if matches else ""
        raise ValueError(
            f"Unknown VM state '{normalized_state}'.{hint} "
            f"Valid VM states: {', '.join(VM_STATES)}."
        )

    if normalized_lcm is not None:
        if normalized_lcm in VM_STATES:
            raise ValueError(
                f"Invalid LCM state '{normalized_lcm}': '{normalized_lcm}' is a VM state, "
                f"not an LCM state. Try '--state {normalized_lcm}'."
            )
        if normalized_lcm not in LCM_STATES:
            matches = difflib.get_close_matches(normalized_lcm, LCM_STATES, n=3, cutoff=0.5)
            hint = f" Did you mean: {', '.join(matches)}?" if matches else ""
            raise ValueError(
                f"Unknown LCM state '{normalized_lcm}'.{hint} "
                f"Valid LCM states include: LCM_INIT, PROLOG, BOOT, RUNNING, SHUTDOWN_POWEROFF."
            )

    return normalized_state, normalized_lcm


def _enum_label(raw: object, labels: tuple[str, ...]) -> str:
    value = object_get(raw, "value", raw)
    if isinstance(value, int):
        return labels[value] if 0 <= value < len(labels) else str(value)
    if isinstance(value, str) and value.isdigit():
        index = int(value)
        return labels[index] if 0 <= index < len(labels) else value
    return str(value)


def _latest_history_entry(history: object) -> object | None:
    if not history:
        return None
    entries = ensure_list(object_get(history, "HISTORY"))
    if entries:
        return entries[-1]
    return history


class Vm(BaseModel):
    """Normalized OpenNebula VM model."""

    model_config = ConfigDict(frozen=True)

    id: int
    name: str
    state: str
    state_id: int | None = None
    lcm_state: str | None = None
    lcm_state_id: int | None = None
    host: str | None = None
    host_id: int | None = None
    ips: list[str] = Field(default_factory=list)
    template: dict[str, Any] = Field(default_factory=dict)
    user_template: dict[str, Any] = Field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: object) -> Vm:
        template = normalize_value(object_get(raw, "TEMPLATE", {}))
        user_template = normalize_value(object_get(raw, "USER_TEMPLATE", {}))
        latest_history = _latest_history_entry(object_get(raw, "HISTORY_RECORDS"))
        ips: list[str] = []
        if isinstance(template, dict):
            nic = template.get("NIC")
            if isinstance(nic, list):
                ips = [
                    str(item.get("IP")) for item in nic if isinstance(item, dict) and item.get("IP")
                ]
            elif isinstance(nic, dict) and nic.get("IP"):
                ips = [str(nic["IP"])]
        state = object_get(raw, "STATE_STR")
        if state is None:
            state = _enum_label(object_get(raw, "STATE", ""), VM_STATES)
        lcm_state_raw = object_get(raw, "LCM_STATE_STR")
        if lcm_state_raw is None:
            lcm_state_raw = _enum_label(object_get(raw, "LCM_STATE", ""), LCM_STATES)
        lcm_state = str(lcm_state_raw) or None
        history_host = object_get(latest_history, "HOSTNAME", None) if latest_history else None
        host = str(history_host) if history_host not in (None, "") else None
        host_id = int_or_none(object_get(latest_history, "HID", None)) if latest_history else None
        normalized_template = template if isinstance(template, dict) else {"value": template}
        normalized_user_template = (
            user_template if isinstance(user_template, dict) else {"value": user_template}
        )
        return cls(
            id=int(object_get(raw, "ID", 0)),
            name=str(object_get(raw, "NAME", "")),
            state=str(state),
            state_id=int_or_none(object_get(raw, "STATE")),
            lcm_state=lcm_state,
            lcm_state_id=int_or_none(object_get(raw, "LCM_STATE")),
            host=host,
            host_id=host_id,
            ips=ips,
            template=normalized_template,
            user_template=normalized_user_template,
        )


class VmDisk(BaseModel):
    """VM disk summary for recovery workflows."""

    model_config = ConfigDict(frozen=True)

    disk_id: int | None = None
    image_id: int | None = None
    image: str | None = None
    target: str | None = None
    dev_prefix: str | None = None
    datastore_id: int | None = None
    source: str | None = None
    serial: str | None = None
    raw: dict[str, Any] = Field(default_factory=dict)
