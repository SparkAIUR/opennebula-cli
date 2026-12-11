"""Optional Orca orchestration notification dispatcher using `--body-file`."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict

logger = logging.getLogger("opennebula_cli.mcp.orca_notify")


def resolve_orca_cli(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
) -> str:
    """Resolve the Orca CLI executable following Orca skill precedence."""

    environ = env if env is not None else os.environ
    plat = platform_name if platform_name is not None else sys.platform
    override = (environ.get("ORCA_CLI_COMMAND") or "").strip()
    if override:
        return override
    if (environ.get("ORCA_DEV_REPO_ROOT") or "").strip():
        return "orca-dev"
    if plat.startswith("linux") and not (environ.get("ORCA_TERMINAL_HANDLE") or "").strip():
        return "orca-ide"
    return "orca"


def detect_orca_context(
    env: Mapping[str, str] | None = None,
    *,
    platform_name: str | None = None,
) -> dict[str, Any]:
    """Inspect local Orca CLI environment and availability without side effects."""

    environ = env if env is not None else os.environ
    cli = resolve_orca_cli(environ, platform_name=platform_name)
    resolved_path = shutil.which(cli)
    return {
        "cli": cli,
        "available": resolved_path is not None,
        "resolved_path": resolved_path,
        "cli_command": (environ.get("ORCA_CLI_COMMAND") or "").strip() or None,
        "terminal_handle": (environ.get("ORCA_TERMINAL_HANDLE") or "").strip() or None,
        "dev_repo_root": (environ.get("ORCA_DEV_REPO_ROOT") or "").strip() or None,
    }


class NotifyTarget(BaseModel):
    """Notification target configuration attached to an async MCP operation."""

    model_config = ConfigDict(frozen=True)

    enabled: bool = True
    to: str
    subject: str | None = None
    msg_type: str | None = None
    priority: str | None = None
    run_id: str | None = None
    cli_path: str | None = None

    @classmethod
    def from_input(cls, raw: object) -> NotifyTarget | None:
        """Parse either a dict or string (`to` recipient) into a NotifyTarget."""

        if raw is None or raw is False:
            return None
        if isinstance(raw, cls):
            return raw if raw.enabled else None
        if isinstance(raw, str):
            cleaned = raw.strip()
            if not cleaned:
                return None
            return cls(enabled=True, to=cleaned)
        if isinstance(raw, Mapping):
            enabled = bool(raw.get("enabled", True))
            if not enabled:
                return None
            to = str(raw.get("to", "")).strip()
            if not to:
                raise ValueError("notify.to is required when notify is enabled.")
            return cls(
                enabled=True,
                to=to,
                subject=str(raw["subject"]).strip() if raw.get("subject") else None,
                msg_type=str(raw["type"]).strip()
                if raw.get("type")
                else (str(raw["msg_type"]).strip() if raw.get("msg_type") else None),
                priority=str(raw["priority"]).strip() if raw.get("priority") else None,
                run_id=str(raw["run_id"]).strip() if raw.get("run_id") else None,
                cli_path=str(raw["cli_path"]).strip() if raw.get("cli_path") else None,
            )
        raise ValueError("notify must be a recipient string or mapping with 'to'.")


class CommandRunner(Protocol):
    """Protocol for running Orca notification subprocesses."""

    def __call__(self, args: list[str]) -> tuple[int, str]: ...


def _default_runner(args: list[str]) -> tuple[int, str]:
    completed = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    output = (completed.stdout or "") + (completed.stderr or "")
    return completed.returncode, output.strip()


class OrcaNotifier:
    """Dispatches async completion/failure messages via `<orca> orchestration send --body-file`."""

    def __init__(
        self,
        *,
        runner: CommandRunner | None = None,
        temp_dir: Path | None = None,
    ) -> None:
        self._runner = runner or _default_runner
        self._temp_dir = temp_dir

    def notify(
        self,
        target: NotifyTarget,
        *,
        op_id: str,
        status: str,
        resource_type: str,
        resource_id: int,
        action: str,
        body: str,
        subject: str | None = None,
    ) -> tuple[bool, str | None]:
        """Write a 0600 body file and invoke Orca without crashing on failures."""

        if not target.enabled:
            return (True, None)
        to = target.to.strip()
        if not to:
            return (False, "orca notify: target.to is empty")

        cli = (target.cli_path or "").strip() or resolve_orca_cli()
        is_failure = status in {"failed", "timed_out"}
        msg_type = target.msg_type or ("escalation" if is_failure else "handoff")
        priority = target.priority or ("high" if is_failure else "normal")
        resolved_subject = (
            target.subject
            or subject
            or f"OpenNebula {resource_type} {resource_id} {action}: {status} ({op_id})"
        )

        tmp_path: Path | None = None
        try:
            dir_arg = str(self._temp_dir) if self._temp_dir is not None else None
            fd, raw_path = tempfile.mkstemp(
                prefix="opennebula-mcp-orca-",
                suffix=".txt",
                dir=dir_arg,
            )
            tmp_path = Path(raw_path)
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(body)
            os.chmod(tmp_path, 0o600)

            cmd = [
                cli,
                "orchestration",
                "send",
                "--to",
                to,
                "--subject",
                resolved_subject,
                "--body-file",
                str(tmp_path),
                "--type",
                msg_type,
                "--priority",
                priority,
                "--json",
            ]
            if target.run_id:
                cmd.extend(["--run", target.run_id])

            rc, output = self._runner(cmd)
            if rc != 0:
                msg = f"orca notify exited {rc}: {output}" if output else f"orca notify exited {rc}"
                logger.warning(msg)
                return (False, msg)
            return (True, None)
        except Exception as exc:
            msg = f"orca notify failed for op {op_id}: {exc}"
            logger.warning(msg)
            return (False, msg)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
