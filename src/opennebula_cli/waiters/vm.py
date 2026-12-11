"""VM-specific wait predicates."""

from __future__ import annotations

from opennebula_cli.sdk.models.vm import Vm

RESIZE_TRANSITIONAL_LCM_STATES = frozenset(
    {
        "HOTPLUG_RESIZE",
        "DISK_RESIZE",
        "DISK_RESIZE_POWEROFF",
        "DISK_RESIZE_UNDEPLOYED",
    }
)
RESIZE_STEADY_NONACTIVE_STATES = frozenset(
    {"POWEROFF", "UNDEPLOYED", "PENDING", "HOLD", "STOPPED", "SUSPENDED"}
)


def _norm(value: str | None, *, default: str = "") -> str:
    return (value or default).strip().upper()


def is_powered_off(vm: Vm) -> bool:
    """Return true only when a VM has reached steady POWEROFF state."""

    state = _norm(vm.state)
    lcm = _norm(vm.lcm_state, default="LCM_INIT")
    return state == "POWEROFF" and lcm in {"", "LCM_INIT"}


def is_running(vm: Vm) -> bool:
    """Return true when a VM is ACTIVE and RUNNING."""

    return _norm(vm.state) == "ACTIVE" and _norm(vm.lcm_state) == "RUNNING"


def is_undeployed(vm: Vm) -> bool:
    """Return true when a VM has reached steady UNDEPLOYED state."""

    return _norm(vm.state) == "UNDEPLOYED" and _norm(vm.lcm_state, default="LCM_INIT") in {
        "",
        "LCM_INIT",
    }


def is_terminated(vm: Vm) -> bool:
    """Return true when a VM has reached DONE state."""

    return _norm(vm.state) == "DONE"


def is_suspended(vm: Vm) -> bool:
    """Return true when a VM has reached steady SUSPENDED state."""

    return _norm(vm.state) == "SUSPENDED" and _norm(vm.lcm_state, default="LCM_INIT") in {
        "",
        "LCM_INIT",
    }


def is_stopped(vm: Vm) -> bool:
    """Return true when a VM has reached steady STOPPED state."""

    return _norm(vm.state) == "STOPPED" and _norm(vm.lcm_state, default="LCM_INIT") in {
        "",
        "LCM_INIT",
    }


def is_migrated(
    vm: Vm,
    *,
    target_host_id: int | None = None,
    expected_state: str | None = None,
) -> bool:
    """Return true when a VM has migrated to the target host and reached a steady state."""

    if target_host_id is not None and vm.host_id != target_host_id:
        return False
    expected = expected_state.upper() if expected_state else None
    if expected == "ACTIVE":
        return is_running(vm)
    if expected == "POWEROFF":
        return is_powered_off(vm)
    if expected == "SUSPENDED":
        return is_suspended(vm)
    return is_running(vm) or is_powered_off(vm) or is_suspended(vm)


def is_resize_settled(vm: Vm) -> bool:
    """Return true when a VM resize operation has finished and settled."""

    state = _norm(vm.state)
    lcm = _norm(vm.lcm_state, default="LCM_INIT")
    if lcm in RESIZE_TRANSITIONAL_LCM_STATES:
        return False
    if state == "ACTIVE":
        return lcm == "RUNNING"
    return state in RESIZE_STEADY_NONACTIVE_STATES and lcm in {"", "LCM_INIT"}


def vm_failure_reason(
    vm: Vm,
    *,
    allow_done: bool = False,
    reject_poweroff: bool = False,
) -> str | None:
    """Return an error reason when a VM enters a terminal failure or unexpected state."""

    state = _norm(vm.state)
    lcm = _norm(vm.lcm_state)
    if state in {"FAILED", "CLONING_FAILURE"}:
        return f"VM {vm.id} entered {state} state."
    if not allow_done and state == "DONE":
        return f"VM {vm.id} entered DONE state unexpectedly."
    if reject_poweroff and state == "POWEROFF":
        return f"VM {vm.id} entered POWEROFF state unexpectedly."
    if lcm == "FAILURE" or lcm.endswith("_FAILURE"):
        return f"VM {vm.id} entered {state}/{lcm} failure state."
    return None
