"""Tests for the changed-paths list the PR review gate builds (ci/pr-review.yml.in, step "Decide whether to review").

Offline only: the gate's shell script is taken from the source workflow and run under bash with a fake `gh` on PATH.
A renamed file must put its old path on the list too (never-approve-paths and the caller check read that list), and an
API failure while listing the files must stop the gate, so nothing downstream can approve.
"""
import os, stat, subprocess, tempfile, unittest
from pathlib import Path

CI = Path(__file__).resolve().parent.parent
SOURCE = CI / "pr-review.yml.in"
STEP = "      - name: Decide whether to review"
# The step's first lines up to the skip check; everything after it is sizing and review, not needed here.
STOP = '          if [ -n "$skip" ]; then echo "::notice title=PR review skipped::$skip"'

FAKE_GH = """#!/usr/bin/env bash
case "$*" in
  *"pr view"*) echo false ;;
  *"pr diff"*) cat "$FAKE_DIFF" ;;
  *previous_filename*)
    if [ "$FAKE_API_FAIL" = 1 ]; then echo "HTTP 500" >&2; exit 1; fi
    cat "$FAKE_RENAMED" ;;
  *) exit 0 ;;
esac
"""


def gate_script():
    """The gate step's run script, dedented, cut before the skip check."""
    lines = SOURCE.read_text().splitlines()
    start = lines.index(STEP)
    run = next(i for i in range(start, len(lines)) if lines[i].strip() == "run: |")
    body = []
    for line in lines[run + 1:]:
        if line.startswith(STOP):
            break
        body.append(line[10:] if line.startswith(" " * 10) else line.lstrip())
    return "\n".join(body) + "\n"


class ChangedPathsTests(unittest.TestCase):
    def run_gate(self, diff, renamed, api_fail=False):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bindir, runner = tmp / "bin", tmp / "runner"
            bindir.mkdir()
            runner.mkdir()
            gh = bindir / "gh"
            gh.write_text(FAKE_GH)
            gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
            (tmp / "diff.txt").write_text(diff)
            (tmp / "renamed.txt").write_text(renamed)
            script = tmp / "gate.sh"
            script.write_text(gate_script())
            out = tmp / "github_output"
            out.write_text("")
            env = {
                "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "HOME": str(tmp),
                "GH_TOKEN": "test", "GITHUB_REPOSITORY": "example/repo", "PR_NUMBER": "5",
                "IS_DRAFT": "false", "AUTHOR_TYPE": "User", "CALLER": ".github/workflows/review.yml",
                "TRIVIAL": "0", "EVENT_ACTION": "opened", "LABELS": "", "ENGINE": "claude",
                "APPROVAL_ID": "github-token", "RUNNER_TEMP": str(runner), "GITHUB_OUTPUT": str(out),
                "FAKE_DIFF": str(tmp / "diff.txt"), "FAKE_RENAMED": str(tmp / "renamed.txt"),
                "FAKE_API_FAIL": "1" if api_fail else "0",
            }
            proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)
            changed = (runner / "changed.txt").read_text() if (runner / "changed.txt").exists() else ""
            return proc, changed, out.read_text()

    def test_renamed_protected_file_keeps_its_old_path(self):
        proc, changed, _ = self.run_gate(
            diff="docs/new-name.md\n", renamed="ci/guarded/old-name.md\n")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("docs/new-name.md", changed.splitlines())
        self.assertIn("ci/guarded/old-name.md", changed.splitlines())

    def test_failed_file_listing_stops_the_gate(self):
        proc, _, output = self.run_gate(diff="docs/new-name.md\n", renamed="", api_fail=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("could not list the PR's files", proc.stdout + proc.stderr)
        self.assertNotIn("skip=false", output)
        self.assertIn("skip=true", output.splitlines())   # also stops the steps that run with always()


if __name__ == "__main__":
    unittest.main()
