import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO_ROOT, "scripts", "review-packet.py")
TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
if TESTS_DIR not in sys.path:
    sys.path.insert(0, TESTS_DIR)
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

# review-packet.py's filename is hyphenated, so it cannot be a normal
# import — load it once by path (mirrors forge_common._load_sibling) for
# tests that call build_packet directly rather than through the CLI.
_rp_spec = importlib.util.spec_from_file_location("test_rp_direct", SCRIPT)
rp = importlib.util.module_from_spec(_rp_spec)
_rp_spec.loader.exec_module(rp)

PLAN_TASK1 = """# Fixture Plan

**Goal:** Do the thing.

### Task 1: First task
- [ ] Done

**Files:**
- Modify: `foo.txt`

**Acceptance:** `true` passes

**Tier:** trivial

**Depends on:** nothing

### Task 2: Second task
- [ ] Done

**Files:**
- Modify: `bar.txt`
"""


def run_script(args):
    return subprocess.run(
        [sys.executable, SCRIPT] + args,
        capture_output=True,
        text=True,
    )


class ReviewPacketGitFixtureTests(unittest.TestCase):
    def setUp(self):
        self.repo_dir = tempfile.mkdtemp(prefix="review-packet-repo-")
        self.addCleanup(shutil.rmtree, self.repo_dir, ignore_errors=True)
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")

        self.plan_path = os.path.join(self.repo_dir, "plan.md")
        with open(self.plan_path, "w") as f:
            f.write(PLAN_TASK1)

        self.src_path = os.path.join(self.repo_dir, "src.txt")
        with open(self.src_path, "w") as f:
            f.write("line one\n")

        self._git("add", ".")
        self._git("commit", "-m", "initial commit")
        self.commit1 = self._git_output("rev-parse", "HEAD").strip()

        with open(self.src_path, "a") as f:
            f.write("line two\n")
        self._git("add", ".")
        self._git("commit", "-m", "second commit")
        self.commit2 = self._git_output("rev-parse", "HEAD").strip()

    def _git(self, *args):
        subprocess.run(
            ["git"] + list(args),
            cwd=self.repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )

    def _git_output(self, *args):
        result = subprocess.run(
            ["git"] + list(args),
            cwd=self.repo_dir,
            check=True,
            capture_output=True,
            text=True,
        )
        return result.stdout

    def test_packet_contains_task_block_and_diff(self):
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [self.plan_path, "1", "--base", self.commit1, "--out", out_dir]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out_path = result.stdout.strip()
        self.assertTrue(os.path.isfile(out_path))
        with open(out_path) as f:
            content = f.read()
        self.assertIn("### Task 1: First task", content)
        self.assertNotIn("### Task 2:", content)
        self.assertIn("line two", content)
        self.assertIn("```diff", content)

    def test_clean_base_head_yields_empty_diff_notice(self):
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script([self.plan_path, "1", "--base", "HEAD", "--out", out_dir])
        self.assertEqual(result.returncode, 0, result.stderr)
        out_path = result.stdout.strip()
        with open(out_path) as f:
            content = f.read()
        self.assertIn("no changes vs HEAD", content)

    def test_bad_git_ref_exits_nonzero_with_stderr_relayed(self):
        result = run_script([self.plan_path, "1", "--base", "not-a-real-ref-xyz"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not-a-real-ref-xyz", result.stderr)

    def test_unknown_task_number_exits_nonzero(self):
        result = run_script([self.plan_path, "99", "--base", self.commit1])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Task 99", result.stderr)

    def test_fence_survives_backtick_lines_in_diff(self):
        doc_path = os.path.join(self.repo_dir, "doc.md")
        with open(doc_path, "w") as f:
            f.write("intro\n```\ncode\n```\nend\n")
        self._git("add", ".")
        self._git("commit", "-m", "add doc with fences")
        base = self._git_output("rev-parse", "HEAD").strip()
        with open(doc_path, "a") as f:
            f.write("changed tail\n")
        self._git("add", ".")
        self._git("commit", "-m", "change near fences")

        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script([self.plan_path, "1", "--base", base, "--out", out_dir])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            lines = f.read().splitlines()

        open_idx, fence = next(
            (i, l[: len(l) - len(l.lstrip("`"))])
            for i, l in enumerate(lines)
            if l.startswith("`") and l.endswith("diff")
        )
        body = lines[open_idx + 1 : len(lines) - 1 - lines[::-1].index(fence)]
        self.assertIn(" ```", body)
        for line in body:
            stripped = line.lstrip(" ")
            run = len(stripped) - len(stripped.lstrip("`"))
            self.assertLess(run, len(fence), "diff body line closes the outer fence: %r" % line)

    def test_fenced_heading_does_not_terminate_task_block(self):
        # issue #12: a fenced markdown example containing '## ...' inside the
        # task must not end the block — that emits a silently thin packet.
        fenced_plan = os.path.join(self.repo_dir, "fenced_plan.md")
        with open(fenced_plan, "w") as f:
            f.write(
                "**Goal:** Ship it.\n\n"
                "### Task 1: Do it\n"
                "```markdown\n"
                "## Example section\n"
                "```\n"
                "tail line after fence\n\n"
                "### Task 2: Other\nbody\n"
            )
        self._git("add", ".")
        self._git("commit", "-m", "add fenced plan")

        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script([fenced_plan, "1", "--base", "HEAD", "--out", out_dir])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        self.assertIn("## Example section", content)
        self.assertIn("tail line after fence", content)
        self.assertNotIn("### Task 2", content)

    # --- h1 terminator, duplicate task numbers, wrong-level diagnosis
    # (issue #13; parity with extract-brief.py, duplicated by design) ---

    def _write_plan(self, name, content):
        path = os.path.join(self.repo_dir, name)
        with open(path, "w") as f:
            f.write(content)
        self._git("add", ".")
        self._git("commit", "-m", "add " + name)
        return path

    def test_h1_heading_terminates_task_block(self):
        plan = self._write_plan(
            "h1_plan.md",
            "**Goal:** Ship it.\n\n### Task 1: Do it\ntask body\n\n"
            "# Appendix: unrelated dump\nappendix line\n",
        )
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script([plan, "1", "--base", "HEAD", "--out", out_dir])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        self.assertIn("task body", content)
        self.assertNotIn("appendix line", content)

    def test_duplicate_task_number_exits_nonzero(self):
        plan = self._write_plan(
            "dup_plan.md",
            "### Task 1: First version\nold body\n\n"
            "### Task 1: Second version\nnew body\n",
        )
        result = run_script([plan, "1", "--base", "HEAD"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Task 1", result.stderr)
        self.assertNotIn("not found", result.stderr)

    def test_wrong_level_task_heading_fails_loud_with_guidance(self):
        # Same contract as extract-brief.py (#10): name the real cause, don't
        # send the reader hunting with a generic "not found".
        plan = self._write_plan(
            "wrong_level_plan.md",
            "**Goal:** Ship it.\n\n## Task 1: Do it\nbody\n",
        )
        result = run_script([plan, "1", "--base", "HEAD"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("### Task 1:", result.stderr)
        self.assertIn("## Task 1:", result.stderr)
        self.assertNotIn("not found", result.stderr)

    def test_out_dir_honored_and_path_printed(self):
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [self.plan_path, "1", "--base", self.commit1, "--out", out_dir]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out_path = result.stdout.strip()
        self.assertEqual(os.path.dirname(out_path), os.path.abspath(out_dir))
        self.assertEqual(os.path.basename(out_path), "task-1-review.md")

    # --- --prior-findings (Phase 7 Task 5) ---

    def test_no_prior_findings_flag_output_unchanged(self):
        # Byte-identical to pre-Task-5 behavior: omitting --prior-findings
        # must not add a section or otherwise perturb the packet.
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [self.plan_path, "1", "--base", self.commit1, "--out", out_dir]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        expected = (
            "### Task 1: First task\n- [ ] Done\n\n**Files:**\n"
            "- Modify: `foo.txt`\n\n**Acceptance:** `true` passes\n\n"
            "**Tier:** trivial\n\n**Depends on:** nothing\n\n"
            "```diff\ndiff --git a/src.txt b/src.txt\n"
            "index 2d00bd5..e5c5c55 100644\n--- a/src.txt\n+++ b/src.txt\n"
            "@@ -1 +1,2 @@\n line one\n+line two\n```\n"
        )
        self.assertEqual(content, expected)

    def test_prior_findings_flag_appends_labeled_section(self):
        prior_findings = [
            {"id": "f1", "summary": "off-by-one in loop"},
            {"id": "f2", "summary": "unused import"},
        ]
        findings_path = os.path.join(self.repo_dir, "prior-findings.json")
        with open(findings_path, "w") as f:
            json.dump(prior_findings, f)

        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [
                self.plan_path,
                "1",
                "--base",
                self.commit1,
                "--out",
                out_dir,
                "--prior-findings",
                findings_path,
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        self.assertIn("Prior findings", content)
        self.assertIn(
            "label each current finding resolved/carried/new against these",
            content,
        )
        self.assertIn("carried_from", content)
        self.assertIn("f1", content)
        self.assertIn("f2", content)

    # --- --checklist (Phase 13 Task 4) ---

    def test_no_checklist_flag_output_unchanged(self):
        # Byte-identical to pre-Task-4 behavior: omitting --checklist must not
        # add a section or otherwise perturb the packet.
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [self.plan_path, "1", "--base", self.commit1, "--out", out_dir]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        expected = (
            "### Task 1: First task\n- [ ] Done\n\n**Files:**\n"
            "- Modify: `foo.txt`\n\n**Acceptance:** `true` passes\n\n"
            "**Tier:** trivial\n\n**Depends on:** nothing\n\n"
            "```diff\ndiff --git a/src.txt b/src.txt\n"
            "index 2d00bd5..e5c5c55 100644\n--- a/src.txt\n+++ b/src.txt\n"
            "@@ -1 +1,2 @@\n line one\n+line two\n```\n"
        )
        self.assertEqual(content, expected)

    def test_checklist_flag_appends_contract_checklist_section(self):
        checklist = [
            {"id": "spec:A", "source": "spec", "text": "Section A must hold"},
            {"id": "g1", "source": "global", "text": "No new deps"},
        ]
        checklist_path = os.path.join(self.repo_dir, "checklist.json")
        with open(checklist_path, "w") as f:
            json.dump(checklist, f)

        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [
                self.plan_path, "1", "--base", self.commit1, "--out", out_dir,
                "--checklist", checklist_path,
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        self.assertIn("## Contract checklist", content)
        self.assertIn("- spec:A — Section A must hold", content)
        self.assertIn("- g1 — No new deps", content)

    def test_checklist_and_prior_findings_ordering(self):
        # task block -> diff -> checklist -> prior findings.
        checklist = [{"id": "spec:A", "source": "spec", "text": "Section A"}]
        checklist_path = os.path.join(self.repo_dir, "checklist2.json")
        with open(checklist_path, "w") as f:
            json.dump(checklist, f)
        prior_findings = [{"id": "f1", "summary": "issue"}]
        findings_path = os.path.join(self.repo_dir, "prior-findings2.json")
        with open(findings_path, "w") as f:
            json.dump(prior_findings, f)

        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [
                self.plan_path, "1", "--base", self.commit1, "--out", out_dir,
                "--checklist", checklist_path,
                "--prior-findings", findings_path,
            ]
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        task_idx = content.index("### Task 1")
        diff_idx = content.index("```diff")
        checklist_idx = content.index("## Contract checklist")
        findings_idx = content.index("Prior findings")
        self.assertLess(task_idx, diff_idx)
        self.assertLess(diff_idx, checklist_idx)
        self.assertLess(checklist_idx, findings_idx)

    def test_checklist_bad_json_exits_nonzero(self):
        checklist_path = os.path.join(self.repo_dir, "checklist-bad.json")
        with open(checklist_path, "w") as f:
            f.write("not json")

        result = run_script(
            [
                self.plan_path, "1", "--base", self.commit1,
                "--checklist", checklist_path,
            ]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(checklist_path, result.stderr)

    def test_prior_findings_bad_json_exits_nonzero(self):
        findings_path = os.path.join(self.repo_dir, "prior-findings.json")
        with open(findings_path, "w") as f:
            f.write("not json")

        result = run_script(
            [
                self.plan_path,
                "1",
                "--base",
                self.commit1,
                "--prior-findings",
                findings_path,
            ]
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(findings_path, result.stderr)


class ReviewPacketOutsideGitRepoTests(unittest.TestCase):
    def test_plan_outside_git_repo_exits_nonzero(self):
        non_repo_dir = tempfile.mkdtemp(prefix="review-packet-norepo-")
        try:
            plan_path = os.path.join(non_repo_dir, "plan.md")
            with open(plan_path, "w") as f:
                f.write(PLAN_TASK1)
            result = run_script([plan_path, "1", "--base", "HEAD"])
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(result.stderr.strip())
        finally:
            shutil.rmtree(non_repo_dir, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()


class UntrackedFilesInDiffTests(unittest.TestCase):
    """The review diff must include untracked (new, never-staged) files — a
    task whose whole implementation is new files otherwise reviews as an empty
    diff. ``rp.git_diff`` is read-only: no staging, no index mutation."""

    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="review-packet-untracked-")
        self.addCleanup(shutil.rmtree, self.d, ignore_errors=True)
        with open(os.path.join(self.d, ".gitignore"), "w") as f:
            f.write("ignored.txt\n")
        with open(os.path.join(self.d, "tracked.txt"), "w") as f:
            f.write("base\n")
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        self._git("add", ".")
        self._git("commit", "-m", "base")
        self.base = self._git("rev-parse", "HEAD").stdout.strip()
        import importlib.util
        spec = importlib.util.spec_from_file_location("rp_under_test", SCRIPT)
        self.rp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.rp)

    def _git(self, *args):
        return subprocess.run(
            ["git"] + list(args), cwd=self.d, check=True,
            capture_output=True, text=True,
        )

    def _status(self):
        return self._git("status", "--porcelain").stdout

    def test_untracked_file_appears_as_new_file_hunk(self):
        with open(os.path.join(self.d, "brand_new.py"), "w") as f:
            f.write("def added():\n    return 1\n")
        diff = self.rp.git_diff(self.d, self.base)
        self.assertIn("+++ b/brand_new.py", diff)
        self.assertIn("new file mode", diff)
        self.assertIn("+def added():", diff)

    def test_tracked_change_and_untracked_file_both_present(self):
        with open(os.path.join(self.d, "tracked.txt"), "a") as f:
            f.write("changed\n")
        with open(os.path.join(self.d, "brand_new.py"), "w") as f:
            f.write("x = 1\n")
        diff = self.rp.git_diff(self.d, self.base)
        self.assertIn("+changed", diff)
        self.assertIn("+++ b/brand_new.py", diff)
        self.assertLess(diff.index("tracked.txt"), diff.index("brand_new.py"))

    def test_gitignored_file_is_not_included(self):
        with open(os.path.join(self.d, "ignored.txt"), "w") as f:
            f.write("secret\n")
        diff = self.rp.git_diff(self.d, self.base)
        self.assertEqual(diff, "")

    def test_untracked_file_in_subdirectory_uses_repo_relative_path(self):
        os.makedirs(os.path.join(self.d, "src", "pkg"))
        with open(os.path.join(self.d, "src", "pkg", "mod.py"), "w") as f:
            f.write("y = 2\n")
        diff = self.rp.git_diff(self.d, self.base)
        self.assertIn("+++ b/src/pkg/mod.py", diff)

    def test_leaves_index_and_status_untouched(self):
        with open(os.path.join(self.d, "brand_new.py"), "w") as f:
            f.write("x = 1\n")
        before = self._status()
        self.assertEqual(before.strip(), "?? brand_new.py")
        self.rp.git_diff(self.d, self.base)
        self.assertEqual(self._status(), before)

    def test_clean_tree_yields_empty_string(self):
        self.assertEqual(self.rp.git_diff(self.d, self.base), "")

    def test_bad_ref_raises_runtime_error_naming_ref(self):
        with self.assertRaises(RuntimeError) as cm:
            self.rp.git_diff(self.d, "not-a-real-ref-xyz")
        self.assertIn("not-a-real-ref-xyz", str(cm.exception))

    def test_cli_packet_includes_untracked_file(self):
        plan_path = os.path.join(self.d, "plan.md")
        with open(plan_path, "w") as f:
            f.write(PLAN_TASK1)
        self._git("add", "plan.md")
        self._git("commit", "-m", "plan")
        base = self._git("rev-parse", "HEAD").stdout.strip()
        with open(os.path.join(self.d, "brand_new.py"), "w") as f:
            f.write("z = 3\n")
        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script([plan_path, "1", "--base", base, "--out", out_dir])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        self.assertIn("+++ b/brand_new.py", content)
        self.assertIn("+z = 3", content)
        self.assertNotIn("no changes vs", content)


# --- build_packet(spec_sections=...) — Task 8: packet carries spec context ---


class BuildPacketSpecContextTests(unittest.TestCase):
    def test_spec_sections_render_a_spec_context_heading(self):
        packet = rp.build_packet(
            "### Task 1: First task\n- [ ] Done\n",
            "HEAD",
            "",
            spec_sections=[("Contract checklist", "Some spec body.")],
        )
        self.assertIn("## Spec context", packet)

    def test_spec_sections_carry_each_heading_and_body(self):
        packet = rp.build_packet(
            "### Task 1: First task\n- [ ] Done\n",
            "HEAD",
            "",
            spec_sections=[
                ("Contract checklist", "Body one."),
                ("Halt", "Body two."),
            ],
        )
        self.assertIn("Contract checklist", packet)
        self.assertIn("Body one.", packet)
        self.assertIn("Halt", packet)
        self.assertIn("Body two.", packet)

    def test_none_spec_sections_omits_heading(self):
        packet = rp.build_packet(
            "### Task 1: First task\n- [ ] Done\n", "HEAD", "",
        )
        self.assertNotIn("## Spec context", packet)

    def test_empty_spec_sections_omits_heading(self):
        packet = rp.build_packet(
            "### Task 1: First task\n- [ ] Done\n", "HEAD", "", spec_sections=[],
        )
        self.assertNotIn("## Spec context", packet)

    def test_cli_output_unchanged_when_no_spec_sections_supplied(self):
        # The CLI never passes spec_sections — its output must stay
        # byte-identical to pre-Task-8 behavior.
        repo_dir = tempfile.mkdtemp(prefix="review-packet-repo-")
        self.addCleanup(shutil.rmtree, repo_dir, ignore_errors=True)
        subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "config", "user.email", "test@example.com"],
            cwd=repo_dir, check=True, capture_output=True,
        )
        subprocess.run(
            ["git", "config", "user.name", "Test"],
            cwd=repo_dir, check=True, capture_output=True,
        )
        plan_path = os.path.join(repo_dir, "plan.md")
        with open(plan_path, "w") as f:
            f.write(PLAN_TASK1)
        subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", "initial"], cwd=repo_dir, check=True,
            capture_output=True,
        )
        base = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

        out_dir = tempfile.mkdtemp(prefix="review-packet-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script([plan_path, "1", "--base", base, "--out", out_dir])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            content = f.read()
        expected = (
            "### Task 1: First task\n- [ ] Done\n\n**Files:**\n"
            "- Modify: `foo.txt`\n\n**Acceptance:** `true` passes\n\n"
            "**Tier:** trivial\n\n**Depends on:** nothing\n\n"
            "no changes vs {}\n".format(base)
        )
        self.assertIn("```diff\nno changes vs {}\n```\n".format(base), content)
        self.assertNotIn("## Spec context", content)


class BuildCitableSectionTests(unittest.TestCase):
    def test_identical_to_forge_checklist_render_citable_section(self):
        import forge_checklist
        ids = ["t1.t2", "spec:Alpha  section", "g1"]
        self.assertEqual(
            rp.build_citable_section(ids),
            forge_checklist.render_citable_section(ids),
        )

    def test_section_carries_the_role_line_between_heading_and_ids(self):
        out = rp.build_citable_section(["t1.t1", "g1"])
        self.assertTrue(out.startswith(
            "## Citable refs\n\nIds a finding's contract_ref may cite. "
            "Not coverage items \u2014 coverage answers the "
            "Contract checklist only.\n\n- g1\n- t1.t1\n"), out)

    def test_build_packet_with_citable_contains_section_with_every_id(self):
        packet = rp.build_packet(
            "### Task 1: First task\n- [ ] Done\n", "HEAD", "",
            citable={"t1.a1", "spec:Alpha section"},
        )
        self.assertIn("## Citable refs", packet)
        self.assertIn("- t1.a1\n", packet)
        self.assertIn("- spec:Alpha section\n", packet)

    def test_build_packet_without_citable_is_unchanged(self):
        base = rp.build_packet("### Task 1: First task\n- [ ] Done\n", "HEAD", "")
        self.assertNotIn("Citable refs", base)
        self.assertEqual(
            base,
            rp.build_packet(
                "### Task 1: First task\n- [ ] Done\n", "HEAD", "", citable=None,
            ),
        )


class AcceptanceResultsSectionTests(unittest.TestCase):
    TASK = "### Task 1: First task\n- [ ] Done\n"
    ROWS = [
        {"command": "python3 -m unittest tests.alpha", "outcome": "exit 0",
         "exit_code": 0, "passed": True, "output_tail": "tail-alpha-OK"},
        {"command": "grep -q beta file.txt", "outcome": "exit 1",
         "exit_code": 7, "passed": False, "output_tail": "tail-beta-BOOM"},
    ]

    def test_discovery_packet_with_two_results_has_section_assertion_and_rows(self):
        packet = rp.build_packet(
            self.TASK, "HEAD", "", review_kind="discovery",
            acceptance_results=self.ROWS,
        )
        self.assertIn("## Acceptance results", packet)
        self.assertIn(rp.ACCEPTANCE_ASSERTION, packet)
        for row in self.ROWS:
            self.assertIn(row["command"], packet)
            self.assertIn(row["outcome"], packet)
            self.assertIn(str(row["exit_code"]), packet)
            self.assertIn(row["output_tail"], packet)
        self.assertIn("True", packet)
        self.assertIn("False", packet)

    def test_empty_results_render_section_and_assertion_without_rows(self):
        packet = rp.build_packet(
            self.TASK, "HEAD", "", review_kind="discovery", acceptance_results=[],
        )
        self.assertIn("## Acceptance results", packet)
        self.assertIn(rp.ACCEPTANCE_ASSERTION, packet)
        section = rp.build_acceptance_section([])
        self.assertEqual(section.strip().splitlines()[0], "## Acceptance results")
        self.assertNotIn("command", section.split(rp.ACCEPTANCE_ASSERTION)[1])

    def test_assertion_names_not_rerun_and_prose_clauses(self):
        self.assertIn("already been run", rp.ACCEPTANCE_ASSERTION)
        self.assertIn("not to be re-run", rp.ACCEPTANCE_ASSERTION)
        self.assertIn("prose clauses", rp.ACCEPTANCE_ASSERTION)

    def test_discovery_packet_without_argument_has_no_section(self):
        packet = rp.build_packet(self.TASK, "HEAD", "", review_kind="discovery")
        self.assertNotIn("## Acceptance results", packet)

    def test_verification_packet_never_has_section(self):
        packet = rp.build_verification_packet([], "", None)
        self.assertNotIn("## Acceptance results", packet)

    def test_final_review_packet_never_has_section(self):
        from _forge_support import forge_run  # noqa: F401
        import forge_git
        d = tempfile.mkdtemp(prefix="final-packet-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        path = forge_git._final_packet(["spec.md"], "HEAD", "", d)
        with open(path) as f:
            self.assertNotIn("## Acceptance results", f.read())


# --- forge_git._packet_for(spec_path=...) — Task 8 ---


class PacketForSpecContextTests(unittest.TestCase):
    def setUp(self):
        from _forge_support import forge_run  # noqa: F401  (loads sys.path setup)
        import forge_git as _forge_git

        self.forge_run = forge_run
        self.forge_git = _forge_git

        self.repo_dir = tempfile.mkdtemp(prefix="packet-for-repo-")
        self.addCleanup(shutil.rmtree, self.repo_dir, ignore_errors=True)
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")

        self.plan_path = os.path.join(self.repo_dir, "plan.md")
        self.spec_path = os.path.join(self.repo_dir, "spec.md")

    def _git(self, *args):
        subprocess.run(
            ["git", *args], cwd=self.repo_dir, check=True, capture_output=True,
            text=True,
        )

    def _commit_all(self, msg):
        self._git("add", ".")
        self._git("commit", "-m", msg)
        return subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, check=True,
            capture_output=True, text=True,
        ).stdout.strip()

    def test_task_with_spec_line_produces_spec_context_section(self):
        with open(self.spec_path, "w") as f:
            f.write("# Spec\n\n## Widget behavior\n\nWidgets must widget.\n")
        with open(self.plan_path, "w") as f:
            f.write(
                "# Plan\n\n**Goal:** Do it.\n\n"
                "### Task 1: Build the widget\n- [ ] Done\n\n"
                "**Files:**\n- Modify: `foo.txt`\n\n"
                "**Spec:** Widget behavior\n\n"
                "**Acceptance:** `true` passes\n\n**Tier:** standard\n\n"
                "**Depends on:** nothing\n"
            )
        with open(os.path.join(self.repo_dir, "foo.txt"), "w") as f:
            f.write("x\n")
        base = self._commit_all("initial")
        with open(os.path.join(self.repo_dir, "foo.txt"), "a") as f:
            f.write("y\n")

        task = self.forge_run.Task(number=1, title="Build the widget", tier="standard")
        run_dir = tempfile.mkdtemp(prefix="packet-for-out-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)

        path = self.forge_git._packet_for(
            task, self.plan_path, run_dir, base, self.repo_dir,
            spec_path=self.spec_path,
        )
        with open(path) as f:
            content = f.read()
        self.assertIn("## Spec context", content)
        self.assertIn("Widget behavior", content)
        self.assertIn("Widgets must widget.", content)

    def test_task_with_no_spec_line_omits_spec_context_section(self):
        with open(self.spec_path, "w") as f:
            f.write("# Spec\n\n## Widget behavior\n\nWidgets must widget.\n")
        with open(self.plan_path, "w") as f:
            f.write(
                "# Plan\n\n**Goal:** Do it.\n\n"
                "### Task 1: Build the widget\n- [ ] Done\n\n"
                "**Files:**\n- Modify: `foo.txt`\n\n"
                "**Acceptance:** `true` passes\n\n**Tier:** standard\n\n"
                "**Depends on:** nothing\n"
            )
        with open(os.path.join(self.repo_dir, "foo.txt"), "w") as f:
            f.write("x\n")
        base = self._commit_all("initial")
        with open(os.path.join(self.repo_dir, "foo.txt"), "a") as f:
            f.write("y\n")

        task = self.forge_run.Task(number=1, title="Build the widget", tier="standard")
        run_dir = tempfile.mkdtemp(prefix="packet-for-out-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)

        path = self.forge_git._packet_for(
            task, self.plan_path, run_dir, base, self.repo_dir,
            spec_path=self.spec_path,
        )
        with open(path) as f:
            content = f.read()
        self.assertNotIn("## Spec context", content)

    # --- Task 6: per-task packet labels sections across specs ---

    def _two_spec_repo(self, task_spec_line, header=True):
        for name, system, body in (("alpha", "alpha", "ALPHA-BODY"), ("beta", "beta", "BETA-BODY")):
            os.makedirs(os.path.join(self.repo_dir, "specs"), exist_ok=True)
            with open(os.path.join(self.repo_dir, "specs", name + ".md"), "w") as f:
                f.write("---\nsystem: {}\n---\n# T\n\n## Intro\n\n{}\n".format(system, body))
        head = "**Spec files:**\n- specs/alpha.md\n- specs/beta.md\n\n" if header else ""
        with open(self.plan_path, "w") as f:
            f.write(
                "# Plan\n\n**Goal:** Do it.\n" + head +
                "\n### Task 1: Build\n- [ ] Done\n\n"
                "**Files:**\n- Modify: `foo.txt`\n\n"
                + task_spec_line +
                "\n\n**Acceptance:** `true` passes\n\n**Tier:** standard\n\n"
                "**Depends on:** nothing\n"
            )
        with open(os.path.join(self.repo_dir, "foo.txt"), "w") as f:
            f.write("x\n")
        base = self._commit_all("initial")
        with open(os.path.join(self.repo_dir, "foo.txt"), "a") as f:
            f.write("y\n")
        return base

    def _packet(self, base, spec_path=None):
        task = self.forge_run.Task(number=1, title="Build", tier="standard")
        run_dir = tempfile.mkdtemp(prefix="packet-for-out-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        path = self.forge_git._packet_for(
            task, self.plan_path, run_dir, base, self.repo_dir, spec_path=spec_path)
        with open(path) as f:
            return f.read()

    def test_two_spec_plan_packet_labels_each_section_with_its_spec_id(self):
        base = self._two_spec_repo("**Spec:** [alpha] Intro, [beta] Intro")
        content = self._packet(base)
        self.assertIn("### [alpha] Intro", content)
        self.assertIn("### [beta] Intro", content)
        self.assertIn("ALPHA-BODY", content)
        self.assertIn("BETA-BODY", content)

    def test_one_spec_plan_packet_pastes_sections_unlabeled(self):
        base = self._two_spec_repo("**Spec:** Intro", header=False)
        os.remove(os.path.join(self.repo_dir, "specs", "beta.md"))
        content = self._packet(base, spec_path=os.path.join(self.repo_dir, "specs", "alpha.md"))
        self.assertIn("### Intro\n", content)
        self.assertNotIn("[alpha]", content)
        self.assertIn("ALPHA-BODY", content)

    def test_packet_diff_block_is_the_same_with_or_without_spec_context(self):
        base = self._two_spec_repo("**Spec:** [alpha] Intro")
        content = self._packet(base)
        diff = self.forge_git._git_diff(self.repo_dir, base)
        self.assertIn("```diff\n" + diff + "```\n", content)


# --- review-packet.py command line resolves the plan's spec set ---


class CliSpecContextTests(unittest.TestCase):
    def setUp(self):
        from _forge_support import forge_run  # noqa: F401  (loads sys.path setup)
        import forge_git as _forge_git

        self.forge_run = forge_run
        self.forge_git = _forge_git
        self.repo_dir = tempfile.mkdtemp(prefix="cli-spec-repo-")
        self.addCleanup(shutil.rmtree, self.repo_dir, ignore_errors=True)
        self._git("init")
        self._git("config", "user.email", "test@example.com")
        self._git("config", "user.name", "Test")
        self.plan_path = os.path.join(self.repo_dir, "plan.md")

    def _git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo_dir, check=True, capture_output=True,
            text=True,
        ).stdout

    def _write_specs(self):
        os.makedirs(os.path.join(self.repo_dir, "specs"), exist_ok=True)
        for name, body in (("alpha", "ALPHA-BODY"), ("beta", "BETA-BODY")):
            with open(os.path.join(self.repo_dir, "specs", name + ".md"), "w") as f:
                f.write("---\nsystem: {}\n---\n# T\n\n## Intro\n\n{}\n".format(name, body))

    def _repo(self, spec_line, header=""):
        with open(self.plan_path, "w") as f:
            f.write(
                "# Plan\n\n**Goal:** Do it.\n" + header +
                "\n### Task 1: Build\n- [ ] Done\n\n"
                "**Files:**\n- Modify: `foo.txt`\n\n"
                + (spec_line + "\n\n" if spec_line else "") +
                "**Acceptance:** `true` passes\n\n**Tier:** standard\n\n"
                "**Depends on:** nothing\n"
            )
        with open(os.path.join(self.repo_dir, "foo.txt"), "w") as f:
            f.write("x\n")
        self._git("add", ".")
        self._git("commit", "-m", "initial")
        base = self._git("rev-parse", "HEAD").strip()
        with open(os.path.join(self.repo_dir, "foo.txt"), "a") as f:
            f.write("y\n")
        return base

    def _cli(self, base, *extra):
        out_dir = tempfile.mkdtemp(prefix="cli-spec-out-")
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        result = run_script(
            [self.plan_path, "1", "--base", base, "--out", out_dir, *extra]
        )
        return result, out_dir

    def _packet(self, result, out_dir):
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(os.path.join(out_dir, "task-1-review.md")) as f:
            return f.read()

    @staticmethod
    def _context(packet):
        return packet[packet.index("## Spec context"):]

    TWO_HEADER = "**Spec files:**\n- specs/alpha.md\n- specs/beta.md\n"

    def test_two_spec_header_plan_pastes_labeled_sections(self):
        self._write_specs()
        base = self._repo("**Spec:** [alpha] Intro, [beta] Intro", self.TWO_HEADER)
        result, out_dir = self._cli(base)
        ctx = self._context(self._packet(result, out_dir))
        self.assertIn("### [alpha] Intro\n", ctx)
        self.assertIn("ALPHA-BODY", ctx)
        self.assertIn("### [beta] Intro\n", ctx)
        self.assertIn("BETA-BODY", ctx)

    def test_legacy_plan_with_spec_pastes_unlabeled_sections(self):
        self._write_specs()
        base = self._repo("**Spec:** Intro")
        spec = os.path.join(self.repo_dir, "specs", "alpha.md")
        result, out_dir = self._cli(base, "--spec", spec)
        ctx = self._context(self._packet(result, out_dir))
        self.assertIn("### Intro\n", ctx)
        self.assertNotIn("[alpha]", ctx)
        self.assertIn("ALPHA-BODY", ctx)

    def test_one_spec_header_plan_pastes_unlabeled_sections(self):
        self._write_specs()
        base = self._repo("**Spec:** Intro", "**Spec files:**\n- specs/alpha.md\n")
        result, out_dir = self._cli(base)
        ctx = self._context(self._packet(result, out_dir))
        self.assertIn("### Intro\n", ctx)
        self.assertNotIn("[alpha]", ctx)
        self.assertIn("ALPHA-BODY", ctx)

    def test_plan_with_no_spec_and_no_spec_line_has_no_spec_context(self):
        base = self._repo("")
        result, out_dir = self._cli(base)
        packet = self._packet(result, out_dir)
        self.assertNotIn("## Spec context", packet)
        with open(self.plan_path) as f:
            block = rp.extract_task_block(f.read(), 1)
        self.assertEqual(
            packet, rp.build_packet(block, base, rp.git_diff(self.repo_dir, base))
        )

    def test_spec_line_in_plan_with_no_spec_exits_naming_the_task(self):
        base = self._repo("**Spec:** Intro")
        result, _ = self._cli(base)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("task 1", result.stderr)
        self.assertIn("the plan has no spec", result.stderr)

    def test_spec_flag_with_header_plan_exits_naming_both(self):
        self._write_specs()
        base = self._repo("**Spec:** [alpha] Intro", self.TWO_HEADER)
        result, _ = self._cli(
            base, "--spec", os.path.join(self.repo_dir, "specs", "alpha.md")
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("**Spec files:**", result.stderr)
        self.assertIn("--spec", result.stderr)

    def test_cli_packet_equals_the_runners_packet(self):
        self._write_specs()
        base = self._repo("**Spec:** [alpha] Intro, [beta] Intro", self.TWO_HEADER)
        result, out_dir = self._cli(base)
        cli_packet = self._packet(result, out_dir)
        task = self.forge_run.Task(number=1, title="Build", tier="standard")
        run_dir = tempfile.mkdtemp(prefix="cli-spec-run-")
        self.addCleanup(shutil.rmtree, run_dir, ignore_errors=True)
        path = self.forge_git._packet_for(
            task, self.plan_path, run_dir, base, self.repo_dir
        )
        with open(path) as f:
            runner_packet = f.read()
        # The runner's packet opens with the discovery review-kind marker the
        # CLI never writes; everything after it must be identical.
        marker = "## Review kind\n\ndiscovery\n\n"
        self.assertTrue(runner_packet.startswith(marker))
        self.assertEqual(cli_packet, runner_packet[len(marker):])


# --- Widened files section (Scope widening, The packet) ---------------------

WIDENED_MD = (
    "## Widened files\n\n"
    "- \"src/lib/portal/broadcast.ts\"\n"
    "  reason: the shared type moved\n"
    "  serves: t1:f3\n"
)


class WidenedFilesSectionTests(unittest.TestCase):
    TASK = "### Task 1: First task\n- [ ] Done\n"

    def setUp(self):
        self.repo_dir = tempfile.mkdtemp(prefix="review-packet-widened-")
        self.addCleanup(shutil.rmtree, self.repo_dir, ignore_errors=True)
        for args in (["init"], ["config", "user.email", "t@example.com"],
                     ["config", "user.name", "Test"]):
            subprocess.run(["git", *args], cwd=self.repo_dir, check=True,
                           capture_output=True, text=True)
        self.plan_path = os.path.join(self.repo_dir, "plan.md")
        with open(self.plan_path, "w") as f:
            f.write(PLAN_TASK1)
        for args in (["add", "."], ["commit", "-m", "initial"]):
            subprocess.run(["git", *args], cwd=self.repo_dir, check=True,
                           capture_output=True, text=True)
        self.commit1 = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=self.repo_dir, check=True,
            capture_output=True, text=True).stdout.strip()

    def _widened_file(self, text=WIDENED_MD):
        path = os.path.join(self.repo_dir, "widened.md")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_build_packet_inserts_the_section_verbatim(self):
        packet = rp.build_packet(
            self.TASK, "HEAD", "", review_kind="discovery", widened=WIDENED_MD)
        self.assertIn(WIDENED_MD, packet)

    def test_build_packet_without_widened_has_no_section(self):
        packet = rp.build_packet(self.TASK, "HEAD", "", review_kind="discovery")
        self.assertNotIn("## Widened files", packet)

    def test_empty_widened_text_adds_no_section(self):
        packet = rp.build_packet(
            self.TASK, "HEAD", "", review_kind="discovery", widened="")
        self.assertNotIn("## Widened files", packet)

    def test_verification_packet_inserts_the_section_verbatim(self):
        packet = rp.build_verification_packet([], "", None, widened=WIDENED_MD)
        self.assertIn(WIDENED_MD, packet)
        self.assertNotIn(
            "## Widened files", rp.build_verification_packet([], "", None))

    def test_cli_widened_flag_inserts_the_files_section_verbatim(self):
        out = os.path.join(self.repo_dir, "out")
        result = run_script([
            self.plan_path, "1", "--base", self.commit1, "--out", out,
            "--widened", self._widened_file()])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            self.assertIn(WIDENED_MD, f.read())

    def test_cli_without_widened_flag_has_no_section(self):
        out = os.path.join(self.repo_dir, "out")
        result = run_script([
            self.plan_path, "1", "--base", self.commit1, "--out", out])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(result.stdout.strip()) as f:
            self.assertNotIn("## Widened files", f.read())

    def test_cli_unreadable_widened_file_exits_one_naming_it(self):
        result = run_script([
            self.plan_path, "1", "--base", self.commit1,
            "--widened", os.path.join(self.repo_dir, "missing.md")])
        self.assertEqual(result.returncode, 1)
        self.assertIn("missing.md", result.stderr)

    def test_final_packet_carries_the_section(self):
        import forge_git
        d = tempfile.mkdtemp(prefix="final-widened-")
        self.addCleanup(shutil.rmtree, d, ignore_errors=True)
        with open(forge_git._final_packet(
                ["spec.md"], "HEAD", "", d, widened=WIDENED_MD)) as f:
            self.assertIn(WIDENED_MD, f.read())
