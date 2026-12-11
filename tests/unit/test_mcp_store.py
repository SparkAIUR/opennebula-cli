"""Unit tests for the SQLite WAL MCP state store."""

from __future__ import annotations

import os
import stat
import threading
import time
from pathlib import Path

import pytest

from opennebula_cli.mcp.store import (
    LeaseConflictError,
    McpStateStore,
    canonical_hash,
    redact_secrets,
)


def test_wal_mode_and_file_permissions(tmp_path: Path) -> None:
    store = McpStateStore(tmp_path / "state" / "state.db")
    store.init()

    assert store.db_path.exists()
    assert stat.S_IMODE(store.db_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.db_path.parent.stat().st_mode) == 0o700

    with store._connect() as conn:
        mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
    assert str(mode).lower() == "wal"


def test_lease_lifecycle_conflict_ttl_and_concurrency(tmp_path: Path) -> None:
    store = McpStateStore(tmp_path / "state.db")
    store.init()

    lease = store.acquire_lease(
        resource_key="vm:574",
        owner="agent-a",
        reason="maintenance",
        ttl_seconds=60.0,
    )
    assert lease.resource_key == "vm:574"
    assert store.active_lease_count() == 1

    with pytest.raises(LeaseConflictError) as exc_info:
        store.acquire_lease(
            resource_key="vm:574",
            owner="agent-b",
            reason="resize",
            ttl_seconds=60.0,
        )
    detail = exc_info.value.error_detail()
    assert detail["owner"] == "agent-a"
    assert detail["reason"] == "maintenance"
    assert detail["lease_id"] == lease.lease_id

    renewed = store.renew_lease(lease.lease_id, ttl_seconds=120.0)
    assert renewed.expires_at >= lease.expires_at

    # Cannot release as another owner
    with pytest.raises(LeaseConflictError):
        store.release_lease(lease.lease_id, owner="agent-b")

    released = store.release_lease(lease.lease_id, owner="agent-a")
    assert released.released_at is not None
    assert store.active_lease_count() == 0

    # Expired TTL gets reaped automatically on next acquire
    short = store.acquire_lease(
        resource_key="vm:574",
        owner="agent-a",
        reason="short",
        ttl_seconds=0.05,
        now=1000.0,
    )
    next_lease = store.acquire_lease(
        resource_key="vm:574",
        owner="agent-b",
        reason="after-expiry",
        ttl_seconds=60.0,
        now=1001.0,
    )
    assert next_lease.lease_id != short.lease_id
    store.release_lease(next_lease.lease_id)

    # Concurrent threads racing to acquire the same resource_key: exactly 1 succeeds
    winners: list[str] = []
    conflicts: list[str] = []
    barrier = threading.Barrier(6)

    def _worker(idx: int) -> None:
        barrier.wait()
        try:
            rec = store.acquire_lease(
                resource_key="host:9",
                owner=f"worker-{idx}",
                reason="race",
                ttl_seconds=30.0,
            )
            winners.append(rec.owner)
        except LeaseConflictError:
            conflicts.append(f"worker-{idx}")

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5.0)

    assert len(winners) == 1
    assert len(conflicts) == 5


def test_snapshots_and_audit_redaction(tmp_path: Path) -> None:
    store = McpStateStore(tmp_path / "state.db", backups_dir=tmp_path / "backups")
    payload = {"ID": 574, "TEMPLATE": {"FEATURES": {"GUEST_AGENT": "no"}}}
    snap = store.create_snapshot(
        resource_type="vm",
        resource_id=574,
        action="updateconf",
        payload=payload,
    )
    snap_path = Path(snap.file_path)
    assert snap_path.exists()
    assert stat.S_IMODE(snap_path.stat().st_mode) == 0o600
    assert snap.content_hash == canonical_hash(payload)

    loaded = store.get_snapshot(snap.snapshot_id)
    assert loaded["payload"] == payload
    assert len(store.list_snapshots(resource_type="vm", resource_id=574)) == 1

    secret_text = (
        "Authorization: Bearer super_secret_token_123 "
        "Authorization: Basic dXNlcjpzZWNyZXQ= "
        "auth=literal:oneadmin:MyPassWord! "
        "https://admin:topsecret@one.example.com/RPC2 "
        "password=dont_leak_me "
        'password="quoted_pw" '
        "'token': 'quoted_tok' "
        '{"api_key": "json_secret_val"}'
    )
    scrubbed = redact_secrets(secret_text)
    assert "super_secret_token_123" not in scrubbed
    assert "dXNlcjpzZWNyZXQ=" not in scrubbed
    assert "MyPassWord!" not in scrubbed
    assert "topsecret" not in scrubbed
    assert "dont_leak_me" not in scrubbed
    assert "quoted_pw" not in scrubbed
    assert "quoted_tok" not in scrubbed
    assert "json_secret_val" not in scrubbed

    store.record_audit(
        session_id="sess-1",
        context="prod",
        profile="default",
        tool="vm_updateconf",
        resource="vm:574 password=res_secret",
        action="updateconf token=act_secret",
        status="succeeded",
        summary=secret_text,
    )
    logs = store.list_audit(limit=10)
    assert len(logs) == 1
    assert "super_secret_token_123" not in logs[0]["summary"]
    assert "dXNlcjpzZWNyZXQ=" not in logs[0]["summary"]
    assert "MyPassWord!" not in logs[0]["summary"]
    assert "topsecret" not in logs[0]["summary"]
    assert "dont_leak_me" not in logs[0]["summary"]
    assert "quoted_pw" not in logs[0]["summary"]
    assert "quoted_tok" not in logs[0]["summary"]
    assert "json_secret_val" not in logs[0]["summary"]
    assert "res_secret" not in logs[0]["resource"]
    assert "act_secret" not in logs[0]["action"]
    assert os.path.exists(store.db_path)

    for sibling in (Path(f"{store.db_path}-wal"), Path(f"{store.db_path}-shm")):
        if sibling.exists():
            assert stat.S_IMODE(sibling.stat().st_mode) == 0o600

    op = store.create_op(
        kind="vm_lifecycle",
        resource_type="vm",
        resource_id=574,
        action="poweroff",
        status="running",
    )
    done_op, first = store.transition_op(op.op_id, status="succeeded", completed_at=time.time())
    assert first is True
    assert done_op.status == "succeeded"
    again_op, second = store.transition_op(op.op_id, status="failed", error="late")
    assert second is False
    assert again_op.status == "succeeded"
    time.sleep(0.01)
