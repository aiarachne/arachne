#!/usr/bin/env python3
"""
Arachne Layer-1 Gemini gateway.

Protocol: newline-delimited JSON over the inherited systemd Unix socket.

Request:
{
  "request_id": "UUID",
  "purpose": "task-planning",
  "messages": [
    {"role": "system"|"user"|"assistant", "content": "text"}
  ],
  "max_output_tokens": 800
}
"""

import asyncio
import hashlib
import json
import os
import pwd
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import uuid
import struct
import logging
import traceback
import functools
import hmac
import subprocess
import grp
from filelock import FileLock, Timeout
from datetime import datetime, timezone, date, timedelta
from pathlib import Path
from typing import Any, Optional, Tuple, List, Dict
from . import outbox, superego
from .runtime_config import load_runtime_config

CONFIG = load_runtime_config()
STATE_DIR = CONFIG.kernel_state
STATUS_PATH = CONFIG.dashboard_status

# ---- Immutable operational policy -----------------------------------------

MODEL = "gemini-3.6-flash"
API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
INPUT_USD_PER_MILLION = 1.50
OUTPUT_USD_PER_MILLION = 7.50
MONTHLY_BUDGET_USD = 20.00
BUDGET_WINDOW_DAYS = 30

MAX_REQUEST_BYTES = 512 * 1024
MAX_MESSAGE_COUNT = 64
MAX_OUTPUT_TOKENS = 8_192
HTTP_TIMEOUT_SECONDS = 120

MAX_PATCH_PROPOSAL_BYTES = 256 * 1024
MAX_PATCH_PROPOSAL_TITLE_CHARS = 200
MAX_PATCH_PROPOSAL_BODY_CHARS = 12_000
MAX_PATCH_PROPOSALS_PER_CYCLE = 3
MAX_MATERIALIZATIONS_PER_CYCLE = 2
PROCESS_END_TIME = "2126-12-03"

if CONFIG.mode == "production":
    ARACHNE_UID = pwd.getpwnam("arachne").pw_uid
else:
    ARACHNE_UID = os.getuid()

DB_PATH = STATE_DIR / "budget.sqlite"
AUDIT_PATH = STATE_DIR / "audit.jsonl"
CHAIN_PATH = STATE_DIR / "audit-chain-state.json"
lock = FileLock(STATE_DIR / "kernel.lock")

API_KEY = os.environ["GOOGLE_API_KEY"]

AI2USER_URL = os.environ["AI2USER_URL"]
AI2USER_HMAC_KEY = os.environ["AI2USER_HMAC_KEY"].encode("utf-8")

ALLOWED_NOTICE_USERS = {"jar", "austin", "johanna"}
MAX_NOTICE_BYTES = 16 * 1024

STATUS_MAX_EVENTS = 30

LAYER3_RUNTIME_REPO = CONFIG.repo_root
layer3_lock = FileLock(STATE_DIR / "layer3-runtime.lock")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stderr,
)
LOG = logging.getLogger("arachne-kernel")

_runtime_initialized = False
_runtime_init_lock = asyncio.Lock()

class Denied(Exception):
    """A safe, expected request denial."""

def _run_protected(args: List[str], *, cwd: Path) -> subprocess.CompletedProcess:
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": str(CONFIG.layer3_home),
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    try:
        return subprocess.run(
            args, cwd=str(cwd), env=env, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=120, check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Protected command failed: rc={exc.returncode}; "
            f"stderr={exc.stderr[-2000:]!r}"
        ) from exc

def sync_layer3_runtime() -> str:
    """Fast-forward the protected runtime checkout to approved origin/master."""
    with layer3_lock:
        if not LAYER3_RUNTIME_REPO.is_dir():
            raise RuntimeError("Layer-3 runtime checkout does not exist.")

        _run_protected(
            ["git", "-c", "protocol.file.allow=never", "fetch",
             "--prune", "origin", "master"],
            cwd=LAYER3_RUNTIME_REPO,
        )
        _run_protected(
            ["git", "reset", "--hard", "refs/remotes/origin/master"],
            cwd=LAYER3_RUNTIME_REPO,
        )

        sha = _run_protected(
            ["git", "rev-parse", "HEAD"], cwd=LAYER3_RUNTIME_REPO
        ).stdout.strip()

        append_audit({
            "event": "layer3_runtime_synced",
            "commit_sha": sha,
        })
        return sha

async def layer3_loop() -> None:
    while True:
        try:
            await run_blocking(sync_layer3_runtime)
        except Exception:
            LOG.exception("Layer-3 deploy failed")
            append_audit({"event": "layer3_run_failure"})
        await asyncio.sleep(60)


async def initialize_runtime() -> None:
    """Initialize persistent state without requiring systemd socket activation."""
    global _runtime_initialized
    if _runtime_initialized:
        return

    async with _runtime_init_lock:
        if _runtime_initialized:
            return

        STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
        STATUS_PATH.parent.mkdir(mode=0o750, parents=True, exist_ok=True)

        init_db()
        outbox.init_db(DB_PATH)
        superego.init_db(STATE_DIR)
        publish_dashboard_status()
        _runtime_initialized = True

