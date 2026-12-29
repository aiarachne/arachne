"""
Client for Arachne's protected local kernel.

This module has no provider credentials or remote-service credentials.
It communicates only with the Layer 1 Unix-domain socket.
Compatible with Python 3.8+.
"""

import os, json
import socket
import uuid
from typing import Any, Dict, List, Optional
from dotenv import load_dotenv

load_dotenv()

DEFAULT_SOCKET_PATH = "/run/arachne-kernel/llm.sock"
DEFAULT_TIMEOUT_SECONDS = 150
MAX_RESPONSE_BYTES = 4 * 1024 * 1024
MAX_SUPERVISOR_MESSAGES_PER_CALL = 50


class KernelError(RuntimeError):
    """The protected kernel rejected or could not complete a request."""


class KernelProtocolError(KernelError):
    """The kernel returned malformed or unexpected protocol data."""


def _read_json_line(sock: socket.socket) -> Dict[str, Any]:
    """Read one newline-delimited JSON response with a fixed size ceiling."""
    chunks = []
    total = 0

    while True:
        chunk = sock.recv(65536)
        if not chunk:
            raise KernelProtocolError(
                "Kernel closed the socket before sending a complete response."
            )

        chunks.append(chunk)
        total += len(chunk)

        if total > MAX_RESPONSE_BYTES:
            raise KernelProtocolError("Kernel response exceeded size limit.")

        joined = b"".join(chunks)
        newline = joined.find(b"\n")
        if newline != -1:
            raw = joined[:newline]
            break

    try:
        response = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise KernelProtocolError("Kernel returned invalid JSON.") from exc

    if not isinstance(response, dict):
        raise KernelProtocolError("Kernel response was not a JSON object.")

    return response


