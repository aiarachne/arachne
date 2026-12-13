import json
import os
from pathlib import Path
from datetime import datetime, timezone

LAYER3_HOME = Path(os.environ.get(
    "ARACHNE_HOME",
    "/media/jrising/common/arachne/layer3/home",
))
PROTECTED_STATUS_PATH = Path(os.environ.get(
    "ARACHNE_DASHBOARD_STATUS",
    "/run/arachne-kernel/dashboard-status.json",
))


def read_jsonl(path: Path, limit: int = 200):
    if not path.exists():
        return []

    rows = []
    try:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                try:
                    value = json.loads(line)
                    if isinstance(value, dict):
                        rows.append(value)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []

    return rows[-limit:]


def protected_status():
    try:
        return json.loads(PROTECTED_STATUS_PATH.read_text("utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "available": False,
            "error": "Protected monitoring snapshot is unavailable.",
        }


def snapshot():
    state = LAYER3_HOME / "state"
    tasks = read_jsonl(state / "tasks.jsonl", 500)
    completed = read_jsonl(state / "completed.jsonl", 100)
    activity = read_jsonl(state / "activity.jsonl", 100)

    counts = {"queued": 0, "running": 0, "completed": 0, "other": 0}
    for task in tasks:
        status = task.get("status", "other")
        counts[status if status in counts else "other"] += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "protected": protected_status(),
        "tasks": {
            "counts": counts,
            "items": sorted(
                tasks,
                key=lambda task: (
                    task.get("status") != "running",
                    -int(task.get("priority", 0)),
                    task.get("eligible_at", ""),
                ),
            )[:100],
            "recent_completed": completed[-20:][::-1],
        },
        "activity": activity[-50:][::-1],
    }
