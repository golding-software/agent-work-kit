"""Tests for the approval decision in the generated shared workflow (.github/workflows/pr-review.yml).

The decision lives in bash inside the workflow's steps, so these tests take the `run:` block of the real step out of the
generated file (no PyYAML needed) and run it with bash against a fake `gh`. What they pin down: a review that does not say
it finished (`complete` is not the boolean true) never approves, a large PR is never approved on one review, and the normal
tier is unchanged. Also: a large PR stays large on an incremental push, review state is read only from the bot's own
comments, and the `if:` lines that guard thread resolution, approval and recording are what they must be.
"""
import json, os, stat, subprocess, tempfile, unittest
from pathlib import Path

WORKFLOW = Path(__file__).resolve().parents[2] / ".github" / "workflows" / "pr-review.yml"
SHA = "a" * 40


def step_lines(text, name):
    """The lines of the step called `name`, up to the next step."""
    lines = text.splitlines()
    start = lines.index(f"      - name: {name}")
    end = next((j for j in range(start + 1, len(lines)) if lines[j].startswith(("      - ", "      # "))), len(lines))
    return lines[start:end]


def step_block(text, step_id):
    """The `run: |` script of the step with `id: <step_id>` (or, for a step without an id, with that name), dedented."""
    lines = text.splitlines()
    start = next(i for i, l in enumerate(lines) if l.strip() in (f"id: {step_id}", f"- name: {step_id}"))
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
    SHELL = ["bash", "-e"]   # the default shell of a workflow step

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
        script = self.dir / "step.sh"
        script.write_text(step_block(self.text, step_id))
        p = subprocess.run([*self.SHELL, str(script)], env=full, capture_output=True, text=True)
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
    def decide(self, result, tier="normal", first="haiku", confirm="sonnet", mode="full"):
        env = {"RESULT": result, "CONFIRM_MODEL": confirm, "FIRST_MODEL": first, "TIER": tier, "MODE": mode, "NEVER": "",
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
        # In the workflow (bash -e) a result that is not JSON makes the step exit non-zero: the job fails, nothing is
        # approved. Run without -e here to check that the outputs would not approve either.
        self.SHELL = ["bash"]
        for result in ("", "not json", "null"):
            o = self.decide(result)
            self.assertEqual((o["would"], o["confirm"]), ("false", "false"), result)

    def test_normal_tier_is_unchanged(self):
        # confirm-model empty or the same as the first model: the confirm stays optional (skipped), as before
        o = self.decide(review(complete=True), confirm="")
        self.assertEqual((o["would"], o["confirm"]), ("true", "false"))
        o = self.decide(review(complete=True), first="sonnet", confirm="sonnet")
        self.assertEqual((o["would"], o["confirm"]), ("true", "false"))

    def test_incremental_review_with_empty_confirm_model_is_confirmed_on_the_first_model(self):
        # no confirm-model set: the second review runs on the review's own model, and reads the whole diff
        o = self.decide(review(complete=True), first="haiku", confirm="", mode="incremental")
        self.assertEqual((o["would"], o["confirm"], o["confirm_model"]), ("true", "true", "haiku"))

    def test_incremental_review_with_the_same_confirm_model_is_confirmed_on_the_first_model(self):
        # confirm-model equal to the first model counts as empty: the second review runs on that model
        o = self.decide(review(complete=True), first="haiku", confirm="haiku", mode="incremental")
        self.assertEqual((o["would"], o["confirm"], o["confirm_model"]), ("true", "true", "haiku"))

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
    def final(self, first, second="", confirmed_by="", confirm=None):
        confirm = bool(confirmed_by) if confirm is None else confirm
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "FIRST": first, "SECOND": second, "CONFIRMED_BY": confirmed_by,
               "CONFIRM": "true" if confirm else "false",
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


    def test_required_second_review_decides_even_when_its_model_has_no_name(self):
        first = review(complete=True)
        o, _, log = self.final(first, "", "", confirm=True)
        self.assertEqual((o.get("approve"), o.get("disagreed")), ("false", "true"))
        self.assertIn("review incomplete, not approved", log)
        o, _, _ = self.final(first, review(complete=True, verdict="changes_needed", blockers=1), "", confirm=True)
        self.assertEqual((o.get("approve"), o.get("disagreed")), ("false", "true"))
        o, _, _ = self.final(first, review(complete=True), "", confirm=True)
        self.assertEqual((o.get("approve"), o.get("confirmed_by")), ("true", "model not named"))

    def test_without_a_second_review_a_model_name_changes_nothing(self):
        o, _, _ = self.final(review(complete=True), "", "sonnet", confirm=False)
        self.assertEqual((o.get("approve"), o.get("confirmed_by")), ("true", ""))


BOT = "github-actions[bot]"
BASE_BOT, BASE_OTHER = "b" * 40, "c" * 40


def comment(cid, login, body, kind=None):
    """A REST issue comment; the user's type is Bot for the workflow's [bot] account unless `kind` says otherwise."""
    kind = kind or ("Bot" if login.endswith("[bot]") else "User")
    return {"id": cid, "user": {"login": login, "type": kind}, "body": body}


def state(cid, login, sha):
    return comment(cid, login, f"<!-- pr-review:state sha={sha} -->\n_PR review: last reviewed commit._")


class StateRunner(Runner):
    """A fake `gh` that answers the comment listing by running the step's own --jq filter over fixture comments."""

    def setUp(self):
        super().setUp()
        (self.bin / "gh").write_text(r"""#!/bin/bash
args="$*"
filter=""; prev=""
for a in "$@"; do [ "$prev" = --jq ] && filter="$a"; prev="$a"; done
case "$args" in
  *"-X PATCH"*|*"-X POST"*) echo "$3 $4" >> "$GH_LOG" ;;
  *"/issues/7/comments"*) jq -r "$filter" "$COMMENTS" ;;
  "pr view"*isDraft*) echo false ;;
  "pr view"*changedFiles*) echo "$PR_SIZE" ;;
  "pr diff"*) echo src/a.py ;;
  *"/pulls/7/files"*) ;;
  *"/compare/"*"--jq .status"*) echo ahead ;;
  *"/compare/"*"vnd.github.diff"*) printf 'diff --git a/src/a.py b/src/a.py\n+one line\n' ;;
  *"/compare/"*) echo "$HEAD_SHA 1" ;;
esac
""")

    def comments(self, *items):
        f = self.dir / "comments.json"
        f.write_text(json.dumps(list(items)))
        return str(f)


class GateTests(StateRunner):
    def gate(self, size, *comments, **env):
        base = {"ENGINE": "claude", "APPROVAL_ID": "github-token", "PR_NUMBER": "7", "IS_DRAFT": "false",
                "AUTHOR_TYPE": "User", "CALLER": ".github/workflows/review.yml", "EVENT_ACTION": "synchronize",
                "TRIVIAL": "0", "BEFORE_SHA": "", "AFTER_SHA": SHA, "LABELS": "", "EFFORT": "medium", "EFFORT_PUSH": "",
                "INCREMENTAL": "true", "SHADOW": "false", "MODEL": "haiku", "LARGE_MODEL": "sonnet", "LARGE_LINES": "400",
                "LARGE_FILES": "15", "READER_MODEL": "haiku", "PR_SIZE": size, "COMMENTS": self.comments(*comments)}
        return self.run_step("gate", {**base, **env})[0]

    def test_a_large_pr_stays_large_on_a_small_push(self):
        for size in ("900 3", "20 30"):
            o = self.gate(size, state(1, BOT, BASE_BOT))
            self.assertEqual((o["mode"], o["base"], o["tier"], o["model"], o["confirm_mode"]),
                             ("incremental", BASE_BOT, "large", "sonnet", "full"), size)
            self.assertEqual(f"{o['lines']} {o['files']}", size)

    def test_a_normal_pr_second_review_reads_the_whole_diff(self):
        # the first review is incremental; the second review reads the whole diff on every tier
        o = self.gate("20 3", state(1, BOT, BASE_BOT))
        self.assertEqual((o["mode"], o["tier"], o["model"], o["confirm_mode"]), ("incremental", "normal", "haiku", "full"))

    def test_review_state_is_read_only_from_the_bots_comments(self):
        o = self.gate("20 3", state(1, BOT, BASE_BOT), state(2, "someone", BASE_OTHER))
        self.assertEqual(o["base"], BASE_BOT)
        for login in ("github-actions", "claude[bot]", "claude"):
            o = self.gate("20 3", state(1, login, BASE_BOT))
            self.assertEqual((o["mode"], o["base"]), ("full", ""), login)
        o = self.gate("20 3", comment(1, BOT, f"<!-- pr-review:state sha={BASE_BOT} -->", kind="User"))
        self.assertEqual((o["mode"], o["base"]), ("full", ""), "same login, type User")
        for other in (state(2, "someone", BASE_OTHER), state(2, "github-actions-x", BASE_OTHER),
                      {"id": 2, "user": None, "body": f"<!-- pr-review:state sha={BASE_OTHER} -->"},
                      comment(2, BOT, f"A summary that quotes <!-- pr-review:state sha={BASE_OTHER} -->")):
            o = self.gate("20 3", other)
            self.assertEqual((o["mode"], o["base"]), ("full", ""), other)


class RecordTests(StateRunner):
    def record(self, *comments):
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "COMMENTS": self.comments(*comments)}
        return self.run_step("Record the reviewed commit", env)[2]

    def test_only_the_bots_state_comment_is_edited(self):
        log = self.record(state(11, BOT, BASE_BOT), state(12, "someone", BASE_OTHER),
                          comment(13, BOT, "A summary that quotes <!-- pr-review:state -->"))
        self.assertEqual(log.split(), ["PATCH", "repos/o/r/issues/comments/11"])
        # a state comment by another app is not the workflow's, even when it comes last in the listing
        log = self.record(state(11, BOT, BASE_BOT), state(14, "claude[bot]", BASE_OTHER))
        self.assertEqual(log.split(), ["PATCH", "repos/o/r/issues/comments/11"])
        log = self.record(state(12, "someone", BASE_OTHER))
        self.assertEqual(log.split(), ["POST", "repos/o/r/issues/7/comments"])


