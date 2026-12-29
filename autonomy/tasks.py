"""Durable, dependency-aware Layer-3 task storage."""

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def read_jsonl(path: Path) -> List[Dict[str, Any]]:
    records = []
    if not path.exists():
        return records
    for line in path.read_text("utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
            if isinstance(record, dict):
                records.append(record)
        except json.JSONDecodeError:
            continue
    return records


def write_jsonl(path: Path, records: List[Dict[str, Any]]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        for record in records:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _initial_tasks_path() -> Path:
    # autonomy/tasks.py and autonomy/initialtasks.jsonl live together.
    return Path(__file__).resolve().with_name("initialtasks.jsonl")


def ensure_state(layer3_state: Path) -> Dict[str, Path]:
    layer3_state.mkdir(parents=True, exist_ok=True)

    paths = {
        "state": layer3_state,
        "tasks": layer3_state / "tasks.jsonl",
        "completed": layer3_state / "completed.jsonl",
    }

    tasks_path = paths["tasks"]
    completed_path = paths["completed"]

    # Seed only when this is genuinely first initialization. In particular,
    # do not reseed simply because all tasks have been completed.
    if not tasks_path.exists():
        initial_path = _initial_tasks_path()
        initial_tasks = read_jsonl(initial_path)
        if not initial_tasks:
            raise RuntimeError(
                "Initial task list is missing or empty: {}".format(initial_path)
            )
        write_jsonl(tasks_path, initial_tasks)

    completed_path.touch(exist_ok=True)
    return paths


def create_task(
    paths: Dict[str, Path],
    title: str,
    description: str,
    priority: int = 0,
    kind: str = "one_shot",
    pretask_ids: Optional[List[str]] = None,
    eligible_at: Optional[str] = None,
    recurrence: Optional[Dict[str, int]] = None,
        task_id: Optional[str] = None
) -> Dict[str, Any]:
    if kind not in {"one_shot", "recurring"}:
        raise ValueError("kind must be one_shot or recurring")

    task = {
        "task_id": task_id or str(uuid.uuid4()),
        "kind": kind,
        "status": "queued",
        "priority": priority,
        "iteration": 1,
        "created_at": now(),
        "title": title,
        "description": description,
    }
    if pretask_ids:
        task["pretask_ids"] = list(pretask_ids)
    if eligible_at:
        task["eligible_at"] = eligible_at
    if recurrence:
        interval = recurrence.get("interval_seconds")
        if not isinstance(interval, int) or interval < 1:
            raise ValueError("recurrence interval_seconds must be positive")
        task["recurrence"] = {"interval_seconds": interval}

    append_jsonl(paths["tasks"], task)
    return task


def _completed_ids(paths: Dict[str, Path]) -> set:
    return {
        record["task_id"] for record in read_jsonl(paths["completed"])
        if record.get("status") == "completed" and isinstance(record.get("task_id"), str)
    }


def _eligible(task: Dict[str, Any], completed: set, current: str) -> bool:
    return (
        task.get("status") == "queued"
        and task.get("eligible_at", "") <= current
        and all(item in completed for item in task.get("pretask_ids", []))
    )


def choose_next_task(paths: Dict[str, Path]) -> Optional[Dict[str, Any]]:
    current = now()
    completed = _completed_ids(paths)
    print("HERE")
    print(paths["tasks"])
    candidates = [
        task for task in read_jsonl(paths["tasks"])
        if _eligible(task, completed, current)
    ]
    print(candidates)
    if not candidates:
        return None
    return sorted(
        candidates,
        key=lambda task: (-int(task.get("priority", 0)), task["created_at"]),
    )[0]


def mark_running(paths: Dict[str, Path], task_id: str) -> Dict[str, Any]:
    tasks = read_jsonl(paths["tasks"])
    for task in tasks:
        if task.get("task_id") == task_id and task.get("status") == "queued":
            task["status"] = "running"
            task["started_at"] = now()
            write_jsonl(paths["tasks"], tasks)
            return task
    raise RuntimeError("Queued task not found: {}".format(task_id))


def requeue(paths: Dict[str, Path], task_id: str, error: str, attempt_note=None) -> None:
    tasks = read_jsonl(paths["tasks"])
    for task in tasks:
        if task.get("task_id") == task_id:
            task.update(status="queued", last_error=error, last_attempt_at=now())

            if attempt_note:
                journal = task.setdefault("attempt_journal", [])
                journal.append({
                    "at": datetime.now(timezone.utc).isoformat(),
                    "reason": reason[:1_500],
                    "note": attempt_note[:8_000],
                })
                task["attempt_journal"] = journal[-3:]

                # Make it available in the normal prompt context.
                task["description"] = (
                    task["description"].split("\n\n## Prior failed attempt")[0].rstrip()
                    + "\n\n"
                    + "\n\n".join(item["note"] for item in task["attempt_journal"])
                )
            
            write_jsonl(paths["tasks"], tasks)
            return
    raise RuntimeError("Task not found: {}".format(task_id))


def complete(
    paths: Dict[str, Path],
    task: Dict[str, Any],
    report: str,
    artifacts: Optional[List[Dict[str, Any]]] = None,
) -> None:
    tasks = [item for item in read_jsonl(paths["tasks"])
             if item.get("task_id") != task["task_id"]]
    write_jsonl(paths["tasks"], tasks)

    completed_at = now()
    append_jsonl(paths["completed"], {
        "record_id": str(uuid.uuid4()),
        "task_id": task["task_id"],
        "status": "completed",
        "started_at": task.get("started_at"),
        "completed_at": completed_at,
        "report": report,
        "artifacts": artifacts or [],
    })

    if task.get("kind") == "recurring":
        interval = task.get("recurrence", {}).get("interval_seconds")
        if not interval:
            return
        successor = dict(task)
        successor.update(
            task_id=str(uuid.uuid4()),
            status="queued",
            iteration=int(task.get("iteration", 1)) + 1,
            created_at=completed_at,
            eligible_at=(datetime.fromisoformat(completed_at) +
                         timedelta(seconds=interval)).isoformat(),
        )
        successor.pop("started_at", None)
        append_jsonl(paths["tasks"], successor)
        
def create_task_batch(
    paths: Dict[str, Path],
    proposals: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    existing_ids = {
        task.get("task_id") for task in read_jsonl(paths["tasks"])
    } | _completed_ids(paths)

    local_ids = {}
    for proposal in proposals:
        local_id = proposal.get("local_id")
        if isinstance(local_id, str) and local_id:
            if local_id in local_ids:
                raise ValueError("Duplicate proposed local_id: {}".format(local_id))
            local_ids[local_id] = str(uuid.uuid4())

    created = []
    for proposal in proposals:
        refs = proposal.get("pretask_ids", [])
        resolved = []
        for ref in refs:
            if not isinstance(ref, str):
                raise ValueError("pretask_ids must contain strings")
            if ref.startswith("new:"):
                local_id = ref[4:]
                if local_id not in local_ids:
                    raise ValueError("Unknown proposed pretask: {}".format(ref))
                resolved.append(local_ids[local_id])
            elif ref in existing_ids:
                resolved.append(ref)
            else:
                raise ValueError("Unknown existing pretask: {}".format(ref))

        task = create_task(
            paths=paths,
            title=str(proposal["title"])[:200],
            description=str(proposal["description"])[:8000],
            priority=max(0, min(10, int(proposal.get("priority", 0)))),
            pretask_ids=resolved or None,
        )
        if proposal.get("local_id") in local_ids:
            # `create_task` currently generates its own UUID, so modify it
            # to accept an optional task_id= argument before using this.
            pass
        created.append(task)

    return created

def find_task_by_source_message(paths, message_id):
    for task in read_jsonl(paths["tasks"]):
        if task.get("source_message_id") == message_id:
            return task
    return None

def create_imported_task(paths, task_spec, message_id):
    existing = find_task_by_source_message(paths, message_id)
    if existing is not None:
        return existing

    task = dict(task_spec)
    task["task_id"] = str(uuid.uuid5(
        uuid.NAMESPACE_URL,
        "arachne:supervisor-outbox:" + message_id,
    ))
    task["source_message_id"] = message_id
    task["status"] = "queued"
    task["created_at"] = datetime.now(timezone.utc).isoformat()
    task["iteration"] = 1

    append_jsonl(paths["tasks"], task)  # use your existing locked/atomic writer
    return task
