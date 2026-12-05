import hashlib
import hmac
import json
import os
from datetime import datetime
import memory

from flask import Blueprint, current_app, jsonify, request

ai2user_bp = Blueprint("ai2user", __name__)

ALLOWED_AI_USERS = {"jar", "austin", "johanna"}
MAX_NOTICE_BYTES = 16 * 1024


@ai2user_bp.post("/ai2user")
def ai2user():
    raw_body = request.get_data(cache=False)

    if len(raw_body) > MAX_NOTICE_BYTES + 2048:
        return jsonify(error="request too large"), 413

    supplied_signature = request.headers.get("X-Arachne-Signature", "")
    secret = current_app.config["AI2USER_HMAC_KEY"].encode("utf-8")
    expected_signature = hmac.new(
        secret, raw_body, hashlib.sha256
    ).hexdigest()

    if not hmac.compare_digest(supplied_signature, expected_signature):
        return jsonify(error="unauthorized"), 401

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        notice_id = payload["notice_id"]
        username = payload["username"]
        text = payload["text"]
        created_at = datetime.fromisoformat(
            payload["created_at"].replace("Z", "+00:00")
        )
    except (KeyError, TypeError, ValueError, UnicodeDecodeError, json.JSONDecodeError):
        return jsonify(error="invalid request"), 400

    if (
        not isinstance(notice_id, str)
        or not notice_id
        or len(notice_id) > 128
        or username not in ALLOWED_AI_USERS
        or not isinstance(text, str)
        or not text.strip()
        or len(text.encode("utf-8")) > MAX_NOTICE_BYTES
    ):
        return jsonify(error="invalid notice"), 400

    record = memory.models.MemoryRecord(
        memory_id="",
        user_id=username,
        kind="ai4user",
        content=text,
        summary=text[:400],
        created_at=created_at,
        source="autonomous_arachne",
        importance=0.6,
        confidence=0.8,
        tags=["for_user", "autonomous_arachne"],
        metadata={
            "notice_id": notice_id,
            "delivery_channel": "arachne_kernel",
            "received_at": datetime.utcnow().isoformat() + "Z",
        },
    )

    current_app.memory_store.add_memory(record)
    return jsonify(ok=True, memory_id=record.memory_id), 201
