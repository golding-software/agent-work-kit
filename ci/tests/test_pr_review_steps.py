"""Tests for the steps that feed the reviewer in the generated shared workflow: the changed-files list and the diff when
GitHub refuses a very large one, the inlined modules, and the command line and time limit of both review passes.

Offline: the steps' own scripts run under bash with a fake `gh`; the git fallback runs real git against a local repository.
"""
import json, os, subprocess, sys, time, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pr_review_decision import Runner, SHA, step_block  # noqa: E402

CI = Path(__file__).resolve().parent.parent


class StepRunner(Runner):
    def step(self, step_id, env):
        """Like run_step, for steps that may fail: (exit code, printed text, outputs text)."""
        out = self.dir / "output"
        out.write_text("")
        script = self.dir / "step.sh"
        script.write_text(step_block(self.text, step_id))
        full = {"PATH": f"{self.bin}:{os.environ['PATH']}", "HOME": str(self.dir), "RUNNER_TEMP": str(self.dir), "GITHUB_OUTPUT": str(out),
                "GITHUB_REPOSITORY": "o/r", "GITHUB_WORKSPACE": str(self.dir / "ws"), **env}
        p = subprocess.run(["bash", "-e", str(script)], env=full, capture_output=True, text=True, timeout=120)
        return p.returncode, p.stdout + p.stderr, out.read_text()

    def tool(self, name, text):
        f = self.bin / name
        f.write_text(text)
        f.chmod(0o755)


class LargeFileListTests(StepRunner):
    """`gh pr diff --name-only` is refused for a very large PR too."""

    def gate(self, count, listed, renamed="", caller=".github/workflows/review.yml"):
        (self.dir / "names").write_text("".join(f"{n}\n" for n in listed))
        (self.dir / "renamed").write_text(renamed)
        self.tool("gh", r"""#!/bin/bash
case "$*" in
  *isDraft*) echo false ;;
  "pr diff"*) echo "HTTP 406: the diff exceeded the maximum number of files (300)" >&2; exit 1 ;;
  *"--jq .changedFiles"*) echo "$COUNT" ;;
  *previous_filename*) cat "$D/renamed" ;;
  *"/pulls/7/files"*) cat "$D/names" ;;
  *additions*) echo "90000 $COUNT" ;;
esac
""")
        return self.step("gate", {
            "ENGINE": "claude", "APPROVAL_ID": "github-token", "PR_NUMBER": "7", "IS_DRAFT": "false", "AUTHOR_TYPE": "User", "CALLER": caller,
            "EVENT_ACTION": "opened", "TRIVIAL": "0", "BEFORE_SHA": "", "AFTER_SHA": SHA, "HEAD_SHA": SHA, "LABELS": "", "EFFORT": "medium",
            "EFFORT_PUSH": "", "INCREMENTAL": "true", "SHADOW": "false", "MODEL": "haiku", "LARGE_MODEL": "sonnet", "LARGE_LINES": "400",
            "LARGE_FILES": "15", "COUNT": str(count), "D": str(self.dir)})

    def test_the_files_api_fills_in(self):
        code, text, out = self.gate(3, ["a.py", "b c.py", "d.py"], renamed="ci/old.py\n")
        self.assertEqual(code, 0, text)
        self.assertEqual((self.dir / "changed.txt").read_text().splitlines(), ["a.py", "b c.py", "d.py", "ci/old.py"])
        self.assertIn("skip=false", out.splitlines())
        self.assertIn("tier=large", out.splitlines())

    def test_a_list_cut_short_stops_the_gate(self):
        for count, listed in ((3001, ["a.py", "b.py"]), ("", ["a.py"])):
            code, text, out = self.gate(count, listed)
            self.assertNotEqual(code, 0, text)
            self.assertIn("Changed files unknown", text)
            self.assertIn("skip=true", out.splitlines())
            self.assertNotIn("skip=false", out)

    def test_the_caller_workflow_is_still_seen(self):
        code, _, out = self.gate(2, ["a.py", ".github/workflows/review.yml"])
        self.assertEqual((code, "skip=true" in out.splitlines()), (0, True))