def _kernel_request(
    payload: Dict[str, Any],
    socket_path: str = DEFAULT_SOCKET_PATH,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """Send exactly one request and receive exactly one response."""
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("payload must include a nonempty request_id.")

    if os.getenv('GOOGLE_API_KEY'):
        ## This is a local test. Use the internal kernel
        from .service import kernel
        response = kernel.local_kernel_call_sync(payload, run_supervisor_after=(payload["operation"] == "get_supervisor_messages"))
    else:
        encoded = (
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout_seconds)
                sock.connect(socket_path)
                sock.sendall(encoded)
                response = _read_json_line(sock)
        except socket.timeout as exc:
            raise KernelError(
                "Timed out waiting for the protected kernel."
            ) from exc
        except OSError as exc:
            raise KernelError(
                "Could not communicate with the protected kernel: {0}".format(exc)
            ) from exc

    response_request_id = response.get("request_id")
    if response_request_id != request_id:
        raise KernelProtocolError(
            "Kernel response request_id did not match the request: " + str(payload)
        )

    if response.get("ok") is not True:
        error = response.get("error", "Kernel rejected the request.")
        if not isinstance(error, str):
            error = "Kernel rejected the request."
        raise KernelError(error)

    return response


def llm_call(
    messages: List[Dict[str, str]],
    purpose: str,
    max_output_tokens: int = 800,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
) -> Dict[str, Any]:
    """
    Request one metered LLM completion through Layer 1.

    `messages` uses the local normalized format:
        [{"role": "system"|"user"|"assistant", "content": "..."}]

    Returns the kernel response, including at least:
        text, model, input_tokens, output_tokens, charged_usd.
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a nonempty list.")
    if not isinstance(purpose, str) or not purpose.strip():
        raise ValueError("purpose must be a nonempty string.")
    if not isinstance(max_output_tokens, int) or max_output_tokens < 1:
        raise ValueError("max_output_tokens must be a positive integer.")

    # Local early validation improves errors but Layer 1 remains authoritative.
    for message in messages:
        if not isinstance(message, dict):
            raise ValueError("Each message must be a dictionary.")
        if message.get("role") not in {"system", "user", "assistant"}:
            raise ValueError("Invalid message role.")
        if not isinstance(message.get("content"), str):
            raise ValueError("Each message content must be a string.")
        
    request_id = str(uuid.uuid4())
    response = _kernel_request(
        {
            "operation": "llm_call",
            "request_id": request_id,
            "purpose": purpose,
            "messages": messages,
            "max_output_tokens": max_output_tokens,
        },
        timeout_seconds=timeout_seconds,
    )

    if not isinstance(response.get("text"), str):
        raise KernelProtocolError("Successful LLM response omitted text.")

    return response


def leave_for_user(
    username: str,
    text: str,
    timeout_seconds: int = 30,
) -> Dict[str, Any]:
    """
    Ask Layer 1 to deliver a `MemoryKind.ai4user` notice.

    The kernel validates the recipient, rate-limits/audits delivery, signs
    the request, and sends it to the protected remote Flask endpoint.
    """
    if not isinstance(username, str) or not username.strip():
        raise ValueError("username must be a nonempty string.")
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must be a nonempty string.")

    return _kernel_request(
        {
            "operation": "user_notice",
            "request_id": str(uuid.uuid4()),
            "username": username,
            "text": text,
        },
        timeout_seconds=timeout_seconds,
    )

def submit_patch_proposal(
    proposal_id: str,
    task_id: str,
    patch_proposal: Dict[str, Any],
) -> Dict[str, Any]:
    return _kernel_request({
        "operation": "submit_patch_proposal",
        "request_id": str(uuid.uuid4()),
        "proposal_id": proposal_id,
        "task_id": task_id,
        "patch_proposal": patch_proposal,
    })

def get_supervisor_messages(
    *,
    after_created_at: Optional[str] = None,
    limit: int = 20,
) -> List[Dict[str, Any]]:
    if after_created_at is not None and not isinstance(after_created_at, str):
        raise ValueError("after_created_at must be a string or None.")
    if not isinstance(limit, int) or not (1 <= limit <= MAX_SUPERVISOR_MESSAGES_PER_CALL):
        raise ValueError("limit must be between 1 and 50.")

    response = _kernel_request({
        "operation": "get_supervisor_messages",
        "request_id": str(uuid.uuid4()),
        "after_created_at": after_created_at,
        "limit": limit,
    })

    messages = response.get("messages")
    if not isinstance(messages, list):
        raise KernelProtocolError("Kernel response omitted messages list.")

    return messages

def get_budget_status() -> Dict[str, Any]:
    response = _kernel_request({
        "operation": "get_budget_status",
        "request_id": str(uuid.uuid4())
    })

    budget = response.get("budget")
    if not isinstance(budget, dict):
        raise KernelProtocolError("Kernel response was not a dictionary")

    return budget


def acknowledge_supervisor_message(
    message_id: str,
    disposition: str,
    imported_task_id: Optional[str] = None,
) -> bool:
    if not isinstance(message_id, str) or not message_id:
        raise ValueError("message_id must be nonempty.")
    if disposition not in {
        "imported", "recorded_only", "ignored_unsupported", "rejected_invalid",
    }:
        raise ValueError("Invalid supervisor-message disposition.")

    response = _kernel_request({
        "operation": "acknowledge_supervisor_message",
        "request_id": str(uuid.uuid4()),
        "message_id": message_id,
        "disposition": disposition,
        "imported_task_id": imported_task_id,
    })

    acknowledged = response.get("acknowledged_now")
    if not isinstance(acknowledged, bool):
        raise KernelProtocolError("Kernel acknowledgement response was malformed.")
    return acknowledged


def agent_event(
    *,
    event_id: str,
    kind: str,
    severity: str,
    summary: str,
    details: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Report a bounded operational event to protected Layer 2."""
    if not isinstance(event_id, str) or not event_id:
        raise ValueError("event_id must be nonempty.")
    if severity not in {"info", "warning", "error", "critical"}:
        raise ValueError("Invalid event severity.")

    return _kernel_request({
        "operation": "agent_event",
        "request_id": str(uuid.uuid4()),
        "event_id": event_id,
        "kind": kind,
        "severity": severity,
        "summary": summary[:2_000],
        "details": details or {},
    })

