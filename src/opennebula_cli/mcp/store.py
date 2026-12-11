"""Thread-safe SQLite WAL state store for leases, async ops, snapshots, and audit logs."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from opennebula_cli.mcp.config import ensure_private_dir
from opennebula_cli.sdk.exceptions import OpenNebulaError

OpStatus = Literal["pending", "running", "succeeded", "failed", "timed_out"]

_BEARER_RE = re.compile(r"((?:Bearer|Basic)\s+)[A-Za-z0-9._\-+/=]+", re.IGNORECASE)
_LITERAL_AUTH_RE = re.compile(r"(literal:)([^:\s]+):([^\s,;\"']+)", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r'(["\']?(?:password|passwd|token|secret|auth|api_key|apikey)["\']?\s*[=:]\s*["\']?)([^\s,;\"\'\}]+)',
    re.IGNORECASE,
)
_URL_CREDS_RE = re.compile(r"(https?://)([^:@/\s]+):([^@/\s]+)@", re.IGNORECASE)


def redact_secrets(text: str) -> str:
    """Scrub passwords, bearer tokens, and inline auth credentials from audit strings."""

    redacted = _BEARER_RE.sub(r"\1<REDACTED>", text)
    redacted = _LITERAL_AUTH_RE.sub(r"\1\2:<REDACTED>", redacted)
    redacted = _KV_SECRET_RE.sub(r"\1<REDACTED>", redacted)
    redacted = _URL_CREDS_RE.sub(r"\1\2:<REDACTED>@", redacted)
    return redacted


def canonical_hash(payload: object) -> str:
    """Return deterministic SHA-256 hex digest for a JSON-serializable object."""

    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _utc_iso(ts: float | None = None) -> str:
    stamp = time.time() if ts is None else ts
    return datetime.fromtimestamp(stamp, tz=UTC).isoformat()


class LeaseConflictError(OpenNebulaError):
    """Raised when an exclusive resource lease is already held."""

    error_type = "lease_conflict"

    def __init__(
        self,
        message: str,
        *,
        resource_key: str,
        lease_id: str,
        owner: str,
        reason: str,
        expires_at: float,
    ) -> None:
        super().__init__(message)
        self.resource_key = resource_key
        self.lease_id = lease_id
        self.owner = owner
        self.reason = reason
        self.expires_at = expires_at

    def error_detail(self) -> dict[str, Any]:
        detail = super().error_detail()
        detail.update(
            {
                "resource_key": self.resource_key,
                "lease_id": self.lease_id,
                "owner": self.owner,
                "reason": self.reason,
                "expires_at": self.expires_at,
                "expires_at_iso": _utc_iso(self.expires_at),
            }
        )
        return detail


class LeaseRecord(BaseModel):
    """Persisted resource lease metadata."""

    model_config = ConfigDict(frozen=True)

    lease_id: str
    resource_key: str
    owner: str
    reason: str
    ttl_seconds: float
    created_at: float
    expires_at: float
    released_at: float | None = None
    op_id: str | None = None


class OpRecord(BaseModel):
    """Persisted async lifecycle operation record."""

    model_config = ConfigDict(frozen=True)

    op_id: str
    kind: str
    resource_type: str
    resource_id: int
    target_host_id: int | None = None
    action: str
    status: OpStatus
    last_state: str | None = None
    last_lcm_state: str | None = None
    error: str | None = None
    lease_id: str | None = None
    notify_json: str | None = None
    session_json: str | None = None
    result_json: str | None = None
    timeout_seconds: float = 300.0
    created_at: float
    updated_at: float
    completed_at: float | None = None


class SnapshotRecord(BaseModel):
    """Persisted pre-mutation snapshot record."""

    model_config = ConfigDict(frozen=True)

    snapshot_id: str
    resource_type: str
    resource_id: int
    action: str
    file_path: str
    content_hash: str
    created_at: float


class McpStateStore:
    """Thread-safe SQLite WAL state store with 0600 database and backup files."""

    def __init__(self, db_path: Path, backups_dir: Path | None = None) -> None:
        self.db_path = db_path
        self.backups_dir = backups_dir or (db_path.parent / "backups")
        self._lock = threading.RLock()
        self._initialized = False

    def _chmod_db_files(self) -> None:
        for path in (
            self.db_path,
            Path(f"{self.db_path}-wal"),
            Path(f"{self.db_path}-shm"),
        ):
            if path.exists():
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass

    def _connect(self) -> sqlite3.Connection:
        ensure_private_dir(self.db_path.parent)
        ensure_private_dir(self.backups_dir)
        conn = sqlite3.connect(
            self.db_path,
            timeout=30.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        self._chmod_db_files()
        return conn

    @contextmanager
    def _tx(self, *, write: bool = True) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self.init()
            conn = self._connect()
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if write:
                    conn.execute("COMMIT")
                    self._chmod_db_files()
            except BaseException:
                if write:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                raise
            finally:
                conn.close()

    def init(self) -> None:
        """Create schema and ensure WAL mode + 0600 permissions."""

        with self._lock:
            if self._initialized and self.db_path.exists():
                return
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS leases (
                        lease_id TEXT PRIMARY KEY,
                        resource_key TEXT NOT NULL,
                        owner TEXT NOT NULL,
                        reason TEXT NOT NULL DEFAULT '',
                        ttl_seconds REAL NOT NULL,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL,
                        released_at REAL,
                        op_id TEXT
                    );
                    CREATE INDEX IF NOT EXISTS idx_leases_resource_active
                        ON leases(resource_key, released_at, expires_at);
                    CREATE UNIQUE INDEX IF NOT EXISTS idx_leases_active_unique
                        ON leases(resource_key) WHERE released_at IS NULL;

                    CREATE TABLE IF NOT EXISTS ops (
                        op_id TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        resource_type TEXT NOT NULL,
                        resource_id INTEGER NOT NULL,
                        target_host_id INTEGER,
                        action TEXT NOT NULL,
                        status TEXT NOT NULL,
                        last_state TEXT,
                        last_lcm_state TEXT,
                        error TEXT,
                        lease_id TEXT,
                        notify_json TEXT,
                        session_json TEXT,
                        result_json TEXT,
                        timeout_seconds REAL NOT NULL DEFAULT 300.0,
                        created_at REAL NOT NULL,
                        updated_at REAL NOT NULL,
                        completed_at REAL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ops_status
                        ON ops(status, created_at);

                    CREATE TABLE IF NOT EXISTS snapshots (
                        snapshot_id TEXT PRIMARY KEY,
                        resource_type TEXT NOT NULL,
                        resource_id INTEGER NOT NULL,
                        action TEXT NOT NULL,
                        file_path TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        created_at REAL NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_snapshots_resource
                        ON snapshots(resource_type, resource_id, created_at);

                    CREATE TABLE IF NOT EXISTS audit_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        timestamp TEXT NOT NULL,
                        session_id TEXT,
                        context TEXT,
                        profile TEXT,
                        tool TEXT NOT NULL,
                        resource TEXT,
                        action TEXT,
                        status TEXT NOT NULL,
                        summary TEXT NOT NULL
                    );
                    """
                )
                self._chmod_db_files()
                self._initialized = True
            finally:
                conn.close()

    @staticmethod
    def _row_to_lease(row: sqlite3.Row) -> LeaseRecord:
        return LeaseRecord(
            lease_id=str(row["lease_id"]),
            resource_key=str(row["resource_key"]),
            owner=str(row["owner"]),
            reason=str(row["reason"]),
            ttl_seconds=float(row["ttl_seconds"]),
            created_at=float(row["created_at"]),
            expires_at=float(row["expires_at"]),
            released_at=float(row["released_at"]) if row["released_at"] is not None else None,
            op_id=str(row["op_id"]) if row["op_id"] is not None else None,
        )

    @staticmethod
    def _row_to_op(row: sqlite3.Row) -> OpRecord:
        status_raw = str(row["status"])
        status: OpStatus = (
            status_raw  # type: ignore[assignment]
            if status_raw in {"pending", "running", "succeeded", "failed", "timed_out"}
            else "failed"
        )
        return OpRecord(
            op_id=str(row["op_id"]),
            kind=str(row["kind"]),
            resource_type=str(row["resource_type"]),
            resource_id=int(row["resource_id"]),
            target_host_id=(
                int(row["target_host_id"]) if row["target_host_id"] is not None else None
            ),
            action=str(row["action"]),
            status=status,
            last_state=str(row["last_state"]) if row["last_state"] is not None else None,
            last_lcm_state=(
                str(row["last_lcm_state"]) if row["last_lcm_state"] is not None else None
            ),
            error=str(row["error"]) if row["error"] is not None else None,
            lease_id=str(row["lease_id"]) if row["lease_id"] is not None else None,
            notify_json=str(row["notify_json"]) if row["notify_json"] is not None else None,
            session_json=str(row["session_json"]) if row["session_json"] is not None else None,
            result_json=str(row["result_json"]) if row["result_json"] is not None else None,
            timeout_seconds=float(row["timeout_seconds"]),
            created_at=float(row["created_at"]),
            updated_at=float(row["updated_at"]),
            completed_at=float(row["completed_at"]) if row["completed_at"] is not None else None,
        )

    @staticmethod
    def _row_to_snapshot(row: sqlite3.Row) -> SnapshotRecord:
        return SnapshotRecord(
            snapshot_id=str(row["snapshot_id"]),
            resource_type=str(row["resource_type"]),
            resource_id=int(row["resource_id"]),
            action=str(row["action"]),
            file_path=str(row["file_path"]),
            content_hash=str(row["content_hash"]),
            created_at=float(row["created_at"]),
        )

    def _reap_expired(self, conn: sqlite3.Connection, now: float) -> int:
        cursor = conn.execute(
            """
            UPDATE leases
               SET released_at = expires_at
             WHERE released_at IS NULL
               AND expires_at <= ?
            """,
            (now,),
        )
        return int(cursor.rowcount)

    def reap_expired_leases(self, *, now: float | None = None) -> int:
        """Mark expired active leases as released."""

        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            return self._reap_expired(conn, ts)

    def acquire_lease(
        self,
        *,
        resource_key: str,
        owner: str,
        reason: str = "",
        ttl_seconds: float = 300.0,
        op_id: str | None = None,
        now: float | None = None,
    ) -> LeaseRecord:
        """Atomically acquire an exclusive lease for `resource_key`."""

        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be greater than zero.")
        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            self._reap_expired(conn, ts)
            existing = conn.execute(
                """
                SELECT * FROM leases
                 WHERE resource_key = ?
                   AND released_at IS NULL
                   AND expires_at > ?
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (resource_key, ts),
            ).fetchone()
            if existing is not None:
                record = self._row_to_lease(existing)
                raise LeaseConflictError(
                    (
                        f"Resource '{resource_key}' is currently leased by '{record.owner}' "
                        f"(lease_id={record.lease_id}, reason={record.reason!r}, "
                        f"expires_at={_utc_iso(record.expires_at)})."
                    ),
                    resource_key=resource_key,
                    lease_id=record.lease_id,
                    owner=record.owner,
                    reason=record.reason,
                    expires_at=record.expires_at,
                )
            lease_id = f"lease_{uuid.uuid4().hex[:16]}"
            expires_at = ts + float(ttl_seconds)
            conn.execute(
                """
                INSERT INTO leases (
                    lease_id, resource_key, owner, reason, ttl_seconds,
                    created_at, expires_at, released_at, op_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (lease_id, resource_key, owner, reason, float(ttl_seconds), ts, expires_at, op_id),
            )
            row = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_lease(row)

    def renew_lease(
        self,
        lease_id: str,
        *,
        ttl_seconds: float | None = None,
        now: float | None = None,
    ) -> LeaseRecord:
        """Extend an active lease's expiration timestamp."""

        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            self._reap_expired(conn, ts)
            row = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Lease '{lease_id}' was not found.")
            record = self._row_to_lease(row)
            if record.released_at is not None or record.expires_at <= ts:
                raise ValueError(f"Lease '{lease_id}' is no longer active.")
            new_ttl = float(ttl_seconds) if ttl_seconds is not None else record.ttl_seconds
            if new_ttl <= 0:
                raise ValueError("ttl_seconds must be greater than zero.")
            new_expiry = ts + new_ttl
            conn.execute(
                "UPDATE leases SET ttl_seconds = ?, expires_at = ? WHERE lease_id = ?",
                (new_ttl, new_expiry, lease_id),
            )
            updated = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_lease(updated)

    def release_lease(
        self,
        lease_id: str,
        *,
        owner: str | None = None,
        now: float | None = None,
    ) -> LeaseRecord:
        """Release an active lease (idempotent if already released)."""

        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            row = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Lease '{lease_id}' was not found.")
            record = self._row_to_lease(row)
            if owner is not None and record.owner != owner:
                raise LeaseConflictError(
                    (
                        f"Cannot release lease '{lease_id}' owned by '{record.owner}' "
                        f"as '{owner}'."
                    ),
                    resource_key=record.resource_key,
                    lease_id=record.lease_id,
                    owner=record.owner,
                    reason=record.reason,
                    expires_at=record.expires_at,
                )
            if record.released_at is None:
                conn.execute(
                    "UPDATE leases SET released_at = ? WHERE lease_id = ?",
                    (ts, lease_id),
                )
            updated = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            assert updated is not None
            return self._row_to_lease(updated)

    def validate_lease(
        self,
        lease_id: str,
        *,
        resource_key: str,
        now: float | None = None,
    ) -> LeaseRecord:
        """Verify that `lease_id` is active and matches `resource_key`."""

        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            self._reap_expired(conn, ts)
            row = conn.execute(
                "SELECT * FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Lease '{lease_id}' was not found.")
            record = self._row_to_lease(row)
            if record.resource_key != resource_key:
                raise ValueError(
                    f"Lease '{lease_id}' is for '{record.resource_key}', not '{resource_key}'."
                )
            if record.released_at is not None or record.expires_at <= ts:
                raise ValueError(f"Lease '{lease_id}' is expired or released.")
            return record

    def attach_op_to_lease(self, lease_id: str, op_id: str) -> None:
        with self._tx(write=True) as conn:
            conn.execute(
                "UPDATE leases SET op_id = ? WHERE lease_id = ?",
                (op_id, lease_id),
            )

    def get_active_lease_for_resource(
        self, resource_key: str, *, now: float | None = None
    ) -> LeaseRecord | None:
        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            self._reap_expired(conn, ts)
            row = conn.execute(
                """
                SELECT * FROM leases
                 WHERE resource_key = ?
                   AND released_at IS NULL
                   AND expires_at > ?
                 ORDER BY created_at DESC
                 LIMIT 1
                """,
                (resource_key, ts),
            ).fetchone()
            return self._row_to_lease(row) if row is not None else None

    def list_leases(
        self,
        *,
        include_inactive: bool = False,
        resource_key: str | None = None,
        now: float | None = None,
    ) -> list[LeaseRecord]:
        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            self._reap_expired(conn, ts)
            clauses: list[str] = []
            params: list[object] = []
            if not include_inactive:
                clauses.append("released_at IS NULL AND expires_at > ?")
                params.append(ts)
            if resource_key is not None:
                clauses.append("resource_key = ?")
                params.append(resource_key)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            rows = conn.execute(
                f"SELECT * FROM leases {where} ORDER BY created_at DESC",
                tuple(params),
            ).fetchall()
            return [self._row_to_lease(row) for row in rows]

    def active_lease_count(self, *, now: float | None = None) -> int:
        ts = time.time() if now is None else now
        with self._tx(write=True) as conn:
            self._reap_expired(conn, ts)
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM leases WHERE released_at IS NULL AND expires_at > ?",
                (ts,),
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def create_op(
        self,
        *,
        kind: str,
        resource_type: str,
        resource_id: int,
        action: str,
        target_host_id: int | None = None,
        status: OpStatus = "running",
        lease_id: str | None = None,
        notify_json: str | None = None,
        session_json: str | None = None,
        timeout_seconds: float = 300.0,
        last_state: str | None = None,
        last_lcm_state: str | None = None,
        op_id: str | None = None,
    ) -> OpRecord:
        """Create an async operation record."""

        now = time.time()
        resolved_id = op_id or f"op_{uuid.uuid4().hex[:16]}"
        with self._tx(write=True) as conn:
            conn.execute(
                """
                INSERT INTO ops (
                    op_id, kind, resource_type, resource_id, target_host_id, action,
                    status, last_state, last_lcm_state, error, lease_id,
                    notify_json, session_json, result_json, timeout_seconds,
                    created_at, updated_at, completed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, NULL, ?, ?, ?, NULL)
                """,
                (
                    resolved_id,
                    kind,
                    resource_type,
                    resource_id,
                    target_host_id,
                    action,
                    status,
                    last_state,
                    last_lcm_state,
                    lease_id,
                    notify_json,
                    session_json,
                    float(timeout_seconds),
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM ops WHERE op_id = ?", (resolved_id,)).fetchone()
            assert row is not None
            return self._row_to_op(row)

    def get_op(self, op_id: str) -> OpRecord | None:
        with self._tx(write=False) as conn:
            row = conn.execute("SELECT * FROM ops WHERE op_id = ?", (op_id,)).fetchone()
            return self._row_to_op(row) if row is not None else None

    def list_ops(
        self, *, status: str | None = None, limit: int = 50
    ) -> list[OpRecord]:
        with self._tx(write=False) as conn:
            if status is not None:
                rows = conn.execute(
                    "SELECT * FROM ops WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, max(1, limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM ops ORDER BY created_at DESC LIMIT ?",
                    (max(1, limit),),
                ).fetchall()
            return [self._row_to_op(row) for row in rows]

    def list_active_ops(self) -> list[OpRecord]:
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM ops WHERE status IN ('pending', 'running') ORDER BY created_at ASC"
            ).fetchall()
            return [self._row_to_op(row) for row in rows]

    def active_op_count(self) -> int:
        with self._tx(write=False) as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM ops WHERE status IN ('pending', 'running')"
            ).fetchone()
            return int(row["cnt"]) if row is not None else 0

    def update_op(
        self,
        op_id: str,
        *,
        status: OpStatus | None = None,
        last_state: str | None = None,
        last_lcm_state: str | None = None,
        error: str | None = None,
        result_json: str | None = None,
        completed_at: float | None = None,
    ) -> OpRecord:
        """Update fields on an existing op record."""

        now = time.time()
        with self._tx(write=True) as conn:
            sets: list[str] = ["updated_at = ?"]
            params: list[object] = [now]
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if last_state is not None:
                sets.append("last_state = ?")
                params.append(last_state)
            if last_lcm_state is not None:
                sets.append("last_lcm_state = ?")
                params.append(last_lcm_state)
            if error is not None:
                sets.append("error = ?")
                params.append(redact_secrets(error))
            if result_json is not None:
                sets.append("result_json = ?")
                params.append(result_json)
            if completed_at is not None:
                sets.append("completed_at = ?")
                params.append(completed_at)
            params.append(op_id)
            conn.execute(f"UPDATE ops SET {', '.join(sets)} WHERE op_id = ?", tuple(params))
            row = conn.execute("SELECT * FROM ops WHERE op_id = ?", (op_id,)).fetchone()
            if row is None:
                raise KeyError(f"Operation '{op_id}' was not found.")
            return self._row_to_op(row)

    def transition_op(
        self,
        op_id: str,
        *,
        status: OpStatus | None = None,
        last_state: str | None = None,
        last_lcm_state: str | None = None,
        error: str | None = None,
        result_json: str | None = None,
        completed_at: float | None = None,
    ) -> tuple[OpRecord, bool]:
        """Atomically update an op only if it is still active (`pending` or `running`)."""

        now = time.time()
        with self._tx(write=True) as conn:
            sets: list[str] = ["updated_at = ?"]
            params: list[object] = [now]
            if status is not None:
                sets.append("status = ?")
                params.append(status)
            if last_state is not None:
                sets.append("last_state = ?")
                params.append(last_state)
            if last_lcm_state is not None:
                sets.append("last_lcm_state = ?")
                params.append(last_lcm_state)
            if error is not None:
                sets.append("error = ?")
                params.append(redact_secrets(error))
            if result_json is not None:
                sets.append("result_json = ?")
                params.append(result_json)
            if completed_at is not None:
                sets.append("completed_at = ?")
                params.append(completed_at)
            params.append(op_id)
            cursor = conn.execute(
                f"UPDATE ops SET {', '.join(sets)} "
                "WHERE op_id = ? AND status IN ('pending', 'running')",
                tuple(params),
            )
            transitioned = cursor.rowcount > 0
            row = conn.execute("SELECT * FROM ops WHERE op_id = ?", (op_id,)).fetchone()
            if row is None:
                raise KeyError(f"Operation '{op_id}' was not found.")
            return self._row_to_op(row), transitioned

    def create_snapshot(
        self,
        *,
        resource_type: str,
        resource_id: int,
        action: str,
        payload: object,
    ) -> SnapshotRecord:
        """Write an immutable pre-mutation backup file at 0600 and index it in SQLite."""

        now = time.time()
        snapshot_id = f"snap_{uuid.uuid4().hex[:16]}"
        serialized = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
        digest = canonical_hash(payload)
        ensure_private_dir(self.backups_dir)
        target = self.backups_dir / f"{resource_type}-{resource_id}-{snapshot_id}.json"
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{snapshot_id}-", suffix=".tmp", dir=str(self.backups_dir)
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, target)
        except BaseException:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        with self._tx(write=True) as conn:
            conn.execute(
                """
                INSERT INTO snapshots (
                    snapshot_id, resource_type, resource_id, action,
                    file_path, content_hash, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (snapshot_id, resource_type, resource_id, action, str(target), digest, now),
            )
            row = conn.execute(
                "SELECT * FROM snapshots WHERE snapshot_id = ?", (snapshot_id,)
            ).fetchone()
            assert row is not None
            return self._row_to_snapshot(row)

    def list_snapshots(
        self,
        *,
        resource_type: str | None = None,
        resource_id: int | None = None,
        limit: int = 50,
    ) -> list[SnapshotRecord]:
        with self._tx(write=False) as conn:
            clauses: list[str] = []
            params: list[object] = []
            if resource_type is not None:
                clauses.append("resource_type = ?")
                params.append(resource_type)
            if resource_id is not None:
                clauses.append("resource_id = ?")
                params.append(resource_id)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            params.append(max(1, limit))
            rows = conn.execute(
                f"SELECT * FROM snapshots {where} ORDER BY created_at DESC LIMIT ?",
                tuple(params),
            ).fetchall()
            return [self._row_to_snapshot(row) for row in rows]

    def get_snapshot(self, snapshot_id: str) -> dict[str, Any]:
        with self._tx(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM snapshots WHERE snapshot_id = ?", (snapshot_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Snapshot '{snapshot_id}' was not found.")
            record = self._row_to_snapshot(row)
        payload = json.loads(Path(record.file_path).read_text(encoding="utf-8"))
        return {
            **record.model_dump(mode="json"),
            "payload": payload,
        }

    def record_audit(
        self,
        *,
        session_id: str | None,
        context: str | None,
        profile: str | None,
        tool: str,
        resource: str | None,
        action: str | None,
        status: str,
        summary: str,
    ) -> None:
        """Append a redacted operation entry to the audit log."""

        with self._tx(write=True) as conn:
            conn.execute(
                """
                INSERT INTO audit_log (
                    timestamp, session_id, context, profile, tool,
                    resource, action, status, summary
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    _utc_iso(),
                    redact_secrets(session_id) if session_id else None,
                    redact_secrets(context) if context else None,
                    redact_secrets(profile) if profile else None,
                    tool,
                    redact_secrets(resource) if resource else None,
                    redact_secrets(action) if action else None,
                    status,
                    redact_secrets(summary),
                ),
            )

    def list_audit(self, *, limit: int = 100) -> list[dict[str, Any]]:
        with self._tx(write=False) as conn:
            rows = conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?",
                (max(1, limit),),
            ).fetchall()
            return [dict(row) for row in rows]
