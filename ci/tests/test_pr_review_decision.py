"""Tests for the approval decision in the generated shared workflow (.github/workflows/pr-review.yml).

The decision lives in bash inside the workflow's steps, so these tests take the `run:` block of the real step out of the
generated file (no PyYAML needed) and run it with bash against a fake `gh`. What they pin down: a review that does not say
it finished (`complete` is not the boolean true) never approves, a large PR is never approved on one review, and the normal
tier is unchanged.
"""
import json, os, stat, subprocess, tempfile, unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pr-review.yml"
SHA = "a" * 40


def step_block(text, step_id):
    """The `run: |` script of the step with `id: <step_id>`, dedented."""
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip() == f"id: {step_id}")
    i = next(j for j in range(start, len(lines)) if lines[j].strip() == "run: |")
    body = []
    indent = None
    for l in lines[i + 1:]:
        if l.strip() and indent is None:
            indent = len(l) - len(l.lstrip())
        if l.strip() and (len(l) - len(l.lstrip())) < (indent or 0):
            break
        body.append(l[indent:] if l.strip() else "")
    return "\n".join(body) + "\n"


class Runner(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = WORKFLOW.read_text()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text('#!/bin/bash\n'
                      'case "$1 $2" in\n'
                      '  "pr view") echo "$HEAD_SHA" ;;\n'
                      '  "pr comment") echo "$*" >> "$GH_LOG" ;;\n'
                      'esac\n')
        gh.chmod(gh.stat().st_mode | stat.S_IEXEC)

    def tearDown(self):
        self.tmp.cleanup()

    def run_step(self, step_id, env):
        out, summary, log = self.dir / "output", self.dir / "summary", self.dir / "gh.log"
        for f in (out, summary, log):
            f.write_text("")
        full = {"PATH": f"{self.bin}:{os.environ['PATH']}", "RUNNER_TEMP": str(self.dir), "GITHUB_OUTPUT": str(out),
                "GITHUB_STEP_SUMMARY": str(summary), "GITHUB_REPOSITORY": "o/r", "GH_LOG": str(log), "HEAD_SHA": SHA, **env}
        script = self.dir / f"{step_id}.sh"
        script.write_text(step_block(self.text, step_id))
        p = subprocess.run(["bash", str(script)], env=full, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        outputs = {}
        for line in out.read_text().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                outputs[k] = v
        return outputs, p.stdout, log.read_text()


READY = {"verdict": "ready", "blockers": 0, "majors": 0, "findings": 0}


def review(**kw):
    return json.dumps({**READY, **kw})


class DecideTests(Runner):
    def decide(self, result, tier="normal", first="haiku", confirm="sonnet"):
        env = {"RESULT": result, "CONFIRM_MODEL": confirm, "FIRST_MODEL": first, "TIER": tier, "NEVER": "",
               "ON_MINOR": "false", "MAXF": "-1", "NO_OPEN": "false", "MINOR_OK": "false", "THREADS": str(self.dir / "none.json")}
        return self.run_step("decide", env)[0]

    def test_complete_review_that_would_approve_is_confirmed(self):
        o = self.decide(review(complete=True))
        self.assertEqual((o["would"], o["confirm"], o["confirm_model"], o["complete"]), ("true", "true", "sonnet", "true"))

    def test_missing_null_false_or_non_boolean_complete_never_approves(self):
        for extra in ({}, {"complete": None}, {"complete": False}, {"complete": "true"}, {"complete": 1}):
            for tier in ("normal", "large"):
                o = self.decide(review(**extra), tier=tier)
                self.assertEqual((o["would"], o["confirm"], o["complete"]), ("false", "false", "false"), (extra, tier))

    def test_garbage_result_never_approves(self):
        for result in ("", "not json", "null"):
            o = self.decide(result)
            self.assertEqual((o["would"], o["confirm"]), ("false", "false"), result)

    def test_normal_tier_is_unchanged(self):
        # confirm-model empty or the same as the first model: the confirm stays optional (skipped), as before
        o = self.decide(review(complete=True), confirm="")
        self.assertEqual((o["would"], o["confirm"]), ("true", "false"))
        o = self.decide(review(complete=True), first="sonnet", confirm="sonnet")
        self.assertEqual((o["would"], o["confirm"]), ("true", "false"))

    def test_large_tier_always_confirms(self):
        # same model: a second pass on that model; empty: the same; different: that one
        o = self.decide(review(complete=True), tier="large", first="sonnet", confirm="sonnet")
        self.assertEqual((o["would"], o["confirm"], o["confirm_model"]), ("true", "true", "sonnet"))
        o = self.decide(review(complete=True), tier="large", first="sonnet", confirm="")
        self.assertEqual((o["would"], o["confirm"], o["confirm_model"]), ("true", "true", "sonnet"))
        o = self.decide(review(complete=True), tier="large", first="sonnet", confirm="opus")
        self.assertEqual((o["would"], o["confirm"], o["confirm_model"]), ("true", "true", "opus"))

    def test_no_confirm_when_the_first_review_would_not_approve(self):
        o = self.decide(review(complete=True, verdict="changes_needed", blockers=1), tier="large", first="sonnet", confirm="sonnet")
        self.assertEqual((o["would"], o["confirm"]), ("false", "false"))


class FinalTests(Runner):
    def final(self, first, second="", confirmed_by=""):
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "FIRST": first, "SECOND": second, "CONFIRMED_BY": confirmed_by,
               "ON_MINOR": "false", "MAXF": "-1", "NO_OPEN": "false", "MINOR_OK": "false", "SHADOW": "false"}
        return self.run_step("final", env)

    def test_first_review_alone_approves_only_when_complete(self):
        self.assertEqual(self.final(review(complete=True))[0].get("approve"), "true")
        for extra in ({}, {"complete": False}, {"complete": None}):
            o, _, _ = self.final(review(**extra))
            self.assertEqual(o.get("approve"), "false", extra)

    def test_second_review_must_be_complete_too(self):
        first = review(complete=True)
        o, _, log = self.final(first, review(complete=True, summary="ok"), "sonnet")
        self.assertEqual((o.get("approve"), o.get("confirmed_by")), ("true", "sonnet"))
        for second in (review(summary="s"), review(summary="s", complete=False), ""):
            o, _, log = self.final(first, second, "sonnet")
            self.assertEqual((o.get("approve"), o.get("disagreed")), ("false", "true"), second)
            self.assertIn("review incomplete, not approved", log)
        # a second review that did confirm is not "incomplete"
        o, _, log = self.final(first, review(complete=True, verdict="changes_needed", blockers=1, summary="s"), "sonnet")
        self.assertEqual(o.get("approve"), "false")
        self.assertIn("did not confirm approval", log)
        self.assertNotIn("incomplete", log)

    def test_first_review_must_be_complete_even_when_the_second_is(self):
        o, _, _ = self.final(review(), review(complete=True, summary="ok"), "sonnet")
        self.assertEqual(o.get("approve"), "false")


class RecoverAndSummaryTests(Runner):
    def recover(self, structured):
        f = self.dir / "exec.json"
        f.write_text(json.dumps([{"type": "result", "subtype": "success", "is_error": False, "structured_output": structured}]))
        o, out, _ = self.run_step("recover", {"F": str(f)})
        return json.loads(o["result"]) if "result" in o else None, out

    def test_recovered_result_counts_as_complete_only_when_it_says_so(self):
        res, _ = self.recover({**READY, "complete": True})
        self.assertIs(res["complete"], True)
        for extra in ({}, {"complete": False}, {"complete": "yes"}):
            res, out = self.recover({**READY, **extra})
            self.assertIs(res["complete"], False, extra)
            self.assertIn("cannot approve", out)

    def test_reviewed_outcome_reports_complete(self):
        for direct, want in ((review(complete=True), "true"), (review(), "false"), (review(complete=False), "false")):
            o, _, _ = self.run_step("reviewed", {"OK": "true", "DIRECT": direct, "RECOVERED": ""})
            self.assertEqual((o["ok"], o["complete"]), ("true", want))
        o, _, _ = self.run_step("reviewed", {"OK": "false", "DIRECT": "", "RECOVERED": ""})
        self.assertEqual((o["ok"], o["complete"]), ("false", "false"))

    def test_summary_says_incomplete_not_approved(self):
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "MODE": "full", "BASE": ""}
        _, _, log = self.run_step("summary", {**env, "RESULT": review(complete=False, report="**Verdict: ready**")})
        self.assertIn("PR review incomplete, not approved", log)
        self.assertIn("**Verdict: ready**", log)
        _, _, log = self.run_step("summary", {**env, "RESULT": review(complete=True, report="**Verdict: ready**")})
        self.assertNotIn("incomplete", log)


class WorkflowTextTests(Runner):
    def test_both_engines_ask_for_complete(self):
        self.assertEqual(self.text.count('"complete":{"type":"boolean"}'), 2)           # first review and confirm, claude engine
        self.assertEqual(self.text.count('"required":["verdict","blockers","majors","findings","complete"]'), 1)
        self.assertIn('"summary","complete"]', self.text)
        self.assertIn('"complete": {"type": "boolean"}', self.text)                    # the api engine's script, embedded

    def test_background_tasks_are_off_for_both_claude_reviews(self):
        self.assertEqual(self.text.count("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS: '1'"), 2)

    def test_confirm_steps_use_the_model_the_decision_chose(self):
        self.assertNotIn("--model ${{ inputs.confirm-model }}", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s+MODEL: \$\{\{ inputs\.confirm-model")
        self.assertEqual(self.text.count("steps.decide.outputs.confirm_model"), 3)


if __name__ == "__main__":
    unittest.main()
