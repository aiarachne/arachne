"""Protected Layer-1 -> Layer-3 supervisory outbox."""

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

MAX_PAYLOAD_BYTES = 1024 * 1024  # 1 MiB
MAX_KIND_CHARS = 128
MAX_SEVERITY_CHARS = 32
MAX_CAUSATION_ID_CHARS = 128

ALLOWED_SEVERITIES = {"info", "warning", "error", "critical"}


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def init_db(db_path) -> None:
    with sqlite3.connect(db_path) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS supervisor_outbox (
                message_id TEXT PRIMARY KEY,
                created_at TEXT NOT NULL,
                kind TEXT NOT NULL,
                schema_version INTEGER NOT NULL,
                severity TEXT NOT NULL,
                causation_json TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                dedupe_key TEXT,
                acknowledged_at TEXT,
                acknowledgement_json TEXT
            )
        """)
        db.execute("""
            CREATE INDEX IF NOT EXISTS idx_outbox_pending
            ON supervisor_outbox(acknowledged_at, created_at)
        """)
        db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_outbox_dedupe
            ON supervisor_outbox(dedupe_key)
            WHERE dedupe_key IS NOT NULL
        """)


def publish(
    db_path,
    *,
    kind: str,
    payload: Dict[str, Any],
    severity: str = "info",
    causation: Optional[Dict[str, str]] = None,
    schema_version: int = 1,
    dedupe_key: Optional[str] = None,
) -> Dict[str, Any]:
    """Persist one immutable, at-least-once-delivered supervisory message."""
    if not isinstance(kind, str) or not kind or len(kind) > MAX_KIND_CHARS:
        raise ValueError("Outbox kind must be a short nonempty string.")
    if severity not in ALLOWED_SEVERITIES:
        raise ValueError("Invalid outbox severity.")
    if not isinstance(schema_version, int) or schema_version < 1:
        raise ValueError("Invalid outbox schema version.")
    if not isinstance(payload, dict):
        raise ValueError("Outbox payload must be an object.")

    causation = causation or {}
    if not isinstance(causation, dict):
        raise ValueError("Outbox causation must be an object.")
    causation = {
        str(key)[:64]: str(value)[:MAX_CAUSATION_ID_CHARS]
        for key, value in causation.items()
        if value is not None
    }

    payload_json = canonical_json(payload)
    if len(payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise ValueError("Outbox payload exceeds protected size limit.")

    if dedupe_key is not None:
        if not isinstance(dedupe_key, str) or not dedupe_key or len(dedupe_key) > 256:
            raise ValueError("Invalid outbox dedupe key.")

    message_id = str(uuid.uuid4())
    created_at = utc_now()

    with sqlite3.connect(db_path, isolation_level="IMMEDIATE") as db:
        try:
            db.execute("""
                INSERT INTO supervisor_outbox (
                    message_id, created_at, kind, schema_version, severity,
                    causation_json, payload_json, dedupe_key
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                message_id, created_at, kind, schema_version, severity,
                canonical_json(causation), payload_json, dedupe_key,
            ))
        except sqlite3.IntegrityError:
            if dedupe_key is None:
                raise
            row = db.execute("""
                SELECT message_id, created_at FROM supervisor_outbox
                WHERE dedupe_key = ?
            """, (dedupe_key,)).fetchone()
            return {
                "message_id": row[0],
                "created_at": row[1],
                "inserted": False,
            }

    return {
        "message_id": message_id,
        "created_at": created_at,
        "inserted": True,
    }


def get_pending(db_path, *, after_created_at: Optional[str], limit: int) -> List[Dict[str, Any]]:
    if not isinstance(limit, int) or not (1 <= limit <= 50):
        raise ValueError("Outbox limit must be between 1 and 50.")

    with sqlite3.connect(db_path) as db:
        rows = db.execute("""
            SELECT message_id, created_at, kind, schema_version, severity,
                   causation_json, payload_json
            FROM supervisor_outbox
            WHERE acknowledged_at IS NULL
              AND (? IS NULL OR created_at > ?)
            ORDER BY created_at ASC, message_id ASC
            LIMIT ?
        """, (after_created_at, after_created_at, limit)).fetchall()

    return [{
        "message_id": row[0],
        "created_at": row[1],
        "kind": row[2],
        "schema_version": row[3],
        "severity": row[4],
        "causation": json.loads(row[5]),
        "payload": json.loads(row[6]),
    } for row in rows]


def acknowledge(
    db_path,
    *,
    message_id: str,
    disposition: str,
    imported_task_id: Optional[str] = None,
) -> bool:
    """Acknowledgement is retained immutably; messages are never deleted."""
    if not isinstance(message_id, str) or len(message_id) > 128:
        raise ValueError("Invalid outbox message ID.")
    if disposition not in {
        "imported", "recorded_only", "ignored_unsupported", "rejected_invalid",
    }:
        raise ValueError("Invalid outbox acknowledgement disposition.")

    acknowledgement = {
        "disposition": disposition,
        "imported_task_id": imported_task_id,
        "acknowledged_at": utc_now(),
    }

    with sqlite3.connect(db_path, isolation_level="IMMEDIATE") as db:
        cursor = db.execute("""
            UPDATE supervisor_outbox
            SET acknowledged_at = ?, acknowledgement_json = ?
            WHERE message_id = ? AND acknowledged_at IS NULL
        """, (
            acknowledgement["acknowledged_at"],
            canonical_json(acknowledgement),
            message_id,
        ))
    return cursor.rowcount == 1

