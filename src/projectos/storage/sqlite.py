"""SQLite runtime store: runs, checkpoints, transitions, invocations, decisions, audit, events.

Durable project knowledge never lives here; this is operational state only.
All writes are short transactions; WAL mode + busy timeout allow the daemon and CLI
processes to share the file safely, while run *execution* is serialized via leases.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from projectos.exceptions import ConflictError, NotFoundError
from projectos.models.decision import DecisionRequest, DecisionStatus
from projectos.models.event import Event
from projectos.models.run import Checkpoint, RunStatus

SCHEMA_VERSION = 1

MIGRATIONS: dict[int, str] = {
    1: """
    CREATE TABLE IF NOT EXISTS counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS runs (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        task_id TEXT,
        workflow TEXT NOT NULL,
        objective TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        checkpoint TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        started_at TEXT,
        finished_at TEXT,
        lease_owner TEXT,
        lease_expires TEXT,
        pause_requested INTEGER NOT NULL DEFAULT 0,
        cancel_requested INTEGER NOT NULL DEFAULT 0,
        error TEXT,
        origin TEXT NOT NULL DEFAULT 'cli',
        idempotency_key TEXT UNIQUE
    );
    CREATE INDEX IF NOT EXISTS runs_status ON runs(status);
    CREATE TABLE IF NOT EXISTS transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL REFERENCES runs(id),
        from_state TEXT NOT NULL,
        outcome TEXT NOT NULL,
        to_state TEXT NOT NULL,
        at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS invocations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT,
        project TEXT NOT NULL,
        state TEXT,
        role TEXT NOT NULL,
        provider TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT,
        status TEXT,
        exit_code INTEGER,
        session_id TEXT,
        cost_usd REAL,
        usage TEXT,
        context_manifest TEXT,
        stdout_path TEXT,
        stderr_path TEXT,
        error TEXT
    );
    CREATE TABLE IF NOT EXISTS decisions (
        id TEXT PRIMARY KEY,
        project TEXT NOT NULL,
        run_id TEXT,
        status TEXT NOT NULL,
        version INTEGER NOT NULL,
        payload TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT
    );
    CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        actor TEXT NOT NULL,
        channel TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT,
        allowed INTEGER NOT NULL,
        detail TEXT
    );
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        type TEXT NOT NULL,
        project TEXT,
        run_id TEXT,
        payload TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        channel TEXT NOT NULL,
        status TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        delivered_at TEXT,
        last_error TEXT,
        UNIQUE(event_id, channel)
    );
    CREATE TABLE IF NOT EXISTS processed_updates (
        source TEXT NOT NULL,
        update_key TEXT NOT NULL,
        at TEXT NOT NULL,
        PRIMARY KEY(source, update_key)
    );
    CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    """,
}


def now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        new = not path.exists()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            path, timeout=30, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        if new:
            os.chmod(path, 0o600)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    # ------------------------------------------------------------ infra
    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _migrate(self) -> None:
        current = self._conn.execute("PRAGMA user_version").fetchone()[0]
        for version in sorted(MIGRATIONS):
            if version > current:
                with self.tx() as c:
                    for stmt in MIGRATIONS[version].split(";"):
                        if stmt.strip():
                            c.execute(stmt)
                    c.execute(f"PRAGMA user_version={version}")

    def schema_version(self) -> int:
        return int(self._conn.execute("PRAGMA user_version").fetchone()[0])

    def next_id(self, name: str, prefix: str, width: int = 4) -> str:
        with self.tx() as c:
            row = c.execute("SELECT value FROM counters WHERE name=?", (name,)).fetchone()
            value = (row["value"] if row else 0) + 1
            c.execute(
                "INSERT INTO counters(name, value) VALUES(?, ?) "
                "ON CONFLICT(name) DO UPDATE SET value=excluded.value",
                (name, value),
            )
        return f"{prefix}-{value:0{width}d}"

    # ------------------------------------------------------------ runs
    def create_run(
        self,
        *,
        project: str,
        workflow: str,
        objective: str,
        task_id: str | None,
        checkpoint: Checkpoint,
        origin: str = "cli",
        idempotency_key: str | None = None,
    ) -> str:
        if idempotency_key:
            row = self._conn.execute(
                "SELECT id FROM runs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if row:
                return str(row["id"])
        run_id = self.next_id("run", "RUN")
        ts = iso(now())
        try:
            with self.tx() as c:
                c.execute(
                    "INSERT INTO runs(id, project, task_id, workflow, objective, status,"
                    " checkpoint,"
                    " created_at, updated_at, origin, idempotency_key)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        run_id,
                        project,
                        task_id,
                        workflow,
                        objective,
                        RunStatus.QUEUED.value,
                        checkpoint.model_dump_json(),
                        ts,
                        ts,
                        origin,
                        idempotency_key,
                    ),
                )
        except sqlite3.IntegrityError as exc:  # idempotency race
            row = self._conn.execute(
                "SELECT id FROM runs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if row:
                return str(row["id"])
            raise ConflictError(str(exc)) from exc
        return run_id

    def run_by_key(self, key: str) -> str | None:
        row = self._conn.execute("SELECT id FROM runs WHERE idempotency_key=?", (key,)).fetchone()
        return str(row["id"]) if row else None

    def get_run(self, run_id: str) -> dict[str, Any]:
        row = self._conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if not row:
            raise NotFoundError(f"run {run_id} not found")
        return dict(row)

    def run_checkpoint(self, run_id: str) -> Checkpoint:
        return Checkpoint.model_validate_json(self.get_run(run_id)["checkpoint"])

    def list_runs(
        self, *, project: str | None = None, statuses: list[str] | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM runs WHERE 1=1"
        args: list[Any] = []
        if project:
            q += " AND project=?"
            args.append(project)
        if statuses:
            q += f" AND status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        q += " ORDER BY created_at DESC, id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._conn.execute(q, args).fetchall()]

    def update_run(
        self,
        run_id: str,
        *,
        status: RunStatus | None = None,
        checkpoint: Checkpoint | None = None,
        error: str | None = None,
        expected_status: list[RunStatus] | None = None,
        task_id: str | None = None,
        **flags: Any,
    ) -> None:
        sets = ["updated_at=?"]
        args: list[Any] = [iso(now())]
        if status is not None:
            sets.append("status=?")
            args.append(status.value)
            if status == RunStatus.RUNNING:
                sets.append("started_at=COALESCE(started_at, ?)")
                args.append(iso(now()))
            if status in (
                RunStatus.COMPLETED,
                RunStatus.FAILED,
                RunStatus.CANCELLED,
                RunStatus.BLOCKED,
            ):
                sets.append("finished_at=?")
                args.append(iso(now()))
        if checkpoint is not None:
            sets.append("checkpoint=?")
            args.append(checkpoint.model_dump_json())
        if error is not None:
            sets.append("error=?")
            args.append(error)
        if task_id is not None:
            sets.append("task_id=?")
            args.append(task_id)
        for k, v in flags.items():
            if k not in ("pause_requested", "cancel_requested"):
                raise ValueError(k)
            sets.append(f"{k}=?")
            args.append(int(v))
        q = f"UPDATE runs SET {', '.join(sets)} WHERE id=?"  # noqa: S608 - fixed column names
        args.append(run_id)
        if expected_status:
            q += f" AND status IN ({','.join('?' * len(expected_status))})"
            args.extend(s.value for s in expected_status)
        with self.tx() as c:
            cur = c.execute(q, args)
            if cur.rowcount == 0:
                row = c.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()
                if not row:
                    raise NotFoundError(f"run {run_id} not found")
                raise ConflictError(f"run {run_id} is {row['status']}; cannot apply update")

    def acquire_lease(self, run_id: str, owner: str, ttl: int = 120) -> bool:
        ts = now()
        with self.tx() as c:
            cur = c.execute(
                "UPDATE runs SET lease_owner=?, lease_expires=? WHERE id=? AND "
                "(lease_owner IS NULL OR lease_owner=? OR lease_expires < ?)",
                (owner, iso(ts + timedelta(seconds=ttl)), run_id, owner, iso(ts)),
            )
            return cur.rowcount == 1

    def renew_lease(self, run_id: str, owner: str, ttl: int = 120) -> bool:
        with self.tx() as c:
            cur = c.execute(
                "UPDATE runs SET lease_expires=? WHERE id=? AND lease_owner=?",
                (iso(now() + timedelta(seconds=ttl)), run_id, owner),
            )
            return cur.rowcount == 1

    def release_lease(self, run_id: str, owner: str) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE runs SET lease_owner=NULL, lease_expires=NULL WHERE id=? AND lease_owner=?",
                (run_id, owner),
            )

    def add_transition(self, run_id: str, src: str, outcome: str, dst: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO transitions(run_id, from_state, outcome, to_state, at) "
                "VALUES(?,?,?,?,?)",
                (run_id, src, outcome, dst, iso(now())),
            )

    def transitions(self, run_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM transitions WHERE run_id=? ORDER BY id", (run_id,)
            ).fetchall()
        ]

    # ------------------------------------------------------------ invocations
    def start_invocation(
        self,
        *,
        run_id: str | None,
        project: str,
        state: str | None,
        role: str,
        provider: str,
        context_manifest: list[dict[str, Any]],
        stdout_path: str,
        stderr_path: str,
    ) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO invocations(run_id, project, state, role, provider, started_at,"
                " context_manifest, stdout_path, stderr_path) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    project,
                    state,
                    role,
                    provider,
                    iso(now()),
                    json.dumps(context_manifest),
                    stdout_path,
                    stderr_path,
                ),
            )
            return int(cur.lastrowid or 0)

    def finish_invocation(
        self,
        inv_id: int,
        *,
        status: str,
        exit_code: int | None,
        session_id: str | None,
        cost_usd: float | None,
        usage: dict[str, Any] | None,
        error: str | None,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE invocations SET finished_at=?, status=?, exit_code=?, session_id=?,"
                " cost_usd=?, usage=?, error=? WHERE id=?",
                (
                    iso(now()),
                    status,
                    exit_code,
                    session_id,
                    cost_usd,
                    json.dumps(usage) if usage is not None else None,
                    error,
                    inv_id,
                ),
            )

    def invocations(self, run_id: str) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM invocations WHERE run_id=? ORDER BY id", (run_id,)
            ).fetchall()
        ]

    # ------------------------------------------------------------ decisions
    def save_decision(self, d: DecisionRequest) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO decisions(id, project, run_id, status, version, payload, created_at,"
                " expires_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    d.id,
                    d.project,
                    d.run_id,
                    d.status.value,
                    d.version,
                    d.model_dump_json(),
                    iso(d.created_at),
                    iso(d.expires_at),
                ),
            )

    def get_decision(self, decision_id: str) -> DecisionRequest:
        row = self._conn.execute(
            "SELECT payload FROM decisions WHERE id=?", (decision_id,)
        ).fetchone()
        if not row:
            raise NotFoundError(f"decision {decision_id} not found")
        return DecisionRequest.model_validate_json(row["payload"])

    def list_decisions(
        self, *, status: str | None = "pending", project: str | None = None
    ) -> list[DecisionRequest]:
        q = "SELECT payload FROM decisions WHERE 1=1"
        args: list[Any] = []
        if status:
            q += " AND status=?"
            args.append(status)
        if project:
            q += " AND project=?"
            args.append(project)
        q += " ORDER BY created_at, id"
        return [
            DecisionRequest.model_validate_json(r["payload"])
            for r in self._conn.execute(q, args).fetchall()
        ]

    def resolve_decision(self, d: DecisionRequest, expected_version: int) -> None:
        """Compare-and-set: only one resolution can ever win (single-use approvals)."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE decisions SET status=?, version=?, payload=? "
                "WHERE id=? AND version=? AND status=?",
                (
                    d.status.value,
                    d.version,
                    d.model_dump_json(),
                    d.id,
                    expected_version,
                    DecisionStatus.PENDING.value,
                ),
            )
            if cur.rowcount != 1:
                raise ConflictError(f"decision {d.id} was already resolved or changed")

    # ------------------------------------------------------------ audit/events
    def audit(
        self,
        *,
        actor: str,
        channel: str,
        action: str,
        target: str | None,
        allowed: bool,
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO audit(at, actor, channel, action, target, allowed, detail)"
                " VALUES(?,?,?,?,?,?,?)",
                (
                    iso(now()),
                    actor,
                    channel,
                    action,
                    target,
                    int(allowed),
                    json.dumps(detail or {}),
                ),
            )

    def audit_log(self, limit: int = 100) -> list[dict[str, Any]]:
        return [
            dict(r)
            for r in self._conn.execute(
                "SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]

    def record_event(self, event: Event, channels: list[str]) -> int:
        with self.tx() as c:
            cur = c.execute(
                "INSERT INTO events(at, type, project, run_id, payload) VALUES(?,?,?,?,?)",
                (iso(event.at), event.type, event.project, event.run_id, event.model_dump_json()),
            )
            eid = int(cur.lastrowid or 0)
            for ch in channels:
                c.execute(
                    "INSERT INTO notifications(event_id, channel, status, created_at)"
                    " VALUES(?,?,?,?)",
                    (eid, ch, "pending", iso(now())),
                )
            return eid

    def events(self, *, run_id: str | None = None, limit: int = 100) -> list[Event]:
        q = "SELECT payload FROM events"
        args: list[Any] = []
        if run_id:
            q += " WHERE run_id=?"
            args.append(run_id)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [
            Event.model_validate_json(r["payload"]) for r in self._conn.execute(q, args).fetchall()
        ]

    def pending_notifications(self, channel: str, max_attempts: int = 5) -> list[tuple[int, Event]]:
        rows = self._conn.execute(
            "SELECT n.id, e.payload FROM notifications n JOIN events e ON e.id=n.event_id "
            "WHERE n.channel=? AND n.status='pending' AND n.attempts < ? ORDER BY n.id",
            (channel, max_attempts),
        ).fetchall()
        return [(int(r["id"]), Event.model_validate_json(r["payload"])) for r in rows]

    def mark_notification(self, nid: int, *, delivered: bool, error: str | None = None) -> None:
        with self.tx() as c:
            if delivered:
                c.execute(
                    "UPDATE notifications SET status='delivered', delivered_at=?,"
                    " attempts=attempts+1 WHERE id=?",
                    (iso(now()), nid),
                )
            else:
                c.execute(
                    "UPDATE notifications SET attempts=attempts+1, last_error=? WHERE id=?",
                    (error, nid),
                )

    def claim_update(self, source: str, key: str) -> bool:
        """Return True the first time (source,key) is seen; False for duplicates."""
        with self.tx() as c:
            cur = c.execute(
                "INSERT OR IGNORE INTO processed_updates(source, update_key, at) VALUES(?,?,?)",
                (source, key, iso(now())),
            )
            return cur.rowcount == 1

    def kv_get(self, key: str) -> str | None:
        row = self._conn.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return str(row["value"]) if row else None

    def kv_set(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT INTO kv(key, value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
