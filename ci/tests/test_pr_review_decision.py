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
                      '  "pr comment") echo "$*" >> "$GH_LOG"\n'
                      '    while [ $# -gt 0 ]; do [ "$1" = --body-file ] && cat "$2" >> "$GH_LOG"; shift; done ;;\n'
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
        f = self.dir / "confirm.json"
        f.write_text(second)
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "FIRST": first, "SECOND_FILE": str(f) if second else "", "CONFIRMED_BY": confirmed_by,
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


def open_thread(path, body="**major** wrong"):
    said = {"author": {"login": "github-actions"}, "body": body, "url": f"https://x/{path}"}
    return {"id": "PRRT_" + path.replace(".", "_"), "isResolved": False, "isOutdated": False, "path": path, "line": 3,
            "comments": {"nodes": [said]}, "last": {"nodes": [said]}}


def thread_page(nodes=(), more=False):
    info = {"hasNextPage": more, "endCursor": "c1"}
    return json.dumps({"data": {"repository": {"pullRequest": {"reviewThreads": {"pageInfo": info, "nodes": list(nodes)}}}}})


# `gh api graphql --paginate` prints one document for each page. Without --paginate or the cursor this gh refuses.
PAGED_GH = r"""#!/bin/bash
case "$1 $2" in
  "pr view") echo "$HEAD_SHA" ;;
  "api graphql")
    case "$*" in *--paginate*'$endCursor:String'*'after:$endCursor'*'pageInfo{hasNextPage endCursor}'*) ;; *) exit 9 ;; esac
    cat "$PAGES"; exit "${GH_RC:-0}" ;;
esac
"""


class ThreadPageTests(Runner):
    """The thread list is read to its last page, and a list that is not whole never approves."""

    def final(self, *pages, rc=0):
        (self.dir / "bin" / "gh").write_text(PAGED_GH)
        (self.dir / "pages").write_text("".join(f"{p}\n" for p in pages))
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "FIRST": review(complete=True), "SECOND_FILE": "", "CONFIRMED_BY": "",
               "CONFIRM": "false", "ON_MINOR": "false", "MAXF": "-1", "NO_OPEN": "true", "MINOR_OK": "false", "SHADOW": "false",
               "PAGES": str(self.dir / "pages"), "GH_RC": str(rc)}
        o, log, _ = self.run_step("final", env)
        return o.get("approve"), log

    def test_an_open_thread_on_a_later_page_blocks(self):
        approve, log = self.final(thread_page(more=True), thread_page([open_thread("b.py")]))
        self.assertEqual(approve, "false")
        self.assertIn("1 earlier review thread(s) of the bot are still open", log)

    def test_every_page_clean_approves(self):
        self.assertEqual(self.final(thread_page(more=True), thread_page())[0], "true")

    def test_a_list_that_is_not_whole_never_approves(self):
        for pages, rc in (((thread_page(more=True),), 0),                    # a next page that was never read
                          ((thread_page(more=True),), 1),                    # the second call failed
                          ((thread_page(),), 1),
                          ((thread_page(more=True), '{"errors": [{}]}'), 0),
                          (('{"errors": [{}]}', thread_page()), 0),
                          ((), 0)):
            approve, log = self.final(*pages, rc=rc)
            self.assertEqual(approve, "false", (pages, rc))
            self.assertIn("could not read the open review threads", log)

    def test_the_reviewer_gets_the_threads_of_every_page(self):
        (self.dir / "bin" / "gh").write_text(PAGED_GH)
        (self.dir / "pages").write_text(thread_page([open_thread("a.py")], more=True) + "\n" + thread_page([open_thread("b.py")]) + "\n")
        out = self.dir / "threads.json"
        o, _, _ = self.run_step("threads", {"GH_TOKEN": "x", "PR_NUMBER": "7", "OUT": str(out), "SHADOW": "false",
                                            "PAGES": str(self.dir / "pages")})
        self.assertEqual([t["path"] for t in json.loads(out.read_text())], ["a.py", "b.py"])
        self.assertEqual(o.get("open"), "2")

    def test_a_partial_thread_list_fails_the_step(self):
        (self.dir / "bin" / "gh").write_text(PAGED_GH)
        script = self.dir / "step.sh"
        script.write_text(step_block(self.text, "threads"))
        for pages, rc in (([thread_page(more=True)], 1), ([thread_page(more=True)], 0), (['{"errors": [{}]}'], 0), ([], 0)):
            (self.dir / "pages").write_text("".join(f"{p}\n" for p in pages))
            env = {"PATH": f"{self.dir / 'bin'}:{os.environ['PATH']}", "RUNNER_TEMP": str(self.dir), "GITHUB_OUTPUT": str(self.dir / "output"),
                   "GITHUB_REPOSITORY": "o/r", "GH_TOKEN": "x", "PR_NUMBER": "7", "OUT": str(self.dir / "threads.json"), "SHADOW": "false",
                   "PAGES": str(self.dir / "pages"), "GH_RC": str(rc)}
            p = subprocess.run([*self.SHELL, str(script)], env=env, capture_output=True, text=True)
            self.assertNotEqual(p.returncode, 0, (pages, rc))
            self.assertIn("Review threads unread", p.stdout)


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
  "pr view"*"--json changedFiles "*) echo 1 ;;
  "pr view"*changedFiles*) echo "$PR_SIZE" ;;
  "pr diff"*) echo src/a.py ;;
  *"/pulls/7/files"*) echo '[{"filename":"src/a.py"}]' | jq -r "$filter" ;;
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
                "LARGE_FILES": "15", "PR_SIZE": size, "COMMENTS": self.comments(*comments)}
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
            "steps.decide.outputs.confirm == 'true'",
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
        step = "\n".join(step_lines(self.text, "Confirm with a second review"))
        self.assertIn("MODE: ${{ steps.gate.outputs.confirm_mode }}", step)
        self.assertNotIn("steps.gate.outputs.mode", step)