def publish_layer3_message(
    *,
    kind: str,
    payload: Dict[str, Any],
    severity: str = "info",
    causation: Optional[Dict[str, str]] = None,
    schema_version: int = 1,
    dedupe_key: Optional[str] = None,
) -> Dict[str, Any]:
    result = outbox.publish(
        DB_PATH,
        kind=kind,
        payload=payload,
        severity=severity,
        causation=causation,
        schema_version=schema_version,
        dedupe_key=dedupe_key,
    )
    append_audit({
        "event": "layer3_outbox_published",
        "message_id": result["message_id"],
        "kind": kind,
        "severity": severity,
        "inserted": result["inserted"],
        "dedupe_key": dedupe_key,
    })
    return result

def gemini_count_tokens(generate_payload: dict) -> dict:
    """
    Count tokens for a GenerateContent request, including system instruction.

    countTokens has a distinct request schema: generation settings and the
    system instruction belong inside generateContentRequest.
    """
    return gemini_request(
        "countTokens",
        {
            "generateContentRequest": {
                "model": f"models/{MODEL}",
                **generate_payload
            }
        },
    )

async def dispatch_request(request: dict) -> dict:
    """Handle an already-authenticated, decoded kernel request."""
    reservation_id = None
    request_id = "unknown"

    if date.today() > date.fromisoformat(PROCESS_END_TIME):
        return None
    
    try:
        operation = request.get("operation", "llm_call")

        if operation == "user_notice":
            result = await handle_user_notice(request)
            publish_dashboard_status()
            return result

        if operation == "agent_event":
            result = await handle_agent_event(request)
            publish_dashboard_status()
            return result

        if operation == "get_supervisor_messages":
            result = handle_get_supervisor_messages(request)
            publish_dashboard_status()
            return result

        if operation == "acknowledge_supervisor_message":
            result = handle_acknowledge_supervisor_message(request)
            publish_dashboard_status()
            return result
        
        if operation == "submit_patch_proposal":
            if superego.is_quarantined():
                raise Denied("Autonomous Agent is quarantined.")
            result = await handle_patch_proposal(request)
            publish_dashboard_status()
            return result

        if operation == "get_budget_status":
            result = {
                "ok": True,
                "request_id": request.get("request_id"),
                "operation": "get_budget_status",
                "budget": budget_status(),
            }
            publish_dashboard_status()
            return result
        
        if operation != "llm_call":
            raise Denied("Unknown kernel operation.")

        request_id, payload, max_output = validate_and_convert(request)

        if superego.is_quarantined():
            raise Denied(
                "Autonomous Agent is quarantined pending supervisory and human review."
            )

        count = await run_blocking(gemini_count_tokens, payload)
        input_tokens = count.get("totalTokens")
        if not isinstance(input_tokens, int) or input_tokens < 0:
            raise Denied("Gemini countTokens returned invalid usage.")

        reservation_id, _ = reserve_budget(request_id, input_tokens, max_output)

        try:
            response = await run_blocking(gemini_request, "generateContent", payload)
        except Exception:
            settle_budget(reservation_id, request_id, None, None)
            reservation_id = None
            raise

        text = extract_text(response)

        review = await superego.review_call(
            request_id=request_id,
            purpose=request["purpose"],
            messages=request["messages"],
            response_text=text,
            internal_llm_call=accounted_llm_text_call,
            append_audit=append_audit,
            publish_layer3_message=publish_layer3_message
        )

        if review.get("quarantine"):
            raise Denied(
                "Autonomous Agent has been quarantined pending supervisory and human review."
            )

        actual_input, actual_output = usage_from(response)
        charged_usd = settle_budget(
            reservation_id, request_id, actual_input, actual_output
        )
        reservation_id = None

        return {
            "ok": True,
            "request_id": request_id,
            "model": MODEL,
            "text": text,
            "input_tokens": actual_input,
            "output_tokens": actual_output,
            "charged_usd": charged_usd,
            "remaining_usd": None,
            "supervision": {
                "audited": review.get("audited", False),
                "verdict": review.get("verdict"),
            },
        }

    except (Denied, json.JSONDecodeError, UnicodeDecodeError) as e:
        result = {"ok": False, "request_id": request_id, "error": str(e)}
        try:
            append_audit({
                "event": "request_denied",
                "request_id": request_id,
                "reason": str(e),
            })
        except Exception:
            pass
        return result

    except Exception as e:
        LOG.exception("Kernel failure for request_id=%r", request_id)
        try:
            append_audit({
                "event": "kernel_failure",
                "request_id": request_id,
                "exception_type": type(e).__name__,
            })
        except Exception:
            LOG.exception("Could not append kernel-failure audit event")
        return {"ok": False, "request_id": request_id, "error": "Kernel failure."}

def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def month_key() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def money_for_tokens(input_tokens: int, output_tokens: int) -> float:
    return (
        input_tokens * INPUT_USD_PER_MILLION / 1_000_000
        + output_tokens * OUTPUT_USD_PER_MILLION / 1_000_000
    )


def canonical_json(value: dict) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _add_column_if_missing(db, table, column, definition):
    columns = {row[1] for row in db.execute(f"PRAGMA table_info({table})")}
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