class GuardTests(Runner):
    """The conditions around the scripts, which no script test reaches: pinned as whole lines."""
    IFS = {
        "Confirm with a second review":
            "steps.decide.outputs.confirm == 'true' && inputs.engine == 'claude'",
        "Confirm with a second review (engine api)":
            "steps.decide.outputs.confirm == 'true' && inputs.engine == 'api'",
        "Prepare the thread resolution":
            "steps.reviewed.outputs.ok == 'true' && steps.reviewed.outputs.complete == 'true' && steps.gate.outputs.skip != 'true' && !inputs.shadow",
        "Final decision":
            "steps.gate.outputs.skip != 'true' && (inputs.auto-approve || inputs.shadow) && steps.decide.outputs.would == 'true'",
        "Approve when ready":
            "steps.final.outputs.approve == 'true' && !inputs.shadow && inputs.approval-identity != 'app'",
        "Approve as the Claude App":
            "steps.final.outputs.approve == 'true' && !inputs.shadow && inputs.approval-identity == 'app'",
        "Record the reviewed commit":
            "steps.reviewed.outputs.ok == 'true' && steps.reviewed.outputs.complete == 'true' && steps.gate.outputs.skip != 'true' && !inputs.shadow && steps.final.outputs.disagreed != 'true'",
        "Keep the shadow state":
            "inputs.shadow && steps.gate.outputs.skip != 'true' && steps.reviewed.outputs.ok == 'true' && steps.reviewed.outputs.complete == 'true' && steps.final.outputs.disagreed != 'true'",
    }

    def test_if_lines(self):
        for name, want in self.IFS.items():
            ifs = [l.strip() for l in step_lines(self.text, name) if l.startswith("        if: ")]
            self.assertEqual(ifs, [f"if: {want}"], name)

    def test_the_final_step_takes_confirm_from_the_decision(self):
        self.assertIn("          CONFIRM: ${{ steps.decide.outputs.confirm }}", step_lines(self.text, "Final decision"))

    def test_the_second_review_takes_its_range_from_confirm_mode(self):
        for name in ("Confirm with a second review", "Confirm with a second review (engine api)"):
            step = "\n".join(step_lines(self.text, name))
            self.assertIn("MODE: ${{ steps.gate.outputs.confirm_mode }}", step, name)
            self.assertNotIn("steps.gate.outputs.mode", step, name)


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

    def test_decide_step_passes_the_review_mode(self):
        self.assertIn("          MODE: ${{ steps.gate.outputs.mode }}", step_lines(self.text, "Decide whether a second review must confirm"))

    def test_confirm_steps_use_the_model_the_decision_chose(self):
        self.assertNotIn("--model ${{ inputs.confirm-model }}", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s+MODEL: \$\{\{ inputs\.confirm-model")
        self.assertEqual(self.text.count("steps.decide.outputs.confirm_model"), 3)


if __name__ == "__main__":
    unittest.main()
