"""End-to-end plan-loop subprocess runs, resume, and the --effort CLI path."""
import contextlib
import io
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import types
import unittest

from _forge_support import *  # noqa: F401,F403

import forge_common


class LoopSubprocessTests(unittest.TestCase):
    """End-to-end: invoke forge-run.py as a subprocess with a fake codex on the
    --codex-bin seam and the plan's dir as cwd (so acceptance commands run there)."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-run-loop-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write(MINIMAL_SPEC)
        self.run_dir = os.path.join(self.d, "run")
        self.log = os.path.join(self.d, "fakelog")

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _run(self, plan_path, responses=None):
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        if responses is not None:
            resp_path = os.path.join(self.d, "responses.json")
            with open(resp_path, "w") as f:
                json.dump(responses, f)
            env["FORGE_FAKE_RESPONSES"] = resp_path
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan_path,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", self.fake],
            cwd=self.d, capture_output=True, text=True, env=env,
        )

    def test_help_exits_zero(self):
        res = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--help"],
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_passing_task_writes_receipt_with_all_fields_and_brief_sha(self):
        plan = self._plan(PLAN_PASS)
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        receipt_path = os.path.join(self.run_dir, "task-1-attempt-1.json")
        with open(receipt_path) as f:
            receipt = json.load(f)
        for key in ("task_number", "title", "tier", "model", "effort",
                    "brief_path", "brief_sha256", "worker_exit_code",
                    "acceptance_results", "review_verdict", "attempt", "status"):
            self.assertIn(key, receipt)
        self.assertEqual(receipt["status"], "passed")
        self.assertEqual(receipt["tier"], "trivial")
        self.assertEqual(receipt["model"], "gpt-6-luna")
        self.assertEqual(receipt["effort"], "high")
        import hashlib
        with open(receipt["brief_path"], "rb") as f:
            actual = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual(receipt["brief_sha256"], actual)

    def test_run_json_summarizes_task_statuses(self):
        plan = self._plan(PLAN_PASS)
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.run_dir, "run.json")) as f:
            summary = json.load(f)
        self.assertEqual(summary["status"], "passed")
        statuses = {t["number"]: t["status"] for t in summary["tasks"]}
        self.assertEqual(statuses[1], "passed")

    def test_ledger_annotated_passed_with_attempts(self):
        plan = self._plan(PLAN_PASS)
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(plan) as f:
            content = f.read()
        self.assertIn("[x] Done", content)
        self.assertIn("passed, 1 attempt(s)", content)

    def test_depends_on_order_dependency_dispatched_first(self):
        plan = self._plan(PLAN_DEPS)
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(self.log) as f:
            log_lines = f.read().splitlines()
        # Each line is the argv of one worker dispatch; the --output-last-message
        # path names the task. Task 1 must be dispatched before Task 2.
        joined = "\n".join(log_lines)
        pos1 = joined.find("task-1-worker-last")
        pos2 = joined.find("task-2-worker-last")
        self.assertNotEqual(pos1, -1)
        self.assertNotEqual(pos2, -1)
        self.assertLess(pos1, pos2)

    def test_dependency_failure_halts_before_dependent_dispatched(self):
        # Task 1 (the dependency) fails; Task 2 depends on it and must never be
        # dispatched. Guards run_plan's break-on-escalation: a refactor that kept
        # looping would dispatch the dependent, and this test would catch it.
        plan = self._plan(PLAN_DEPS)
        res = self._run(plan, responses=[{"exit": 1, "msg": ""}])
        self.assertEqual(res.returncode, 2, res.stderr)
        with open(self.log) as f:
            log_lines = [ln for ln in f.read().splitlines() if ln.strip()]
        # Every worker dispatch is the failed dependency (task 1), never the
        # dependent (task 2). A crashing worker consumes the rework cap, so task 1
        # is dispatched more than once (initial + one rework) — the invariant under
        # test is that task 2 is never reached, not the exact attempt count.
        self.assertTrue(log_lines)
        self.assertTrue(
            all("task-1-worker-last" in ln for ln in log_lines), log_lines
        )
        self.assertNotIn("task-2-worker-last", "\n".join(log_lines))
        # Task 2's worker last-message file is never created.
        self.assertFalse(
            os.path.exists(os.path.join(self.run_dir, "task-2-worker-last.txt"))
        )

    def test_worker_nonzero_exit_marks_attempt_failed_and_halts(self):
        plan = self._plan(PLAN_PASS)
        res = self._run(plan, responses=[{"exit": 1, "msg": ""}])
        self.assertEqual(res.returncode, 2, res.stderr)
        with open(os.path.join(self.run_dir, "task-1-attempt-1.json")) as f:
            receipt = json.load(f)
        self.assertEqual(receipt["worker_exit_code"], 1)
        self.assertNotEqual(receipt["status"], "passed")

    def test_acceptance_failure_marks_attempt_failed_and_halts(self):
        plan = self._plan(PLAN_ACC_FAIL)
        res = self._run(plan)
        self.assertEqual(res.returncode, 2, res.stderr)
        with open(os.path.join(self.run_dir, "task-1-attempt-1.json")) as f:
            receipt = json.load(f)
        self.assertNotEqual(receipt["status"], "passed")
        self.assertTrue(
            any(r["exit_code"] != 0 for r in receipt["acceptance_results"])
        )

    def _acc_plan(self, *clauses):
        return PLAN_PASS.replace("**Acceptance:** `true` passes",
                                 "**Acceptance:**\n" + "\n".join("- " + c for c in clauses))

    def _receipt(self, attempt=1):
        with open(os.path.join(self.run_dir, "task-1-attempt-{}.json".format(attempt))) as f:
            return json.load(f)

    def test_prints_nothing_clause_with_grep_finding_nothing_passes(self):
        open(os.path.join(self.d, "foo.txt"), "w").write("alpha\n")
        plan = self._plan(self._acc_plan("`grep -n zzz foo.txt` prints nothing"))
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        r = self._receipt()["acceptance_results"][0]
        self.assertEqual(r["exit_code"], 1)
        self.assertTrue(r["passed"])

    def test_prose_clause_with_inline_code_is_never_executed(self):
        plan = self._plan(self._acc_plan(
            "The marker is created by `touch proof.txt` in the worker."))
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.d, "proof.txt")))

    def test_rework_finding_names_first_failing_clause_in_plan_order(self):
        plan = self._plan(self._acc_plan(
            "`true` passes",
            "`echo first-out; exit 3` passes",
            "`echo second-out; exit 4` passes"))
        self._run(plan)
        rc = self._receipt()
        self.assertEqual([r["passed"] for r in rc["acceptance_results"]],
                         [True, False, False])
        with open(os.path.join(self.run_dir, "task-1-attempt-2-brief.md")) as f:
            text = f.read().split("## Rework", 1)[1]
        self.assertIn("echo first-out; exit 3", text)
        self.assertIn("passes", text)
        self.assertIn("exit 3", text)
        self.assertIn("first-out", text)
        self.assertNotIn("second-out", text)

    def test_clause_that_can_never_meet_outcome_halts_stuck_at_attempt_2(self):
        plan = self._plan(self._acc_plan("`echo actual-out` prints `never-said`"))
        res = self._run(plan)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertFalse(
            os.path.exists(os.path.join(self.run_dir, "task-1-attempt-3.json")))
        rc = self._receipt(2)
        self.assertEqual(rc["status"], "escalated")
        self.assertEqual(rc["halt_reason"], "stuck")
        text = "\n".join(rc["outstanding_findings"])
        self.assertIn("echo actual-out", text)
        self.assertIn("never-said", text)
        self.assertIn("actual-out", text.split("Output tail:", 1)[1])

    def test_stuck_worker_halt_cause_names_repeated_acceptance_failure(self):
        cause = forge_run.HALT_CAUSE_FOR_WORKER["stuck"]
        self.assertIn("acceptance", cause)
        self.assertIn("same", cause)

    def test_repair_out_of_scope_halt_cause_names_the_files_outside_the_diff(self):
        cause = forge_run.HALT_CAUSE_FOR_WORKER["repair-out-of-scope"]
        self.assertIn("repair-out-of-scope", cause)
        self.assertIn("outside", cause)

    def test_malformed_plan_bad_heading_exits_one_naming_cause(self):
        plan = self._plan(PLAN_BAD_HEADING)
        res = self._run(plan)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("### Task 1:", res.stderr)

    def test_malformed_plan_duplicate_number_exits_one_naming_cause(self):
        plan = self._plan(PLAN_DUP)
        res = self._run(plan)
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("duplicate", res.stderr.lower())

    def test_run_writes_forge_gitignore(self):
        # Receipts spec (2026-07-13 amendment): on run-dir creation the runner
        # writes a self-ignoring `.forge/.gitignore` containing `*` — no
        # target-repo setup required.
        plan = self._plan(PLAN_PASS)
        res = self._run(plan)
        self.assertEqual(res.returncode, 0, res.stderr)
        gitignore_path = os.path.join(self.d, ".forge", ".gitignore")
        self.assertTrue(os.path.exists(gitignore_path))
        with open(gitignore_path) as f:
            content = f.read()
        self.assertEqual(content.strip(), "*")

    def test_missing_contract_source_cli_exits_one_naming_cause(self):
        # Spec Tests bullet: "missing agents/*.md contract source exits 1" —
        # driven through the CLI (not just the unit-level dispatch_worker raise).
        plan = self._plan(PLAN_PASS)
        empty = os.path.join(self.d, "no-agents")
        os.makedirs(empty, exist_ok=True)
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        env["FORGE_AGENTS_DIR"] = empty
        res = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", self.fake],
            cwd=self.d, capture_output=True, text=True, env=env,
        )
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("contract source", res.stderr.lower())


class ResumeTests(unittest.TestCase):
    """Re-invocation with an existing --run-dir skips tasks whose latest receipt
    status is ``passed`` and resumes at the incomplete/escalated one. Trivial
    tasks + worker-crash escalation keep this off the git path."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-run-resume-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write(MINIMAL_SPEC)
        self.run_dir = os.path.join(self.d, "run")
        self.log = os.path.join(self.d, "fakelog")

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _run(self, plan_path, responses):
        # Fresh log every invocation so the fake's response index starts at 0 and
        # the log reflects only this invocation's dispatches.
        if os.path.exists(self.log):
            os.remove(self.log)
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        resp_path = os.path.join(self.d, "responses.json")
        with open(resp_path, "w") as f:
            json.dump(responses, f)
        env["FORGE_FAKE_RESPONSES"] = resp_path
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan_path,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", self.fake],
            cwd=self.d, capture_output=True, text=True, env=env,
        )

    def test_resume_skips_passed_tasks_and_resumes_at_escalated(self):
        plan = self._plan(PLAN_TWO_TRIVIAL)  # task 2 depends on task 1
        # Run 1: task 1 passes, task 2 crashes both attempts -> escalated, exit 2.
        res1 = self._run(plan, responses=[
            {"exit": 0, "msg": ""},  # task 1 worker
            {"exit": 1, "msg": ""},  # task 2 worker attempt 1
            {"exit": 1, "msg": ""},  # task 2 worker attempt 2
        ])
        self.assertEqual(res1.returncode, 2, res1.stderr)
        # Run 2 (same run-dir): task 1 is skipped (passed receipt); task 2 resumes
        # and now passes.
        res2 = self._run(plan, responses=[{"exit": 0, "msg": ""}])
        self.assertEqual(res2.returncode, 0, res2.stderr)
        joined = "\n".join(ln for ln in open(self.log).read().splitlines())
        self.assertNotIn("task-1-worker-last", joined)  # task 1 not re-dispatched
        self.assertIn("task-2-worker-last", joined)     # task 2 resumed
        with open(os.path.join(self.run_dir, "run.json")) as f:
            summary = json.load(f)
        self.assertEqual(summary["status"], "passed")
        with open(plan) as f:
            content = f.read()
        self.assertIn("[x] Done", content)

    def test_resume_forwards_to_run_plan_with_declared_signature(self):
        # resume(plan_path, spec_path, run_dir) is the documented re-invocation
        # entry: it forwards to run_plan with the production defaults (codex on
        # PATH, cwd = getcwd()). Guards against signature drift and dead code.
        calls = []
        orig = forge_run.run_plan

        def _record(*a, **k):
            calls.append(a)
            return 0

        forge_run.run_plan = _record
        try:
            rc = forge_run.resume("plan.md", "spec.md", "/run/dir")
        finally:
            forge_run.run_plan = orig
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        args = calls[0]
        self.assertEqual(args[0], "plan.md")
        self.assertEqual(args[1], "spec.md")
        self.assertEqual(args[2], "/run/dir")
        self.assertEqual(args[3], "codex")
        self.assertEqual(args[4], os.getcwd())


