"""Tests for the changed-paths list the PR review gate builds (ci/pr-review.yml.in, step "Decide whether to review").

Offline only: the gate's shell script is taken from the source workflow and run under bash with a fake `gh` on PATH. The
fake `gh` answers the files API by running the workflow's own jq filter over a JSON fixture, so the names are what GitHub
sends. A renamed file must put its old path on the list too (never-approve-paths and the caller check read that list), a
list cut short must stop the gate, and a name with a newline must stay one row. The list is taken from the files API, never
from `gh pr diff --name-only`, because gh drops a file whose header git prints in quotes (a non-ASCII or control character).
"""
import json, os, stat, subprocess, tempfile, unittest
from pathlib import Path

CI = Path(__file__).resolve().parent.parent
SOURCE = CI / "pr-review.yml.in"
STEP = "      - name: Decide whether to review"
# The step's first lines up to the skip check; everything after it is sizing and review, not needed here.
STOP = '          if [ -n "$skip" ]; then echo "::notice title=PR review skipped::$skip"'

FAKE_GH = """#!/usr/bin/env bash
case "$*" in
  *isDraft*) echo false ;;
  *changedFiles*) echo "$FAKE_COUNT" ;;
  *"pr diff"*) cat "$FAKE_DIFF" ;;
  *"/pulls/5/files"*)
    if [ "$FAKE_API_FAIL" = 1 ]; then echo "HTTP 500" >&2; exit 1; fi
    prog=""; prev=""
    for a in "$@"; do if [ "$prev" = --jq ]; then prog="$a"; fi; prev="$a"; done
    jq -r "$prog" "$FAKE_FILES" ;;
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
    def run_gate(self, files, count=None, diff="", api_fail=False):
        """files: what the files API returns (dicts with filename and optionally previous_filename); count: changedFiles;
        diff: what `gh pr diff --name-only` would print (only the old code calls it)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            bindir, runner = tmp / "bin", tmp / "runner"
            bindir.mkdir()
            runner.mkdir()
            gh = bindir / "gh"
            gh.write_text(FAKE_GH)
            gh.chmod(gh.stat().st_mode | stat.S_IEXEC)
            (tmp / "files.json").write_text(json.dumps(files))
            (tmp / "diff.txt").write_text(diff)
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
                "FAKE_DIFF": str(tmp / "diff.txt"), "FAKE_FILES": str(tmp / "files.json"),
                "FAKE_COUNT": str(len(files) if count is None else count),
                "FAKE_API_FAIL": "1" if api_fail else "0",
            }
            proc = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=60)
            changed = (runner / "changed.txt").read_text() if (runner / "changed.txt").exists() else ""
            return proc, changed, out.read_text()

    def test_renamed_protected_file_keeps_its_old_path(self):
        proc, changed, _ = self.run_gate(
            files=[{"filename": "docs/new-name.md", "previous_filename": "ci/guarded/old-name.md"}])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("docs/new-name.md", changed.splitlines())
        self.assertIn("ci/guarded/old-name.md", changed.splitlines())

    def test_a_non_ascii_name_under_github_is_on_the_list(self):
        # gh pr diff --name-only prints no line for the quoted header of .github/café.yml; the files API names it.
        proc, changed, output = self.run_gate(
            files=[{"filename": ".github/café.yml"}, {"filename": "docs/a.md"}],
            diff="docs/a.md\n")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(changed.splitlines(), [".github/café.yml", "docs/a.md"])
        self.assertNotIn("skip=true", output.splitlines())

    def test_a_newline_in_a_name_is_one_row(self):
        proc, changed, _ = self.run_gate(files=[{"filename": ".github/x\n.github/y.yml"}, {"filename": "docs/a.md"}])
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        rows = changed.splitlines()
        self.assertEqual(len(rows), 2, rows)
        self.assertTrue(rows[0].startswith(".github/"), rows)

    def test_a_newline_cannot_make_up_for_a_missing_file(self):
        # GitHub says 3 changed files but the files API listed 2; the newline name must not pass the count check.
        proc, _, output = self.run_gate(
            files=[{"filename": "docs/a.md"}, {"filename": ".github/x\n.github/y.yml"}], count=3)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Changed files unknown", proc.stdout + proc.stderr)
        self.assertIn("skip=true", output.splitlines())

    def test_failed_file_listing_stops_the_gate(self):
        proc, _, output = self.run_gate(files=[{"filename": "docs/new-name.md"}], api_fail=True)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("Changed files unknown", proc.stdout + proc.stderr)
        self.assertNotIn("skip=false", output)
        self.assertIn("skip=true", output.splitlines())   # also stops the steps that run with always()


if __name__ == "__main__":
    unittest.main()
