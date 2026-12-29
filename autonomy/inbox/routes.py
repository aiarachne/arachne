import hashlib
import hmac
import json
from datetime import datetime

from flask import Blueprint, current_app, jsonify, request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .db import InboxEventRow

ai2user_bp = Blueprint("ai2user", __name__)

ALLOWED_AI_USERS = {"jar", "austin", "johanna"}
MAX_NOTICE_BYTES = 16 * 1024
MAX_POLL_LIMIT = 100


def _authorized_sync_client():
    supplied = request.headers.get("Authorization", "")
    expected = "Bearer " + os.getenv("AUTONOMY_SYNC_TOKEN")
    return hmac.compare_digest(supplied, expected)


@ai2user_bp.post("/ai2user")
def receive_ai2user():
    raw_body = request.get_data(cache=False)
    if len(raw_body) > MAX_NOTICE_BYTES + 2048:
        return jsonify(error="request too large"), 413

    supplied = request.headers.get("X-Arachne-Signature", "")
    secret = os.getenv("AI2USER_HMAC_KEY").encode("utf-8")
    expected = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()

    if not hmac.compare_digest(supplied, expected):
        return jsonify(error="unauthorized"), 401

    try:
        payload = json.loads(raw_body.decode("utf-8"))
        notice_id = payload["notice_id"]
        username = payload["username"]
        text = payload["text"]
        created_at = datetime.fromisoformat(
            payload["created_at"].replace("Z", "+00:00")
        )
    except (KeyError, TypeError, ValueError, UnicodeDecodeError,
            json.JSONDecodeError):
        return jsonify(error="invalid request"), 400

    if (
        not isinstance(notice_id, str) or not notice_id
        or len(notice_id) > 128
        or username not in ALLOWED_AI_USERS
        or not isinstance(text, str) or not text.strip()
        or len(text.encode("utf-8")) > MAX_NOTICE_BYTES
    ):
        return jsonify(error="invalid notice"), 400

    Session = current_app.autonomy_inbox_session_factory
    with Session() as session:
        event = InboxEventRow(
            notice_id=notice_id,
            username=username,
            text=text,
            created_at=created_at,
            source="autonomous_arachne",
            metadata_json={
                "delivery_channel": "arachne_kernel",
                "received_at": datetime.utcnow().isoformat() + "Z",
            },
        )
        session.add(event)
        try:
            session.commit()
        except IntegrityError:
            # Same notice_id means successful prior delivery, not an error.
            session.rollback()
            existing = session.scalar(
                select(InboxEventRow).where(
                    InboxEventRow.notice_id == notice_id
                )
            )
            return jsonify(
                ok=True,
                duplicate=True,
                sequence=existing.sequence,
            ), 200

    return jsonify(ok=True, sequence=event.sequence), 201


@ai2user_bp.get("/autonomy/inbox")
def poll_autonomy_inbox():
    if not _authorized_sync_client():
        return jsonify(error="unauthorized"), 401

    try:
        after = max(0, int(request.args.get("after", "0")))
        limit = min(
            MAX_POLL_LIMIT,
            max(1, int(request.args.get("limit", "50"))),
        )
    except ValueError:
        return jsonify(error="invalid cursor"), 400

    Session = current_app.autonomy_inbox_session_factory
    with Session() as session:
        rows = session.scalars(
            select(InboxEventRow)
            .where(InboxEventRow.sequence > after)
            .order_by(InboxEventRow.sequence)
            .limit(limit)
        ).all()

    events = [{
        "sequence": row.sequence,
        "notice_id": row.notice_id,
        "username": row.username,
        "text": row.text,
        "created_at": row.created_at.isoformat() + "Z",
        "source": row.source,
        "metadata": row.metadata_json,
    } for row in rows]

    return jsonify(
        events=events,
        next_after=(events[-1]["sequence"] if events else after),
    )