class EffortOverrideCliTests(unittest.TestCase):
    """CLI --effort N=LEVEL applies only to task N's worker dispatch."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-run-effort-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write(MINIMAL_SPEC)
        self.run_dir = os.path.join(self.d, "run")
        self.log = os.path.join(self.d, "fakelog")

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _run(self, plan_path, extra_args=(), responses=None):
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        if responses is not None:
            resp_path = os.path.join(self.d, "responses.json")
            with open(resp_path, "w") as f:
                json.dump(responses, f)
            env["FORGE_FAKE_RESPONSES"] = resp_path
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan_path,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", self.fake, *extra_args],
            cwd=self.d, capture_output=True, text=True, env=env,
        )

    def test_override_changes_effort_for_only_that_task(self):
        plan = self._plan(PLAN_DEPS)  # task 1 (trivial) then task 2 depends on it
        res = self._run(plan, extra_args=["--effort", "1=medium"])
        self.assertEqual(res.returncode, 0, res.stderr)
        argvs = _log_argvs(self.log)
        t1 = _find_dispatch(argvs, "task-1-worker-last")
        t2 = _find_dispatch(argvs, "task-2-worker-last")
        self.assertIsNotNone(t1)
        self.assertIsNotNone(t2)
        self.assertIn("model_reasoning_effort=medium", t1)
        self.assertIn("model_reasoning_effort=high", t2)  # trivial default, unaffected by the override

    def test_ultra_effort_rejected_cli_exits_one_naming_cause(self):
        plan = self._plan(PLAN_PASS)
        res = self._run(plan, extra_args=["--effort", "1=ultra"])
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("ultra", res.stderr.lower())

    def test_unknown_task_number_rejected_cli_exits_one_naming_cause(self):
        plan = self._plan(PLAN_PASS)  # only task 1 exists
        res = self._run(plan, extra_args=["--effort", "99=max"])
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("99", res.stderr)


# --- halt freeze / resume (Halt resolution spec) -----------------------------

# A standard (reviewed) task whose acceptance passes only when FROZENWORK is
# present in the tracked f1.txt. The scripted worker writes that line on the
# first invocation only, so a resumed invocation passes acceptance if — and
# only if — the frozen attempt was really restored to the working tree.
# Acceptance is command-only (no prose clause), so the task has no contract
# checklist and the fixture verdicts need no coverage array.
PLAN_FREEZE = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: Standard task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `grep -q FROZENWORK f1.txt` passes

**Tier:** standard

**Depends on:** nothing
"""

# The same task with an acceptance command that is satisfied by the checkpoint
# itself, so a halted attempt leaves nothing to freeze.
PLAN_FREEZE_NOOP = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: Standard task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `true` passes

**Tier:** standard