class OutcomeAndSummaryTests(Runner):
    def reviewed(self, text, ok="true"):
        f = self.dir / "review.json"
        f.write_text(text)
        out, _, _ = self.run_step("reviewed", {"OK": ok, "F": str(f)})
        # the result is a heredoc output: its one line has no "=" that run_step could read as a name
        lines = (self.dir / "output").read_text().splitlines()
        return out, lines[lines.index("result<<PRREVIEW_EOF") + 1]

    def test_reviewed_outcome_reports_complete(self):
        for text, want in ((review(complete=True), "true"), (review(), "false"), (review(complete=False), "false"),
                           (review(complete="yes"), "false"), (review(complete=None), "false")):
            o, result = self.reviewed(text)
            self.assertEqual((o["ok"], o["complete"]), ("true", want), text)
            self.assertEqual(json.loads(result), json.loads(text))
        o, result = self.reviewed(review(complete=True), ok="false")       # the step failed: its file counts for nothing
        self.assertEqual((o["ok"], o["complete"], result), ("false", "false", ""))

    def test_a_result_that_is_not_an_object_is_no_review(self):
        for text in ("", "not json", "null", "[]", '"ready"'):
            o, result = self.reviewed(text)
            self.assertEqual((o["ok"], o["complete"], result), ("false", "false", ""), text)

    def test_the_result_that_goes_through_env_stays_small(self):
        # Linux allows 128 KiB for one environment variable; a report and its comments can be larger
        o, result = self.reviewed(review(complete=True, resolved=["PRRT_x"], report="r" * 200000, comments=[{"body": "c" * 4000}] * 10))
        self.assertEqual(o["complete"], "true")
        self.assertEqual(json.loads(result), {**READY, "complete": True, "resolved": ["PRRT_x"]})

    def summary(self, complete, report):
        f = self.dir / "review.json"
        f.write_text(review(complete=complete, report=report))
        env = {"GH_TOKEN": "x", "PR_NUMBER": "7", "MODE": "full", "BASE": "", "RESULT": review(complete=complete), "F": str(f)}
        return self.run_step("summary", env)[2]

    def test_summary_says_incomplete_not_approved(self):
        log = self.summary(False, "**Verdict: ready**")
        self.assertIn("PR review incomplete, not approved", log)
        self.assertIn("**Verdict: ready**", log)
        self.assertIn("<!-- pr-review:summary -->", log)
        self.assertNotIn("incomplete", self.summary(True, "**Verdict: ready**"))

    def test_a_report_too_long_for_a_command_line_is_posted_whole(self):
        report = "\u6f22" * 60000                                                     # 180,000 bytes
        self.assertIn(report, self.summary(True, report))

    def test_a_review_with_no_report_still_gets_a_summary(self):
        self.assertIn("**Verdict: ready** (0 blockers, 0 majors, 0 findings in all)", self.summary(True, ""))


class WorkflowTextTests(Runner):
    def test_both_engines_ask_for_complete(self):
        # one driver for both engines and both passes, and its schema has `complete` as a required boolean
        self.assertIn('"complete": {"type": "boolean"}', self.text)
        self.assertEqual(self.text.count('chunked_review.py" review --engine "$ENGINE"'), 1)
        self.assertEqual(self.text.count('chunked_review.py" confirm --engine "$ENGINE"'), 1)

    def test_background_tasks_are_off_for_both_claude_reviews(self):
        # both passes start the CLI through the driver, which gives every call this environment
        self.assertIn('"CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"', self.text)

    def test_the_reviews_hold_no_github_token(self):
        for name in ("Review", "Confirm with a second review"):
            step = "\n".join(step_lines(self.text, name))
            for word in ("GH_TOKEN", "GITHUB_TOKEN", "github.token"):
                self.assertNotIn(word, step, name)
        self.assertIn("          persist-credentials: false", self.text)

    def test_the_action_only_runs_as_a_courier(self):
        lines = self.text.splitlines()
        uses = [i for i, l in enumerate(lines) if "uses: anthropics/claude-code-action@" in l]
        names = [next(l for l in reversed(lines[:i]) if l.startswith("      - name: ")).split("name: ")[1] for i in uses]
        self.assertEqual(names, ["Resolve the threads the new code fixed", "Approve as the Claude App"])

    def test_decide_step_passes_the_review_mode(self):
        self.assertIn("          MODE: ${{ steps.gate.outputs.mode }}", step_lines(self.text, "Decide whether a second review must confirm"))

    def test_confirm_steps_use_the_model_the_decision_chose(self):
        self.assertNotIn("--model ${{ inputs.confirm-model }}", self.text)
        self.assertNotRegex(self.text, r"(?m)^\s+MODEL: \$\{\{ inputs\.confirm-model")
        self.assertEqual(self.text.count("steps.decide.outputs.confirm_model"), 2)   # the confirm and the final decision


if __name__ == "__main__":
    unittest.main()
