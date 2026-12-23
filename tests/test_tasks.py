import tempfile
import unittest
from pathlib import Path

from autonomy import tasks


def empty_task_state(home: Path):
    """Create a deliberately unseeded task state for isolated unit tests."""
    home.mkdir(parents=True, exist_ok=True)

    # Presence of this file tells ensure_state this is not first initialization.
    (home / "tasks.jsonl").touch()
    return tasks.ensure_state(home)


class TaskTests(unittest.TestCase):
    def test_posttask_waits_for_pretask(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = empty_task_state(Path(directory))
            tasks.choose_next_task(paths) ## TESTING

            pre = tasks.create_task(paths, "Research", "Inspect system.")
            post = tasks.create_task(
                paths,
                "Implement",
                "Make change.",
                pretask_ids=[pre["task_id"]],
            )

            print(paths)
            self.assertEqual(
                tasks.choose_next_task(paths)["task_id"],
                pre["task_id"],
            )

            running = tasks.mark_running(paths, pre["task_id"])
            tasks.complete(paths, running, "Done.")

            self.assertEqual(
                tasks.choose_next_task(paths)["task_id"],
                post["task_id"],
            )

    def test_recurrence_creates_distinct_successor(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = empty_task_state(Path(directory))

            task = tasks.create_task(
                paths,
                "Weekly review",
                "Review.",
                kind="recurring",
                recurrence={"interval_seconds": 3600},
            )

            running = tasks.mark_running(paths, task["task_id"])
            tasks.complete(paths, running, "Done.")

            queued = tasks.read_jsonl(paths["tasks"])
            print(queued)
            self.assertEqual(len(queued), 1)

            successor = queued[0]
            self.assertNotEqual(successor["task_id"], task["task_id"])
            self.assertEqual(successor["iteration"], 2)
            self.assertEqual(successor["status"], "queued")
            self.assertIn("eligible_at", successor)

    def test_initial_state_is_seeded_once(self):
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)

            paths = tasks.ensure_state(home)
            seeded = tasks.read_jsonl(paths["tasks"])

            self.assertGreater(len(seeded), 0)
            self.assertTrue(all(item["status"] == "queued" for item in seeded))

            # A second initialization must not duplicate the seed list.
            paths = tasks.ensure_state(home)
            self.assertEqual(
                len(tasks.read_jsonl(paths["tasks"])),
                len(seeded),
            )


if __name__ == "__main__":
    unittest.main()
