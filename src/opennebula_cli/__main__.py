"""Console entrypoint."""

from __future__ import annotations

import sys

from opennebula_cli.cli.app import app
from opennebula_cli.cli.argv import hoist_global_options

__all__ = ["_normalize_root_output_argv", "main"]

_normalize_root_output_argv = hoist_global_options


def main() -> None:
    """Run the Typer application."""
    sys.argv = [sys.argv[0], *hoist_global_options(sys.argv[1:])]
    app()


if __name__ == "__main__":
    main()
