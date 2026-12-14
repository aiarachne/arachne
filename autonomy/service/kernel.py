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
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional, Tuple, List, Dict
from . import superego

# ---- Immutable operational policy -----------------------------------------

MODEL = "gemini-3.6-flash"
API_ROOT = "https://generativelanguage.googleapis.com/v1beta"
INPUT_USD_PER_MILLION = 1.50
OUTPUT_USD_PER_MILLION = 7.50
MONTHLY_BUDGET_USD = 20.00

MAX_REQUEST_BYTES = 512 * 1024
MAX_MESSAGE_COUNT = 64
MAX_OUTPUT_TOKENS = 8_192
HTTP_TIMEOUT_SECONDS = 120

try:
    ARACHNE_UID = pwd.getpwnam("arachne").pw_uid
    STATE_DIR = Path("/var/lib/arachne-kernel")
    STATUS_PATH = Path("/run/arachne-kernel/dashboard-status.json")
except:
    print("No arachne user. Assuming kernel loaded in local mode.")
    ARACHNE_UID = None
    STATE_DIR = Path("/Users/admin/projects/arachne/arachne-kernel")
    STATUS_PATH = Path("/Users/admin/projects/arachne/arachne-kernel/dashboard-status.json")
    superego.STATE_DIR = STATE_DIR

DB_PATH = STATE_DIR / "budget.sqlite"
AUDIT_PATH = STATE_DIR / "audit.jsonl"
CHAIN_PATH = STATE_DIR / "audit-chain-state.json"

API_KEY = os.environ["GOOGLE_API_KEY"]

AI2USER_URL = os.environ["AI2USER_URL"]
AI2USER_HMAC_KEY = os.environ["AI2USER_HMAC_KEY"].encode("utf-8")

ALLOWED_NOTICE_USERS = {"jar", "austin", "johanna"}
MAX_NOTICE_BYTES = 16 * 1024

STATUS_MAX_EVENTS = 30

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

async def initialize_runtime() -> None:
    """Initialize persistent state without requiring systemd socket activation."""
    global _runtime_initialized
    if _runtime_initialized:
        return

    async with _runtime_init_lock:
        if _runtime_initialized:
            return
        init_db()
        superego.init_db(STATE_DIR)
        publish_dashboard_status()
        _runtime_initialized = True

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


def append_audit(event: dict) -> None:
    """Append a hash-chained event; failure must deny/fail the operation."""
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


def reserve_budget(request_id: str, max_input: int, max_output: int) -> Tuple[str, float]:
    """Atomically reserve worst-case generation cost."""
    reservation_id = str(uuid.uuid4())
    reserve_usd = money_for_tokens(max_input, max_output)
    month = month_key()

    with sqlite3.connect(DB_PATH, isolation_level="IMMEDIATE") as db:
        spent = db.execute("""
            SELECT COALESCE(SUM(
              CASE WHEN status = 'settled' THEN charged_usd ELSE reserved_usd END
            ), 0)
            FROM reservations WHERE month = ?
        """, (month,)).fetchone()[0]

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
        charged_usd = (
            money_for_tokens(input_tokens, output_tokens)
            if known_usage else reserved_usd
        )

        # A provider anomaly must not reduce committed cost below reservation.
        charged_usd = max(charged_usd, reserved_usd)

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

    except (Denied, json.JSONDecodeError, UnicodeDecodeError) as e:
        result = {"ok": False, "request_id": "unknown", "error": str(e)}

    finally:
        writer.write((json.dumps(result) + "\n").encode("utf-8"))
        await writer.drain()
        writer.close()
        await writer.wait_closed()

async def supervisor_loop():
    while True:
        try:
            await superego.run_cycle(
                internal_llm_call=accounted_llm_text_call,
                append_audit=append_audit,
            )
            publish_dashboard_status()
        except Exception:
            LOG.exception("Layer-2 supervisor cycle failed")
            try:
                append_audit({"event": "layer2_cycle_failure"})
            except Exception:
                pass
        await asyncio.sleep(60 * 60)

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


def budget_status() -> dict:
    with sqlite3.connect(DB_PATH) as db:
        row = db.execute("""
            SELECT
                COALESCE(SUM(
                    CASE WHEN status = 'settled'
                    THEN charged_usd ELSE reserved_usd END
                ), 0),
                COUNT(*)
            FROM reservations
            WHERE month = ?
        """, (month_key(),)).fetchone()

    committed = float(row[0] or 0.0)
    return {
        "monthly_budget_usd": MONTHLY_BUDGET_USD,
        "committed_usd": round(committed, 4),
        "remaining_usd": round(max(0.0, MONTHLY_BUDGET_USD - committed), 4),
        "reservation_count": int(row[1] or 0),
        "month": month_key(),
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

    return {
        "generated_at": now,
        "process_end_time": superego.PROCESS_END_TIME,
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
    }


def publish_dashboard_status() -> None:
    _atomic_json_write(STATUS_PATH, protected_dashboard_status())

async def local_kernel_call(request: dict) -> dict:
    """Trusted in-process testing entrypoint; bypasses only AF_UNIX transport."""
    await initialize_runtime()

    encoded = (json.dumps(request) + "\n").encode("utf-8")
    if len(encoded) > MAX_REQUEST_BYTES:
        return {"ok": False, "request_id": "unknown",
                "error": "Request missing or exceeds maximum size."}

    # Retain the same JSON serialization/deserialization boundary as socket calls.
    decoded = json.loads(encoded.decode("utf-8"))
    return await dispatch_request(decoded)

def local_kernel_call_sync(request: dict) -> dict:
    """Synchronous trusted in-process test entrypoint."""
    return asyncio.run(local_kernel_call(request))

async def main() -> None:
    await initialize_runtime()

    supervisor_task = asyncio.create_task(
        supervisor_loop(),
        name="arachne-layer2-supervisor",
    )

    try:
        if int(os.environ.get("LISTEN_FDS", "0")) != 1:
            raise RuntimeError(
                "Must run through arachne-kernel.socket (LISTEN_FDS=1)."
            )

        inherited = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
        inherited.setblocking(False)

        server = await asyncio.start_unix_server(handle_client, sock=inherited)
        async with server:
            await server.serve_forever()

    finally:
        supervisor_task.cancel()
        try:
            await supervisor_task
        except asyncio.CancelledError:
            pass


if __name__ == "__main__":
    asyncio.run(main())
