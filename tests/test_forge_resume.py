"""Resume dispatch + cold-spawn fallback (Phase 13 Task 5: Session continuity /
Continuity scope and failure specs).

Two layers:
  - Pure argv-shape unit tests: `dispatch_worker`/`dispatch_reviewer` called
    directly with `resume_thread` set, asserting the resume argv shape/order
    (`codex exec resume --json --output-last-message <path> -m <model> -c
    'model_reasoning_effort="<effort>"' <thread_id> <prompt>`), tier pinning,
    and last-message capture preserved.
  - `execute_task`-level integration tests (direct call, no subprocess, so the
    per-task `threads` dict can be pre-seeded and inspected): rework laps
    resume the worker with a findings-only prompt; discovery reviews never
    resume even when a reviewer thread id already exists; verification laps
    resume the reviewer; a missing thread id or a failed resume falls back to
    exactly one cold spawn with the full brief/packet and records
    `resume_fallback: true`; a fallback that also fails still yields the
    ordinary execution-failure finding path.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from _forge_support import *  # noqa: F401,F403
import test_forge_loop

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import forge_common  # noqa: E402


def _approved_halt_plus_regression_msg():
    """A single review verdict carrying two findings: `h1` (pre-existing x
    contract-breaking -> disposition `halt`, with a drafted `repair_task`)
    and `f1` (in-diff x contract-breaking -> disposition `fix`, reappearing
    carried from the prior attempt -> the stuck rule).
    `h1`'s disposition stays `halt` regardless of whether its canonical id is
    later passed as `approved_ids` — that exemption is `convergence_
    decision`'s step-2 check alone, never the disposition matrix — so this
    is the shape a real reviewer output takes when an already-approved scope
    finding is still named alongside a separately reappearing one."""
    findings = [
        {
            "id": "h1", "summary": "the legacy guard is wrong",
            "location": {"file": "f1.txt", "lines": "99"},
            "provenance": "in-diff", "impact": "contract-breaking",
            "contract_ref": "Acceptance: `true`",
            "convergence": None, "carried_from": None,
            "repair_task": {
                "title": "Fix the legacy guard", "files": ["f1.txt"],
                "spec": "Halt resolution", "tests": ["the guard holds"],
                "acceptance": "`true`", "tier": "standard",
            },
        },
        {
            "id": "f1", "summary": "back again",
            "location": {"file": "f1.txt", "lines": "2"},
            "provenance": "in-diff", "impact": "contract-breaking",
            "contract_ref": "Acceptance: `true`",
            "convergence": None, "carried_from": None,
            "repair_task": None,
        },
    ]
    return json.dumps({"verdict": "findings", "findings": findings})


def _worker_event_stream(thread_id, text="ok"):
    events = [
        {"type": "thread.started", "thread_id": thread_id},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"item_type": "agent_message", "text": text}},
        {"type": "turn.completed"},
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


# --- argv shape: resume_thread set -------------------------------------------


class DispatchResumeArgvTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-resume-argv-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.brief = os.path.join(self.d, "brief.md")
        with open(self.brief, "w") as f:
            f.write("# findings only\n- fix the thing\n")
        self.packet = os.path.join(self.d, "packet.md")
        with open(self.packet, "w") as f:
            f.write("# Packet\n")
        self.run_dir = os.path.join(self.d, "run")
        os.makedirs(self.run_dir, exist_ok=True)
        self.log = os.path.join(self.d, "fakelog")
        self._old_env = {
            k: os.environ.get(k) for k in (
                "FORGE_FAKE_LOG", "FORGE_FAKE_RESPONSES", "FORGE_FAKE_PROMPT_LOG")
        }
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _set_responses(self, responses):
        path = os.path.join(self.d, "responses.json")
        with open(path, "w") as f:
            json.dump(responses, f)
        os.environ["FORGE_FAKE_RESPONSES"] = path
        os.environ["FORGE_FAKE_LOG"] = self.log
        self.plog = self.log + ".prompts"
        os.environ["FORGE_FAKE_PROMPT_LOG"] = self.plog

    def test_worker_resume_argv_shape_and_ordering(self):
        self._set_responses([{"exit": 0, "msg": ""}])
        task = forge_run.Task(number=1, title="t", tier="standard")
        threads = {}
        last_msg_path = os.path.join(self.run_dir, "task-1-worker-last.txt")
        res = forge_run.dispatch_worker(
            task, self.brief, self.fake, self.run_dir, threads,
            resume_thread="th-worker-1",
            models=FIXTURE_MODELS,
        )
        self.assertEqual(
            res.argv,
            [
                self.fake, "exec", "resume", "--json",
                *forge_common.CODEX_ISOLATION_ARGS,
                "--output-last-message", last_msg_path,
                "-m", "gpt-6.2-sol",
                "-c", 'model_reasoning_effort="medium"',
                "th-worker-1",
                # no trailing PROMPT: it rides stdin, unbounded by ARG_MAX
            ],
        )
        self.assertEqual(res.prompt, "# findings only\n- fix the thing\n")

    def test_worker_resume_prompt_has_no_contract_preamble(self):
        # Cold spawn prepends the tier's contract preamble; resume does not —
        # the worker already holds it from the cold-spawn attempt.
        self._set_responses([{"exit": 0, "msg": ""}])
        task = forge_run.Task(number=1, title="t", tier="standard")
        cold = forge_run.dispatch_worker(
            task, self.brief, self.fake, self.run_dir, {},
            models=FIXTURE_MODELS,
        )
        resumed = forge_run.dispatch_worker(
            task, self.brief, self.fake, self.run_dir, {}, resume_thread="th-x",
            models=FIXTURE_MODELS,
        )
        self.assertNotEqual(cold.prompt, resumed.prompt)
        self.assertEqual(resumed.prompt, "# findings only\n- fix the thing\n")
        self.assertGreater(len(cold.prompt), len(resumed.prompt))

    def test_reviewer_resume_argv_shape_and_ordering(self):
        self._set_responses([{"exit": 0, "msg": _pass_msg()}])
        task = forge_run.Task(number=1, title="t", tier="standard")
        threads = {}
        last_msg_path = os.path.join(self.run_dir, "task-1-review-last.txt")
        forge_run.dispatch_reviewer(
            task, self.packet, self.fake, self.run_dir, threads,
            resume_thread="th-reviewer-1", cwd=scratch_repo(self),
            models=FIXTURE_MODELS,
        )
        argvs = _log_argvs(self.log)
        argv = argvs[-1]
        # The fake codex's own log strips argv[0] (its own path, sys.argv[1:]),
        # so this starts at "exec".
        iso = list(forge_common.CODEX_ISOLATION_ARGS)
        self.assertEqual(argv[0:3], ["exec", "resume", "--json"])
        self.assertEqual(argv[3:3 + len(iso)], iso)
        rest = argv[3 + len(iso):]
        self.assertEqual(rest[0:2], ["--output-last-message", last_msg_path])
        self.assertEqual(rest[2:6], [
            "-m", "gpt-6.2-sol", "-c", 'model_reasoning_effort="medium"',
        ])
        self.assertEqual(rest[6], "th-reviewer-1")
        # No sandbox override: the unchanged-repository check is the guarantee.
        self.assertEqual(rest[7:], [])

    def test_resume_output_last_message_still_captures_verdict(self):
        self._set_responses([{"exit": 0, "msg": _pass_msg()}])
        task = forge_run.Task(number=1, title="t", tier="standard")
        verdict = forge_run.dispatch_reviewer(
            task, self.packet, self.fake, self.run_dir, {}, resume_thread="th-1",
            cwd=scratch_repo(self),
            models=FIXTURE_MODELS,
        )
        self.assertEqual(verdict.kind, "pass")


# --- execute_task-level: rework/verification resume + fallback --------------


class ExecuteTaskResumeTests(unittest.TestCase):
    """Direct `execute_task` calls (no subprocess) so the per-task `threads`
    dict can be pre-seeded and read back after the run."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-resume-exec-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.spec_marker = "SPECMARKERUNIQUE"
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write("# Spec\n\n{}\n".format(self.spec_marker))
        self.run_dir = os.path.join(self.d, "run")
        os.makedirs(self.run_dir, exist_ok=True)
        self.log = os.path.join(self.d, "fakelog")
        self._old_env = {
            k: os.environ.get(k) for k in (
                "FORGE_FAKE_LOG", "FORGE_FAKE_RESPONSES", "FORGE_FAKE_PROMPT_LOG")
        }
        self.addCleanup(self._restore_env)

    def _restore_env(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _git(self, *args):
        subprocess.run(
            ["git", *args], cwd=self.d, check=True, capture_output=True, text=True
        )

    def _init_repo(self):
        with open(os.path.join(self.d, ".gitignore"), "w") as f:
            f.write("fakelog*\nresponses.json\nrun/\n.forge/\n")
        self._git("init")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "Test")
        self._git("add", "-A")
        self._git("commit", "-m", "base")

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _set_responses(self, responses):
        path = os.path.join(self.d, "responses.json")
        with open(path, "w") as f:
            json.dump(responses, f)
        os.environ["FORGE_FAKE_RESPONSES"] = path
        os.environ["FORGE_FAKE_LOG"] = self.log
        self.plog = self.log + ".prompts"
        os.environ["FORGE_FAKE_PROMPT_LOG"] = self.plog

    def _task1(self, plan_path):
        tasks = forge_run.parse_plan_tasks(plan_path)
        return forge_run.order_tasks(tasks)[0]

    def test_rework_resumes_worker_with_findings_only_prompt(self):
        # A fix finding on attempt 1 reworks; attempt 2's worker dispatch must
        # resume (using the thread captured on attempt 1) with a prompt that
        # carries the finding text but neither the brief nor the spec.
        plan = self._plan(PLAN_STD_TRACKED)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        self._init_repo()
        self._set_responses([
            {"exit": 0, "msg": "", "stdout": _worker_event_stream("th-w1")},  # a1 worker
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "GUARDXYZ needed here")},                      # a1 review
            {"exit": 0, "msg": ""},                                          # a2 worker (resume)
            {"exit": 0, "msg": _pass_msg()},                                 # a2 review
        ])
        task = self._task1(plan)
        threads = {}
        outcome = forge_run.execute_task(
            task, plan, self.spec, self.run_dir, self.fake, self.d, threads,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(threads.get("task-1-worker"), "th-w1")
        argvs = _log_argvs(self.log)
        prompts = _log_prompts(self.plog)
        worker_calls = [
            (a, pr) for a, pr in zip(argvs, prompts)
            if "--output-last-message" in a
            and "task-1-worker-last" in a[a.index("--output-last-message") + 1]
        ]
        self.assertEqual(len(worker_calls), 2)
        worker_a2, prompt = worker_calls[-1]
        self.assertIn("resume", worker_a2)
        self.assertIn("th-w1", worker_a2)
        self.assertIn("GUARDXYZ", prompt)
        self.assertNotIn(self.spec_marker, prompt)
        self.assertNotIn("Do the thing", prompt)  # the plan's Goal text (brief re-paste)
        # The task block is never re-pasted; the record path and instruction
        # are the one addition every resumed worker prompt carries (Scope
        # widening, The worker's record), so the widenings text itself, which
        # mentions `**Files:**`, is cut off before checking for the block.
        self.assertNotIn("### Task 1", prompt)
        body, _, record = prompt.partition("# Widenings record")
        self.assertNotIn("Files:", body)
        self.assertIn("task-1/widenings.json", record)

    def test_discovery_review_dispatches_cold_even_with_a_preexisting_thread_id(self):
        plan = self._plan(PLAN_STD)
        self._init_repo()
        self._set_responses([
            {"exit": 0, "msg": ""},           # worker
            {"exit": 0, "msg": _pass_msg()},  # reviewer (discovery)
        ])
        task = self._task1(plan)
        # A stale reviewer thread id pre-seeded for this task's role -- must be
        # ignored on attempt 1 (discovery is always cold), even though it's
        # sitting right there.
        threads = {"task-1-reviewer": "th-stale-preexisting"}
        outcome = forge_run.execute_task(
            task, plan, self.spec, self.run_dir, self.fake, self.d, threads,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        argvs = _log_argvs(self.log)
        rev = _find_dispatch(argvs, "task-1-review-last")
        self.assertIsNotNone(rev, argvs)
        self.assertNotIn("resume", rev)
        self.assertNotIn("th-stale-preexisting", rev)
        with open(os.path.join(self.run_dir, "task-1-attempt-1.json")) as f:
            receipt = json.load(f)
        self.assertFalse(receipt["resume_fallback"])

    def test_verification_review_resumes_when_thread_id_exists(self):
        plan = self._plan(PLAN_STD_TRACKED)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        self._init_repo()
        self._set_responses([
            {"exit": 0, "msg": "", "stdout": _worker_event_stream("th-w1")},  # a1 worker
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "issue"), "stdout": _worker_event_stream("th-r1")},  # a1 review
            {"exit": 0, "msg": ""},           # a2 worker (resume)
            {"exit": 0, "msg": _pass_msg()},  # a2 review (verification, resume)
        ])
        task = self._task1(plan)
        threads = {}
        outcome = forge_run.execute_task(
            task, plan, self.spec, self.run_dir, self.fake, self.d, threads,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(threads.get("task-1-reviewer"), "th-r1")
        argvs = _log_argvs(self.log)
        review_calls = [
            a for a in argvs
            if "--output-last-message" in a
            and "task-1-review-last" in a[a.index("--output-last-message") + 1]
        ]
        self.assertEqual(len(review_calls), 2)
        self.assertNotIn("resume", review_calls[0])   # discovery: cold
        self.assertIn("resume", review_calls[1])       # verification: resumed
        self.assertIn("th-r1", review_calls[1])

    def test_missing_worker_thread_id_falls_back_cold_with_resume_flag(self):
        # Attempt 1's worker never emits a thread.started event (no captured
        # id), so attempt 2's rework lap has nothing to resume -- it must
        # dispatch cold with the full brief and record the fallback.
        plan = self._plan(PLAN_STD_TRACKED)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        self._init_repo()
        self._set_responses([
            {"exit": 0, "msg": ""},                                          # a1 worker (no thread)
            {"exit": 0, "msg": _fix_findings_msg("f1.txt", "2", "issue")},    # a1 review
            {"exit": 0, "msg": ""},                                          # a2 worker (cold fallback)
            {"exit": 0, "msg": _pass_msg()},                                 # a2 review
        ])
        task = self._task1(plan)
        threads = {}
        outcome = forge_run.execute_task(
            task, plan, self.spec, self.run_dir, self.fake, self.d, threads,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        argvs = _log_argvs(self.log)
        worker_calls = [
            a for a in argvs
            if "--output-last-message" in a
            and "task-1-worker-last" in a[a.index("--output-last-message") + 1]
        ]
        self.assertEqual(len(worker_calls), 2)  # no doubled resume-then-cold call
        self.assertNotIn("resume", worker_calls[1])
        with open(os.path.join(self.run_dir, "task-1-attempt-2.json")) as f:
            receipt = json.load(f)
        self.assertTrue(receipt["resume_fallback"])
        self.assertEqual(receipt["status"], "passed")

    def test_failed_worker_resume_retries_cold_once_and_converges(self):
        plan = self._plan(PLAN_STD_TRACKED)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        self._init_repo()
        self._set_responses([
            {"exit": 0, "msg": "", "stdout": _worker_event_stream("th-w1")},  # a1 worker
            {"exit": 0, "msg": _fix_findings_msg("f1.txt", "2", "issue")},    # a1 review
            {"exit": 9, "msg": ""},                                          # a2 worker resume: fails
            {"exit": 0, "msg": ""},                                          # a2 worker cold fallback: ok
            {"exit": 0, "msg": _pass_msg()},                                 # a2 review
        ])
        task = self._task1(plan)
        threads = {}
        outcome = forge_run.execute_task(
            task, plan, self.spec, self.run_dir, self.fake, self.d, threads,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        argvs = _log_argvs(self.log)
        worker_calls = [
            a for a in argvs
            if "--output-last-message" in a
            and "task-1-worker-last" in a[a.index("--output-last-message") + 1]
        ]
        # Attempt 1 (cold) + attempt 2 resume (fails) + attempt 2 cold fallback.
        self.assertEqual(len(worker_calls), 3)
        self.assertIn("resume", worker_calls[1])
        self.assertNotIn("resume", worker_calls[2])
        with open(os.path.join(self.run_dir, "task-1-attempt-2.json")) as f:
            receipt = json.load(f)
        self.assertTrue(receipt["resume_fallback"])
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["worker_exit_code"], 0)  # the cold fallback's exit code

    def test_failed_cold_fallback_worker_still_yields_execution_failure_finding(self):
        # Both the resume attempt AND its cold-spawn fallback fail: the
        # execution-failure finding path (worker crash -> implicit fix-retry
        # finding, rework) is exercised exactly as it was before Task 5 —
        # continuity never changes what a genuine dispatch failure means.
        plan = self._plan(PLAN_STD_TRACKED)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        self._init_repo()
        self._set_responses([
            {"exit": 0, "msg": "", "stdout": _worker_event_stream("th-w1")},  # a1 worker
            {"exit": 0, "msg": _fix_findings_msg("f1.txt", "2", "issue")},    # a1 review
            {"exit": 9, "msg": ""},                                          # a2 worker resume: fails
        ])
        task = self._task1(plan)
        threads = {}
        outcome = forge_run.execute_task(
            task, plan, self.spec, self.run_dir, self.fake, self.d, threads,
            models=FIXTURE_MODELS,
        )
        # Every remaining call clamps to the last scripted response (exit 9),
        # so the worker never recovers and the backstop eventually halts.
        self.assertEqual(outcome.status, "escalated")
        with open(os.path.join(self.run_dir, "task-1-attempt-2.json")) as f:
            receipt = json.load(f)
        self.assertEqual(receipt["status"], "rework")
        self.assertTrue(receipt["resume_fallback"])
        self.assertEqual(receipt["worker_exit_code"], 9)
        self.assertEqual(receipt["outstanding_findings"], [])
        self.assertIsNone(receipt["review_verdict"])  # execution failure preempts review


if __name__ == "__main__":
    unittest.main()


# --- reconciliation after a halt (Halt resolution spec) ----------------------


class ReconcileResumeTests(unittest.TestCase):
    """`execute_task` resuming a frozen `scope-decision` halt: the first
    worker prompt is the reconciliation brief (resolution delta + the
    resolved finding), and the restored convergence state carries the prior
    attempt count and resolved-id set forward."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-reconcile-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write("# Spec\n\nNothing referenced.\n")
        self.run_dir = os.path.join(self.d, "run")
        os.makedirs(self.run_dir, exist_ok=True)
        self.log = os.path.join(self.d, "fakelog")
        self._old_env = {
            k: os.environ.get(k) for k in (
                "FORGE_FAKE_LOG", "FORGE_FAKE_RESPONSES", "FORGE_FAKE_PROMPT_LOG")
        }
        self.addCleanup(self._restore_env)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        with open(os.path.join(self.d, ".gitignore"), "w") as f:
            f.write("fake_codex.py\nfakelog*\nresponses.json\nrun/\n.forge/\nplan.md\nspec.md\n")
        self._git("init")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "Test")
        self._git("add", "-A")
        self._git("commit", "-m", "base")
        self.plan = self._plan(PLAN_STD_TRACKED)

    def _restore_env(self):
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def _git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.d, check=True, capture_output=True, text=True
        ).stdout

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        # Committed (not ignored): scope reads the plan as committed at the
        # checkpoint, and an in-repo plan absent there is a contract error.
        subprocess.run(["git", "add", "-f", name], cwd=self.d, check=True,
                       capture_output=True, text=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m",
                        "plan " + name], cwd=self.d, check=True,
                       capture_output=True, text=True)
        return p

    def _set_responses(self, responses):
        path = os.path.join(self.d, "responses.json")
        with open(path, "w") as f:
            json.dump(responses, f)
        os.environ["FORGE_FAKE_RESPONSES"] = path
        os.environ["FORGE_FAKE_LOG"] = self.log
        self.plog = self.log + ".prompts"
        os.environ["FORGE_FAKE_PROMPT_LOG"] = self.plog

    def _task1(self):
        return forge_run.order_tasks(forge_run.parse_plan_tasks(self.plan))[0]

    # A halt-avoidance nudge is any sentence that names the halt and then
    # offers a condition under which it goes away. This matches the escape
    # CONNECTIVE rather than one fixed phrase, so a reword of the same nudge
    # still trips it: "will halt again unless the work answers them", "until
    # they are fixed", "if you address them", "by clearing them" all match.
    # The nudge matters because the only way a worker can clear a
    # pre-existing scope finding is to edit code the plan never claimed —
    # which reclassifies it in-diff, flips its disposition from `halt` to
    # `fix`, and launders the human's scope decision into an auto-repair.
    NUDGE_RE = re.compile(
        r"halt[^.]*?\b(unless|until|if you|once you|when you|so long as|"
        r"by (?:fixing|resolving|addressing|answering|clearing)|"
        r"avoid|prevent)\b",
        re.IGNORECASE,
    )
    # A finding the worker must not act on has to carry an explicit
    # prohibition; a line that merely describes the resolution reads as
    # licence to act on it.
    PROHIBITION_RE = re.compile(r"\b(do not|don't|never|not your job)\b",
                                re.IGNORECASE)

    def test_reconcile_brief_never_offers_a_way_out_of_the_halt(self):
        task = self._task1()
        unresolved = forge_run._reconcile_brief(
            task, self.run_dir, True, "", "", [],
        )
        # The consequence is named — the worker should know the task halts
        # again — but with no condition attached under which it would not.
        # Anchored on the halt-consequence sentence itself, not merely the
        # section heading ("## Resumed after a halt"): `assertIn("halt", ...)`
        # alone is satisfied by that heading and stays green even if the
        # sentence naming the consequence is deleted outright.
        self.assertRegex(
            unresolved,
            r"will halt on them again|not your job",
        )
        self.assertIsNone(self.NUDGE_RE.search(unresolved), unresolved)
        # And the edit that would launder the scope decision is forbidden
        # outright, not merely left unmentioned.
        self.assertRegex(unresolved, r"(?i)do not edit[^.]*pre-existing")
        resolved = forge_run._reconcile_brief(
            task, self.run_dir, True, "", "",
            [{"id": "h1", "summary": "legacy guard", "resolution": "repair"},
             {"id": "h2", "summary": "other thing", "resolution": "defer"}],
        )
        self.assertIsNone(self.NUDGE_RE.search(resolved), resolved)
        finding_lines = [ln for ln in resolved.splitlines()
                         if ln.startswith("- h")]
        self.assertEqual(len(finding_lines), 2, resolved)
        for line in finding_lines:
            # Both resolutions bound the worker: `repair` says the fix is
            # already made, `defer` says leave it — neither is an opening to
            # edit the pre-existing code further.
            self.assertTrue(self.PROHIBITION_RE.search(line), line)

    def test_reconcile_brief_no_resolution_text_is_class_aware(self):
        # Task 6 widened freezing to every halt class, but the scope-decision
        # prose is false for the others — and its "clearing it is not your
        # job" tells a `stuck`/`backstop` worker not to do the very work the
        # resume exists to let it do.
        task = self._task1()
        causes = {
            "regression": "regression",
            "stuck": "stuck",
            "backstop": "backstop",
            "gate": "gate",
        }
        for reason, word in causes.items():
            brief = forge_run._reconcile_brief(
                task, self.run_dir, True, "", "", [], halt_reason=reason,
            )
            self.assertIn(word, brief)
            # None of the scope-decision-only claims may appear.
            self.assertNotIn("scope findings still stand", brief)
            self.assertNotIn("not your job", brief)
            self.assertNotIn("--resolve", brief)
            # And no halt-avoidance nudge in the class-specific text either.
            self.assertIsNone(self.NUDGE_RE.search(brief), brief)
        # The scope-decision text is unchanged and still explicit.
        scope = forge_run._reconcile_brief(
            task, self.run_dir, True, "", "", [], halt_reason="scope-decision",
        )
        self.assertIn("not your job", scope)
        self.assertRegex(scope, r"(?i)do not edit[^.]*pre-existing")

    def test_reconcile_brief_class_comes_from_the_halt_record(self):
        # The class must reach `_reconcile_brief` from the resumed halt
        # record, not be assumed: a `stuck` resume dispatched with the
        # scope-decision brief is the defect.
        self._set_responses([
            {"exit": 0, "msg": ""},           # resumed worker
            {"exit": 0, "msg": _pass_msg()},  # review
        ])
        resume = forge_run.HaltResume(
            restored=True, resolution_delta="", frozen_diff="",
            findings=[], attempt=1, state=forge_run.ConvergenceState(),
            halt_reason="stuck",
        )
        outcome = forge_run.execute_task(
            self._task1(), self.plan, self.spec, self.run_dir, self.fake,
            self.d, {}, resume=resume,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        with open(os.path.join(self.run_dir, "task-1-reconcile.md")) as f:
            reconcile = f.read()
        self.assertIn("stuck", reconcile)
        self.assertNotIn("not your job", reconcile)

    def test_reconcile_brief_carries_delta_and_names_resolved_finding(self):
        self._set_responses([
            {"exit": 0, "msg": ""},           # resumed worker
            {"exit": 0, "msg": _pass_msg()},  # review
        ])
        resume = forge_run.HaltResume(
            restored=True,
            resolution_delta="--- a/f1.txt\n+++ b/f1.txt\n+HUMANFIXMARKER\n",
            frozen_diff="",
            findings=[{"id": "h1", "identity": "t1:h1",
                       "summary": "the legacy guard is wrong",
                       "disposition": "halt"}],
            attempt=1,
            state=forge_run.ConvergenceState(),
        )
        outcome = forge_run.execute_task(
            self._task1(), self.plan, self.spec, self.run_dir, self.fake,
            self.d, {}, approved_ids=frozenset({"t1:h1"}), resume=resume,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        brief_path = os.path.join(self.run_dir, "task-1-attempt-2-brief.md")
        with open(brief_path) as f:
            brief = f.read()
        self.assertIn("HUMANFIXMARKER", brief)
        self.assertIn("- t1:h1 (", brief)
        self.assertIn("the legacy guard is wrong", brief)
        prompts = _log_prompts(self.plog)
        self.assertTrue(any("HUMANFIXMARKER" in p for p in prompts), prompts)

    def test_restored_state_keeps_attempt_count(self):
        # The halt happened on attempt 2 with `f1` already recorded resolved.
        # The resumed attempt is 3 (the backstop is not reset); a finding
        # reusing the id `f1` is an ordinary fix finding, so it reworks on
        # attempt 3 and passes on attempt 4.
        self._set_responses([
            {"exit": 0, "msg": ""},                                        # worker
            {"exit": 0, "msg": _fix_findings_msg("f1.txt", "2", "back again")},
            {"exit": 0, "msg": ""},                                        # worker
            {"exit": 0, "msg": _pass_msg()},                               # review
        ])
        resume = forge_run.HaltResume(
            restored=False, resolution_delta="", frozen_diff="",
            findings=[{"id": "h1", "summary": "scope call"}],
            attempt=2,
            state=forge_run.ConvergenceState(resolved_ids={"t1:f1"}),
        )
        outcome = forge_run.execute_task(
            self._task1(), self.plan, self.spec, self.run_dir, self.fake,
            self.d, {}, approved_ids=frozenset({"t1:h1"}), resume=resume,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "passed")
        self.assertEqual(outcome.attempts, 4)
        with open(os.path.join(self.run_dir, "task-1-attempt-3.json")) as f:
            receipt = json.load(f)
        self.assertEqual(receipt["attempt"], 3)

    def test_approved_scope_finding_does_not_leak_repair_task_into_a_different_halt_class(self):
        # h1 is an approved scope-decision finding (still named by the
        # reviewer, disposition stays `halt`) but exempted from step 2; f1
        # is carried from the prior attempt with nothing resolved, halting as
        # `stuck`.
        # The record must not surface h1's already-human-actioned
        # repair_task under this non-scope halt reason (Task 6 Interface:
        # "repair_task is null for the classes that carry no drafted
        # repair").
        self._set_responses([
            {"exit": 0, "msg": ""},                                        # worker
            {"exit": 0, "msg": _approved_halt_plus_regression_msg()},
        ])
        resume = forge_run.HaltResume(
            restored=False, resolution_delta="", frozen_diff="",
            findings=[{"id": "h1", "summary": "scope call"}],
            attempt=2,
            state=forge_run.ConvergenceState(carried_ids={"t1:f1"}),
        )
        outcome = forge_run.execute_task(
            self._task1(), self.plan, self.spec, self.run_dir, self.fake,
            self.d, {}, approved_ids=frozenset({"t1:h1"}), resume=resume,
            models=FIXTURE_MODELS,
        )
        self.assertEqual(outcome.status, "escalated")
        self.assertEqual(outcome.halt_reason, "stuck")
        self.assertIsNone(outcome.repair_task)
        with open(os.path.join(self.run_dir, "task-1-attempt-3.json")) as f:
            receipt = json.load(f)
        self.assertIsNone(receipt["repair_task"])
        self.assertFalse(
            os.path.exists(os.path.join(self.run_dir, "task-1-attempt-1.json"))
        )


PLAN_APPROVED = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: Standard task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `grep -q FROZENWORK f1.txt` passes

**Tier:** standard

**Depends on:** nothing
"""


class ApprovalsOutliveHaltTests(unittest.TestCase):
    """An approval is run-level state: it is written to run.json's own
    `approved` field, survives the halt record being cleared, and is read back
    on every later invocation without restating `--resolve` (Halt resolution /
    Receipts and run state). End-to-end through the CLI."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-approved-resume-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.run_dir = os.path.join(self.d, "run")
        self.log = os.path.join(self.d, "fakelog")
        self.f1 = os.path.join(self.d, "f1.txt")
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write(MINIMAL_SPEC)
        with open(self.f1, "w") as f:
            f.write("base\n")
        with open(os.path.join(self.d, ".gitignore"), "w") as f:
            f.write("fake_codex.py\nfakelog*\nresponses.json\nrun/\n.forge/\n")
        self.plan = os.path.join(self.d, "plan.md")
        with open(self.plan, "w") as f:
            f.write(PLAN_APPROVED)
        for args in (("init",), ("config", "user.email", "t@example.com"),
                     ("config", "user.name", "Test"), ("add", "-A"),
                     ("commit", "-m", "base")):
            subprocess.run(["git", *args], cwd=self.d, check=True,
                           capture_output=True, text=True)

    def _run(self, responses, extra_args=()):
        for suffix in ("", ".prompts"):
            if os.path.exists(self.log + suffix):
                os.remove(self.log + suffix)
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        env["FORGE_FAKE_PROMPT_LOG"] = self.log + ".prompts"
        resp_path = os.path.join(self.d, "responses.json")
        with open(resp_path, "w") as f:
            json.dump(responses, f)
        env["FORGE_FAKE_RESPONSES"] = resp_path
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), self.plan, "--spec", self.spec,
             "--run-dir", self.run_dir, "--codex-bin", self.fake, *extra_args],
            cwd=self.d, capture_output=True, text=True, env=env,
        )

    def _run_json(self):
        with open(os.path.join(self.run_dir, "run.json")) as f:
            return json.load(f)

    def _halt_msg(self, ref="Acceptance: `true`", carried_from=None):
        return _fix_findings_msg(
            "f1.txt", "99", "the legacy guard is wrong", id="h1",
            contract_ref=ref, carried_from=carried_from,
            repair_task={
                "title": "Fix the legacy guard", "files": ["f1.txt"],
                "spec": "Halt resolution", "tests": ["the guard holds"],
                "acceptance": "`true`", "tier": "standard",
            },
        )

    def _halt_then_resolve(self):
        res = self._run([
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "FROZENWORK\n"},
            {"exit": 0, "msg": self._halt_msg()},
        ])
        self.assertEqual(res.returncode, 2, res.stderr)
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_resolve_survives_the_halt_record_being_cleared(self):
        self._halt_then_resolve()
        run = self._run_json()
        self.assertIsNone(run.get("halt"))
        self.assertEqual(run["approved"], ["t1:h1"])

    def test_second_resume_keeps_first_approval_without_restating_resolve(self):
        self._halt_then_resolve()
        res = self._run([{"exit": 0, "msg": _pass_msg()}])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._run_json()["approved"], ["t1:h1"])

    # --- rework lap: every write site, final-review wiring, defer, validation

    def _halt(self):
        res = self._run([
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "FROZENWORK\n"},
            {"exit": 0, "msg": self._halt_msg()},
        ])
        self.assertEqual(res.returncode, 2, res.stderr)

    def _env_for(self, responses):
        for suffix in ("", ".prompts"):
            if os.path.exists(self.log + suffix):
                os.remove(self.log + suffix)
        resp_path = os.path.join(self.d, "responses.json")
        with open(resp_path, "w") as f:
            json.dump(responses, f)
        patcher = mock.patch.dict(os.environ, {
            "FORGE_FAKE_LOG": self.log, "FORGE_FAKE_RESPONSES": resp_path,
        })
        patcher.start()
        self.addCleanup(patcher.stop)

    def _seed_the_approved_finding(self):
        # A scoped carried_from may only name a prior finding the final review
        # was given, so the final reviewer that re-raises the approved t1:h1
        # is handed it as a replayed seed (run.json's seeded_findings).
        path = os.path.join(self.run_dir, "run.json")
        run = self._run_json()
        run["seeded_findings"] = [{
            "id": "t1:h1", "identity": "t1:h1", "summary": "the legacy guard",
            "location": {"file": "f1.txt", "lines": "99"},
            "provenance": "in-run", "impact": "unverifiable",
            "contract_ref": None, "convergence": None, "carried_from": None,
            "repair_task": None, "disposition": "seed",
        }]
        with open(path, "w") as f:
            json.dump(run, f)

    def _in_process(self, responses, **kw):
        self._env_for(responses)
        return forge_run.run_plan(
            self.plan, self.spec, self.run_dir, self.fake, self.d, **kw)

    def test_final_review_of_a_later_resume_honors_the_run_level_approval(self):
        self._halt_then_resolve()
        # The final reviewer re-raises the already-approved pre-existing
        # finding; only the runner threading approved_ids into the final
        # review's convergence lets that pass instead of halting again.
        self._seed_the_approved_finding()
        res = self._run([{"exit": 0, "msg": self._halt_msg(ref="t1", carried_from="t1:h1")}])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

    def test_every_run_json_write_of_a_resumed_run_carries_approved(self):
        self._halt()
        real = forge_run.write_run_json
        seen = []

        def spy(*args, **kwargs):
            seen.append(kwargs.get("approved"))
            return real(*args, **kwargs)

        with mock.patch.object(forge_run, "write_run_json", side_effect=spy):
            rc = self._in_process(
                [{"exit": 0, "msg": ""},
                 {"exit": 0, "msg": self._halt_msg()},
                 {"exit": 0, "msg": _pass_msg()}],
                resolve={"h1": "repair"})
        self.assertEqual(rc, 0)
        self.assertGreaterEqual(len(seen), 4)
        for approved in seen:
            self.assertEqual(sorted(approved or []), ["t1:h1"], seen)

    def test_contract_error_write_keeps_run_level_approved_and_halt(self):
        self._halt()
        path = os.path.join(self.run_dir, "run.json")
        run = self._run_json()
        run["approved"] = ["h0"]
        with open(path, "w") as f:
            json.dump(run, f)
        res = self._run([], extra_args=["--resolve", "nope9=repair"])
        self.assertEqual(res.returncode, 1, res.stderr)
        after = self._run_json()
        self.assertEqual(after["approved"], ["h0"])
        self.assertEqual(after["halt"]["task"], 1)

    def test_malformed_approved_never_discards_the_halt_record(self):
        self._halt()
        path = os.path.join(self.run_dir, "run.json")
        run = self._run_json()
        halt = run["halt"]
        run["approved"] = {"h1": "repair"}
        with open(path, "w") as f:
            json.dump(run, f)
        res = self._run([], extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn(path, res.stderr)
        self.assertEqual(self._run_json().get("halt"), halt)

    def test_defer_resolution_survives_a_kill_after_the_halt_clears(self):
        self._halt()
        with mock.patch.object(
            forge_run, "run_final_review_loop",
            side_effect=RuntimeError("simulated kill"),
        ):
            with self.assertRaises(RuntimeError):
                self._in_process(
                    [{"exit": 0, "msg": ""},
                     {"exit": 0, "msg": self._halt_msg()}],
                    resolve={"h1": "defer"})
        run = self._run_json()
        self.assertIsNone(run.get("halt"))
        self.assertEqual(run["approved"], ["t1:h1"])
        self.assertEqual(
            [d.get("id") for d in run.get("deferrals") or []], ["h1"])
        self.assertEqual(
            [d.get("identity") for d in run.get("deferrals") or []], ["t1:h1"])
        # The next resume neither re-halts nor loses the deferral.
        self._seed_the_approved_finding()
        res = self._run([{"exit": 0, "msg": self._halt_msg(ref="t1", carried_from="t1:h1")}])
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(
            [d.get("id") for d in self._run_json().get("deferrals") or []],
            ["h1"])

    def test_resolve_of_a_run_level_only_id_still_errors_without_a_halt(self):
        self._halt_then_resolve()
        res = self._run([], extra_args=["--resolve", "h1=defer"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("h1", res.stderr)
        self.assertIn("no halt record", res.stderr)
        self.assertEqual(self._run_json()["approved"], ["t1:h1"])

    # --- review-scoped identities (#128)

    def _edit_halt(self, fn):
        path = os.path.join(self.run_dir, "run.json")
        run = self._run_json()
        fn(run["halt"])
        with open(path, "w") as f:
            json.dump(run, f)

    def test_resolve_accepts_a_full_identity_on_a_scope_decision_halt(self):
        self._halt()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "t1:h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._run_json()["approved"], ["t1:h1"])

    def test_resolve_accepts_a_bare_id_matching_exactly_one_identity(self):
        self._halt()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._run_json()["approved"], ["t1:h1"])

    def test_resolve_raises_listing_candidates_for_an_ambiguous_bare_id(self):
        self._halt()

        def add_twin(halt):
            twin = dict(halt["findings"][0], identity="t2:h1")
            halt["findings"].append(twin)

        self._edit_halt(add_twin)
        before = self._run_json()["halt"]
        res = self._run([], extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("ambiguous", res.stderr)
        self.assertIn("t1:h1", res.stderr)
        self.assertIn("t2:h1", res.stderr)
        self.assertEqual(self._run_json()["halt"], before)

    def test_resolve_raises_naming_an_identity_no_halt_record_carries(self):
        self._halt()
        res = self._run([], extra_args=["--resolve", "t9:h1=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("t9:h1", res.stderr)
        self.assertIn("t1:h1", res.stderr)  # the outstanding identity, listed

    def test_reconciliation_brief_names_resolved_findings_by_identity(self):
        self._halt_then_resolve()
        with open(os.path.join(self.run_dir, "task-1-reconcile.md")) as f:
            brief = f.read()
        self.assertIn("- t1:h1 (repair)", brief)

    def test_a_halt_record_whose_findings_lack_identity_raises_naming_run_json(self):
        self._halt()

        def strip(halt):
            for f in halt["findings"]:
                f.pop("identity", None)

        self._edit_halt(strip)
        res = self._run([], extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn(os.path.join(self.run_dir, "run.json"), res.stderr)
        self.assertIn("identity", res.stderr)

    def test_resolve_defer_stages_exactly_the_named_identity(self):
        self._halt()

        def add_other_task_twin(halt):
            twin = dict(halt["findings"][0], identity="t5:h1")
            halt["findings"].append(twin)

        self._edit_halt(add_other_task_twin)
        with mock.patch.object(
            forge_run, "run_final_review_loop",
            side_effect=RuntimeError("simulated kill"),
        ):
            with self.assertRaises(RuntimeError):
                self._in_process(
                    [{"exit": 0, "msg": ""},
                     {"exit": 0, "msg": self._halt_msg(
                         carried_from=None)}],
                    resolve={"t1:h1": "defer"})
        run = self._run_json()
        staged = run.get("deferrals") or []
        self.assertEqual([d.get("identity") for d in staged], ["t1:h1"])
        self.assertEqual([d.get("task_number") for d in staged], [1])
        self.assertEqual(run["approved"], ["t1:h1"])

    def test_scope_approval_in_one_task_does_not_exempt_another_tasks_finding(self):
        # f1 approved while resolving task 2 (identity t2:h1) must not exempt
        # task 5's own h1 (identity t5:h1): it halts scope-decision.
        os.makedirs(self.run_dir, exist_ok=True)
        # Outside the repository: an in-repo plan must be committed (scope
        # reads it at the checkpoint), and this one is deliberately not.
        outside = tempfile.mkdtemp(prefix="forge-plan5-")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        plan5 = os.path.join(outside, "plan5.md")
        with open(plan5, "w") as f:
            f.write(PLAN_APPROVED.replace("Task 1", "Task 5"))
        task = forge_run.order_tasks(forge_run.parse_plan_tasks(plan5))[0]
        self.assertEqual(task.number, 5)
        outcome = self._execute_task5(
            task, plan5, frozenset({"t2:h1"}))
        self.assertEqual(outcome.status, "escalated")
        self.assertEqual(outcome.halt_reason, "scope-decision")
        outcome = self._execute_task5(
            task, plan5, frozenset({"t5:h1"}))
        self.assertEqual(outcome.status, "passed")

    def _execute_task5(self, task, plan5, approved_ids):
        run_dir = os.path.join(self.run_dir, "run5-{}".format(
            "-".join(sorted(i.replace(":", "_") for i in approved_ids))))
        os.makedirs(run_dir, exist_ok=True)
        self._env_for([{"exit": 0, "msg": "", "append_file": self.f1,
                        "append_text": "FROZENWORK\n"},
                       {"exit": 0, "msg": self._halt_msg()}])
        return forge_run.execute_task(
            task, plan5, self.spec, run_dir, self.fake, self.d, {},
            approved_ids=approved_ids, models=FIXTURE_MODELS)


class UnverifiedResolveTests(UnverifiedCase):
    """`--resolve` on an `unverified` stage halt: the id is an unverified
    entry's, `accept:<evidence>` | `defer` | `repair` is the human's call, and
    the resumed run re-runs the final review (Resume; Halt resolution)."""

    EVIDENCE = "ran the migration by hand against prod snapshot"

    def _halt(self, *pairs):
        rc, _, err = self.run_main(self.first_call(self.seed_msg(*pairs)))
        self.assertEqual(rc, 2, err)

    def _resume(self, args, *pairs):
        """Resume with the final reviewer re-raising ``pairs`` as seeds."""
        return self.run_main(
            [self.final(self.seed_msg(*pairs)), self.DOC_SYNC_CLEAN], args)

    def test_accept_records_evidence_reruns_final_review_and_completes(self):
        self._halt(("f1", "no prod data"))
        rc, _, err = self._resume(
            ["--resolve", "f1=accept:" + self.EVIDENCE], ("f1", "no prod data"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.dispatches("final-review-last")), 1)
        self.assertEqual(len(self.dispatches("doc-sync-last")), 1)
        self.assertEqual(self.run_json()["status"], "passed")
        self.assertEqual(self.entry("final:f1")["call"],
                         {"verb": "accept", "evidence": self.EVIDENCE})
        self.assertIsNone(self.run_json().get("halt"))

    def test_defer_stages_a_deferral_naming_the_entry_and_completes(self):
        self._halt(("f1", "no prod data"))
        rc, _, err = self._resume(["--resolve", "f1=defer"], ("f1", "no prod data"))
        self.assertEqual(rc, 0, err)
        deferrals = self.run_json()["deferrals"]
        self.assertEqual([d["id"] for d in deferrals], ["final:f1"])
        self.assertIn("f1", deferrals[0]["summary"])
        self.assertEqual(deferrals[0]["stage"], "final-review")
        self.assertEqual(self.entry("final:f1")["call"],
                         {"verb": "defer", "evidence": None})

    def test_repair_reruns_final_review_and_completes(self):
        self._halt(("f1", "no prod data"))
        rc, _, err = self._resume(["--resolve", "f1=repair"], ("f1", "no prod data"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(self.dispatches("final-review-last")), 1)
        self.assertEqual(self.entry("final:f1")["call"],
                         {"verb": "repair", "evidence": None})

    def test_resolving_one_of_two_halts_again_naming_only_the_other(self):
        self._halt(("f1", "a"), ("f2", "b"))
        rc, _, err = self._resume(
            ["--resolve", "f1=repair"], ("f1", "a"), ("f2", "b"))
        self.assertEqual(rc, 2, err)
        halt = self.run_json()["halt"]
        self.assertEqual([o["id"] for o in halt["outstanding"]], ["final:f2"])
        self.assertEqual(len(self.dispatches("doc-sync-last")), 0)

    def test_resolve_accepts_a_full_identity_on_an_unverified_entry(self):
        self._halt(("f1", "no prod data"))
        rc, _, err = self._resume(
            ["--resolve", "final:f1=repair"], ("f1", "no prod data"))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.entry("final:f1")["call"],
                         {"verb": "repair", "evidence": None})

    def _add_twin_entry(self):
        """A second open finding entry whose local id is f1, as a seed
        replayed from task 2 would leave beside the final review's own."""
        path = os.path.join(self.run_dir, "run.json")
        run = self.run_json()
        twin = {"kind": "finding", "id": "t2:f1", "reason": "twin",
                "call": None}
        run["unverified"].append(twin)
        run["halt"]["outstanding"].append(
            {"kind": "finding", "id": "t2:f1", "reason": "twin"})
        with open(path, "w") as f:
            json.dump(run, f)

    def test_bare_id_resolves_to_the_one_open_entry_carrying_it(self):
        self._halt(("f1", "a"), ("f2", "b"))
        rc, _, err = self._resume(
            ["--resolve", "f2=repair"], ("f1", "a"), ("f2", "b"))
        self.assertEqual(rc, 2, err)
        self.assertEqual(self.entry("final:f2")["call"],
                         {"verb": "repair", "evidence": None})
        self.assertIsNone(self.entry("final:f1")["call"])

    def test_bare_id_carried_by_two_open_entries_raises_listing_both(self):
        self._halt(("f1", "a"))
        self._add_twin_entry()
        before = self.run_json()
        rc, _, err = self.run_main([], ["--resolve", "f1=repair"])
        self.assertEqual(rc, 1, err)
        self.assertIn("ambiguous", err)
        self.assertIn("final:f1", err)
        self.assertIn("t2:f1", err)
        self.assertEqual(self.run_json()["unverified"], before["unverified"])

    def test_malformed_forms_are_contract_errors_naming_the_form(self):
        self._halt(("f1", "no prod data"))
        for entry in ("f1=accept", "f1=accept:", "f1=accept:   ",
                      "f1=repair:text", "f1=defer:text"):
            with self.subTest(entry=entry):
                rc, _, err = self.run_main([], ["--resolve", entry])
                self.assertEqual(rc, 1, err)
                self.assertIn(entry.strip(), err)
                self.assertEqual(self.run_json()["halt"]["halt_reason"],
                                 "unverified")
        self.assertIsNone(self.entry("final:f1")["call"])

    def test_accept_on_a_scope_decision_id_is_a_contract_error(self):
        halt_msg = _fix_findings_msg(
            "f1.txt", "99", "the legacy guard is wrong", id="h1",
            repair_task={
                "title": "Fix the legacy guard", "files": ["f1.txt"],
                "spec": "Halt resolution", "tests": ["the guard holds"],
                "acceptance": "`true`", "tier": "standard",
            })
        rc, _, err = self.run_main([self.WORKER, {"exit": 0, "msg": halt_msg}])
        self.assertEqual(rc, 2, err)
        self.assertEqual(self.run_json()["halt"]["halt_reason"], "scope-decision")
        rc, _, err = self.run_main([], ["--resolve", "h1=accept:I checked it"])
        self.assertEqual(rc, 1)
        self.assertIn("h1=accept:", err)
        self.assertIn("scope-decision", err)
        self.assertEqual(self.run_json()["halt"]["halt_reason"], "scope-decision")

    def test_unknown_id_is_a_contract_error_and_changes_nothing(self):
        self._halt(("f1", "a"), ("f2", "b"))
        before = self.run_json()
        rc, _, err = self.run_main([], ["--resolve", "f9=repair"])
        self.assertEqual(rc, 1)
        self.assertIn("f9", err)
        after = self.run_json()
        self.assertEqual(after["unverified"], before["unverified"])
        self.assertEqual(after["halt"], before["halt"])


class UnverifiedSurvivalTests(UnverifiedCase):
    """The unverified list rides every run.json write of a resumed run, so a
    call recorded before the final review re-runs survives a kill."""

    ENTRY = {"kind": "finding", "id": "x1", "reason": "r",
             "call": {"verb": "repair", "evidence": None}}

    def _kill_final(self):
        from unittest import mock
        return mock.patch.object(
            forge_run, "run_final_review_loop",
            side_effect=RuntimeError("simulated kill"))

    def test_call_recorded_before_the_rerun_survives_a_kill_mid_rerun(self):
        rc, _, err = self.run_main(self.first_call(self.seed_msg(("f1", "r"))))
        self.assertEqual(rc, 2, err)
        with self._kill_final():
            rc, _, _ = self.run_main([], ["--resolve", "f1=repair"])
        self.assertEqual(rc, 1)
        self.assertEqual(self.entry("final:f1")["call"],
                         {"verb": "repair", "evidence": None})

    def test_every_write_of_a_resumed_run_carries_the_unverified_list(self):
        # A scope-decision task halt resumes through every write site: the
        # initial write, the task-running write, the task-passed write and the
        # pre-final-review flush.
        from unittest import mock
        halt_msg = _fix_findings_msg(
            "f1.txt", "99", "the legacy guard is wrong", id="h1",
            repair_task={
                "title": "Fix", "files": ["f1.txt"], "spec": "Halt resolution",
                "tests": ["t"], "acceptance": "`true`", "tier": "standard"})
        rc, _, err = self.run_main([self.WORKER, {"exit": 0, "msg": halt_msg}])
        self.assertEqual(rc, 2, err)
        path = os.path.join(self.run_dir, "run.json")
        run = self.run_json()
        run["unverified"] = [self.ENTRY]
        with open(path, "w") as f:
            json.dump(run, f)
        real = forge_run.write_run_json
        seen = []

        def spy(*args, **kwargs):
            seen.append((args[3], kwargs.get("unverified")))
            return real(*args, **kwargs)

        with self._kill_final(), \
                mock.patch.object(forge_run, "write_run_json", side_effect=spy):
            self.run_main([self.WORKER, {"exit": 0, "msg": halt_msg}],
                          ["--resolve", "h1=repair"])
        # initial, task running, task passed, pre-final flush, contract error
        self.assertGreaterEqual(len(seen), 5, seen)
        for status, unverified in seen:
            self.assertEqual(unverified, [self.ENTRY], (status, seen))

    def test_accept_against_a_doc_sync_halt_names_the_stage(self):
        rc, _, err = self.run_main(self.first_call('{"verdict": "pass"}')
                                   + [self.DOC_SYNC_CLEAN])
        self.assertEqual(rc, 0, err)
        run = self.run_json()
        run["status"] = "escalated-doc-sync"
        run["halt"] = {"stage": "doc-sync", "freeze_commit": None,
                       "freeze_base": "b" * 40, "halt_reason": None}
        with open(os.path.join(self.run_dir, "run.json"), "w") as f:
            json.dump(run, f)
        rc, _, err = self.run_main([], ["--resolve", "f1=accept:checked"])
        self.assertEqual(rc, 1)
        self.assertIn("doc-sync", err)
        self.assertNotIn("None", err)


class UnverifiedIdCollisionTests(UnverifiedCase):
    """A reviewer-chosen finding id may equal a checklist coverage id; both
    entries are kept and `--resolve` never guesses between them."""

    def _collision_msg(self):
        return json.dumps({
            "verdict": "findings",
            "findings": [self.seed_finding("t1", "finding reason")],
            "coverage": [{"id": "t1", "status": "unverifiable",
                          "evidence": "coverage reason"}],
        })

    def _halt(self):
        rc, _, err = self.run_main(self.first_call(self._collision_msg()))
        self.assertEqual(rc, 2, err)

    def test_both_entries_are_kept(self):
        self._halt()
        got = [(e["kind"], e["id"]) for e in self.unverified()]
        self.assertEqual(got, [("finding", "final:t1"), ("coverage", "t1")])
        self.assertEqual(len(self.run_json()["halt"]["outstanding"]), 2)

    def test_bare_id_is_ambiguous_and_raises_naming_it(self):
        self._halt()
        before = self.run_json()
        rc, _, err = self.run_main([], ["--resolve", "t1=repair"])
        self.assertEqual(rc, 1)
        self.assertIn("ambiguous", err)
        self.assertIn("finding:final:t1", err)
        self.assertIn("coverage:t1", err)
        self.assertEqual(self.run_json()["unverified"], before["unverified"])

    def test_kind_qualified_id_addresses_one_entry(self):
        self._halt()
        rc, _, err = self.run_main(
            [self.final(self._collision_msg())],
            ["--resolve", "finding:t1=repair"])
        self.assertEqual(rc, 2, err)
        calls = {(e["kind"], e["id"]): e["call"] for e in self.unverified()}
        self.assertEqual(calls[("finding", "final:t1")],
                         {"verb": "repair", "evidence": None})
        self.assertIsNone(calls[("coverage", "t1")])
        self.assertEqual(
            [(o["kind"], o["id"]) for o in self.run_json()["halt"]["outstanding"]],
            [("coverage", "t1")])


# --- Scope widening: run state across a halt and resume (Task 6) -------------

PLAN_WIDEN_TWO = test_forge_loop.PLAN_WIDEN + """
### Task 2: Second task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `true` passes

**Tier:** standard

**Depends on:** Task 1
"""


class WideningResumeTests(test_forge_loop.WideningCase):
    def halting_accept(self):
        """A verdict that accepts the widening and halts on a pre-existing
        finding, so the accepted ruling is frozen into the halt record."""
        verdict = json.loads(test_forge_loop._fix_findings_msg(
            "f1.txt", "99", "the legacy guard is wrong", id="h1",
            repair_task=test_forge_loop.REPAIR_TASK))
        verdict["widenings"] = self.ACCEPT_PASS["widenings"]
        return verdict

    def commit_all(self, message):
        self.git("add", "-A")
        self.git("commit", "-m", message)

    def test_run_json_widenings_survive_a_halt_and_resume(self):
        with open(self.plan, "w") as f:
            f.write(PLAN_WIDEN_TWO.format(acceptance="true", tier="standard"))
        delete = {"op": "delete", "path": os.path.join(self.repo, "other.txt")}
        res = self.run_cli([
            self.worker(self.edit_op(), self.record_op([self.entry()])),
            self.reviewer(self.ACCEPT_PASS),
            self.worker(delete),
        ])
        self.assertEqual(res.returncode, 2, res.stderr)
        entry = {
            "scope": "t1", "path": "other.txt", "added": 1, "removed": 0,
            "reason": "shared helper moved", "serves": None,
            "ruling_reason": "needed", "unarbitrated": False}
        self.assertEqual(self.run_json()["widenings"], [entry])
        self.assertEqual(self.halt_record()["halt_reason"], "scope-delete")
        # The human restores the path; the resumed task 2 passes.
        with open(os.path.join(self.repo, "other.txt"), "a") as f:
            f.write("restored\n")
        self.commit_all("restore other.txt")
        res = self.run_cli(
            [self.worker(), self.reviewer({"verdict": "pass"})] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.run_json()["widenings"], [entry])

    def test_a_resumed_tasks_checkpoint_is_head_at_the_new_invocation_so_a_humans_committed_fix_is_not_a_widening(self):
        delete = {"op": "delete", "path": os.path.join(self.repo, "other.txt")}
        res = self.run_cli([self.worker(delete)])
        self.assertEqual(res.returncode, 2, res.stderr)
        # The human's fix edits an existing file outside the task's Files and
        # is committed before re-invoking.
        with open(os.path.join(self.repo, "other.txt"), "a") as f:
            f.write("human fix\n")
        self.commit_all("human fix")
        fixed = self.git("rev-parse", "HEAD").strip()
        rc, out, err = self.run_main(
            [self.worker(self.edit_op("f1.txt", "ok\n")),
             self.reviewer({"verdict": "pass"})] + self.tail,
            spies=[self.spy("scope_widenings")])
        self.assertEqual(rc, 0, err)
        task_calls = [c for c in self.mocks[0].call_args_list
                      if c.args[3] == "t1"]
        self.assertEqual([c.args[5] for c in task_calls], [fixed])
        self.assertNotIn("\n## Widened files\n\n", self.prompts()[1])


    def test_a_path_accepted_before_a_halt_is_not_relisted_after_resume(self):
        res = self.run_cli([
            self.worker(self.edit_op(), self.record_op([self.entry()])),
            self.reviewer(self.halting_accept()),
        ])
        self.assertEqual(res.returncode, 2, res.stderr)
        halt = self.halt_record()
        self.assertEqual(
            list(halt["convergence_state"]["accepted_widenings"]),
            ["other.txt"])
        self.assertNotIn("widenings", self.run_json())
        res = self.run_cli(
            [self.worker(), self.reviewer({"verdict": "pass"})] + self.tail,
            extra_args=("--resolve", "t1:h1=repair"))
        self.assertEqual(res.returncode, 0, res.stderr)
        # The resumed review's packet lists no widened file: the replayed
        # edit still holds the content the reviewer accepted.
        self.assertNotIn("\n## Widened files\n\n", self.prompts()[1])
        self.assertEqual(
            [(e["scope"], e["path"], e["ruling_reason"])
             for e in self.run_json()["widenings"]],
            [("t1", "other.txt", "needed")])

    def test_a_legacy_repair_out_of_scope_halt_resumes_under_widening_rules(self):
        delete = {"op": "delete", "path": os.path.join(self.repo, "other.txt")}
        res = self.run_cli([self.worker(delete)])
        self.assertEqual(res.returncode, 2, res.stderr)
        # Rewrite the record as an older runner wrote it.
        path = os.path.join(self.run_dir, "run.json")
        data = self.run_json()
        data["halt"]["halt_reason"] = "repair-out-of-scope"
        data["halt"].pop("deleted", None)
        with open(path, "w") as f:
            json.dump(data, f)
        with open(os.path.join(self.repo, "other.txt"), "a") as f:
            f.write("restored\n")
        self.commit_all("restore other.txt")
        res = self.run_cli([
            self.worker(self.edit_op(), self.record_op([self.entry()])),
            self.reviewer(self.ACCEPT_PASS),
        ] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNone(self.halt_record())
        with open(os.path.join(self.run_dir, "task-1-attempt-2-brief.md")) as f:
            self.assertIn("repair-out-of-scope", f.read())
        self.assertIn("\n## Widened files\n\n", self.prompts()[1])
        self.assertEqual(
            [e["path"] for e in self.run_json()["widenings"]], ["other.txt"])
