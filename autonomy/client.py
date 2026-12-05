"""
Client for Arachne's protected local kernel.

This module has no provider credentials or remote-service credentials.
It communicates only with the Layer 1 Unix-domain socket.
Compatible with Python 3.8+.
"""

import json
import socket
import uuid
from typing import Any, Dict, List, Optional


DEFAULT_SOCKET_PATH = "/run/arachne-kernel/llm.sock"
DEFAULT_TIMEOUT_SECONDS = 150
MAX_RESPONSE_BYTES = 4 * 1024 * 1024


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
            "Kernel response request_id did not match the request."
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
A minimal use example:

from autonomy.client import KernelError, leave_for_user, llm_call

try:
    result = llm_call(
        purpose="initial-agent-test",
        messages=[
            {
                "role": "system",
                "content": "You are a careful autonomous assistant.",
            },
            {
                "role": "user",
                "content": "Give a one-sentence test response.",
            },
        ],
        max_output_tokens=128,
    )
    print(result["text"])
    print("Cost: ${:.6f}".format(result["charged_usd"]))

    leave_for_user(
        "jar",
        "Layer 3 successfully completed its first protected-kernel test.",
    )
except KernelError as exc:
    print("Kernel request failed:", exc)