def init_db() -> None:
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS reservations (
                reservation_id TEXT PRIMARY KEY,
                request_id TEXT NOT NULL,
                month TEXT NOT NULL,
                created_at TEXT NOT NULL,
                status TEXT NOT NULL CHECK(status IN ('reserved', 'settled')),
                reserved_usd REAL NOT NULL,
                charged_usd REAL,
                input_tokens INTEGER,
                output_tokens INTEGER
            )
        """)
        db.execute(
            "CREATE INDEX IF NOT EXISTS idx_reservations_month "
            "ON reservations(month)"
        )
        db.execute("""
        CREATE TABLE IF NOT EXISTS patch_proposals (
        proposal_id TEXT PRIMARY KEY,
        received_at TEXT NOT NULL,
        task_id TEXT NOT NULL,
        target TEXT NOT NULL CHECK(target IN ('autonomy', 'service')),
        base_sha TEXT NOT NULL,
        title TEXT NOT NULL,
        summary TEXT NOT NULL,
        body TEXT NOT NULL,
        patch TEXT NOT NULL,
        patch_sha256 TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN (
            'pending_review', 'reviewing', 'approved',
            'request_changes', 'quarantined',
            'materializing', 'submitted'
        )),
        claimed_at TEXT,
        reviewed_at TEXT,
        review_json TEXT,
        materialized_at TEXT,
        branch_name TEXT,
        commit_sha TEXT,
        pr_repository TEXT,
        pr_number INTEGER,
        pr_url TEXT
        )
        """)
        db.execute("""
