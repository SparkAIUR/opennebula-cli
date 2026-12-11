"""Shared global CLI argument hoisting and option classification helpers."""

from __future__ import annotations

HOISTABLE_VALUE_OPTIONS: frozenset[str] = frozenset(
    {
        "--output",
        "--value",
        "--select",
        "--sort",
    }
)

HOISTABLE_FLAG_OPTIONS: frozenset[str] = frozenset(
    {
        "--compact",
        "--no-header",
        "--no-pager",
        "--full",
        "--official-schema",
    }
)

NON_HOISTED_VALUE_OPTIONS: frozenset[str] = frozenset(
    {
        "--profile",
        "--context",
        "--require-context",
        "--backend",
        "--endpoint",
        "--auth",
        "--user",
        "--password",
        "--timeout",
        "--cert-dir",
        "--filter",
    }
)

NON_HOISTED_FLAG_OPTIONS: frozenset[str] = frozenset(
    {
        "--password-stdin",
        "--no-verify",
        "--verbose",
        "-v",
        "--debug",
    }
)

NON_HOISTED_GLOBAL_OPTIONS: frozenset[str] = (
    NON_HOISTED_VALUE_OPTIONS | NON_HOISTED_FLAG_OPTIONS
)

ALL_KNOWN_GLOBAL_OPTIONS: frozenset[str] = (
    HOISTABLE_VALUE_OPTIONS | HOISTABLE_FLAG_OPTIONS | NON_HOISTED_GLOBAL_OPTIONS
)


def hoist_global_options(argv: list[str]) -> list[str]:
    """Hoist unambiguous global display/formatting options before subcommands.

    Stops hoisting at `--` so pass-through arguments remain untouched.
    For repeated value options (e.g. `--output`), the last occurrence wins.
    """

    remaining: list[str] = []
    hoisted_values: dict[str, list[str]] = {}
    hoisted_flags: list[str] = []
    seen_flags: set[str] = set()
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            remaining.extend(argv[index:])
            break
        if token in HOISTABLE_FLAG_OPTIONS:
            if token not in seen_flags:
                hoisted_flags.append(token)
                seen_flags.add(token)
            index += 1
            continue
        option_name, separator, _ = token.partition("=")
        if option_name in HOISTABLE_VALUE_OPTIONS:
            if separator:
                hoisted_values.pop(option_name, None)
                hoisted_values[option_name] = [token]
                index += 1
                continue
            if index + 1 >= len(argv):
                raise SystemExit(f"Missing value for global option: {option_name}")
            hoisted_values.pop(option_name, None)
            hoisted_values[option_name] = [option_name, argv[index + 1]]
            index += 2
            continue
        if option_name in NON_HOISTED_VALUE_OPTIONS and not separator:
            remaining.append(token)
            if index + 1 < len(argv):
                remaining.append(argv[index + 1])
                index += 2
            else:
                index += 1
            continue
        remaining.append(token)
        index += 1

    hoisted: list[str] = []
    for tokens in hoisted_values.values():
        hoisted.extend(tokens)
    hoisted.extend(hoisted_flags)
    return [*hoisted, *remaining]
