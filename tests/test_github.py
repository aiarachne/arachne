import tempfile
import unittest
from pathlib import Path

from autonomy.github import _safe_files


class GithubSafetyTests(unittest.TestCase):
    def test_accepts_relative_file(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "x.py").write_text("x = 1\n")
            self.assertEqual(_safe_files(repo, ["x.py"]), ["x.py"])

    def test_rejects_escape(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                _safe_files(Path(directory), ["../../etc/passwd"])

    def test_rejects_empty_files(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                _safe_files(Path(directory), [])