def git(cwd, *args):
    env = {**os.environ, "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


class DiffStepTests(StepRunner):
    def setUp(self):
        super().setUp()
        repo = self.dir / "server" / "o" / "r.git"
        repo.mkdir(parents=True)
        git(repo, "init", "-q", "-b", "main")
        (repo / "a.txt").write_text("one\n")
        git(repo, "add", "a.txt")
        git(repo, "commit", "-qm", "base")
        self.base = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-qb", "topic")
        (repo / "a.txt").write_text("two\n")
        (repo / "b.txt").write_text("new\n")
        (repo / ".gitattributes").write_text("*.txt -diff\n")       # the PR must not be able to hide its own text
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "head")
        self.head = git(repo, "rev-parse", "HEAD")
        git(repo, "checkout", "-q", "main")
        (repo / "c.txt").write_text("somebody else\n")
        git(repo, "add", ".")
        git(repo, "commit", "-qm", "main moved")
        self.tip = git(repo, "rev-parse", "HEAD")
        real = subprocess.run(["bash", "-c", "command -v git"], capture_output=True, text=True).stdout.strip()
        self.tool("git", f'#!/bin/bash\necho "$*" >> "$D/git.log"\nexec {real} "$@"\n')
        self.tool("sleep", "#!/bin/bash\n")

    def fetch(self, answer, files="3", merge_base=None):
        self.tool("gh", r"""#!/bin/bash
case "$*" in
  "pr diff"*) [ -f "$D/answer" ] || { echo "HTTP 406: diff too large" >&2; exit 1; }; cat "$D/answer" ;;
  "api graphql"*) echo "$TIP" ;;
  "api repos/o/r/compare/$TIP...$HEAD_SHA?per_page=1"*) echo "$MB" ;;
  *) exit 1 ;;
esac
""")
        if answer is not None:
            (self.dir / "answer").write_text(answer)
        code, text, _ = self.step("diff", {
            "GH_TOKEN": "tok-secret", "PR_NUMBER": "7", "HEAD_SHA": self.head, "FILES": files, "TIP": self.tip, "D": str(self.dir),
            "MB": self.base if merge_base is None else merge_base, "GITHUB_SERVER_URL": f"file://{self.dir}/server"})
        f = self.dir / "pr.diff"
        return code, text, f.read_text() if f.exists() else None

    def test_githubs_diff_is_used_when_it_is_whole(self):
        answer = "diff --git a/x b/x\n+1\n"
        self.assertEqual(self.fetch(answer, files="1")[::2], (0, answer))
        self.assertFalse((self.dir / "git.log").exists())

    def test_an_empty_pr_is_an_empty_diff_and_not_a_failure_here(self):
        self.assertEqual(self.fetch("", files="0")[::2], (0, ""))       # the reviewer then says there is nothing to review

    def check_git_diff(self, text, diff):
        self.assertIn("diff made with git", text)
        self.assertIn("-one\n+two\n", diff)                             # in full, whatever .gitattributes says
        self.assertIn("diff --git a/b.txt b/b.txt", diff)
        self.assertNotIn("c.txt", diff)                                 # from the merge base, not from the moved branch
        self.assertNotIn("somebody else", diff)

    def test_a_refused_diff_is_made_with_git(self):
        code, text, diff = self.fetch(None)
        self.assertEqual(code, 0, text)
        self.check_git_diff(text, diff)

    def test_a_diff_with_files_missing_is_made_with_git(self):
        code, text, diff = self.fetch("diff --git a/a.txt b/a.txt\n+two\n")
        self.assertEqual(code, 0, text)
        self.check_git_diff(text, diff)

    def test_the_token_is_on_no_command_line(self):
        self.fetch(None)
        log = (self.dir / "git.log").read_text()
        self.assertIn("fetch", log)
        for word in ("tok-secret", "AUTHORIZATION", "eC1hY2Nlc3M"):     # the last one: how the encoded credential starts
            self.assertNotIn(word, log)

    def test_no_diff_at_all_fails_the_step(self):
        for mb in ("", "null", "f" * 40):                               # unreadable, missing, not on the server
            code, text, diff = self.fetch(None, merge_base=mb)
            self.assertEqual((code, diff), (1, None), text)
            self.assertIn("::error title=No PR diff::", text)


