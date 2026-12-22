import os, requests
from datetime import datetime

from sqlalchemy import select
from dotenv import load_dotenv

import memory
from .db import ImportedInboxEventRow, SyncStateRow

load_dotenv()

def _parse_datetime(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def import_event_to_memory(app, event):
    """Import one server inbox event into this installation's memory store."""

    # A stable ID makes the memory-side operation naturally idempotent,
    # assuming add_memory respects supplied memory IDs.
    memory_id = "autonomy-inbox:" + event["notice_id"]

    record = memory.models.MemoryRecord(
        memory_id=memory_id,
        user_id=event["username"],
        kind="ai4user",
        content=event["text"],
        summary=event["text"][:400],
        created_at=_parse_datetime(event["created_at"]),
        source=event.get("source", "autonomous_arachne"),
        importance=0.6,
        confidence=0.8,
        tags=["for_user", "autonomous_arachne"],
        metadata={
            **event.get("metadata", {}),
            "notice_id": event["notice_id"],
            "inbox_sequence": event["sequence"],
            "delivery_channel": "autonomy_inbox_sync",
        },
    )

    app.memory_store.add_memory(record)
    return record.memory_id


def sync_autonomy_inbox(app, max_pages=10):
    """
    Fetch and import inbox events.

    Raises on network, authentication, malformed-response, or memory errors.
    A failed event is deliberately not skipped.
    """
    base_url = os.getenv("AUTONOMY_INBOX_URL").rstrip("/")
    token = os.getenv("AUTONOMY_SYNC_TOKEN")
    client_id = os.getenv("AUTONOMY_SYNC_CLIENT_ID", "default")
    page_size = os.getenv("AUTONOMY_SYNC_PAGE_SIZE", 50)

    session_factory = app.autonomy_inbox_session_factory

    with session_factory() as db:
        state = db.get(SyncStateRow, client_id)
        if state is None:
            state = SyncStateRow(client_id=client_id, last_sequence=0)
            db.add(state)
            db.commit()
        after = state.last_sequence

    headers = {"Authorization": "Bearer " + token}
    imported_count = 0

    for _ in range(max_pages):
        response = requests.get(
            base_url + "/autonomy/inbox",
            params={"after": after, "limit": page_size},
            headers=headers,
            timeout=(5, 30),
        )
        response.raise_for_status()

        payload = response.json()
        events = payload.get("events")
        if not isinstance(events, list):
            raise ValueError("Autonomy inbox returned invalid events payload")

        if not events:
            break

        for event in events:
            required = {"sequence", "notice_id", "username", "text", "created_at"}
            if not isinstance(event, dict) or not required.issubset(event):
                raise ValueError("Autonomy inbox returned malformed event")

            sequence = event["sequence"]
            notice_id = event["notice_id"]

            if not isinstance(sequence, int) or sequence <= after:
                raise ValueError("Autonomy inbox returned invalid sequence")

            # First consult the durable local import ledger.
            with session_factory() as db:
                already_imported = db.get(ImportedInboxEventRow, notice_id)

            if already_imported is None:
                memory_id = import_event_to_memory(app, event)

                # Only record success after memory insertion succeeds.
                with session_factory() as db:
                    existing = db.get(ImportedInboxEventRow, notice_id)
                    if existing is None:
                        db.add(ImportedInboxEventRow(
                            notice_id=notice_id,
                            sequence=sequence,
                            memory_id=memory_id,
                        ))
                        db.commit()

            # Advance only after the event is known imported.
            with session_factory() as db:
                state = db.get(SyncStateRow, client_id)
                if sequence > state.last_sequence:
                    state.last_sequence = sequence
                    db.commit()

            after = sequence
            imported_count += 1

        if len(events) < page_size:
            break

    return {
        "imported_or_confirmed": imported_count,
        "last_sequence": after,
    }
