"""Tests for the "gone" thread check of the generated workflow (ci/pr-review.yml.in, the step that reads the review threads).

The jq program is taken from the source workflow and run with real jq, over the changed-files list the gate writes. A thread
is gone only when it is outdated and its file is no longer in the PR; a path compares the same way the list was written (a
newline or carriage return in a name is "?"), so a file whose name holds a newline and is still in the PR is not gone.
"""
import json, subprocess, tempfile, unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parent.parent / "pr-review.yml.in"


def gone_program(source_text):
    """The jq program of the gone check: the single-quoted argument that follows --rawfile c in its line."""
    line = next(ln for ln in source_text.splitlines() if "--rawfile c" in ln and "gone: (" in ln)
    start = line.index("'", line.index("--rawfile c")) + 1
    return line[start:line.index("' \"$OUT\"", start)]


def run_gone(program, changed, threads):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / "changed.txt").write_text(changed, encoding="utf-8")
        (tmp / "threads.json").write_text(json.dumps(threads), encoding="utf-8")
        proc = subprocess.run(["jq", "--rawfile", "c", str(tmp / "changed.txt"), program, str(tmp / "threads.json")],
                              capture_output=True, text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        return {t["id"]: t["gone"] for t in json.loads(proc.stdout)}


class ThreadGoneTests(unittest.TestCase):
    def setUp(self):
        self.program = gone_program(SOURCE.read_text(encoding="utf-8"))

    def test_a_thread_on_a_file_with_a_newline_still_in_the_pr_is_not_gone(self):
        # The gate writes a changed name with a newline as one row, newline turned into "?".
        gone = run_gone(self.program, ".github/x?.github/y.yml\ndocs/a.md\n",
                        [{"id": "t1", "path": ".github/x\n.github/y.yml", "outdated": True}])
        self.assertEqual(gone, {"t1": False})

    def test_a_non_ascii_thread_on_a_file_still_in_the_pr_is_not_gone(self):
        gone = run_gone(self.program, ".github/café.yml\ndocs/a.md\n",
                        [{"id": "t2", "path": ".github/café.yml", "outdated": True}])
        self.assertEqual(gone, {"t2": False})

    def test_an_outdated_thread_on_a_file_no_longer_in_the_pr_is_gone(self):
        gone = run_gone(self.program, "docs/a.md\n",
                        [{"id": "t3", "path": "old/gone.md", "outdated": True},
                         {"id": "t4", "path": "x\n.github/gone.yml", "outdated": True}])
        self.assertEqual(gone, {"t3": True, "t4": True})

    def test_a_thread_that_is_not_outdated_is_never_gone(self):
        gone = run_gone(self.program, "docs/a.md\n",
                        [{"id": "t5", "path": "old/gone.md", "outdated": False},
                         {"id": "t6", "path": "x\n.github/gone.yml", "outdated": False}])
        self.assertEqual(gone, {"t5": False, "t6": False})


if __name__ == "__main__":
    unittest.main()
