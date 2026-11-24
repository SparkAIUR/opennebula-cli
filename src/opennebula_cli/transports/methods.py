"""XML-RPC method classification for authorization and transport selection."""

from collections.abc import Sequence

_ADDITIONAL_READ_METHODS = frozenset(
    {
        "one.system.config",
        "one.vmpool.accounting",
        "one.vmpool.infoset",
        "one.vmpool.showback",
        "one.zone.raftstatus",
    }
)


def is_read_only_method(method: str) -> bool:
    """Return whether the read-only context permits this method."""

    return method == "one.system.version" or method.endswith(
        (".info", ".infoextended", ".monitoring")
    )


def uses_read_transport(method: str) -> bool:
    """Keep the regular route and retry behavior for documented reads."""

    return is_read_only_method(method) or method in _ADDITIONAL_READ_METHODS


def is_whole_vm_restore(method: str, args: Sequence[object]) -> bool:
    return (
        method == "one.vm.restore"
        and len(args) == 4
        and all(type(selector) is int and selector == -1 for selector in args[2:])
    )
