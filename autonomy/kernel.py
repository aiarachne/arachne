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
from typing import Optional, Tuple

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

STATE_DIR = Path("/var/lib/arachne-kernel")
DB_PATH = STATE_DIR / "budget.sqlite"
AUDIT_PATH = STATE_DIR / "audit.jsonl"
CHAIN_PATH = STATE_DIR / "audit-chain-state.json"

ARACHNE_UID = pwd.getpwnam("arachne").pw_uid
API_KEY = os.environ["GOOGLE_API_KEY"]  # Set this in secrets.env.

AI2USER_URL = os.environ["AI2USER_URL"]
AI2USER_HMAC_KEY = os.environ["AI2USER_HMAC_KEY"].encode("utf-8")

ALLOWED_NOTICE_USERS = {"jar", "austin", "johanna"}
MAX_NOTICE_BYTES = 16 * 1024

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    stream=sys.stderr,
)
LOG = logging.getLogger("arachne-kernel")

class Denied(Exception):
    """A safe, expected request denial."""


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


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    reservation_id = None
    request_id = "unknown"

    try:
        sock = writer.get_extra_info("socket")
        pid, uid, gid = struct.unpack(
            "3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        )

        if uid != ARACHNE_UID:
            raise Denied("Unauthorized Unix-socket caller.")

        raw = await asyncio.wait_for(reader.readline(), timeout=30)
        if not raw or len(raw) > MAX_REQUEST_BYTES:
            raise Denied("Request missing or exceeds maximum size.")

        request = json.loads(raw.decode("utf-8"))
        operation = request.get("operation", "llm_call")

        if operation == "user_notice":
            result = await handle_user_notice(request)
            return

        if operation != "llm_call":
            raise Denied("Unknown kernel operation.")

        request_id, payload, max_output = validate_and_convert(request)

        # Actual prompt token count before any billable generation.
        count = await run_blocking(gemini_request, "countTokens", {
            "contents": payload["contents"],
            **({"systemInstruction": payload["systemInstruction"]}
               if "systemInstruction" in payload else {}),
        })
        input_tokens = count.get("totalTokens")
        if not isinstance(input_tokens, int) or input_tokens < 0:
            raise Denied("Gemini countTokens returned invalid usage.")

        reservation_id, reserved_usd = reserve_budget(
            request_id, input_tokens, max_output
        )

        try:
            response = await run_blocking(
                gemini_request, "generateContent", payload
            )
        except Exception:
            # Generation outcome/cost may be uncertain: retain reservation.
            settle_budget(reservation_id, request_id, None, None)
            reservation_id = None
            raise

        actual_input, actual_output = usage_from(response)
        charged_usd = settle_budget(
            reservation_id, request_id, actual_input, actual_output
        )
        reservation_id = None

        result = {
            "ok": True,
            "request_id": request_id,
            "model": MODEL,
            "text": extract_text(response),
            "input_tokens": actual_input,
            "output_tokens": actual_output,
            "charged_usd": charged_usd,
            "remaining_usd": None,  # Add a ledger query if Layer 3 needs this.
        }

    except (Denied, json.JSONDecodeError, UnicodeDecodeError) as e:
        result = {"ok": False, "request_id": request_id, "error": str(e)}
        try:
            append_audit({"event": "request_denied", "request_id": request_id,
                          "reason": str(e)})
        except Exception:
            pass
    except Exception as e:
        # Full details go only to journald; Layer 3 gets no internals.
        LOG.exception("Kernel failure for request_id=%r", request_id)

        result = {
            "ok": False,
            "request_id": request_id,
            "error": "Kernel failure.",
        }

        try:
            append_audit({
                "event": "kernel_failure",
                "request_id": request_id,
                "exception_type": type(e).__name__,
            })
        except Exception:
            LOG.exception("Could not append kernel-failure audit event")
    finally:
        try:
            writer.write((json.dumps(result) + "\n").encode("utf-8"))
            await writer.drain()
        except (ConnectionError, BrokenPipeError, ConnectionResetError):
            LOG.info("Client disconnected before response could be delivered.")
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, BrokenPipeError, ConnectionResetError):
                pass


async def main() -> None:
    init_db()

    # systemd socket activation convention: first inherited FD is descriptor 3.
    if int(os.environ.get("LISTEN_FDS", "0")) != 1:
        raise RuntimeError("Must run through arachne-kernel.socket (LISTEN_FDS=1).")

    inherited = socket.fromfd(3, socket.AF_UNIX, socket.SOCK_STREAM)
    inherited.setblocking(False)

    server = await asyncio.start_unix_server(handle_client, sock=inherited)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