**Depends on:** nothing
"""

REPAIR_TASK = {
    "title": "Fix the legacy guard",
    "files": ["f1.txt"],
    "spec": "Halt resolution",
    "tests": ["the guard holds"],
    "acceptance": "`true`",
    "tier": "standard",
}


class HaltFreezeResumeTests(unittest.TestCase):
    """A `scope-decision` halt freezes the paused attempt, leaves the tree
    clean, and records a halt record the next invocation resumes from
    (Halt resolution spec). End-to-end through the CLI so `--resolve`, the
    clean-tree precondition and the exit codes are exercised as shipped."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-halt-resume-")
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
            # The fake binary, its logs and the run dir must be ignored: the
            # freeze's `git clean -fd` removes untracked, non-ignored paths.
            f.write("fake_codex.py\nfakelog*\nresponses.json\nrun/\n.forge/\n")
        self.plan = self._plan(PLAN_FREEZE)
        self._git("init")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "Test")
        self._git("add", "-A")
        self._git("commit", "-m", "base")

    def _git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.d, check=True, capture_output=True, text=True
        ).stdout

    def _plan(self, content, name="plan.md", where=None):
        p = os.path.join(where or self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _run(self, responses, extra_args=(), plan=None):
        # Fresh log every invocation so the fake's response index restarts.
        if os.path.exists(self.log):
            os.remove(self.log)
        if os.path.exists(self.log + ".prompts"):
            os.remove(self.log + ".prompts")
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        env["FORGE_FAKE_PROMPT_LOG"] = self.log + ".prompts"
        resp_path = os.path.join(self.d, "responses.json")
        with open(resp_path, "w") as f:
            json.dump(responses, f)
        env["FORGE_FAKE_RESPONSES"] = resp_path
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan or self.plan,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", self.fake, *extra_args],
            cwd=self.d, capture_output=True, text=True, env=env,
        )

    def _halt_msg(self, id="h1"):
        # Line 99 is far outside the reviewed diff -> verified pre-existing;
        # contract-breaking + pre-existing is the scope-decision cell.
        return _fix_findings_msg(
            "f1.txt", "99", "the legacy guard is wrong", id=id,
            repair_task=REPAIR_TASK,
        )

    def _worker_writes_frozen(self):
        return {"exit": 0, "msg": "", "append_file": self.f1,
                "append_text": "FROZENWORK\n"}

    def _halt_run(self, plan=None):
        res = self._run([self._worker_writes_frozen(),
                         {"exit": 0, "msg": self._halt_msg()}], plan=plan)
        self.assertEqual(res.returncode, 2, res.stderr)
        return res

    def _halt_record(self):
        with open(os.path.join(self.run_dir, "run.json")) as f:
            return json.load(f).get("halt")

    def _porcelain(self):
        return subprocess.run(
            ["git", "status", "--porcelain"], cwd=self.d,
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def _briefs(self):
        """Every worker brief this invocation wrote, newest last."""
        out = []
        for name in sorted(os.listdir(self.run_dir)):
            if name.startswith("task-1-attempt-") and name.endswith("-brief.md"):
                with open(os.path.join(self.run_dir, name)) as f:
                    out.append(f.read())
        return out

    def test_scope_decision_halt_freezes_and_leaves_tree_clean(self):
        self._halt_run()
        record = self._halt_record()
        self.assertIsNotNone(record)
        self.assertEqual(record["task"], 1)
        self.assertEqual(record["attempt"], 1)
        self.assertEqual(record["halt_reason"], "scope-decision")
        head = self._git("rev-parse", "HEAD").strip()
        self.assertEqual(record["freeze_base"], head)
        self.assertTrue(record["freeze_commit"])
        # The freeze holds the paused attempt and is parked off the branch.
        show = self._git("show", record["freeze_commit"])
        self.assertIn("FROZENWORK", show)
        self.assertEqual(self._porcelain(), "")

    def test_reinvocation_after_halt_is_not_refused_by_clean_tree_check(self):
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertNotIn("working tree not clean", res.stderr)
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_unrelated_dirty_tree_at_resume_is_still_refused(self):
        self._halt_run()
        with open(os.path.join(self.d, "unrelated.txt"), "w") as f:
            f.write("a human's uncommitted work\n")
        res = self._run([{"exit": 0, "msg": ""}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("working tree not clean", res.stderr)
        self.assertIn("unrelated.txt", res.stderr)

    def test_resume_restores_frozen_work_and_dispatches_reconcile_brief(self):
        self._halt_run()
        # The resumed worker writes nothing: acceptance (`grep -q FROZENWORK`)
        # can only pass if the freeze was replayed into the working tree.
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        brief = self._briefs()[-1]
        self.assertIn("restored", brief.lower())
        # Not the plain brief: the plain brief has no reconciliation section.
        self.assertIn("Resumed after a halt", brief)
        prompts = _log_prompts(self.log + ".prompts")
        self.assertTrue(any("Resumed after a halt" in p for p in prompts))

    def test_resumed_task_review_is_never_told_the_task_halted(self):
        # `discovery-review-is-cold`: the resumed task's reviewer is a fresh
        # agent that must not learn the work was frozen. The `escalated:`
        # ledger annotation is the leak — it lands in the plan file the packet
        # extracts its task block from, and (restored with the freeze) in the
        # diff the reviewer is handed.
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.run_dir, "task-1-review.md")) as f:
            packet = f.read()
        self.assertNotIn("escalated", packet)
        # The reviewer is dispatched the packet as its prompt; assert on what
        # it was actually sent, not only on the file.
        prompts = _log_prompts(self.log + ".prompts")
        self.assertTrue(prompts)
        for prompt in prompts:
            self.assertNotIn("escalated", prompt)

    def test_conflicting_replay_leaves_checkpoint_and_supplies_frozen_diff(self):
        self._halt_run()
        # The human's fix rewrites exactly the line the frozen attempt added
        # after, so the replay cannot apply.
        with open(self.f1, "w") as f:
            f.write("base\nHUMANFIX\n")
        self._git("add", "-A")
        self._git("commit", "-m", "human fix")
        head = self._git("rev-parse", "HEAD").strip()
        res = self._run([self._worker_writes_frozen(),
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        brief = self._briefs()[-1]
        self.assertIn("reference", brief.lower())
        self.assertIn("FROZENWORK", brief)  # the frozen diff, as reference text
        # The task restarted from the checkpoint: the human's commit is the
        # parent of the task's own commit, nothing was replayed onto it.
        parents = self._git(
            "rev-list", "--parents", "-n", "1",
            self._git("log", "--format=%H", "--grep", "forge: task 1",
                      "-n", "1").strip(),
        ).split()
        self.assertEqual(parents[1], head)

    def test_resume_without_resolve_halts_again_on_the_same_finding(self):
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()}])
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertEqual(record["halt_reason"], "scope-decision")
        self.assertEqual(record["approved"], {})
        # The brief must not tell the worker a decision was made: nothing was
        # resolved, so the scope finding is still an open question.
        brief = self._briefs()[-1]
        self.assertNotIn("### Resolved finding(s)", brief)
        self.assertIn("NO finding resolved", brief)

    def test_resolve_repair_lets_the_same_finding_pass(self):
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.run_dir, "run.json")) as f:
            run = json.load(f)
        self.assertEqual(run["status"], "passed")
        self.assertIsNone(run.get("halt"))
        # Only what the human actually answered is named as resolved, with
        # the resolution they gave.
        brief = self._briefs()[-1]
        self.assertIn("### Resolved finding(s)", brief)
        self.assertIn("h1 (repair)", brief)

    def test_resolve_defer_stages_a_deferral_and_does_not_halt(self):
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=defer"])
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.run_dir, "run.json")) as f:
            run = json.load(f)
        staged = run.get("deferrals") or []
        self.assertTrue(any(d.get("id") == "h1" for d in staged), staged)
        self.assertEqual(
            [d.get("task_number") for d in staged if d.get("id") == "h1"], [1]
        )

    def test_resolve_of_an_id_absent_from_the_halt_record_raises_naming_it(self):
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""}],
                        extra_args=["--resolve", "nope9=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn("nope9", res.stderr)
        # The halt record survives the failed invocation — the run is still
        # resumable once the human names a real finding id.
        self.assertIsNotNone(self._halt_record())

    def test_missing_freeze_commit_object_at_resume_raises_naming_the_sha(self):
        self._halt_run()
        bogus = "0" * 40
        path = os.path.join(self.run_dir, "run.json")
        with open(path) as f:
            run = json.load(f)
        run["halt"]["freeze_commit"] = bogus
        with open(path, "w") as f:
            json.dump(run, f)
        res = self._run([{"exit": 0, "msg": ""}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 1, res.stdout)
        self.assertIn(bogus, res.stderr)

    def test_halt_with_nothing_to_freeze_records_null_and_resumes(self):
        # The plan lives outside the repo, so not even the ledger annotation
        # touches the tree: the halted attempt has nothing to freeze at all.
        outside = tempfile.mkdtemp(prefix="forge-halt-plan-")
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        plan = self._plan(PLAN_FREEZE_NOOP, where=outside)
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": self._halt_msg()}], plan=plan)
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertIsNone(record["freeze_commit"])
        self.assertEqual(self._porcelain(), "")
        res2 = self._run([{"exit": 0, "msg": ""},
                          {"exit": 0, "msg": _pass_msg()}],
                         extra_args=["--resolve", "h1=repair"], plan=plan)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        brief = self._briefs()[-1]
        self.assertIn("checkpoint", brief.lower())

    def test_reconcile_brief_carries_the_real_resolution_delta(self):
        # End-to-end wiring of freeze_base -> resolution delta: the delta is
        # `git diff <the checkpoint the freeze was taken against>`, so the
        # human's fix — committed on top of that checkpoint while the task was
        # paused — must appear in the resumed worker's brief. Recomputing the
        # base from the current HEAD, or dropping the diff, empties exactly
        # this assertion.
        self._halt_run()
        with open(os.path.join(self.d, "fix.txt"), "w") as f:
            f.write("HUMANFIXMARKER\n")
        self._git("add", "-A")
        self._git("commit", "-m", "human fix")
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        brief = self._briefs()[-1]
        self.assertIn("Resolution delta", brief)
        self.assertIn("HUMANFIXMARKER", brief)
        # And the worker was actually sent it, not merely a file on disk.
        prompts = _log_prompts(self.log + ".prompts")
        self.assertTrue(any("HUMANFIXMARKER" in p for p in prompts), prompts)

    def test_passed_task_after_a_resumed_halt_commits_the_frozen_work(self):
        self._halt_run()
        res = self._run([{"exit": 0, "msg": ""},
                         {"exit": 0, "msg": _pass_msg()}],
                        extra_args=["--resolve", "h1=repair"])
        self.assertEqual(res.returncode, 0, res.stderr)
        sha = self._git("log", "--format=%H", "--grep", "forge: task 1",
                        "-n", "1").strip()
        self.assertTrue(sha)
        self.assertIn("FROZENWORK", self._git("show", "{}:f1.txt".format(sha)))
        self.assertEqual(self._porcelain(), "")


# --- freeze on every halt class (Task 6: Halt resolution — every class) -----

# A standard task whose acceptance flips green -> red depending on whether
# `fail_flag` exists, so a second attempt can manufacture the regression
# rule's acceptance-based trigger without any harness change.
PLAN_REGRESSION = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: Standard task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `test ! -f fail_flag` passes

**Tier:** standard

**Depends on:** nothing
"""

# A standard task whose acceptance is satisfied by the very first marker
# written and stays green forever after (nothing ever removes it) — so a
# scope-decision-then-regression sequence can be scripted without the
# acceptance command itself flipping red mid-sequence.
PLAN_REGRESSION_SEQUENCE = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: Standard task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `grep -q PARTIALFIX f1.txt` passes

**Tier:** standard

**Depends on:** nothing
"""


class FreezeEveryHaltClassTests(unittest.TestCase):
    """Every halt class — not only `scope-decision` — freezes the paused
    attempt, writes the halt record, and leaves the tree clean (Halt
    resolution: "Every halt class freezes"). `--resolve` and the
    approved-finding exemption stay scope-decision-only."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-halt-freeze-classes-")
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
        self._git("init")
        self._git("config", "user.email", "t@example.com")
        self._git("config", "user.name", "Test")
        self._git("add", "-A")
        self._git("commit", "-m", "base")

    def _git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.d, check=True, capture_output=True, text=True
        ).stdout

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _set_plan(self, content):
        """Write plan.md and commit it: every fixture plan here lives inside
        the repo, so it must be part of the clean-tree checkpoint the same
        way HaltFreezeResumeTests' setUp commits PLAN_FREEZE before `git
        init` — otherwise plan.md itself is the dirty path the clean-tree
        precondition (correctly) refuses."""
        self.plan = self._plan(content)
        self._git("add", "-A")
        self._git("commit", "-m", "plan")

    def _run(self, responses, extra_args=(), plan=None):
        if os.path.exists(self.log):
            os.remove(self.log)
        if os.path.exists(self.log + ".prompts"):
            os.remove(self.log + ".prompts")
        env = os.environ.copy()
        env["FORGE_FAKE_LOG"] = self.log
        env["FORGE_FAKE_PROMPT_LOG"] = self.log + ".prompts"
        resp_path = os.path.join(self.d, "responses.json")
        with open(resp_path, "w") as f:
            json.dump(responses, f)
        env["FORGE_FAKE_RESPONSES"] = resp_path
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan or self.plan,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", self.fake, *extra_args],
            cwd=self.d, capture_output=True, text=True, env=env,
        )

    def _halt_record(self):
        with open(os.path.join(self.run_dir, "run.json")) as f:
            return json.load(f).get("halt")

    def _porcelain(self):
        return subprocess.run(
            ["git", "status", "--porcelain"], cwd=self.d,
            capture_output=True, text=True, check=True,
        ).stdout.strip()

    def test_regression_halt_freezes_and_leaves_tree_clean(self):
        self._set_plan(PLAN_REGRESSION)
        head = self._git("rev-parse", "HEAD").strip()
        responses = [
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "OK\n"},                                   # a1 worker
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "needs work")},                         # a1 review: fix -> rework
            {"exit": 0, "msg": "", "append_file":
                os.path.join(self.d, "fail_flag"), "append_text": "x\n"},
        ]
        res = self._run(responses)
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertIsNotNone(record)
        self.assertEqual(record["halt_reason"], "regression")
        self.assertEqual(record["task"], 1)
        self.assertEqual(record["freeze_base"], head)
        self.assertTrue(record["freeze_commit"])
        self.assertIsNone(record["repair_task"])
        show = self._git("show", record["freeze_commit"])
        self.assertIn("OK", show)
        self.assertEqual(self._porcelain(), "")

    def test_a_resumed_task_keeps_its_first_start_and_carries_active_time(self):
        # A halt ends the task's timing segment; a resume opens a new one. The
        # per-task timer must not restart: first_started_at keeps the first
        # start, and active_secs carries every closed segment forward.
        self._set_plan(PLAN_REGRESSION)
        res = self._run([
            {"exit": 0, "msg": "", "append_file": self.f1, "append_text": "OK\n"},
            {"exit": 0, "msg": _fix_findings_msg("f1.txt", "2", "needs work")},
            {"exit": 0, "msg": "", "append_file":
                os.path.join(self.d, "fail_flag"), "append_text": "x\n"},
        ])
        self.assertEqual(res.returncode, 2, res.stderr)
        run_json = os.path.join(self.run_dir, "run.json")
        with open(run_json) as f:
            data = json.load(f)
        # Pin the halted segment to known times: a 5-minute first segment.
        data["tasks"][0]["started_at"] = "2026-01-01T00:00:00Z"
        data["tasks"][0]["ended_at"] = "2026-01-01T00:05:00Z"
        data["tasks"][0]["first_started_at"] = "2026-01-01T00:00:00Z"
        data["tasks"][0]["active_secs"] = 0
        with open(run_json, "w") as f:
            json.dump(data, f)

        res2 = self._run([
            {"exit": 0, "msg": "", "file_ops": [
                {"op": "delete", "path": os.path.join(self.d, "fail_flag")}]},
            {"exit": 0, "msg": _pass_msg()},
        ])
        self.assertEqual(res2.returncode, 0, res2.stderr)
        with open(run_json) as f:
            task = json.load(f)["tasks"][0]
        self.assertEqual(task["status"], "passed")
        self.assertEqual(task["first_started_at"], "2026-01-01T00:00:00Z")
        self.assertEqual(task["active_secs"], 300)
        self.assertNotEqual(task["started_at"], "2026-01-01T00:00:00Z")

    def test_stuck_halt_freezes_and_leaves_tree_clean(self):
        self._set_plan(PLAN_STD)
        head = self._git("rev-parse", "HEAD").strip()
        responses = [
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "OK\n"},                                   # a1 worker
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "needs work")},                         # a1 review -> rework
            {"exit": 0, "msg": ""},                                    # a2 worker: no progress
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "needs work")},                         # a2 review: same, unresolved
        ]
        res = self._run(responses)
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertIsNotNone(record)
        self.assertEqual(record["halt_reason"], "stuck")
        self.assertEqual(record["freeze_base"], head)
        self.assertTrue(record["freeze_commit"])
        self.assertIsNone(record["repair_task"])
        self.assertEqual(self._porcelain(), "")

    def test_backstop_halt_freezes_and_leaves_tree_clean(self):
        self._set_plan(PLAN_STD)
        head = self._git("rev-parse", "HEAD").strip()
        responses = [
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "OK\n"},                                   # a1 worker
        ]
        for i, fid in enumerate(["a1", "a2", "a3", "a4", "a5"]):
            if i > 0:
                responses.append({"exit": 0, "msg": ""})
            responses.append({"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "issue {}".format(fid), id=fid)})
        res = self._run(responses)
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertIsNotNone(record)
        self.assertEqual(record["halt_reason"], "backstop")
        self.assertEqual(record["attempt"], 5)
        self.assertEqual(record["freeze_base"], head)
        self.assertTrue(record["freeze_commit"])
        self.assertIsNone(record["repair_task"])
        self.assertEqual(self._porcelain(), "")

    def test_gate_mode_halt_freezes_and_leaves_tree_clean(self):
        self._set_plan(PLAN_STD_TRACKED)
        head = self._git("rev-parse", "HEAD").strip()
        responses = [
            {"exit": 0, "msg": ""},                                    # a1 worker
            {"exit": 0, "msg": _findings_msg("a stylistic nit")},       # a1 review: any finding -> gate halt
        ]
        res = self._run(responses, extra_args=["--autofix", "gate"])
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertIsNotNone(record)
        self.assertEqual(record["halt_reason"], "gate")
        self.assertEqual(record["freeze_base"], head)
        self.assertTrue(record["freeze_commit"])
        self.assertIsNone(record["repair_task"])
        self.assertEqual(self._porcelain(), "")

    def test_non_scope_halt_status_offers_no_resolve_command(self):
        self._set_plan(PLAN_REGRESSION)
        responses = [
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "OK\n"},
            {"exit": 0, "msg": _fix_findings_msg("f1.txt", "2", "needs work")},
            {"exit": 0, "msg": "", "append_file":
                os.path.join(self.d, "fail_flag"), "append_text": "x\n"},
        ]
        res = self._run(responses)
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertEqual(record["halt_reason"], "regression")
        self.assertIsNone(record["repair_task"])
        status = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--status", "--run-dir", self.run_dir],
            cwd=self.d, capture_output=True, text=True,
        )
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertNotIn("--resolve", status.stdout)

    def test_resolve_naming_a_finding_from_a_non_scope_halt_raises(self):
        self._set_plan(PLAN_REGRESSION)
        responses = [
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "OK\n"},
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "needs work", id="regfind")},
            {"exit": 0, "msg": "", "append_file":
                os.path.join(self.d, "fail_flag"), "append_text": "x\n"},
        ]
        res = self._run(responses)
        self.assertEqual(res.returncode, 2, res.stderr)
        record = self._halt_record()
        self.assertEqual(record["halt_reason"], "regression")
        # The finding named in the record's `findings` list still cannot be
        # resolved with --resolve: the record it came from is not a
        # scope-decision halt, so the id is rejected exactly like an unknown
        # one (Halt resolution: --resolve stays scope-decision-only).
        finding_id = record["findings"][0]["id"]
        res2 = self._run([{"exit": 0, "msg": ""}],
                         extra_args=["--resolve", "{}=repair".format(finding_id)])
        self.assertEqual(res2.returncode, 1, res2.stdout)
        self.assertIn(finding_id, res2.stderr)
        self.assertIsNotNone(self._halt_record())

    def test_scope_decision_then_regression_on_resume_reflects_the_second_freeze(self):
        # The exact reported sequence: a scope-decision halt, a resume with
        # --resolve, then a regression halt on the resumed attempt. The run
        # is still resumable, the tree is clean, and the record names the
        # second freeze rather than the first.
        #
        # Acceptance checks only the marker round A writes (never removed),
        # so it stays green through every attempt — unlike PLAN_FREEZE's
        # FROZENWORK-gated acceptance, which round A's PARTIALFIX-only
        # attempt would fail, misaligning the scripted responses against an
        # execution-failure attempt neither review response was meant for.
        self._set_plan(PLAN_REGRESSION_SEQUENCE)
        # Round A: a real fix finding ("regfind") that will later reappear.
        # Round B: the scope-decision halt (h1), during which "regfind"
        # disappears from the reviewer's findings and is recorded resolved.
        responses = [
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "PARTIALFIX\n"},                           # a1 worker
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "2", "needs more work", id="regfind")},      # a1 review -> rework
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "MOREWORK\n"},                             # a2 worker
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "99", "the legacy guard is wrong", id="h1",
                repair_task=REPAIR_TASK)},                              # a2 review -> scope-decision halt
        ]
        res = self._run(responses)
        self.assertEqual(res.returncode, 2, res.stderr)
        first_record = self._halt_record()
        self.assertEqual(first_record["halt_reason"], "scope-decision")
        first_freeze = first_record["freeze_commit"]

        # Resume: --resolve h1=repair. The worker rewrites f1.txt without the
        # PARTIALFIX marker, so acceptance goes green -> red: the regression
        # rule.
        res2 = self._run(
            [{"exit": 0, "msg": "", "file_ops": [
                {"op": "write", "path": self.f1, "text": "REWRITTEN\n"}]}],
            extra_args=["--resolve", "h1=repair"],
        )
        self.assertEqual(res2.returncode, 2, res2.stderr)
        second_record = self._halt_record()
        self.assertIsNotNone(second_record)
        self.assertEqual(second_record["task"], 1)
        self.assertEqual(second_record["halt_reason"], "regression")
        self.assertEqual(second_record["attempt"], 3)  # count continues, not reset
        self.assertTrue(second_record["freeze_commit"])
        # The record names the SECOND freeze: not the scope-decision halt's
        # freeze, and not its original h1 finding.
        self.assertNotEqual(second_record["freeze_commit"], first_freeze)
        self.assertNotIn("h1", [f["id"] for f in second_record["findings"]])
        self.assertEqual(self._porcelain(), "")

    def test_resumed_run_halted_twice_in_a_row_refreezes_each_time_no_orphan(self):
        # A resumed run that halts again re-freezes and rewrites the record —
        # never left dirty-and-unrecorded — and the freeze ref is reused
        # (same ref name), never orphaned.
        self._set_plan(PLAN_FREEZE)
        res = self._run([
            {"exit": 0, "msg": "", "append_file": self.f1,
             "append_text": "FROZENWORK\n"},
            {"exit": 0, "msg": _fix_findings_msg(
                "f1.txt", "99", "the legacy guard is wrong", id="h1",
                repair_task=REPAIR_TASK)},
        ])
        self.assertEqual(res.returncode, 2, res.stderr)
        first_record = self._halt_record()
        first_freeze = first_record["freeze_commit"]
        run_id = os.path.basename(os.path.normpath(self.run_dir))
        ref = "refs/forge/freeze/{}/task-1".format(run_id)
        refs_before = self._git(
            "for-each-ref", "--format=%(refname)", "refs/forge/freeze/"
        ).split()
        self.assertEqual(refs_before, [ref])

        # Resume with no --resolve: the same scope-decision finding is still
        # outstanding, so the task halts again on the same class.
        res2 = self._run(
            [{"exit": 0, "msg": ""},
             {"exit": 0, "msg": _fix_findings_msg(
                 "f1.txt", "99", "the legacy guard is wrong", id="h1",
                 repair_task=REPAIR_TASK)}],
        )
        self.assertEqual(res2.returncode, 2, res2.stderr)
        second_record = self._halt_record()
        self.assertIsNotNone(second_record)
        self.assertTrue(second_record["freeze_commit"])
        refs_after = self._git(
            "for-each-ref", "--format=%(refname)", "refs/forge/freeze/"
        ).split()
        self.assertEqual(refs_after, [ref])  # still exactly one ref: reused, not orphaned
        self.assertEqual(self._git("cat-file", "-e", second_record["freeze_commit"]
                                    ), "")  # resolvable
        self.assertEqual(self._porcelain(), "")


# --- Scope widening: detection after every worker turn (Task 5) -------------

PLAN_WIDEN = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: Standard task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `{acceptance}` passes

**Tier:** {tier}

**Depends on:** nothing
"""


PLAN_WIDEN_TWO_TASKS = PLAN_WIDEN.format(acceptance="true", tier="standard") + """
### Task 2: Second task
- [ ] Done

**Files:**
- Modify: `f1.txt`

**Acceptance:** `true` passes

**Tier:** standard

**Depends on:** Task 1
"""


class WideningCase(ReviewerWroteCase):
    """Runner harness for Scope widening: ``other.txt`` is tracked and outside
    task 1's ``**Files:**``, so a worker that touches it widens the task. The
    worker's record is written by the fake worker itself (``record_op``), as a
    real worker would; ``run_main`` drives ``forge_run.main`` in-process so a
    test can spy on the helpers the runner calls."""

    ACCEPT_PASS = {"verdict": "pass", "widenings": [
        {"path": "other.txt", "ruling": "accepted", "reason": "needed"}]}

    def setUp(self):
        super().setUp()
        self.write_plan()
        with open(os.path.join(self.repo, "other.txt"), "w") as f:
            f.write("other\n")
        self.git("add", "-A")
        self.git("commit", "-m", "other")
        self.base_sha = self.git("rev-parse", "HEAD").strip()

    @property
    def tail(self):
        """The calls after the last task: the final reviewer, then doc-sync."""
        return [{"exit": 0, "msg": json.dumps({"verdict": "pass"})},
                {"exit": 0, "msg": json.dumps({"doc_sync": "clean"})}]

    def write_plan(self, acceptance="true", tier="standard"):
        with open(self.plan, "w") as f:
            f.write(PLAN_WIDEN.format(acceptance=acceptance, tier=tier))

    def record_path(self, scope="task-1"):
        return os.path.join(self.run_dir, scope, "widenings.json")

    def record_op(self, entries, scope="task-1"):
        return {"op": "write", "path": self.record_path(scope),
                "text": json.dumps(entries)}

    def edit_op(self, name="other.txt", text="more\n"):
        return {"op": "append", "path": os.path.join(self.repo, name),
                "text": text}

    def entry(self, path="other.txt", reason="shared helper moved",
              serves=None):
        return {"path": path, "reason": reason, "serves": serves}

    def worker(self, *ops, **extra):
        return dict({"exit": 0, "msg": "", "file_ops": list(ops)}, **extra)

    def reviewer(self, verdict, **extra):
        return dict({"exit": 0, "msg": json.dumps(verdict)}, **extra)

    def prompts(self):
        return _log_prompts(self.log + ".prompts")

    def receipt(self, attempt=1):
        with open(os.path.join(self.run_dir,
                               "task-1-attempt-{}.json".format(attempt))) as f:
            return json.load(f)

    def run_main(self, responses, extra_args=(), spies=()):
        """``forge_run.main`` in-process; returns (rc, stdout, stderr)."""
        from unittest import mock
        env = {
            "FORGE_FAKE_LOG": self.log,
            "FORGE_FAKE_PROMPT_LOG": self.log + ".prompts",
            "FORGE_FAKE_RESPONSES": self.write_responses(responses),
        }
        old_cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old_cwd)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, env))
            stack.enter_context(contextlib.redirect_stdout(out))
            stack.enter_context(contextlib.redirect_stderr(err))
            self.mocks = [stack.enter_context(spy) for spy in spies]
            rc = forge_run.main([
                self.plan, "--spec", self.spec, "--run-dir", self.run_dir,
                "--codex-bin", self.fake, *extra_args,
            ])
        return rc, out.getvalue(), err.getvalue()

    def spy(self, name, module=None):
        """A patch of ``module.name`` (default: forge_dispose) that wraps the
        real function, for ``run_main(spies=...)``; the mocks come back, in
        order, as ``self.mocks``."""
        from unittest import mock
        import forge_dispose
        module = module or forge_dispose
        return mock.patch.object(
            module, name, wraps=getattr(module, name))


class WideningPacketTests(WideningCase):
    def test_a_worker_modifying_an_undeclared_file_gets_a_packet_listing_it(self):
        res = self.run_cli([
            self.worker(self.edit_op(), self.record_op([self.entry()])),
            self.reviewer(self.ACCEPT_PASS),
        ] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        packet = self.prompts()[1]
        self.assertIn("\n## Widened files\n\n", packet)
        self.assertIn('- "other.txt"', packet)
        self.assertIn("reason: shared helper moved", packet)
        self.assertIn("serves: none", packet)

    def test_an_unjustified_widening_is_listed_as_no_justification_given(self):
        res = self.run_cli([
            self.worker(self.edit_op()), self.reviewer(self.ACCEPT_PASS),
        ] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("no justification given", self.prompts()[1])

    def test_every_worker_brief_names_its_record_path(self):
        responses = [
            self.worker(self.edit_op("f1.txt", "NEW\n"),
                        stdout=thread_stream("th-w1")),
            self.reviewer({"verdict": "findings", "findings": [{
                "id": "f1", "summary": "NEEDS A FIX",
                "location": {"file": "f1.txt", "lines": "2"},
                "provenance": "in-diff", "impact": "contract-breaking",
                "contract_ref": "Acceptance: `true`", "convergence": None,
                "carried_from": None, "repair_task": None}]}),
            self.worker(self.edit_op("f1.txt", "FIXED\n")),
            self.reviewer({"verdict": "pass"}),
            {"exit": 0, "msg": json.dumps({"verdict": "pass"})},
            {"exit": 0, "msg": json.dumps({"doc_sync": "clean"})},
        ]
        rc, out, err = self.run_main(responses)
        self.assertEqual(rc, 0, err)
        record = self.record_path()
        with open(os.path.join(self.run_dir, "task-1-attempt-1-brief.md")) as f:
            cold = f.read()
        with open(os.path.join(
                self.run_dir, "task-1-attempt-2-resume-prompt.md")) as f:
            resumed = f.read()
        for text in (cold, resumed):
            self.assertIn(record, text)
            self.assertIn(forge_common.WIDENING_INSTRUCTION, text)
        # The resumed prompt really is the resume form, not a cold fallback.
        argvs = _log_argvs(self.log)
        self.assertIn("resume", argvs[2])


class WideningDetectionTurnTests(WideningCase):
    FIX_FINDING = {"verdict": "findings", "findings": [{
        "id": "f1", "summary": "NEEDS A FIX",
        "location": {"file": "f1.txt", "lines": "2"},
        "provenance": "in-diff", "impact": "contract-breaking",
        "contract_ref": "Acceptance: `true`", "convergence": None,
        "carried_from": None, "repair_task": None}]}

    def rework_responses(self):
        return [
            self.worker(self.edit_op("f1.txt", "NEW\n"),
                        stdout=thread_stream("th-w1")),
            self.reviewer(self.FIX_FINDING),
            self.worker(self.edit_op("f1.txt", "FIXED\n")),
            self.reviewer({"verdict": "pass"}),
            {"exit": 0, "msg": json.dumps({"verdict": "pass"})},
            {"exit": 0, "msg": json.dumps({"doc_sync": "clean"})},
        ]

    def test_a_cold_turn_and_a_rework_resume_each_run_detection(self):
        rc, out, err = self.run_main(
            self.rework_responses(), spies=[self.spy("scope_widenings")])
        self.assertEqual(rc, 0, err)
        spy = self.mocks[0]
        # Two task turns, the cold attempt and the rework resume; the final
        # review dispatched no fixer, so nothing at scope final.
        self.assertEqual([c.args[3] for c in spy.call_args_list], ["t1", "t1"])
        self.assertIn("resume", _log_argvs(self.log)[2])

    def test_the_runner_never_passes_a_repair_snapshot_to_the_decision(self):
        rc, out, err = self.run_main(
            self.rework_responses(),
            spies=[self.spy("convergence_decision", forge_run)])
        self.assertEqual(rc, 0, err)
        spy = self.mocks[0]
        self.assertGreaterEqual(spy.call_count, 2)
        for call in spy.call_args_list:
            self.assertLessEqual(
                set(call.kwargs), {"approved_ids", "failed_acceptance", "deleted"})


class WideningHaltAndReworkTests(WideningCase):
    DELETE = {"op": "delete", "path": None}

    def delete_op(self, name="other.txt"):
        return {"op": "delete", "path": os.path.join(self.repo, name)}

    def test_an_out_of_scope_deletion_escalates_before_any_review_and_freezes(self):
        res = self.run_cli([self.worker(self.delete_op())])
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(len(self.dispatches("task-1-review-last")), 0)
        receipt = self.receipt()
        self.assertEqual(receipt["status"], "escalated")
        self.assertEqual(receipt["halt_reason"], "scope-delete")
        guidance = " ".join(receipt["outstanding_findings"])
        self.assertIn("other.txt", guidance)
        self.assertIn("restore", guidance)
        self.assertIn("approve", guidance)
        halt = self.halt_record()
        self.assertEqual(halt["halt_reason"], "scope-delete")
        self.assertEqual(halt["task"], 1)
        self.assertTrue(halt["freeze_commit"])
        self.assertEqual(halt["deleted"], ["other.txt"])
        self.assertEqual(self.porcelain(), "")
        self.assertTrue(os.path.exists(os.path.join(self.repo, "other.txt")))
        self.assertEqual(self.commit_count(), 2)  # no task commit

    def test_a_deletion_in_a_turn_whose_acceptance_failed_still_escalates(self):
        self.write_plan(acceptance="false")
        res = self.run_cli([self.worker(self.delete_op())])
        self.assertEqual(res.returncode, 2, res.stderr)
        receipt = self.receipt()
        self.assertEqual(receipt["halt_reason"], "scope-delete")
        self.assertEqual(len(self.dispatches("task-1-review-last")), 0)
        self.assertEqual(len(self.dispatches("task-1-worker-last")), 1)

    def test_a_deletion_in_a_crashed_worker_turn_still_escalates(self):
        res = self.run_cli([dict(self.worker(self.delete_op()), exit=1)])
        self.assertEqual(self.receipt()["halt_reason"], "scope-delete")
        self.assertEqual(res.returncode, 2, res.stderr)

    def test_resolve_naming_a_scope_delete_halt_is_a_contract_error(self):
        res = self.run_cli([self.worker(self.delete_op())])
        self.assertEqual(res.returncode, 2, res.stderr)
        res = self.run_cli(
            [self.worker(), self.reviewer({"verdict": "pass"})],
            extra_args=("--resolve", "t1:other=repair"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("scope-delete", res.stderr)
        self.assertIn("--resolve", res.stderr)
        self.assertEqual(self.halt_record()["halt_reason"], "scope-delete")
        self.assertEqual(len(_log_argvs(self.log)), 0)  # nothing dispatched

    def test_a_scope_delete_halt_resumes_after_the_human_restores_the_path(self):
        res = self.run_cli([self.worker(self.delete_op())])
        self.assertEqual(res.returncode, 2, res.stderr)
        # The human's answer: a commit that puts the path back in shape. The
        # freeze's deletion no longer applies to it, so the task restarts from
        # the corrected checkpoint.
        with open(os.path.join(self.repo, "other.txt"), "a") as f:
            f.write("restored by hand\n")
        self.git("add", "-A")
        self.git("commit", "-m", "restore other.txt")
        res = self.run_cli(
            [self.worker(), self.reviewer({"verdict": "pass"})] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNone(self.halt_record())
        with open(os.path.join(self.run_dir, "task-1-attempt-2-brief.md")) as f:
            brief = f.read()
        self.assertIn("scope-delete", brief)

    def test_a_defective_record_entry_reworks_without_a_review(self):
        res = self.run_cli([
            self.worker(self.edit_op(), self.record_op(
                [self.entry("ghost.txt")])),
            self.worker(self.record_op([self.entry()])),
            self.reviewer(self.ACCEPT_PASS),
        ] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.receipt(1)["status"], "rework")
        self.assertIsNone(self.receipt(1)["review_verdict"])
        prompts = self.prompts()
        self.assertEqual(len(self.dispatches("task-1-review-last")), 1)
        # The second worker prompt names the offending entry; the one review
        # packet came after it.
        self.assertIn("ghost.txt", prompts[1])
        self.assertIn("\n## Widened files\n\n", prompts[2])
        self.assertNotIn("ghost.txt", prompts[2])

    def test_a_rejected_widening_drives_a_rework_carrying_the_rejection(self):
        reject = {"verdict": "pass", "widenings": [
            {"path": "other.txt", "ruling": "rejected",
             "reason": "UNNEEDED CHURN"}]}
        res = self.run_cli([
            self.worker(self.edit_op(), self.record_op([self.entry()]),
                        stdout=thread_stream("th-w1")),
            self.reviewer(reject, stdout=thread_stream("th-r1")),
            self.worker({"op": "git", "args": ["checkout", "--", "other.txt"]},
                        self.record_op([])),
            self.reviewer({"verdict": "pass"}),
        ] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.receipt(1)["status"], "rework")
        rework = self.prompts()[2]
        self.assertIn("UNNEEDED CHURN", rework)
        self.assertIn("other.txt", rework)
        self.assertIn("resume", _log_argvs(self.log)[2])

    def test_a_trivial_task_is_checked_once_and_its_widenings_are_tagged(self):
        self.write_plan(tier="trivial — test fixture, mechanical")
        outcomes = []
        real = forge_run.execute_task

        def capture(*args, **kwargs):
            outcomes.append(real(*args, **kwargs))
            return outcomes[-1]

        from unittest import mock
        rc, out, err = self.run_main(
            [self.worker(self.edit_op(), self.record_op([self.entry()]))]
            + self.tail,
            spies=[self.spy("scope_widenings"),
                   mock.patch.object(forge_run, "execute_task", capture)])
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.mocks[0].call_count, 1)
        self.assertEqual(len(self.dispatches("task-1-review-last")), 0)
        # The unarbitrated widening, with the record's justification and the
        # task number it is tagged with, reaches the outcome for the close-out
        # list (Task 6 persists it).
        self.assertEqual(outcomes[0].widenings, [{
            "tasks": [1], "path": "other.txt", "added": 1, "removed": 0,
            "reason": "shared helper moved", "serves": None}])


class WorkerCommittedTests(WideningCase):
    """A worker that commits, resets, amends, switches branch or detaches HEAD
    halts `worker-committed` before detection (Scope widening, A worker commit
    halts)."""

    COMMIT = {"op": "git", "args": ["commit", "-am", "worker commit"]}

    def halted(self, *ops, plan_tier=None, extra_args=()):
        if plan_tier:
            self.write_plan(tier=plan_tier)
        return self.run_cli([self.worker(*ops)], extra_args=extra_args)

    def test_a_worker_that_commits_halts_worker_committed_naming_the_commit_before_detection(self):
        rc, out, err = self.run_main(
            [self.worker(self.edit_op(), self.COMMIT)],
            spies=[self.spy("scope_widenings")])
        self.assertEqual(rc, 2, err)
        self.assertEqual(self.mocks[0].call_count, 0)  # detection never ran
        self.assertEqual(len(self.dispatches("task-1-review-last")), 0)
        receipt = self.receipt()
        self.assertEqual(receipt["status"], "escalated")
        self.assertEqual(receipt["halt_reason"], "worker-committed")
        head = self.git("rev-parse", "HEAD").strip()
        self.assertIn(head, " ".join(receipt["outstanding_findings"]))
        halt = self.halt_record()
        self.assertEqual(halt["halt_reason"], "worker-committed")
        self.assertEqual(halt["task"], 1)
        self.assertEqual(halt["worker_committed"], {
            "recorded_head": self.base_sha, "recorded_branch": "refs/heads/main",
            "current_head": head, "current_branch": "refs/heads/main",
            "commits": [head]})

    def test_the_worker_committed_freeze_moves_no_ref(self):
        res = self.halted(self.edit_op(), self.COMMIT, self.edit_op(text="more\n"))
        self.assertEqual(res.returncode, 2, res.stderr)
        head = self.git("rev-parse", "HEAD").strip()
        halt = self.halt_record()
        self.assertEqual(halt["worker_committed"]["current_head"], head)
        self.assertEqual(self.git("rev-parse", "refs/heads/main").strip(), head)
        self.assertEqual(self.git("symbolic-ref", "HEAD").strip(), "refs/heads/main")
        self.assertNotEqual(head, self.base_sha)  # the commit stays where the worker left it
        self.assertEqual(halt["freeze_base"], head)
        self.assertTrue(halt["freeze_commit"])  # the uncommitted part is parked
        self.assertEqual(self.porcelain(), "")
        self.assertEqual(self.commit_count(), 3)  # no task commit on top

    def test_resolve_naming_a_worker_committed_halt_is_a_contract_error(self):
        res = self.halted(self.edit_op(), self.COMMIT)
        self.assertEqual(res.returncode, 2, res.stderr)
        res = self.run_cli(
            [self.worker(), self.reviewer({"verdict": "pass"})],
            extra_args=("--resolve", "t1:other=repair"))
        self.assertEqual(res.returncode, 1)
        self.assertIn("worker-committed", res.stderr)
        self.assertIn("--resolve", res.stderr)
        self.assertEqual(self.halt_record()["halt_reason"], "worker-committed")
        self.assertEqual(len(_log_argvs(self.log)), 0)  # nothing dispatched

    def assert_halts_worker_committed(self, *ops):
        res = self.halted(*ops)
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(self.receipt()["halt_reason"], "worker-committed")
        self.assertEqual(len(self.dispatches("task-1-review-last")), 0)
        wc = self.halt_record()["worker_committed"]
        self.assertEqual(wc["recorded_head"], self.base_sha)
        self.assertEqual(wc["recorded_branch"], "refs/heads/main")
        return wc

    def test_a_worker_that_resets_halts_worker_committed(self):
        wc = self.assert_halts_worker_committed(
            {"op": "git", "args": ["reset", "--hard", "HEAD~1"]})
        self.assertNotEqual(wc["current_head"], self.base_sha)

    def test_a_worker_that_amends_halts_worker_committed(self):
        wc = self.assert_halts_worker_committed(
            {"op": "git", "args": ["commit", "--amend", "--allow-empty",
                                   "-m", "rewritten"]})
        self.assertNotEqual(wc["current_head"], self.base_sha)

    def test_a_worker_that_switches_branch_halts_worker_committed(self):
        wc = self.assert_halts_worker_committed(
            {"op": "git", "args": ["checkout", "-b", "elsewhere"]})
        self.assertEqual(wc["current_branch"], "refs/heads/elsewhere")
        self.assertEqual(wc["current_head"], self.base_sha)

    def test_a_worker_that_detaches_head_halts_worker_committed(self):
        wc = self.assert_halts_worker_committed(
            {"op": "git", "args": ["checkout", "--detach"]})
        self.assertIsNone(wc["current_branch"])

    def test_a_trivial_tier_workers_commit_halts_worker_committed(self):
        res = self.halted(
            self.edit_op(), self.COMMIT,
            plan_tier="trivial — test fixture, mechanical")
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(self.receipt()["halt_reason"], "worker-committed")

    def test_a_rework_lap_commit_halts_worker_committed(self):
        fix = {"verdict": "findings", "findings": [{
            "id": "f1", "summary": "NEEDS A FIX",
            "location": {"file": "f1.txt", "lines": "2"},
            "provenance": "in-diff", "impact": "contract-breaking",
            "contract_ref": "Acceptance: `true`", "convergence": None,
            "carried_from": None, "repair_task": None}]}
        res = self.run_cli([
            self.worker(self.edit_op("f1.txt", "NEW\n"),
                        stdout=thread_stream("th-w1")),
            self.reviewer(fix),
            self.worker(self.edit_op("f1.txt", "FIXED\n"), self.COMMIT),
        ])
        self.assertEqual(res.returncode, 2, res.stderr)
        self.assertEqual(self.receipt(2)["halt_reason"], "worker-committed")
        self.assertEqual(
            self.halt_record()["worker_committed"]["recorded_head"],
            self.base_sha)

    def test_a_resumed_run_whose_human_kept_the_workers_commit_records_a_fresh_checkpoint_containing_it(self):
        res = self.halted(self.edit_op(), self.COMMIT)
        self.assertEqual(res.returncode, 2, res.stderr)
        kept = self.git("rev-parse", "HEAD").strip()
        res = self.run_cli(
            [self.worker(self.edit_op("f1.txt", "ok\n")),
             self.reviewer({"verdict": "pass"})] + self.tail)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIsNone(self.halt_record())
        # The kept commit is inside the new checkpoint: not a widening, so no
        # ruling is asked and the reviewer's packet lists none.
        self.assertNotIn("\n## Widened files\n\n", self.prompts()[1])
        self.assertTrue(self.in_commit(kept, "other.txt"))

    def test_an_in_repo_plan_absent_at_the_checkpoint_fails_before_any_worker_is_dispatched(self):
        # A git-ignored plan inside the repository is in no commit.
        with open(os.path.join(self.repo, ".gitignore"), "a") as f:
            f.write("ignored-plan.md\n")
        self.git("add", ".gitignore")
        self.git("commit", "-m", "ignore the plan")
        inside = os.path.join(self.repo, "ignored-plan.md")
        with open(inside, "w") as f:
            f.write(PLAN_WIDEN.format(acceptance="true", tier="standard"))
        self.plan = inside
        res = self.run_cli([self.worker(self.edit_op())])
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("ignored-plan.md", res.stderr)
        self.assertIn("checkpoint", res.stderr)
        self.assertEqual(len(_log_argvs(self.log)), 0)  # no worker ran


class CheckpointPassingTests(WideningCase):
    FIX = {"verdict": "findings", "findings": [{
        "id": "f1", "summary": "NEEDS A FIX",
        "location": {"file": "f1.txt", "lines": "2"},
        "provenance": "in-diff", "impact": "contract-breaking",
        "contract_ref": "Acceptance: `true`", "convergence": None,
        "carried_from": None, "repair_task": None}]}

    def test_the_runner_passes_the_stages_checkpoint_on_every_rework_lap(self):
        rc, out, err = self.run_main([
            self.worker(self.edit_op("f1.txt", "NEW\n"),
                        stdout=thread_stream("th-w1")),
            self.reviewer(self.FIX),
            self.worker(self.edit_op("f1.txt", "FIXED\n")),
            self.reviewer({"verdict": "pass"}),
        ] + self.tail, spies=[self.spy("scope_widenings")])
        self.assertEqual(rc, 0, err)
        calls = self.mocks[0].call_args_list
        self.assertEqual([c.args[3] for c in calls], ["t1", "t1"])
        # (cwd, plan, spec, scope, base, checkpoint, state, record)
        self.assertEqual([c.args[5] for c in calls],
                         [self.base_sha, self.base_sha])
        self.assertEqual([c.args[4] for c in calls],
                         [self.base_sha, self.base_sha])

    def test_the_checkpoint_recorded_at_a_stages_first_dispatch_is_the_one_passed_on_its_later_laps(self):
        from unittest import mock
        real_head = forge_run._git_head
        seen = {"after_first_dispatch": False}
        real_dispatch = forge_run.dispatch_worker

        def dispatch(*a, **k):
            seen["after_first_dispatch"] = True
            return real_dispatch(*a, **k)

        def head(cwd):
            # Once the first worker has been dispatched, HEAD is never a
            # source for detection: a later read would yield this sha.
            return "f" * 40 if seen["after_first_dispatch"] else real_head(cwd)

        rc, out, err = self.run_main([
            self.worker(self.edit_op("f1.txt", "NEW\n"),
                        stdout=thread_stream("th-w1")),
            self.reviewer(self.FIX),
            self.worker(self.edit_op("f1.txt", "FIXED\n")),
            self.reviewer({"verdict": "pass"}),
        ] + self.tail, spies=[
            self.spy("scope_widenings"),
            mock.patch.object(forge_run, "dispatch_worker", dispatch),
            mock.patch.object(forge_run, "_git_head", head)])
        task_calls = [c for c in self.mocks[0].call_args_list
                      if c.args[3] == "t1"]
        self.assertEqual([c.args[5] for c in task_calls],
                         [self.base_sha, self.base_sha])

    def test_a_final_stage_whose_last_tasks_commit_was_skipped_still_has_a_checkpoint(self):
        with open(self.plan, "w") as f:
            f.write(PLAN_WIDEN_TWO_TASKS)
        # The final review cites an integration ref (`t1`), which is citable
        # at scope final.
        fix = json.loads(json.dumps(self.FIX))
        fix["findings"][0]["contract_ref"] = "t1"
        rc, out, err = self.run_main([
            self.worker(self.edit_op("f1.txt", "NEW\n")),
            self.reviewer({"verdict": "pass"}),
            self.worker(),  # task 2 changes nothing: its commit is skipped
            self.reviewer({"verdict": "pass"}),
            self.reviewer(fix),  # the final review finds something
            {"exit": 0, "msg": "", "file_ops": [
                self.edit_op("f1.txt", "FINAL\n")]},
            self.reviewer({"verdict": "pass"}),
            {"exit": 0, "msg": json.dumps({"doc_sync": "clean"})},
        ], spies=[self.spy("scope_widenings")])
        self.assertEqual(rc, 0, err)
        finals = [c for c in self.mocks[0].call_args_list if c.args[3] == "final"]
        self.assertEqual(len(finals), 1)
        task1_commit = self.run_json()["tasks"][0]["commit"]
        self.assertTrue(task1_commit)
        self.assertIsNone(self.run_json()["tasks"][1].get("commit"))
        self.assertEqual(finals[0].args[5], task1_commit)


class WideningGitFailureTests(WideningCase):
    def test_a_git_failure_inside_a_repo_during_detection_is_a_contract_error(self):
        from unittest import mock
        boom = mock.patch.object(
            forge_run.forge_dispose, "scope_widenings",
            side_effect=RuntimeError("git diff failed: BOOM"))
        rc, out, err = self.run_main([self.worker()], spies=[boom])
        self.assertEqual(rc, 1)
        self.assertIn("BOOM", err)
        self.assertEqual(len(self.dispatches("task-1-review-last")), 0)

    def test_an_unreadable_head_inside_a_repo_is_a_contract_error(self):
        from unittest import mock
        self.write_plan(tier="trivial — test fixture, mechanical")
        calls = []

        def head(cwd):
            # run_plan's run-base read is the first call; the task's is next.
            calls.append(cwd)
            return self.base_sha if len(calls) == 1 else None

        head = mock.patch.object(forge_run, "_git_head", head)
        rc, out, err = self.run_main([self.worker()], spies=[head])
        self.assertEqual(rc, 1)
        self.assertIn("cannot read HEAD", err)

    def test_a_reverted_accepted_widening_leaves_the_accepted_set(self):
        fix = dict(WideningCase.ACCEPT_PASS, verdict="findings", findings=[{
            "id": "f1", "summary": "NEEDS A FIX",
            "location": {"file": "f1.txt", "lines": "2"},
            "provenance": "in-diff", "impact": "contract-breaking",
            "contract_ref": "Acceptance: `true`", "convergence": None,
            "carried_from": None, "repair_task": None}])
        seen = []
        real = forge_run.convergence_decision

        def capture(findings, state, *a, **k):
            seen.append(sorted(state.accepted_widenings))
            return real(findings, state, *a, **k)

        from unittest import mock
        rc, out, err = self.run_main([
            self.worker(self.edit_op("f1.txt", "NEW\n"), self.edit_op(),
                        self.record_op([self.entry()]),
                        stdout=thread_stream("th-w1")),
            self.reviewer(fix, stdout=thread_stream("th-r1")),
            self.worker({"op": "git", "args": ["checkout", "--", "other.txt"]},
                        self.record_op([])),
            self.reviewer({"verdict": "pass"}),
        ] + self.tail, spies=[
            mock.patch.object(forge_run, "convergence_decision", capture)])
        self.assertEqual(rc, 0, err)
        # Lap 1's ruling accepted other.txt; lap 2's detection saw it reverted.
        self.assertEqual(seen[0], ["other.txt"])
        self.assertEqual(seen[1], [])


class WideningOutsideRepoTests(unittest.TestCase):
    def test_a_directory_that_is_not_a_repository_skips_detection(self):
        from unittest import mock
        d = tempfile.mkdtemp(prefix="forge-nonrepo-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        fake = write_fake_codex(d)
        plan = os.path.join(d, "plan.md")
        with open(plan, "w") as f:
            f.write(PLAN_PASS)
        spec = os.path.join(d, "spec.md")
        with open(spec, "w") as f:
            f.write(MINIMAL_SPEC)
        task = forge_run.parse_plan_tasks(plan)[0]
        with mock.patch.object(
                forge_run.forge_dispose, "scope_widenings") as spy:
            outcome = forge_run.execute_task(
                task, plan, spec, os.path.join(d, "run"), fake, d, {}, models=FIXTURE_MODELS)
        self.assertEqual(outcome.status, "passed")
        spy.assert_not_called()


# --- model resolution at run start (codex-runner: Model resolution) ----------


def _write_catalog(path, slugs, efforts=("low", "medium", "high", "xhigh")):
    """A models_cache.json in ``path`` (a directory) listing ``slugs``."""
    os.makedirs(path, exist_ok=True)
    with open(os.path.join(path, "models_cache.json"), "w") as f:
        json.dump({"models": [
            {"slug": s, "visibility": "list",
             "supported_reasoning_levels": [{"effort": e} for e in efforts]}
            for s in slugs]}, f)
    return path


class ModelResolutionRunTests(unittest.TestCase):
    """The runner resolves families once per run, pins the resolved slug in
    every dispatch, and records it in run.json ``models``."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="forge-run-models-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        self.fake = write_fake_codex(self.d)
        self.spec = os.path.join(self.d, "spec.md")
        with open(self.spec, "w") as f:
            f.write(MINIMAL_SPEC)
        self.run_dir = os.path.join(self.d, "run")
        self.log = os.path.join(self.d, "fakelog")
        self.catalog = _write_catalog(
            os.path.join(self.d, "codex"),
            ["gpt-6-luna", "gpt-7.3-sol", "gpt-7.1-sol"])
        self.env = {"CODEX_HOME": self.catalog}

    def _plan(self, content, name="plan.md"):
        p = os.path.join(self.d, name)
        with open(p, "w") as f:
            f.write(content)
        return p

    def _std_plan(self):
        """PLAN_STD in a git repository (a reviewed task needs one), with the
        harness artifacts ignored so the tree is clean at run start."""
        plan = self._plan(PLAN_STD)
        with open(os.path.join(self.d, "f1.txt"), "w") as f:
            f.write("base\n")
        with open(os.path.join(self.d, ".gitignore"), "w") as f:
            f.write("fakelog*\nresponses.json\nrun/\n.forge/\ncodex/\nxdg/\n"
                    "snap*\n__pycache__/\n")
        for args in (["init", "-b", "main"], ["config", "user.email", "t@example.com"],
                     ["config", "user.name", "Test"], ["add", "-A"],
                     ["commit", "-m", "base"]):
            subprocess.run(["git", *args], cwd=self.d, check=True,
                           capture_output=True, text=True)
        return plan

    STD_RESPONSES = [
        {"exit": 0, "msg": ""},                       # worker
        {"exit": 0, "msg": json.dumps({"verdict": "pass", "findings": []})},
        {"exit": 0, "msg": json.dumps({"verdict": "pass", "findings": []})},
        {"exit": 0, "msg": json.dumps({"doc_sync": "clean"})},
    ]

    def _run(self, plan_path, extra_args=(), env=None, codex_bin=None,
             responses=None):
        e = os.environ.copy()
        e["FORGE_FAKE_LOG"] = self.log
        if responses is not None:
            resp_path = os.path.join(self.d, "responses.json")
            with open(resp_path, "w") as f:
                json.dump(responses, f)
            e["FORGE_FAKE_RESPONSES"] = resp_path
        e.update(self.env)
        e.update(env or {})
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), plan_path,
             "--spec", self.spec, "--run-dir", self.run_dir,
             "--codex-bin", codex_bin or self.fake, *extra_args],
            cwd=self.d, capture_output=True, text=True, env=e,
        )

    def _run_json(self):
        with open(os.path.join(self.run_dir, "run.json")) as f:
            return json.load(f)

    def _override(self, mapping):
        xdg = os.path.join(self.d, "xdg")
        os.makedirs(os.path.join(xdg, "forge"), exist_ok=True)
        with open(os.path.join(xdg, "forge", "models.json"), "w") as f:
            json.dump(mapping, f)
        self.env["XDG_CONFIG_HOME"] = xdg

    def test_every_dispatch_carries_the_resolved_slug_never_a_family(self):
        res = self._run(self._std_plan(), responses=self.STD_RESPONSES)
        self.assertEqual(res.returncode, 0, res.stderr)
        argvs = _log_argvs(self.log)
        for marker in ("task-1-worker-last", "task-1-review-last",
                       "final-review-last", "doc-sync-last"):
            argv = _find_dispatch(argvs, marker)
            self.assertIsNotNone(argv, marker)
            self.assertEqual(argv[argv.index("-m") + 1], "gpt-7.3-sol", marker)

    def test_receipt_model_is_the_resolved_slug(self):
        res = self._run(self._std_plan(), responses=self.STD_RESPONSES)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.run_dir, "task-1-attempt-1.json")) as f:
            receipt = json.load(f)
        self.assertEqual(receipt["model"], "gpt-7.3-sol")
        self.assertEqual(receipt["effort"], "medium")

    def test_live_log_headers_name_resolved_slug_and_effort(self):
        res = self._run(self._std_plan(), responses=self.STD_RESPONSES)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(os.path.join(self.run_dir, "task-1-live.log")) as f:
            log = f.read()
        self.assertIn("── worker · codex exec · gpt-7.3-sol · medium ──", log)
        self.assertIn("── review · codex exec · gpt-7.3-sol · medium ──", log)

    def test_models_recorded_for_every_tier(self):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        models = self._run_json()["models"]
        self.assertEqual(set(models), set(forge_common.TIER_MAP))
        self.assertEqual(models["trivial"], {
            "model": "gpt-6-luna", "effort": "high",
            "supported_efforts": ["low", "medium", "high", "xhigh"]})
        self.assertEqual(models["standard"]["model"], "gpt-7.3-sol")
        self.assertEqual(models["complex"]["effort"], "high")

    def test_first_running_write_carries_models(self):
        snap = os.path.join(self.d, "snap.json")
        wrapper = os.path.join(self.d, "snap_codex.py")
        with open(wrapper, "w") as f:
            f.write(
                "#!/usr/bin/env python3\n"
                "import os, shutil, sys\n"
                "if not os.path.exists({snap!r}):\n"
                "    shutil.copy({rj!r}, {snap!r})\n"
                "os.execv({fake!r}, [{fake!r}] + sys.argv[1:])\n".format(
                    snap=snap, rj=os.path.join(self.run_dir, "run.json"),
                    fake=self.fake))
        os.chmod(wrapper, 0o755)
        res = self._run(self._plan(PLAN_PASS), codex_bin=wrapper)
        self.assertEqual(res.returncode, 0, res.stderr)
        with open(snap) as f:
            first = json.load(f)
        self.assertEqual(first["status"], "running")
        self.assertEqual(set(first["models"]), set(forge_common.TIER_MAP))

    def test_contract_error_write_keeps_models(self):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        before = self._run_json()["models"]
        res = self._run(self._plan(PLAN_PASS), extra_args=["--resolve", "zz=repair"])
        self.assertEqual(res.returncode, 1, res.stderr)
        after = self._run_json()
        self.assertEqual(after["status"], "contract-error")
        self.assertEqual(after["models"], before)

    def test_resume_reuses_models_and_never_reads_the_catalog(self):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        before = self._run_json()["models"]
        shutil.rmtree(self.catalog)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._run_json()["models"], before)

    def test_resume_of_a_run_without_models_resolves_and_records(self):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        run = self._run_json()
        recorded = run.pop("models")
        with open(os.path.join(self.run_dir, "run.json"), "w") as f:
            json.dump(run, f)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self._run_json()["models"], recorded)

    def test_legacy_resume_whose_resolution_fails_writes_contract_error(self):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        run = self._run_json()
        run.pop("models")
        with open(os.path.join(self.run_dir, "run.json"), "w") as f:
            json.dump(run, f)
        shutil.rmtree(self.catalog)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 1, res.stderr)
        after = self._run_json()
        self.assertEqual(after["status"], "contract-error")
        self.assertIn("models_cache.json", after["contract_error"])
        self.assertEqual(after["base_commit"], run["base_commit"])
        self.assertEqual(after["started_at"], run["started_at"])
        self.assertNotIn("models", after)

    def test_lag_warning_on_first_run_and_legacy_resume_not_on_reuse(self):
        self._override({"standard": "luna"})
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("tier standard", res.stderr)
        self.assertIn("gpt-6-luna", res.stderr)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertNotIn("tier standard", res.stderr)
        run = self._run_json()
        run.pop("models")
        with open(os.path.join(self.run_dir, "run.json"), "w") as f:
            json.dump(run, f)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("tier standard", res.stderr)

    def test_unsupported_effort_override_on_first_run_fails_before_run_dir(self):
        _write_catalog(self.catalog, ["gpt-6-luna", "gpt-7.3-sol"],
                       efforts=("low", "medium", "high"))
        res = self._run(self._plan(PLAN_PASS), extra_args=["--effort", "1=xhigh"])
        self.assertEqual(res.returncode, 1, res.stderr)
        for word in ("task 1", "gpt-6-luna", "xhigh"):
            self.assertIn(word, res.stderr)
        self.assertFalse(os.path.exists(self.run_dir))

    def test_unsupported_effort_bump_on_resume_fails_at_dispatch(self):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        recorded = self._run_json()["models"]
        recorded["trivial"]["supported_efforts"] = ["low", "medium", "high"]
        run = self._run_json()
        run["models"] = recorded
        with open(os.path.join(self.run_dir, "run.json"), "w") as f:
            json.dump(run, f)
        os.remove(os.path.join(self.run_dir, "task-1-attempt-1.json"))
        shutil.rmtree(self.catalog)
        res = self._run(self._plan(PLAN_PASS), extra_args=["--effort", "1=xhigh"])
        self.assertEqual(res.returncode, 1, res.stderr)
        after = self._run_json()
        self.assertEqual(after["status"], "contract-error")
        for word in ("task 1", "gpt-6-luna", "xhigh"):
            self.assertIn(word, after["contract_error"])
        self.assertEqual(after["models"], recorded)

    def test_resolution_error_on_first_run_exits_one_and_writes_no_run_json(self):
        shutil.rmtree(self.catalog)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 1, res.stderr)
        self.assertIn("models_cache.json", res.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.run_dir, "run.json")))

    def test_effort_override_changes_effort_never_the_model(self):
        res = self._run(self._std_plan(), extra_args=["--effort", "1=xhigh"],
                        responses=self.STD_RESPONSES)
        self.assertEqual(res.returncode, 0, res.stderr)
        argv = _find_dispatch(_log_argvs(self.log), "task-1-worker-last")
        self.assertIn("model_reasoning_effort=xhigh", argv)
        self.assertEqual(argv[argv.index("-m") + 1], "gpt-7.3-sol")

    def _resume_with_models(self, mutate):
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 0, res.stderr)
        run = self._run_json()
        mutate(run["models"])
        with open(os.path.join(self.run_dir, "run.json"), "w") as f:
            json.dump(run, f)
        res = self._run(self._plan(PLAN_PASS))
        self.assertEqual(res.returncode, 1, res.stderr)
        return res, self._run_json()

    def test_resume_with_a_tier_missing_from_models_is_a_contract_error(self):
        res, after = self._resume_with_models(lambda m: m.pop("complex"))
        self.assertEqual(after["status"], "contract-error")
        for word in ("run.json", "complex"):
            self.assertIn(word, after["contract_error"])

    def test_resume_with_a_malformed_models_entry_is_a_contract_error(self):
        def mutate(m):
            del m["standard"]["effort"]
        res, after = self._resume_with_models(mutate)
        self.assertEqual(after["status"], "contract-error")
        for word in ("run.json", "standard", "effort"):
            self.assertIn(word, after["contract_error"])

    def test_resume_with_wrong_typed_supported_efforts_is_a_contract_error(self):
        def mutate(m):
            m["trivial"]["supported_efforts"] = "high"
        res, after = self._resume_with_models(mutate)
        self.assertIn("supported_efforts", after["contract_error"])