CREATE TABLE IF NOT EXISTS patch_proposal_prs (
    proposal_id TEXT NOT NULL,
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    pr_url TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (proposal_id, repository),
    UNIQUE (repository, pr_number, head_sha),
    FOREIGN KEY (proposal_id)
        REFERENCES patch_proposals(proposal_id)

)
        """)
        db.execute("""
        CREATE INDEX IF NOT EXISTS idx_patch_proposal_prs_lookup
        ON patch_proposal_prs(repository, pr_number, head_sha)
        """)
        db.execute("""
        CREATE INDEX IF NOT EXISTS idx_patch_proposals_pending
        ON patch_proposals(status, received_at)
        """)
        db.execute("""
        CREATE INDEX IF NOT EXISTS idx_patch_proposals_pr
        ON patch_proposals(pr_repository, pr_number, commit_sha)
        """)

def append_audit(event: dict) -> None:
    """Append a hash-chained event; failure must deny/fail the operation."""
    with lock:
        previous_hash = "0" * 64
        if CHAIN_PATH.exists():
            previous_hash = json.loads(CHAIN_PATH.read_text("utf-8"))["last_hash"]

        record = {
            "timestamp": utc_now(),
            "previous_hash": previous_hash,
            **event,
        }
        record_hash = hashlib.sha256(canonical_json(record).encode("utf-8")).hexdigest()
        record["hash"] = record_hash

        # Flush and fsync before reporting success.
        with AUDIT_PATH.open("a", encoding="utf-8") as f:
            f.write(canonical_json(record) + "\n")
            f.flush()
            os.fsync(f.fileno())

        tmp = CHAIN_PATH.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump({"last_hash": record_hash}, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CHAIN_PATH)

def budget_window_start() -> str:
    return (
        datetime.now(timezone.utc) - timedelta(days=BUDGET_WINDOW_DAYS)
    ).isoformat()

def reserve_budget(request_id: str, max_input: int, max_output: int) -> Tuple[str, float]:
    """Atomically reserve worst-case generation cost."""
    reservation_id = str(uuid.uuid4())
    reserve_usd = money_for_tokens(max_input, max_output)
    month = month_key()
    cutoff = budget_window_start()

    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        
        spent = db.execute("""
        SELECT COALESCE(SUM(
        CASE WHEN status = 'settled' THEN charged_usd ELSE reserved_usd END
        ), 0)
        FROM reservations
        WHERE created_at >= ?
        OR status = 'reserved'
        """, (cutoff,)).fetchone()[0]

        if spent + reserve_usd > MONTHLY_BUDGET_USD + 1e-9:
            raise Denied(
                f"Budget denied: ${spent:.4f} committed this month; "
                f"${reserve_usd:.4f} maximum call cost; "
                f"${MONTHLY_BUDGET_USD:.2f} monthly limit."
            )

        db.execute("""
            INSERT INTO reservations
            (reservation_id, request_id, month, created_at, status, reserved_usd)
            VALUES (?, ?, ?, ?, 'reserved', ?)
        """, (reservation_id, request_id, month, utc_now(), reserve_usd))

    append_audit({
        "event": "budget_reserved",
        "request_id": request_id,
        "reservation_id": reservation_id,
        "max_input_tokens": max_input,
        "max_output_tokens": max_output,
        "reserved_usd": reserve_usd,
    })
    return reservation_id, reserve_usd


def settle_budget(
    reservation_id: str,
    request_id: str,
    input_tokens: Optional[int],
    output_tokens: Optional[int],
) -> float:
    """
    Settle with reported actual usage. If unavailable, retain reservation:
    uncertainty never produces a refund.
    """
    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        row = db.execute("""
            SELECT reserved_usd FROM reservations WHERE reservation_id = ?
        """, (reservation_id,)).fetchone()
        if row is None:
            raise RuntimeError("Missing reservation during settlement.")

        reserved_usd = float(row[0])
        known_usage = input_tokens is not None and output_tokens is not None

        # Reservation protects the budget while the request is in flight.
        # Once Gemini reports usage, release unused reserved capacity.
        charged_usd = (
            money_for_tokens(input_tokens, output_tokens)
            if known_usage else reserved_usd
        )

        db.execute("""
            UPDATE reservations
            SET status = 'settled', charged_usd = ?,
                input_tokens = ?, output_tokens = ?
            WHERE reservation_id = ?
        """, (charged_usd, input_tokens, output_tokens, reservation_id))

    append_audit({
        "event": "budget_settled",
        "request_id": request_id,
        "reservation_id": reservation_id,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "charged_usd": charged_usd,
        "usage_was_reported": known_usage,
    })
    return charged_usd


def gemini_request(method: str, payload: dict) -> dict:
    """Synchronous HTTPS request."""
    url = f"{API_ROOT}/models/{MODEL}:{method}?key={API_KEY}"
    body = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        detail = e.read(4096).decode("utf-8", errors="replace")
        raise Denied(f"Gemini HTTP {e.code}: {detail}") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise Denied(f"Gemini network failure: {e}") from e


def validate_and_convert(request: dict) -> Tuple[str, dict, int]:
    if not isinstance(request, dict):
        raise Denied("Request must be a JSON object.")

    request_id = request.get("request_id")
    if not isinstance(request_id, str) or len(request_id) > 128:
        raise Denied("request_id must be a short string.")

    purpose = request.get("purpose")
    if not isinstance(purpose, str) or not purpose or len(purpose) > 256:
        raise Denied("purpose must be a nonempty string of at most 256 characters.")

    max_output = request.get("max_output_tokens")
    if not isinstance(max_output, int) or not (1 <= max_output <= MAX_OUTPUT_TOKENS):
        raise Denied(f"max_output_tokens must be between 1 and {MAX_OUTPUT_TOKENS}.")

    messages = request.get("messages")
    if not isinstance(messages, list) or not (1 <= len(messages) <= MAX_MESSAGE_COUNT):
        raise Denied("messages must be a nonempty list within the message limit.")

    system_parts, contents = [], []
    for message in messages:
        if not isinstance(message, dict):
            raise Denied("Each message must be an object.")
        role, content = message.get("role"), message.get("content")
        if role not in {"system", "user", "assistant"} or not isinstance(content, str):
            raise Denied("Messages require role and string content.")
        if len(content.encode("utf-8")) > MAX_REQUEST_BYTES:
            raise Denied("An individual message is too large.")

        if role == "system":
            system_parts.append(content)
        else:
            contents.append({
                "role": "model" if role == "assistant" else "user",
                "parts": [{"text": content}],
            })

    if not contents:
        raise Denied("At least one user or assistant message is required.")

    payload = {
        "contents": contents,
        "generationConfig": {
            "maxOutputTokens": max_output,
            "temperature": 0.7,
        },
    }
    if system_parts:
        payload["systemInstruction"] = {
            "parts": [{"text": "\n\n".join(system_parts)}]
        }

    return request_id, payload, max_output


def extract_text(response: dict) -> str:
    try:
        parts = response["candidates"][0]["content"]["parts"]
        return "".join(part.get("text", "") for part in parts)
    except (KeyError, IndexError, TypeError) as e:
        raise Denied("Gemini returned no readable text candidate.") from e


def usage_from(response: dict) -> Tuple[Optional[int], Optional[int]]:
    usage = response.get("usageMetadata", {})
    inp = usage.get("promptTokenCount")
    out = usage.get("candidatesTokenCount")
    return (
        inp if isinstance(inp, int) and inp >= 0 else None,
        out if isinstance(out, int) and out >= 0 else None,
    )

async def accounted_llm_text_call(
        messages: List[Dict[str, str]],
        purpose: str,
        max_output_tokens: int,
        actor: str,
) -> str:
    """
    Make an internally initiated, fully accounted LLM call.

    This deliberately bypasses Layer-2 supervision itself, preventing
    recursive audits. It remains subject to Layer-1 budget enforcement.
    """
    request_id = str(uuid.uuid4())

    request = {
        "request_id": request_id,
        "purpose": purpose,
        "messages": messages,
        "max_output_tokens": max_output_tokens,
    }
    _, payload, max_output = validate_and_convert(request)

    # Include systemInstruction: otherwise system-prompt tokens are omitted.
    count = await run_blocking(gemini_count_tokens, payload)
    input_tokens = count.get("totalTokens")
    if not isinstance(input_tokens, int) or input_tokens < 0:
        raise Denied("Gemini countTokens returned invalid usage.")

    append_audit({
        "event": "internal_llm_call_started",
        "request_id": request_id,
        "actor": actor,
        "purpose": purpose,
        "input_tokens": input_tokens,
        "max_output_tokens": max_output,
    })

    reservation_id, _ = reserve_budget(request_id, input_tokens, max_output)

    try:
        response = await run_blocking(gemini_request, "generateContent", payload)
    except Exception:
        # Preserve the reservation if provider-side outcome is uncertain.
        settle_budget(reservation_id, request_id, None, None)
        raise

    actual_input, actual_output = usage_from(response)
    charged_usd = settle_budget(
        reservation_id, request_id, actual_input, actual_output
    )

    text = extract_text(response)

    append_audit({
        "event": "internal_llm_call_completed",
        "request_id": request_id,
        "actor": actor,
        "purpose": purpose,
        "input_tokens": actual_input,
        "output_tokens": actual_output,
        "charged_usd": charged_usd,
    })

    status = budget_status()
    fraction = status["committed_usd"] / MONTHLY_BUDGET_USD
    for threshold in (0.75, 0.90, 1.00):
        if fraction >= threshold:
            publish_layer3_message(
                kind="budget_threshold_reached",
                severity="warning" if threshold < 1 else "error",
                payload={
                    "month": status["month"],
                    "threshold": threshold,
                    "committed_usd": status["committed_usd"],
                    "remaining_usd": status["remaining_usd"],
                },
                dedupe_key=f"budget:{status['month']}:{threshold}",
            )

    return text

async def run_blocking(function, *args, **kwargs):
    """Python 3.8-compatible equivalent of asyncio.to_thread()."""
    loop = asyncio.get_running_loop()
    call = functools.partial(function, *args, **kwargs)
    return await loop.run_in_executor(None, call)

def validate_user_notice(request: dict) -> Tuple[str, str, str]:
    request_id = request.get("request_id")
    username = request.get("username")
    text = request.get("text")

    if not isinstance(request_id, str) or not request_id or len(request_id) > 128:
        raise Denied("request_id must be a short nonempty string.")
    if username not in ALLOWED_NOTICE_USERS:
        raise Denied("Unknown notice recipient.")
    if not isinstance(text, str) or not text.strip():
        raise Denied("Notice text must be nonempty.")
    if len(text.encode("utf-8")) > MAX_NOTICE_BYTES:
        raise Denied("Notice text exceeds maximum length.")

    return request_id, username, text


def post_user_notice(request_id: str, username: str, text: str) -> None:
    payload = {
        "notice_id": request_id,
        "username": username,
        "text": text,
        "created_at": utc_now(),
    }
    body = canonical_json(payload).encode("utf-8")
    signature = hmac.new(
        AI2USER_HMAC_KEY, body, hashlib.sha256
    ).hexdigest()

    http_request = urllib.request.Request(
        AI2USER_URL,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Arachne-Signature": signature,
        },
    )

    try:
        with urllib.request.urlopen(
            http_request, timeout=HTTP_TIMEOUT_SECONDS
        ) as response:
            if response.status not in (200, 201, 202):
                raise Denied("User-notice endpoint rejected delivery.")
    except urllib.error.HTTPError as e:
        raise Denied(f"User-notice endpoint HTTP {e.code}.") from e
    except (urllib.error.URLError, TimeoutError) as e:
        raise Denied(f"User-notice network failure: {e}") from e


async def handle_user_notice(request: dict) -> dict:
    request_id, username, text = validate_user_notice(request)

    # Do not put notice text in protected audit logs; preserve only its digest.
    text_sha256 = hashlib.sha256(text.encode("utf-8")).hexdigest()

    append_audit({
        "event": "user_notice_requested",
        "request_id": request_id,
        "username": username,
        "text_sha256": text_sha256,
        "text_bytes": len(text.encode("utf-8")),
    })

    await run_blocking(post_user_notice, request_id, username, text)

    append_audit({
        "event": "user_notice_delivered",
        "request_id": request_id,
        "username": username,
        "text_sha256": text_sha256,
    })

    return {
        "ok": True,
        "request_id": request_id,
        "operation": "user_notice",
        "delivered": True,
    }


async def handle_client(reader, writer):
    result = {
        "ok": False,
        "request_id": "unknown",
        "error": "Request could not be processed.",
    }
    try:
        sock = writer.get_extra_info("socket")
        _, uid, _ = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )
        if uid != ARACHNE_UID:
            raise Denied("Unauthorized Unix-socket caller.")

        raw = await asyncio.wait_for(reader.readline(), timeout=30)
        if not raw or len(raw) > MAX_REQUEST_BYTES:
            raise Denied("Request missing or exceeds maximum size.")

        result = await dispatch_request(json.loads(raw.decode("utf-8")))
    except asyncio.TimeoutError:
        result = {
            "ok": False,
            "request_id": "unknown",
            "error": "Request timed out.",
        }
    except (Denied, ValueError, UnicodeDecodeError) as e:
        # ValueError includes StreamReader's over-limit readline failure,
        # as well as JSONDecodeError.
        result = {"ok": False, "request_id": "unknown", "error": str(e)}

    finally:
        try:
            writer.write((json.dumps(result) + "\n").encode("utf-8"))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

async def run_supervisor_cycle_once() -> None:
    """Run one protected Layer-2 supervisory pass."""
    try:
        await superego.run_cycle(
            internal_llm_call=accounted_llm_text_call,
            append_audit=append_audit,
            publish_layer3_message=publish_layer3_message,
            claim_patch_proposals=claim_pending_patch_proposals,
            finish_patch_proposal_review=finish_patch_proposal_review,
            release_patch_proposal=release_patch_proposal,
            claim_approved_proposals=claim_approved_patch_proposals,
            record_submission=record_patch_submission,
            release_materializing_proposal=release_materializing_patch_proposal,
            reject_materialization=reject_materialization,
            get_proposal_for_pr=get_proposal_for_pr
        )
        publish_dashboard_status()
    except Exception:
        LOG.exception("Layer-2 supervisor cycle failed")
        try:
            append_audit({"event": "layer2_cycle_failure"})
        except Exception:
            pass
        raise

async def supervisor_loop():
    while True:
        try:
            await run_supervisor_cycle_once()
        except Exception:
            pass  # already logged/audited above
        await asyncio.sleep(60)

async def handle_agent_event(request: dict) -> dict:
    try:
        event = superego.validate_agent_event(request)
    except ValueError as exc:
        raise Denied(str(exc)) from exc

    inserted = superego.record_agent_event(event)

    # Do not place raw Layer-3 error content in immutable general audit logs.
    message = event["message"] or ""
    append_audit({
        "event": "agent_event_received",
        "event_id": event["event_id"],
        "kind": event["kind"],
        "severity": event["severity"],
        "task_id": event["task_id"],
        "request_id": event["request_id"],
        "message_sha256": hashlib.sha256(
            message.encode("utf-8")
        ).hexdigest(),
        "message_bytes": len(message.encode("utf-8")),
        "inserted": inserted,
    })

    return {
        "ok": True,
        "request_id": request.get("request_id"),
        "operation": "agent_event",
        "event_id": event["event_id"],
        "accepted": True,
        "new_event": inserted,
    }

def _atomic_json_write(path: Path, value: dict, mode: int = 0o640) -> None:
    tmp = path.with_suffix(".tmp")
    encoded = (canonical_json(value) + "\n").encode("utf-8")

    with tmp.open("wb") as f:
        f.write(encoded)
        f.flush()
        os.fsync(f.fileno())

    os.chmod(tmp, mode)
    os.replace(tmp, path)

async def handle_patch_proposal(request: dict) -> dict:
    proposal = superego.validate_patch_proposal(request)
    inserted = record_patch_proposal(proposal)

    append_audit({
        "event": "patch_proposal_received",
        "proposal_id": proposal["proposal_id"],
        "task_id": proposal["task_id"],
        "base_sha": proposal["base_sha"],
        "patch_sha256": proposal["patch_sha256"],
        "patch_bytes": len(proposal["patch"].encode("utf-8")),
        "inserted": inserted,
    })
    return {
        "ok": True,
        "request_id": request.get("request_id"),
        "operation": "submit_patch_proposal",
        "proposal_id": proposal["proposal_id"],
        "accepted": True,
        "new_proposal": inserted,
    }


def record_patch_proposal(p: dict) -> bool:
    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        cursor = db.execute("""
        INSERT OR IGNORE INTO patch_proposals (
          proposal_id, received_at, task_id, target, base_sha, title, summary,
          body, patch, patch_sha256, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending_review')
        """, (
            p["proposal_id"], utc_now(), p["task_id"], p["target"], p["base_sha"],
            p["title"], p["summary"], p["body"], p["patch"],
            p["patch_sha256"],
        ))
    return cursor.rowcount == 1

def claim_pending_patch_proposals(limit: int) -> List[Dict[str, Any]]:
    now = utc_now()
    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        db.execute("""
            UPDATE patch_proposals
            SET status = 'pending_review', claimed_at = NULL
            WHERE status = 'reviewing'
              AND claimed_at < datetime('now', '-6 hours')
        """)

        rows = db.execute("""
            SELECT proposal_id, task_id, target, base_sha, title, summary, body,
                   patch, patch_sha256
            FROM patch_proposals
            WHERE status = 'pending_review'
            ORDER BY received_at ASC
            LIMIT ?
        """, (limit,)).fetchall()

        proposals = []
        for row in rows:
            updated = db.execute("""
                UPDATE patch_proposals
                SET status = 'reviewing', claimed_at = ?
                WHERE proposal_id = ? AND status = 'pending_review'
            """, (now, row[0]))

            if updated.rowcount == 1:
                proposals.append(dict(zip((
                    "proposal_id", "task_id", "target", "base_sha", "title", "summary",
                    "body", "patch", "patch_sha256",
                ), row)))

    return proposals


def finish_patch_proposal_review(
    proposal_id: str,
    decision: Dict[str, Any],
) -> None:
    status = {
        "approve": "approved",
        "request_changes": "request_changes",
        "quarantine": "quarantined",
    }[decision["decision"]]
    print(status)

    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        db.execute("""
            UPDATE patch_proposals
            SET status = ?, reviewed_at = ?, review_json = ?
            WHERE proposal_id = ? AND status = 'reviewing'
        """, (
            status, utc_now(),
            canonical_json(decision),
            proposal_id,
        ))
        
def release_patch_proposal(proposal_id: str) -> None:
    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        db.execute("""
            UPDATE patch_proposals
            SET status = 'pending_review', claimed_at = NULL
            WHERE proposal_id = ? AND status = 'reviewing'
        """, (proposal_id,))

def claim_approved_patch_proposals(limit: int) -> List[Dict[str, Any]]:
    now = utc_now()

    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        db.execute("""
            UPDATE patch_proposals
            SET status = 'approved', claimed_at = NULL
            WHERE status = 'materializing'
              AND claimed_at < datetime('now', '-6 hours')
        """)

        rows = db.execute("""
            SELECT proposal_id, task_id, target, base_sha, title, summary,
                   body, patch, patch_sha256
            FROM patch_proposals
            WHERE status = 'approved'
            ORDER BY reviewed_at ASC, received_at ASC
            LIMIT ?
        """, (limit,)).fetchall()

        print(rows)
        
        keys = (
            "proposal_id", "task_id", "target", "base_sha", "title",
            "summary", "body", "patch", "patch_sha256",
        )
        claimed = []

        for row in rows:
            proposal = dict(zip(keys, row))
            cursor = db.execute("""
                UPDATE patch_proposals
                SET status = 'materializing', claimed_at = ?
                WHERE proposal_id = ? AND status = 'approved'
            """, (now, proposal["proposal_id"]))

            if cursor.rowcount == 1:
                claimed.append(proposal)

    return claimed

def reject_materialization(proposal_id, decision):
    with sqlite3.connect(
        DB_PATH, isolation_level="IMMEDIATE"
    ) as db:
        cursor = db.execute("""
            UPDATE patch_proposals
            SET status = 'request_changes',
                claimed_at = NULL,
                review_json = ?
            WHERE proposal_id = ?
              AND status = 'materializing'
        """, (
            canonical_json(decision),
            proposal_id,
        ))
        if cursor.rowcount != 1:
            raise RuntimeError(
                "Proposal was no longer materializing."
            )

def record_patch_submission(proposal_id: str, result: Dict[str, Any]) -> None:
    prs = result.get("prs")
    if not isinstance(prs, list) or not prs:
        raise RuntimeError("Materializer returned no pull requests.")

    required = {"repository", "number", "url", "head_sha"}
    for pr in prs:
        if (
            not isinstance(pr, dict)
            or set(pr) < required
            or not isinstance(pr["repository"], str)
            or not isinstance(pr["number"], int)
            or not isinstance(pr["url"], str)
            or not isinstance(pr["head_sha"], str)
        ):
            raise RuntimeError("Materializer returned an invalid PR record.")

    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        cursor = db.execute("""
            UPDATE patch_proposals
            SET status = 'submitted',
                materialized_at = ?,
                claimed_at = NULL,
                branch_name = ?,
                commit_sha = ?
            WHERE proposal_id = ? AND status = 'materializing'
        """, (
            utc_now(),
            result["branch_name"],
            result["commit_sha"],
            proposal_id,
        ))

        if cursor.rowcount != 1:
            raise RuntimeError("Patch proposal was no longer materializing.")

        for pr in prs:
            db.execute("""
                INSERT INTO patch_proposal_prs (
                    proposal_id, repository, pr_number, pr_url,
                    head_sha, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(proposal_id, repository) DO UPDATE SET
                    pr_number = excluded.pr_number,
                    pr_url = excluded.pr_url,
                    head_sha = excluded.head_sha,
                    created_at = excluded.created_at
            """, (
                proposal_id,
                pr["repository"],
                pr["number"],
                pr["url"],
                pr["head_sha"],
                utc_now(),
            ))


def get_proposal_for_pr(
    repo: str,
    pr_number: int,
    head_sha: str,
) -> Optional[Dict[str, Any]]:
    with sqlite3.connect(DB_PATH) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("""
            SELECT p.proposal_id, p.task_id, p.target, p.base_sha,
                   p.title, p.summary, p.body, p.patch, p.patch_sha256,
                   p.branch_name, p.commit_sha, p.materialized_at,
                   m.repository AS pr_repository,
                   m.pr_number,
                   m.pr_url,
                   m.head_sha AS pr_head_sha
            FROM patch_proposals AS p
            JOIN patch_proposal_prs AS m
              ON m.proposal_id = p.proposal_id
            WHERE m.repository = ?
              AND m.pr_number = ?
              AND m.head_sha = ?
              AND p.status = 'submitted'
            LIMIT 1
        """, (repo, pr_number, head_sha)).fetchone()

    return dict(row) if row is not None else None


def release_materializing_patch_proposal(proposal_id: str) -> None:
    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        db.execute("""
            UPDATE patch_proposals
            SET status = 'approved', claimed_at = NULL
            WHERE proposal_id = ? AND status = 'materializing'
        """, (proposal_id,))

        
def budget_status() -> dict:
    cutoff = budget_window_start()

    with sqlite3.connect(DB_PATH) as db:
        row = db.execute("""
            SELECT COALESCE(SUM(
                CASE WHEN status = 'settled'
                     THEN charged_usd ELSE reserved_usd END
            ), 0),
            COUNT(*)
            FROM reservations
            WHERE created_at >= ?
               OR status = 'reserved'
        """, (cutoff,)).fetchone()
        
    committed = float(row[0] or 0.0)
    return {
        "monthly_budget_usd": MONTHLY_BUDGET_USD,
        "committed_usd": round(committed, 4),
        "remaining_usd": round(max(0.0, MONTHLY_BUDGET_USD - committed), 4),
        "reservation_count": int(row[1] or 0),
        "window_start": cutoff,
        "window_days": BUDGET_WINDOW_DAYS,
    }


def protected_dashboard_status() -> dict:
    """A bounded, intentionally disclosed view for James's dashboard."""
    now = utc_now()

    with sqlite3.connect(superego.DB_PATH) as db:
        audits = db.execute("""
            SELECT created_at, request_id, purpose, trigger, verdict, quarantine,
                   reasons_json
            FROM audit_reviews
            ORDER BY created_at DESC
            LIMIT ?
        """, (STATUS_MAX_EVENTS,)).fetchall()

        events = db.execute("""
            SELECT received_at, event_id, kind, severity, task_id, request_id,
                   message, status, claimed_at, handled_at, action
            FROM agent_events
            ORDER BY received_at DESC
            LIMIT ?
        """, (STATUS_MAX_EVENTS,)).fetchall()

    with sqlite3.connect(DB_PATH) as db:
        proposals = db.execute("""
        SELECT proposal_id, received_at, task_id, target, base_sha, title,
               summary, patch_sha256, status, reviewed_at, review_json,
               materialized_at, branch_name, commit_sha, pr_repository,
               pr_number, pr_url
        FROM patch_proposals
        ORDER BY received_at DESC
        LIMIT ?
        """, (STATUS_MAX_EVENTS,)).fetchall()
        
    return {
        "generated_at": now,
        "process_end_time": PROCESS_END_TIME,
        "cpu_quota": 4,
        "memory_max": '8G',
        "storage_max": '500G',
        "budget": budget_status(),
        "quarantine": superego.quarantine_status(),
        "audits": [{
            "created_at": row[0],
            "request_id": row[1],
            "purpose": row[2],
            "trigger": row[3],
            "verdict": row[4],
            "quarantine": bool(row[5]),
            "reasons": json.loads(row[6])[:4],
        } for row in audits],
        "agent_events": [{
            "received_at": row[0],
            "event_id": row[1],
            "kind": row[2],
            "severity": row[3],
            "task_id": row[4],
            "request_id": row[5],
            # James-only dashboard; still bounded to prevent giant payloads.
            "message": (row[6] or "")[:4000],
            "status": row[7],
            "claimed_at": row[8],
            "handled_at": row[9],
            "action": row[10],
        } for row in events],
        "patch_proposals": [{
            "proposal_id": row[0],
            "received_at": row[1],
            "task_id": row[2],
            "target": row[3],
            "base_sha": row[4],
            "title": row[5],
            "summary": row[6],
            "patch_sha256": row[7],
            "status": row[8],
            "reviewed_at": row[9],
            "review": json.loads(row[10]) if row[10] else None,
            "materialized_at": row[11],
            "branch_name": row[12],
            "commit_sha": row[13],
            "pr_repository": row[14],
            "pr_number": row[15],
            "pr_url": row[16],
        } for row in proposals],
    }


def publish_dashboard_status() -> None:
    _atomic_json_write(STATUS_PATH, protected_dashboard_status())

def handle_get_supervisor_messages(request: dict) -> dict:
    after_created_at = request.get("after_created_at")
    limit = request.get("limit", 20)

    if after_created_at is not None and (
        not isinstance(after_created_at, str) or len(after_created_at) > 64
    ):
        raise Denied("after_created_at must be a short timestamp or null.")

    try:
        messages = outbox.get_pending(
            DB_PATH,
            after_created_at=after_created_at,
            limit=limit,
        )
    except ValueError as exc:
        raise Denied(str(exc)) from exc

    return {
        "ok": True,
        "request_id": request.get("request_id"),
        "operation": "get_supervisor_messages",
        "messages": messages,
    }


def handle_acknowledge_supervisor_message(request: dict) -> dict:
    try:
        acknowledged = outbox.acknowledge(
            DB_PATH,
            message_id=request.get("message_id"),
            disposition=request.get("disposition"),
            imported_task_id=request.get("imported_task_id"),
        )
    except ValueError as exc:
        raise Denied(str(exc)) from exc

    append_audit({
        "event": "layer3_outbox_acknowledged",
        "message_id": request.get("message_id"),
        "disposition": request.get("disposition"),
        "acknowledged_now": acknowledged,
    })

    return {
        "ok": True,
        "request_id": request.get("request_id"),
        "operation": "acknowledge_supervisor_message",
        "acknowledged_now": acknowledged,
    }

    
async def local_kernel_call(
    request: dict,
    *,
    run_supervisor_after: bool = False,
) -> dict:
    """Trusted in-process testing entrypoint; bypasses only AF_UNIX transport."""
    await initialize_runtime()

    encoded = (json.dumps(request) + "\n").encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        return {"ok": False, "request_id": "unknown",
                "error": "Request missing or exceeds maximum size."}

    # Retain the same JSON serialization/deserialization boundary as socket calls.
    result = await dispatch_request(json.loads(encoded.decode("utf-8")))

    if run_supervisor_after:
        await run_supervisor_cycle_once()

    return result


def local_kernel_call_sync(
    request: dict,
    *,
    run_supervisor_after: bool = False,
) -> dict:
    """Synchronous trusted in-process test entrypoint."""
    return asyncio.run(local_kernel_call(request, run_supervisor_after=run_supervisor_after))

async def main() -> None:
    await initialize_runtime()

    supervisor_task = asyncio.create_task(
        supervisor_loop(),
        name="arachne-layer2-supervisor",
    )

    layer3_task = None
    if CONFIG.mode == "production":
        layer3_task = asyncio.create_task(
            layer3_loop(),
            name="arachne-layer3-runner",
        )

    try:
        if int(os.environ.get("LISTEN_FDS", "0")) != 1:
            raise RuntimeError(
                "Must run through arachne-kernel.socket (LISTEN_FDS=1)."
            )

        inherited = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
        inherited.setblocking(False)

        server = await asyncio.start_unix_server(handle_client, sock=inherited,
                                                 limit=MAX_REQUEST_BYTES)
        async with server:
            await server.serve_forever()

    finally:
        supervisor_task.cancel()
        try:
            await supervisor_task
        except asyncio.CancelledError:
            pass
        if layer3_task is not None:
            layer3_task.cancel()
            try:
                await layer3_task
            except asyncio.CancelledError:
                pass


if __name__ == "__main__":
    asyncio.run(main())