class ReviewStepTests(StepRunner):
    ENV = {"ENGINE": "claude", "CLAUDE_PATH": "/x/claude", "TIMEOUT_MIN": "90", "PR_NUMBER": "7", "HEAD_SHA": SHA, "TICKETS": "A-1 A-2",
           "TICKETS_DETAIL": "two; $(tickets)", "REQUIRE_TICKET": "true", "EFFORT": "medium", "MAX_TURNS": "", "BUDGET": "5", "TIER": "large",
           "LINES": "9", "FILES": "2", "MODE": "full", "BASE": "", "SHADOW": "false", "RUBRIC": "r.md", "MODEL": "haiku", "PRELOAD": "true"}

    def run_pass(self, step, code=0, ago=0, **env):
        self.tool("fakepy", '#!/bin/bash\nprintf "%s\\0" "$@" > "$RUNNER_TEMP/args"\nexit ' + str(code) + "\n")
        rc, text, _ = self.step(step, {**self.ENV, "PY": "fakepy", "STARTED": str(int(time.time()) - ago), **env})
        args = (self.dir / "args").read_text().split("\0")[:-1]
        return rc, text, args[:3], dict(zip(args[3::2], args[4::2]))

    def test_the_driver_accepts_both_command_lines(self):
        sys.path.insert(0, str(CI))
        import chunked_review
        for step, command in (("review", "review"), ("confirm", "confirm")):
            for effort in ("medium", ""):
                rc, text, _, _ = self.run_pass(step, EFFORT=effort)
                self.assertEqual(rc, 0, text)
                args = (self.dir / "args").read_text().split("\0")[2:-1]
                a = chunked_review.parse_args(args)
                self.assertEqual((a.command, a.engine, a.model, a.tickets, a.tickets_detail, a.part_chars, a.parallel, a.effort_given),
                                 (command, "claude", "haiku", "A-1 A-2", "two; $(tickets)", 60000, 4, bool(effort)))
                self.assertEqual(bool(a.comments), command == "review")
                self.assertEqual((a.max_turns, a.max_budget_usd), ("", "5"))

    def test_incremental_mode_reviews_the_incremental_diff_and_keeps_the_whole_one(self):
        for mode, name in (("incremental", "incremental.diff"), ("full", "pr.diff")):
            _, _, _, o = self.run_pass("review", MODE=mode)
            self.assertEqual((o["--diff-file"], o["--pr-diff-file"]), (f"{self.dir}/{name}", f"{self.dir}/pr.diff"))

    def test_time_limits(self):
        def limit(step, **kw):
            return int(self.run_pass(step, **kw)[3]["--deadline-seconds"])
        self.assertAlmostEqual(limit("review"), 90 * 60 * 0.6, delta=3)
        self.assertAlmostEqual(limit("review", ago=600), (90 * 60 - 600) * 0.6, delta=3)
        self.assertAlmostEqual(limit("confirm", ago=3600), 1800 - 240, delta=3)
        self.assertAlmostEqual(limit("confirm", TIMEOUT_MIN="30.5"), 1800 - 240, delta=3)
        # nothing left is one second, never 0 (which would mean no limit)
        self.assertEqual(limit("review", ago=90 * 60 + 5), 1)
        self.assertEqual(limit("confirm", ago=88 * 60), 1)

    def test_a_second_review_without_a_result_fails_the_job(self):
        rc, text, _, _ = self.run_pass("confirm", code=1)
        self.assertEqual(rc, 1)
        self.assertIn("::error title=Second review failed::", text)


class InlinedModulesTests(StepRunner):
    def test_the_three_modules_arrive_unchanged_and_run_together(self):
        code, text, _ = self.step("Install the reviewer", {})
        self.assertEqual(code, 0, text)
        d = self.dir / "pr-review"
        for name in ("chunks.py", "api_review.py", "chunked_review.py"):
            self.assertEqual((d / name).read_text(), (CI / name).read_text().rstrip("\n") + "\n", name)
        # system python, isolated mode, no anthropic package: it starts, finds no CLI, and leaves its record
        (self.dir / "ws").mkdir()
        (self.dir / "pr.diff").write_text("diff --git a/x b/x\n")
        env = {**ReviewStepTests.ENV, "PY": "python3", "CLAUDE_PATH": str(self.dir / "none"), "STARTED": str(int(time.time()))}
        code, text, out = self.step("review", env)
        self.assertEqual(code, 1, text)
        self.assertIn("execution_file<<", out)
        record = json.loads((d / "review-usage.json").read_text())[-1]
        self.assertEqual((record["type"], record["subtype"], record["is_error"]), ("result", "error_setup", True))
        code, text, _ = self.step("Explain a failed review", {"F": str(d / "review-usage.json"), "SHADOW": "false", "PR_NUMBER": "7"})
        self.assertEqual(code, 0, text)
        self.assertIn("::error title=Review failed::[error_setup] Claude Code is not installed on the runner", text)



class WorkflowFileTests(unittest.TestCase):
    def test_the_generated_workflow_is_valid_yaml(self):
        # GitHub refuses to start a run of a workflow that does not parse (a ": " in an unquoted description is enough)
        try:
            import yaml
        except ImportError:
            if os.environ.get("CI"):   # the check workflow installs it: a skip there would hide a workflow that does not parse
                self.fail("PyYAML is not installed in CI, so the generated workflow was not parsed")
            self.skipTest("PyYAML is not installed")
        root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        with open(os.path.join(root, ".github", "workflows", "pr-review.yml"), encoding="utf-8") as f:
            doc = yaml.safe_load(f)
        self.assertIn("timeout-minutes", doc[True]["workflow_call"]["inputs"])   # YAML reads the key `on` as true
        self.assertTrue(doc["jobs"]["review"]["steps"])


if __name__ == "__main__":
    unittest.main()
