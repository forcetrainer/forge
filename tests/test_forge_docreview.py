"""Tests for scripts/forge_docreview.py — spec review's reference table.

Loaded via importlib since scripts/ files are not a package (Global
Constraints: no shared module between scripts — forge_docreview itself
reuses forge_common, but the test loads it the same way the other
scripts/*.py suites do).
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent.parent / "scripts"
REPO_ROOT = SCRIPTS_DIR.parent
SCRIPT = str(SCRIPTS_DIR / "forge_docreview.py")

sys.path.insert(0, str(SCRIPTS_DIR))
import forge_docreview as d  # noqa: E402

# Built at runtime, never as one contiguous literal: `git grep -F` (which
# _resolve_symbol uses) searches this file's own tracked bytes, so a sentinel
# meant to resolve nowhere must not appear in them as a contiguous string —
# otherwise committing this test file makes it find itself.
NO_SUCH_SYMBOL = "totallyNonexistent" + "SymbolXyz123"


def _waiver_record(directory):
    """A record file with no dependencies and a waiver: the minimal valid
    dependency record, for tests whose subject is not the record."""
    path = os.path.join(directory, "record-waiver.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"dependencies": [], "waiver": "fixture reads no code"}, f)
    return path


def _empty_record():
    record = d.load_record(_waiver_record(tempfile.gettempdir()), str(REPO_ROOT))
    return record


def _tracked_files():
    result = subprocess.run(
        ["git", "ls-files"], cwd=REPO_ROOT, capture_output=True, text=True, check=True,
    )
    return [line for line in result.stdout.splitlines() if line]


class ExtractReferencesTests(unittest.TestCase):
    def test_slash_span_is_path(self):
        refs = d.extract_references("See `scripts/forge_common.py` for details.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")

    def test_span_ending_in_extension_present_in_repo_is_path(self):
        # forge_common.py is a real tracked file, so .py is a real extension
        # in the repo's extension set even without a slash in the span.
        refs = d.extract_references("Look at `forge_common.py` closely.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")

    # --- f2: a span with whitespace or a quote is never a path (final
    # review) -----------------------------------------------------------

    def test_span_with_whitespace_containing_slash_is_not_path(self):
        refs = d.extract_references('Prints `sh .forge/watch` at start.', str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "other")
        table = d.reference_table('Prints `sh .forge/watch` at start.', str(REPO_ROOT))
        self.assertEqual(table, [])

    def test_span_with_quote_containing_slash_is_not_path(self):
        refs = d.extract_references(
            'Exposes `source: {source: "local", path: "./"}` config.', str(REPO_ROOT)
        )
        self.assertEqual(refs[0].shape, "other")
        table = d.reference_table(
            'Exposes `source: {source: "local", path: "./"}` config.', str(REPO_ROOT)
        )
        self.assertEqual(table, [])

    def test_span_with_whitespace_slash_no_quote_is_not_path(self):
        refs = d.extract_references('Uses `gh issue create/close` for issues.', str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "other")
        table = d.reference_table('Uses `gh issue create/close` for issues.', str(REPO_ROOT))
        self.assertEqual(table, [])

    def test_span_ending_in_extension_absent_from_repo_is_not_path(self):
        refs = d.extract_references("A stray `thing.zzzzqqq` token.", str(REPO_ROOT))
        self.assertNotEqual(refs[0].shape, "path")

    def test_double_dash_flag_is_other_and_dropped(self):
        refs = d.extract_references("Pass `--autofix` to enable it.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "other")
        table = d.reference_table("Pass `--autofix` to enable it.", str(REPO_ROOT))
        self.assertEqual(table, [])

    def test_kebab_constraint_id_is_other_and_dropped(self):
        refs = d.extract_references("Constraint: `stdlib-only`.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "other")
        table = d.reference_table("Constraint: `stdlib-only`.", str(REPO_ROOT))
        self.assertEqual(table, [])

    def test_identifier_present_in_tracked_file_resolves_with_found_at(self):
        refs = d.extract_references("Call `extract_references` to get the list.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "symbol")
        self.assertTrue(refs[0].resolved)
        self.assertIsNotNone(refs[0].found_at)

    def test_identifier_absent_from_every_tracked_file_does_not_resolve(self):
        refs = d.extract_references(f"Call `{NO_SUCH_SYMBOL}` here.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "symbol")
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)

    def test_path_naming_existing_directory_resolves(self):
        refs = d.extract_references("See the `docs/forge/specs` directory.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")
        self.assertTrue(refs[0].resolved)

    def test_path_naming_nonexistent_file_does_not_resolve(self):
        refs = d.extract_references("See `scripts/does_not_exist_at_all.py`.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")
        self.assertFalse(refs[0].resolved)

    def test_duplicate_reference_yields_one_table_entry(self):
        text = "First mention of `scripts/forge_common.py`. Again: `scripts/forge_common.py`."
        table = d.reference_table(text, str(REPO_ROOT))
        self.assertEqual(len(table), 1)

    def test_backticked_span_inside_fenced_block_is_not_extracted(self):
        text = (
            "Prose before.\n\n"
            "```\n"
            "`scripts/forge_common.py`\n"
            "```\n\n"
            "Prose after.\n"
        )
        refs = d.extract_references(text, str(REPO_ROOT))
        self.assertEqual(refs, [])

    def test_extension_set_is_derived_not_hardcoded(self):
        # A real extension only present via a non-.py tracked file (if any)
        # still classifies as path — proof the set comes from git ls-files,
        # not a literal in the module. We check indirectly: every extension
        # among tracked files is honored.
        tracked = _tracked_files()
        exts = {f.rsplit(".", 1)[-1] for f in tracked if "." in f.rsplit("/", 1)[-1]}
        self.assertIn("py", exts)  # sanity: repo has .py files
        refs = d.extract_references("A span ending in `x.py`.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")


class ReworkFindingsTests(unittest.TestCase):
    # f1 — directory resolution must reflect git-tracked state, not raw
    # filesystem existence. An untracked directory must not resolve.
    def test_untracked_directory_does_not_resolve(self):
        untracked_dir = SCRIPTS_DIR / "__test_untracked_dir__"
        untracked_dir.mkdir(exist_ok=True)
        self.addCleanup(lambda: shutil.rmtree(untracked_dir, ignore_errors=True))
        refs = d.extract_references("See `scripts/__test_untracked_dir__` here.", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)

    # f2 — a bare punctuation span like `/` must not spuriously resolve to
    # the repo root once stripped down to the empty string.
    def test_bare_slash_span_does_not_resolve(self):
        refs = d.extract_references("Syntax example: `/`", str(REPO_ROOT))
        self.assertEqual(refs[0].shape, "path")
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)

    # f3 / g4 — a fatal git grep error (anything above exit 1) must raise
    # naming the cause, never collapse into a legal "unresolved" result.
    def test_git_grep_fatal_error_raises_naming_cause(self):
        real_run = subprocess.run

        def fake_run(argv, **kwargs):
            if argv[:2] == ["git", "grep"]:
                return subprocess.CompletedProcess(
                    argv, 128, "", "fatal: not a git repository"
                )
            return real_run(argv, **kwargs)

        with mock.patch.object(d.subprocess, "run", side_effect=fake_run):
            with self.assertRaises(RuntimeError) as ctx:
                d.extract_references("Call `someSymbolNameXyz` here.", str(REPO_ROOT))
        self.assertIn("128", str(ctx.exception))
        self.assertIn("not a git repository", str(ctx.exception))

    def test_git_grep_exit_1_is_legal_no_match(self):
        # Exit 1 (no match) must still be treated as a legal negative result,
        # not swept into the fatal-error path.
        refs = d.extract_references(f"Call `{NO_SUCH_SYMBOL}` here.", str(REPO_ROOT))
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)


# A real tracked file/symbol pair for the fixture's default
# ``dependencies_read`` entry — structural verification (Task 6) rejects a
# fabricated one, so a fixture meant to be schema-*valid* must name
# something real. ``REPO_ROOT`` is defined at forge_common.py's top, a
# stable, unlikely-to-move anchor.
_REAL_DEPENDENCY = {
    "symbol": "REPO_ROOT", "file": "scripts/forge_common.py",
    "behavior": "the repo root path",
}

# The default ``spec_sections`` most ValidateVerdictTests pass — a section
# whose name every fixture finding's ``"section": "sec"`` value is a
# (case-insensitive) unique prefix of. Tests exercising section-matching
# behavior itself pass their own list instead.
DEFAULT_SPEC_SECTIONS = ["sec"]


def _valid_verdict(**overrides):
    """A minimal schema-valid verdict for one unresolved ref ``a/b.py``.
    Overrides replace top-level keys wholesale. ``verdict`` defaults to
    whatever is self-consistent with the (possibly overridden) ``findings``
    list — ``pass`` when empty, ``findings`` when not — unless the caller
    overrides ``verdict`` explicitly (e.g. to test the envelope/findings
    consistency rule itself)."""
    base = {
        "references": [
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "not yet built"}
        ],
        "dependencies_read": [dict(_REAL_DEPENDENCY)],
        "dependencies_waiver": None,
        "replaced_system": {"applies": False, "guarantees": []},
        "findings": [],
    }
    base.update(overrides)
    if "verdict" not in overrides:
        findings = base.get("findings")
        base["verdict"] = "findings" if isinstance(findings, list) and findings else "pass"
    return base


class ValidateVerdictTests(unittest.TestCase):
    # --- verdict envelope (Task 7 rework: the envelope was a top-level
    # scalar, outside _REQUIRED_FIELDS_SCHEMA's reach into the three entry
    # arrays) ------------------------------------------------------------

    def test_missing_top_level_verdict_key_is_invalid(self):
        verdict = _valid_verdict()
        del verdict["verdict"]
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("verdict" in defect for defect in result.defects))

    def test_verdict_value_outside_enum_is_invalid(self):
        verdict = _valid_verdict(verdict="banana")
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("banana" in defect for defect in result.defects))

    def test_verdict_pass_with_findings_is_invalid(self):
        verdict = _valid_verdict(verdict="pass", findings=[{
            "id": "f1", "summary": "s", "kind": "sufficiency", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("pass" in defect and "findings" in defect for defect in result.defects))

    def test_verdict_findings_with_no_findings_is_invalid(self):
        verdict = _valid_verdict(verdict="findings", findings=[])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("findings" in defect for defect in result.defects))

    def test_missing_references_entry_for_unresolved_ref_is_invalid(self):
        verdict = _valid_verdict(references=[])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("a/b.py" in defect for defect in result.defects))

    def test_references_entry_naming_ref_outside_unresolved_set_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "e"},
            {"ref": "c/d.py", "disposition": "intended-new", "evidence": "e"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("c/d.py" in defect for defect in result.defects))

    def test_unknown_disposition_value_on_references_entry_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "bogus", "evidence": "e"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_empty_dependencies_read_with_no_waiver_is_invalid(self):
        verdict = _valid_verdict(dependencies_read=[], dependencies_waiver=None)
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_empty_dependencies_read_with_waiver_is_valid(self):
        verdict = _valid_verdict(dependencies_read=[], dependencies_waiver="nothing to read")
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertTrue(result.valid)

    def test_replaced_system_applies_false_with_guarantees_is_invalid(self):
        verdict = _valid_verdict(replaced_system={"applies": False, "guarantees": ["x"]})
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_replaced_system_applies_true_with_empty_guarantees_is_invalid(self):
        verdict = _valid_verdict(replaced_system={"applies": True, "guarantees": []})
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_missing_replaced_system_is_invalid(self):
        verdict = _valid_verdict()
        del verdict["replaced_system"]
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_present_without_applies_key_is_invalid(self):
        verdict = _valid_verdict(replaced_system={"guarantees": []})
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_applies_non_boolean_is_invalid(self):
        verdict = _valid_verdict(replaced_system={"applies": "yes", "guarantees": []})
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_string_is_invalid_not_raised(self):
        verdict = _valid_verdict(replaced_system="nope")
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_int_is_invalid_not_raised(self):
        verdict = _valid_verdict(replaced_system=7)
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_bool_is_invalid_not_raised(self):
        verdict = _valid_verdict(replaced_system=True)
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_empty_list_is_invalid_not_raised(self):
        verdict = _valid_verdict(replaced_system=[])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_replaced_system_none_is_still_invalid(self):
        verdict = _valid_verdict(replaced_system=None)
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("replaced_system" in defect for defect in result.defects))

    def test_finding_citation_int_is_invalid(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa", "citation": 42,
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "citation" in defect and "f1" in defect for defect in result.defects
        ))

    def test_finding_citation_bool_is_invalid(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa", "citation": True,
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "citation" in defect and "f1" in defect for defect in result.defects
        ))

    def test_finding_citation_null_is_still_legal(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa", "citation": None,
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertTrue(result.valid)

    def test_finding_citation_absent_is_still_legal(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertTrue(result.valid)

    def test_references_entry_missing_evidence_key_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("a/b.py" in defect for defect in result.defects))

    def test_references_entry_empty_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": ""},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("a/b.py" in defect for defect in result.defects))

    def test_references_entry_whitespace_only_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "   "},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("a/b.py" in defect for defect in result.defects))

    def test_references_entry_with_real_evidence_is_valid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "not yet built"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertTrue(result.valid)

    def test_whitespace_only_finding_field_is_invalid(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "   ", "kind": "sufficiency", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_dependencies_read_entry_with_blank_fields_is_invalid(self):
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": "", "file": "  ", "behavior": ""},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_dependencies_read_entry_entirely_empty_is_invalid(self):
        verdict = _valid_verdict(dependencies_read=[{}])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_defect_names_both_field_and_entry(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        matches = [
            defect for defect in result.defects
            if "evidence" in defect and "a/b.py" in defect
        ]
        self.assertTrue(matches)

    def test_new_required_field_in_declared_schema_needs_no_new_code(self):
        # Declaring a new required field in the schema alone must be enough
        # to enforce it — no validation code changes. Demonstrated by
        # patching the declared schema to add a field the fixture verdict
        # doesn't supply, and observing it gets caught with zero code
        # changes to validate_verdict.
        verdict = _valid_verdict()
        patched_schema = dict(d._REQUIRED_FIELDS_SCHEMA)
        patched_schema["references"] = dict(patched_schema["references"])
        patched_schema["references"]["fields"] = (
            patched_schema["references"]["fields"] + ("reviewed_by",)
        )
        with mock.patch.object(d, "_REQUIRED_FIELDS_SCHEMA", patched_schema):
            result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("reviewed_by" in defect for defect in result.defects))

    def test_zero_width_space_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "​"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_byte_order_mark_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "﻿"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_word_joiner_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "⁠"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_nul_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "\x00"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_other_control_character_evidence_is_invalid(self):
        verdict = _valid_verdict(references=[
            {"ref": "a/b.py", "disposition": "intended-new", "evidence": "\x01"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_evidence_with_embedded_newline_and_tab_is_still_valid(self):
        verdict = _valid_verdict(references=[
            {
                "ref": "a/b.py", "disposition": "intended-new",
                "evidence": "line one\n\tline two",
            },
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertTrue(result.valid)

    def test_non_list_references_is_invalid_not_raised(self):
        verdict = _valid_verdict(references="nope")
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("references" in defect for defect in result.defects))

    def test_dict_where_references_list_belongs_is_invalid_not_raised(self):
        verdict = _valid_verdict(references={"ref": "x"})
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("references" in defect for defect in result.defects))

    def test_non_dict_element_in_references_is_invalid_not_raised(self):
        verdict = _valid_verdict(references=["not-a-dict"])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("references[0]" in defect for defect in result.defects))

    def test_null_element_in_references_is_invalid_not_raised(self):
        verdict = _valid_verdict(references=[None])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any("references[0]" in defect for defect in result.defects))

    def test_malformed_entry_reports_alongside_other_defects(self):
        verdict = _valid_verdict(
            references=[None],
            dependencies_read=[],
            dependencies_waiver=None,
            replaced_system={"applies": True, "guarantees": []},
        )
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        # the malformed references[0] entry, the still-unresolved a/b.py
        # (references[0] wasn't a usable entry so it can't cover it),
        # empty dependencies_read with no waiver, and replaced_system: at
        # least 4 independent defects reported, not just a crash on the first.
        self.assertGreaterEqual(len(result.defects), 4)

    def test_finding_missing_proposed_amendment_is_invalid(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "sufficiency", "section": "sec",
            "evidence": "e",
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_unknown_finding_kind_is_invalid(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "bogus", "section": "sec",
            "evidence": "e", "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)

    def test_every_defect_in_one_verdict_reported_in_single_pass(self):
        verdict = _valid_verdict(
            references=[],
            dependencies_read=[],
            dependencies_waiver=None,
            replaced_system={"applies": True, "guarantees": []},
            findings=[{
                "id": "f1", "summary": "s", "kind": "bogus", "section": "sec",
                "evidence": "e",
            }],
        )
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        # missing references + empty deps/no waiver + replaced_system + kind +
        # missing proposed_amendment: at least 5 independent defects, not just one.
        self.assertGreaterEqual(len(result.defects), 5)


class ValidateCitationTests(unittest.TestCase):
    def test_citation_resolving_to_real_file_and_line_is_true(self):
        self.assertTrue(d.validate_citation("scripts/forge_common.py:1", str(REPO_ROOT)))

    def test_citation_naming_missing_file_is_false(self):
        self.assertFalse(
            d.validate_citation("scripts/does_not_exist_at_all.py:1", str(REPO_ROOT))
        )

    def test_citation_naming_line_past_end_of_file_is_false(self):
        self.assertFalse(
            d.validate_citation("scripts/forge_common.py:99999999", str(REPO_ROOT))
        )


class DisposeTests(unittest.TestCase):
    def test_groundedness_with_valid_citation_disposes_to_amend(self):
        findings = [{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "citation": "scripts/forge_common.py:1",
            "proposed_amendment": "pa",
        }]
        disp = d.dispose(findings, str(REPO_ROOT))
        self.assertEqual(len(disp.amend), 1)
        self.assertEqual(disp.amend[0]["id"], "f1")
        self.assertEqual(disp.surface, [])

    def test_groundedness_with_missing_file_citation_downgrades_and_surfaces(self):
        findings = [{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "citation": "scripts/does_not_exist_at_all.py:1",
            "proposed_amendment": "pa",
        }]
        disp = d.dispose(findings, str(REPO_ROOT))
        self.assertEqual(disp.amend, [])
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.surface[0]["kind"], "sufficiency")

    def test_groundedness_with_line_past_end_of_file_downgrades_and_surfaces(self):
        findings = [{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "citation": "scripts/forge_common.py:99999999",
            "proposed_amendment": "pa",
        }]
        disp = d.dispose(findings, str(REPO_ROOT))
        self.assertEqual(disp.amend, [])
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.surface[0]["kind"], "sufficiency")

    def test_groundedness_with_null_citation_downgrades_and_surfaces(self):
        findings = [{
            "id": "f1", "summary": "s", "kind": "groundedness", "section": "sec",
            "evidence": "e", "citation": None,
            "proposed_amendment": "pa",
        }]
        disp = d.dispose(findings, str(REPO_ROOT))
        self.assertEqual(disp.amend, [])
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.surface[0]["kind"], "sufficiency")

    def test_sufficiency_finding_surfaces_and_is_never_auto_amended(self):
        findings = [{
            "id": "f1", "summary": "s", "kind": "sufficiency", "section": "sec",
            "evidence": "e", "citation": None, "stake": "contract",
            "proposed_amendment": "pa",
        }]
        disp = d.dispose(findings, str(REPO_ROOT))
        self.assertEqual(disp.amend, [])
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.surface[0]["kind"], "sufficiency")

    def test_contradiction_finding_surfaces_and_is_never_auto_amended(self):
        findings = [{
            "id": "f1", "summary": "s", "kind": "contradiction", "section": "sec",
            "evidence": "e", "citation": None, "proposed_amendment": "pa",
        }]
        disp = d.dispose(findings, str(REPO_ROOT))
        self.assertEqual(disp.amend, [])
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.surface[0]["kind"], "contradiction")


# --- packet build and CLI (Task 3) ------------------------------------------

# Built with NO_SUCH_SYMBOL (never a contiguous literal — see that constant's
# comment) so this fixture's unresolved symbol reference stays unresolved
# even once this test file's own bytes are searched by `git grep -F`.
# A valid living spec when written as ``spec.md``: the CLI lints the reviewed
# spec before building its packet (#142).
SPEC_FIXTURE = (
    "---\nsystem: spec\n---\n\n"
    "# Fixture spec\n"
    "\n"
    "### Alpha section\n"
    "\n"
    "Alpha references `scripts/forge_common.py` and calls "
    "`" + NO_SUCH_SYMBOL + "`.\n"
    "\n"
    "### Beta section\n"
    "\n"
    "Beta references `scripts/does_not_exist_at_all.py`.\n"
)


class BuildPacketTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="forge-docreview-packet-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.spec_path = os.path.join(self.tmp, "spec.md")
        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write(SPEC_FIXTURE)

    def test_packet_always_contains_every_section_of_the_spec(self):
        # The whole spec always travels, on a scoped re-review too (spec:
        # Spec review): a scope narrows where the reviewer looks, never what
        # the packet carries.
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("Alpha references", packet)
        self.assertIn("Beta references", packet)

    def test_build_packet_takes_no_sections_parameter(self):
        with self.assertRaises(TypeError):
            d.build_packet(
                self.spec_path, str(REPO_ROOT), _empty_record(), sections=["Alpha section"])

    def test_packet_references_anti_patterns_doc_by_path_without_inlining(self):
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("skills/brainstorming/design-anti-patterns.md", packet)
        self.assertNotIn("Gate:", packet)
        self.assertNotIn("Trigger:", packet)
        self.assertNotIn("Instead:", packet)

    def test_packet_lists_every_unresolved_reference(self):
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn(NO_SUCH_SYMBOL, packet)
        self.assertIn("scripts/does_not_exist_at_all.py", packet)

    def test_packet_states_required_verdict_fields(self):
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("disposition", packet)
        self.assertIn("evidence", packet)
        self.assertIn("intended-new", packet)
        self.assertIn("unverifiable", packet)
        self.assertIn("replaced_system", packet)
        self.assertIn("dependencies_read", packet)

    def test_packet_states_how_dependencies_read_is_verified(self):
        # `file` is a tracked path, optionally with `:N` or `:N-M`, and
        # `symbol` must appear literally in it.
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("`scripts/x.py:88-120`", packet)
        self.assertIn("appears literally in that file", packet)

    def test_packet_lists_every_section_name_as_a_quoted_string(self):
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        listed = packet.split("# Section names\n", 1)[1].split("\n# ", 1)[0]
        for name in ("Alpha section", "Beta section"):
            self.assertIn('- "{}"'.format(name), listed)

    def test_packet_states_section_is_one_listed_name_copied_verbatim(self):
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("`findings[].section` is exactly one name from Section names", packet)
        self.assertIn("two findings", packet)

    def test_packet_states_references_are_exactly_the_listed_set(self):
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("exactly one `references` entry for each reference below, and no others", packet)

    def test_packet_states_the_top_level_verdict_envelope(self):
        # A fresh reviewer's entire prompt is this packet — a field the
        # packet doesn't name is a field the reviewer has no way to know to
        # emit (Task 7 rework: the envelope itself, `verdict`, was such a
        # field). Distinctive substrings unique to the envelope statement,
        # not phrases (like the bare word "verdict") that already appear
        # elsewhere in the packet for other reasons — see
        # test_packet_envelope_statement_check_catches_its_own_removal for
        # proof this actually discriminates.
        packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        self.assertIn("written to a file", packet)
        self.assertIn('"verdict"', packet)
        self.assertIn("pass", packet)
        self.assertIn("carries at least one", packet)

    def test_packet_envelope_statement_check_catches_its_own_removal(self):
        # Proves the check above actually discriminates: with the envelope
        # line stripped out of the rendered required-fields text (the rest
        # of the packet, including its "Required verdict fields" heading,
        # left intact), the same assertions must fail.
        lines = d._required_verdict_fields_text().splitlines()
        stripped = "\n".join(l for l in lines if "written to a file" not in l) + "\n"
        with mock.patch.object(d, "_required_verdict_fields_text", return_value=stripped):
            packet = d.build_packet(self.spec_path, str(REPO_ROOT), _empty_record())
        with self.assertRaises(AssertionError):
            self.assertIn("written to a file", packet)

    def test_no_scoped_packet_helper_remains_in_the_module(self):
        # Scoped review is deleted rather than merely unreachable — the
        # helper itself must not exist (Task 7 acceptance).
        self.assertFalse(hasattr(d, "_scoped_reference_table"))


class DocreviewCliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="forge-docreview-cli-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.spec_path = os.path.join(self.tmp, "spec.md")
        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write(SPEC_FIXTURE)

    def run_cli(self, args, record=True):
        if record and "--spec" in args and "--record" not in args:
            args = args + ["--record", _waiver_record(self.tmp)]
        return subprocess.run(
            [sys.executable, SCRIPT] + args,
            capture_output=True, text=True,
        )

    def test_cli_without_verdict_emits_packet_and_exits_zero(self):
        result = self.run_cli(["--spec", self.spec_path])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Alpha references", result.stdout)

    def test_cli_with_valid_verdict_writes_decision_file_and_exits_zero(self):
        verdict = {
            "verdict": "pass",
            "references": [
                {
                    "ref": NO_SUCH_SYMBOL, "disposition": "unverifiable",
                    "evidence": "checked, not found",
                },
                {
                    "ref": "scripts/does_not_exist_at_all.py",
                    "disposition": "intended-new", "evidence": "not yet built",
                },
            ],
            "dependencies_read": [],
            "dependencies_waiver": "nothing relevant read",
            "replaced_system": {"applies": False, "guarantees": []},
            "findings": [],
        }
        verdict_path = os.path.join(self.tmp, "verdict.json")
        with open(verdict_path, "w", encoding="utf-8") as f:
            json.dump(verdict, f)
        out_path = os.path.join(self.tmp, "decision.json")
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT), "--out", out_path,
        ])
        self.assertEqual(result.returncode, 0, result.stderr)
        with open(out_path, "r", encoding="utf-8") as f:
            decision = json.load(f)
        self.assertTrue(decision["valid"])
        self.assertEqual(decision["defects"], [])
        self.assertIn("amend", decision)
        self.assertIn("surface", decision)

    def test_cli_with_invalid_verdict_exits_nonzero_and_names_defect(self):
        verdict = {
            "references": [],
            "dependencies_read": [],
            "dependencies_waiver": "nothing relevant read",
            "replaced_system": {"applies": False, "guarantees": []},
            "findings": [],
        }
        verdict_path = os.path.join(self.tmp, "verdict_bad.json")
        with open(verdict_path, "w", encoding="utf-8") as f:
            json.dump(verdict, f)
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(NO_SUCH_SYMBOL, result.stderr)

    def test_cli_with_missing_spec_exits_nonzero_naming_path(self):
        missing_path = os.path.join(self.tmp, "does-not-exist.md")
        result = self.run_cli(["--spec", missing_path])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(missing_path, result.stderr)

    def test_cli_rejects_section_as_an_unknown_argument(self):
        # Scoped review is deleted, not merely undocumented — argparse must
        # reject --section outright (Task 7 acceptance).
        result = self.run_cli(["--spec", self.spec_path, "--section", "Alpha section"])
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("--section", result.stderr)

    # --- t3-1: a structurally non-object verdict must name the cause and
    # exit non-zero, never crash with an uncaught traceback (parsers-fail-
    # loud is enforced at this CLI boundary since validate_verdict itself
    # deliberately never raises).

    def _verdict_path(self, value):
        path = os.path.join(self.tmp, "verdict_shape.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(value, f)
        return path

    def test_cli_with_list_verdict_exits_nonzero_naming_cause(self):
        verdict_path = self._verdict_path([])
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(verdict_path, result.stderr)

    def test_cli_with_string_verdict_exits_nonzero_naming_cause(self):
        verdict_path = self._verdict_path("a string")
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(verdict_path, result.stderr)

    def test_cli_with_null_verdict_exits_nonzero_naming_cause(self):
        verdict_path = self._verdict_path(None)
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(verdict_path, result.stderr)

    def test_cli_with_number_verdict_exits_nonzero_naming_cause(self):
        verdict_path = self._verdict_path(42)
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(verdict_path, result.stderr)

    def test_cli_with_boolean_verdict_exits_nonzero_naming_cause(self):
        verdict_path = self._verdict_path(True)
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(verdict_path, result.stderr)

    # --- t3-2: an unwritable --out must name the cause and exit non-zero on
    # both the packet-emit path (no --verdict) and the decision-write path
    # (with --verdict), never crash with an uncaught traceback.

    def test_cli_packet_emit_with_unwritable_out_exits_nonzero_naming_cause(self):
        bad_out = os.path.join(self.tmp, "no-such-dir", "o.txt")
        result = self.run_cli(["--spec", self.spec_path, "--out", bad_out])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(bad_out, result.stderr)

    def test_cli_decision_write_with_unwritable_out_exits_nonzero_naming_cause(self):
        verdict = {
            "verdict": "pass",
            "references": [
                {
                    "ref": NO_SUCH_SYMBOL, "disposition": "unverifiable",
                    "evidence": "checked, not found",
                },
                {
                    "ref": "scripts/does_not_exist_at_all.py",
                    "disposition": "intended-new", "evidence": "not yet built",
                },
            ],
            "dependencies_read": [],
            "dependencies_waiver": "nothing relevant read",
            "replaced_system": {"applies": False, "guarantees": []},
            "findings": [],
        }
        verdict_path = os.path.join(self.tmp, "verdict_valid.json")
        with open(verdict_path, "w", encoding="utf-8") as f:
            json.dump(verdict, f)
        bad_out = os.path.join(self.tmp, "no-such-dir", "decision.json")
        result = self.run_cli([
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT), "--out", bad_out,
        ])
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Traceback", result.stderr)
        self.assertIn(bad_out, result.stderr)


class CliValidityOrderingTests(unittest.TestCase):
    """main()'s --verdict path must check validity BEFORE disposing:
    dispose is only meaningful for a verdict that already passed
    validate_verdict, and a defect found there must be reported without
    ever reaching dispose (which assumes a validated shape and can itself
    raise on a field validate_verdict already flagged, e.g. a non-string
    citation)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="forge-docreview-order-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.spec_path = os.path.join(self.tmp, "spec.md")
        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write(SPEC_FIXTURE)

    def _write_verdict(self, verdict):
        path = os.path.join(self.tmp, "verdict.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(verdict, f)
        return path

    def _invalid_verdict_path(self):
        # A non-string citation: validate_verdict flags it as a defect
        # (fixed upstream in cdb910e), but dispose()/validate_citation
        # crashes on it (`"in"` on an int) if ever reached — the exact
        # shape the ordering bug let through.
        return self._write_verdict({
            "verdict": "findings",
            "references": [
                {
                    "ref": NO_SUCH_SYMBOL, "disposition": "unverifiable",
                    "evidence": "checked, not found",
                },
                {
                    "ref": "scripts/does_not_exist_at_all.py",
                    "disposition": "intended-new", "evidence": "not yet built",
                },
            ],
            "dependencies_read": [],
            "dependencies_waiver": "nothing relevant read",
            "replaced_system": {"applies": False, "guarantees": []},
            "findings": [{
                "id": "f1", "summary": "s", "kind": "groundedness",
                "section": "Alpha section", "evidence": "e", "citation": 42,
                "proposed_amendment": "pa",
            }],
        })

    def _valid_verdict_path(self):
        return self._write_verdict({
            "verdict": "findings",
            "references": [
                {
                    "ref": NO_SUCH_SYMBOL, "disposition": "unverifiable",
                    "evidence": "checked, not found",
                },
                {
                    "ref": "scripts/does_not_exist_at_all.py",
                    "disposition": "intended-new", "evidence": "not yet built",
                },
            ],
            "dependencies_read": [],
            "dependencies_waiver": "nothing relevant read",
            "replaced_system": {"applies": False, "guarantees": []},
            "findings": [{
                "id": "f1", "summary": "s", "kind": "groundedness",
                "section": "Alpha section", "evidence": "e",
                "citation": "scripts/forge_common.py:1",
                "proposed_amendment": "pa",
            }],
        })

    def _run_main(self, verdict_path, out_path=None):
        argv = [
            "--spec", self.spec_path, "--verdict", verdict_path,
            "--repo-root", str(REPO_ROOT),
            "--record", _waiver_record(self.tmp),
        ]
        if out_path:
            argv += ["--out", out_path]
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = d.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_invalid_verdict_does_not_reach_dispose(self):
        verdict_path = self._invalid_verdict_path()
        with mock.patch.object(d, "dispose") as mock_dispose:
            code, _stdout, stderr = self._run_main(verdict_path)
        mock_dispose.assert_not_called()
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", stderr)
        self.assertIn("citation", stderr)

    def test_invalid_verdict_exits_nonzero_names_defects_no_traceback(self):
        verdict_path = self._invalid_verdict_path()
        code, _stdout, stderr = self._run_main(verdict_path)
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", stderr)
        self.assertIn("citation", stderr)

    def test_invalid_verdict_decision_has_no_amend_or_surface(self):
        # Nothing was disposed, so inventing empty amend/surface lists would
        # state something false — they're absent, not empty.
        verdict_path = self._invalid_verdict_path()
        out_path = os.path.join(self.tmp, "decision.json")
        self._run_main(verdict_path, out_path=out_path)
        with open(out_path, "r", encoding="utf-8") as f:
            decision = json.load(f)
        self.assertFalse(decision["valid"])
        self.assertTrue(decision["defects"])
        self.assertNotIn("amend", decision)
        self.assertNotIn("surface", decision)

    def test_valid_verdict_still_disposes_and_writes_full_decision(self):
        verdict_path = self._valid_verdict_path()
        with mock.patch.object(
            d, "dispose", wraps=d.dispose
        ) as wrapped_dispose:
            out_path = os.path.join(self.tmp, "decision.json")
            code, _stdout, stderr = self._run_main(verdict_path, out_path=out_path)
        wrapped_dispose.assert_called_once()
        self.assertEqual(code, 0, stderr)
        with open(out_path, "r", encoding="utf-8") as f:
            decision = json.load(f)
        self.assertTrue(decision["valid"])
        self.assertEqual(decision["defects"], [])
        self.assertEqual(len(decision["amend"]), 1)
        self.assertEqual(decision["surface"], [])


# --- Task 6: structural verification of claims + classification precision ---


class TempGitRepoMixin:
    """A throwaway git repo with a controlled tracked-file set, so
    classification-precision tests aren't hostage to what this repo's own
    file layout happens to be. Tests pass ``self.repo`` as the resolver's
    ``repo_root`` (issue #125: the target repo is an explicit argument, no
    module-level root to patch)."""

    def _init_repo(self):
        self.repo = tempfile.mkdtemp(prefix="forge-docreview-repo-")
        self.addCleanup(shutil.rmtree, self.repo, ignore_errors=True)
        for args in (
            ("init", "-q"),
            ("config", "user.email", "t@example.com"),
            ("config", "user.name", "Test"),
        ):
            subprocess.run(["git", *args], cwd=self.repo, check=True,
                            capture_output=True, text=True)

    def _track(self, relpath, content="x\n"):
        full = os.path.join(self.repo, relpath)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)
        subprocess.run(["git", "add", relpath], cwd=self.repo, check=True,
                        capture_output=True, text=True)


class DependenciesReadStructuralTests(unittest.TestCase):
    """t24-t28: dependencies_read[].file/.symbol carry a claim about the
    repository and are verified, not merely non-blank."""

    def test_file_naming_nonexistent_file_is_a_defect(self):
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": "REPO_ROOT", "file": "scripts/does_not_exist_at_all.py",
             "behavior": "x"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "does_not_exist_at_all.py" in defect and "not a tracked file" in defect
            for defect in result.defects
        ))

    def test_file_naming_untracked_file_is_a_defect(self):
        untracked = SCRIPTS_DIR / "__task6_untracked_dep_test__.py"
        untracked.write_text("REPO_ROOT = 1\n")
        self.addCleanup(untracked.unlink)
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": "REPO_ROOT", "file": "scripts/__task6_untracked_dep_test__.py",
             "behavior": "x"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "__task6_untracked_dep_test__.py" in defect and "not a tracked file" in defect
            for defect in result.defects
        ))

    def test_symbol_absent_from_named_file_is_a_defect(self):
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": NO_SUCH_SYMBOL, "file": "scripts/forge_common.py", "behavior": "x"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any(
            NO_SUCH_SYMBOL in defect and "scripts/forge_common.py" in defect
            for defect in result.defects
        ))

    def test_symbol_present_in_named_file_is_valid(self):
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": "REPO_ROOT", "file": "scripts/forge_common.py", "behavior": "x"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertTrue(result.valid, result.defects)

    def _deps_result(self, file_val, symbol="REPO_ROOT"):
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": symbol, "file": file_val, "behavior": "x"},
        ])
        return d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])

    def test_file_with_a_line_suffix_is_valid(self):
        result = self._deps_result("scripts/forge_common.py:12")
        self.assertTrue(result.valid, result.defects)

    def test_file_with_a_line_range_suffix_is_valid(self):
        result = self._deps_result("scripts/forge_common.py:12-40")
        self.assertTrue(result.valid, result.defects)

    def test_line_suffix_on_an_untracked_path_is_a_defect(self):
        result = self._deps_result("scripts/does_not_exist_at_all.py:12")
        self.assertFalse(result.valid)
        self.assertTrue(any("not a tracked file" in x for x in result.defects))

    def test_malformed_line_suffix_is_a_defect_naming_the_value(self):
        for bad in ("scripts/forge_common.py:", "scripts/forge_common.py:abc",
                    "scripts/forge_common.py:12-", "scripts/forge_common.py:-4",
                    "scripts/forge_common.py:12:3"):
            result = self._deps_result(bad)
            self.assertFalse(result.valid, bad)
            self.assertTrue(any(repr(bad) in x for x in result.defects), (bad, result.defects))

    def test_symbol_is_still_checked_against_the_file_behind_a_line_suffix(self):
        result = self._deps_result("scripts/forge_common.py:12", symbol=NO_SUCH_SYMBOL)
        self.assertFalse(result.valid)
        self.assertTrue(any(NO_SUCH_SYMBOL in x for x in result.defects))

    # --- f3a: word-boundary symbol matching (final review) ------------------

    def test_symbol_matching_only_as_substring_of_a_longer_identifier_is_rejected(self):
        # scripts/forge_common.py defines REPO_ROOT but never a standalone
        # `REPO` — a fixed-string-without-boundaries search would satisfy
        # this claim on the substring; word-boundary matching must not.
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": "REPO", "file": "scripts/forge_common.py", "behavior": "x"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "REPO" in defect and "scripts/forge_common.py" in defect
            for defect in result.defects
        ))

    def test_symbol_matching_the_whole_identifier_still_resolves(self):
        # The companion case: over-tightening word-boundary matching so a
        # legitimate whole-symbol claim is wrongly rejected would be the
        # worse defect. REPO_ROOT is the whole identifier, not a substring.
        found, found_at = d._resolve_symbol("REPO_ROOT", str(REPO_ROOT), pathspec="scripts/forge_common.py")
        self.assertTrue(found)
        self.assertIsNotNone(found_at)

    def test_wholly_fabricated_file_and_symbol_pair_is_rejected(self):
        # The motivating case (spec: Spec review) — a reviewer claiming to
        # have read a function that was never opened, in a file that was
        # never opened either.
        verdict = _valid_verdict(dependencies_read=[
            {"symbol": "reticulate_splines", "file": "scripts/does_not_exist.py",
             "behavior": "x"},
        ])
        result = d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, [])
        self.assertFalse(result.valid)


class FindingsSectionStructuralTests(unittest.TestCase):
    """t29-t33: findings[].section must name a real section of the spec
    under review, matched case-insensitively on a unique prefix (consistent
    with extract-brief.find_spec_sections)."""

    def test_section_naming_nonexistent_heading_is_a_defect(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "sufficiency",
            "section": "Nonexistent Section Xyz", "evidence": "e",
            "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(
            verdict, ["a/b.py"], str(REPO_ROOT), ["Spec review", "Plan documents"], []
        )
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "Nonexistent Section Xyz" in defect for defect in result.defects
        ))

    def test_section_naming_real_heading_is_valid(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "sufficiency",
            "section": "Spec review", "evidence": "e",
            "stake": "harm", "demonstration": "d", "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(
            verdict, ["a/b.py"], str(REPO_ROOT), ["Spec review", "Plan documents"], []
        )
        self.assertTrue(result.valid, result.defects)

    def test_section_matching_is_case_insensitive_unique_prefix(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "sufficiency",
            "section": "spec rev", "evidence": "e",
            "stake": "harm", "demonstration": "d", "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(
            verdict, ["a/b.py"], str(REPO_ROOT), ["Spec review", "Plan documents"], []
        )
        self.assertTrue(result.valid, result.defects)

    def test_ambiguous_section_prefix_is_a_defect_never_a_silent_pick(self):
        verdict = _valid_verdict(findings=[{
            "id": "f1", "summary": "s", "kind": "sufficiency",
            "section": "Structural", "evidence": "e",
            "proposed_amendment": "pa",
        }])
        result = d.validate_verdict(
            verdict, ["a/b.py"], str(REPO_ROOT),
            ["Structural verification", "Structural notes"], [],
        )
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "ambiguous" in defect and "Structural" in defect
            for defect in result.defects
        ))

    def test_omitting_spec_sections_is_a_typeerror_never_silently_skipped(self):
        verdict = _valid_verdict()
        with self.assertRaises(TypeError):
            d.validate_verdict(verdict, ["a/b.py"], str(REPO_ROOT))


# ``1.`` / ``1.2`` numbering deliberately left on the *query* side of some
# cases below, and never stripped from it — `find_spec_sections` only strips
# numbering from the candidate heading, and `_resolve_section` must match
# that exactly (rework: f1).
SECTION_PARITY_SPEC = (
    "# Root\n\n"
    "## 1. Spec review\n\n"
    "content a\n\n"
    "## 1.2 Spec review extended\n\n"
    "content b\n\n"
    "## Plan documents\n\n"
    "content c\n"
)


class SectionMatcherParityTests(unittest.TestCase):
    """``_resolve_section`` is documented as matching
    ``extract-brief.find_spec_sections``'s predicate exactly. Run the same
    query against both on the same spec and assert they agree — a direct
    call isn't used (see ``_resolve_section``'s docstring for why: different
    inputs, and fail-fast-raise vs collect-every-defect control flow), so
    this test is the tripwire against the two silently drifting apart."""

    @classmethod
    def setUpClass(cls):
        cls.spec_lines = SECTION_PARITY_SPEC.splitlines(keepends=True)
        cls.spec_sections = d._all_spec_section_names(cls.spec_lines)

    def _find_spec_sections_outcome(self, name):
        """('ok', raw_text) / ('ambiguous', None) / ('not_found', None) —
        never distinguished by parsing the exception's message text."""
        try:
            sections = d.forge_common.eb.find_spec_sections(self.spec_lines, [name])
        except RuntimeError as e:
            if "ambiguous" in str(e):
                return "ambiguous", None
            return "not_found", None
        raw_text, _content = sections[0]
        return "ok", raw_text

    def _resolve_section_outcome(self, name):
        matches = d._resolve_section(name, self.spec_sections)
        if not matches:
            return "not_found", None
        if len(matches) > 1:
            return "ambiguous", None
        return "ok", matches[0]

    def _assert_agree(self, name):
        expected = self._find_spec_sections_outcome(name)
        actual = self._resolve_section_outcome(name)
        self.assertEqual(
            actual, expected,
            "find_spec_sections and _resolve_section disagree on {!r}: "
            "find_spec_sections={!r} _resolve_section={!r}".format(
                name, expected, actual
            ),
        )

    def test_numbered_query_agrees(self):
        # f1's repro: the query itself is numbered like a heading, but
        # numbering is never stripped from the query side — both must
        # report not_found, not a partial/loose match.
        self._assert_agree("1. Spec review")

    def test_ambiguous_prefix_agrees(self):
        self._assert_agree("Spec review")

    def test_exact_match_that_is_also_a_prefix_of_a_longer_heading_agrees(self):
        # "Spec review" exactly equals one heading's stripped text and is
        # also a strict prefix of another's — both must call this
        # ambiguous, never resolve it to the exact match.
        self._assert_agree("Spec review")

    def test_case_differing_name_agrees(self):
        self._assert_agree("SPEC REVIEW EXTENDED")

    def test_unique_exact_match_agrees(self):
        self._assert_agree("Plan documents")

    def test_no_match_agrees(self):
        self._assert_agree("Nonexistent Section Xyz")


class StructuralAndRequiredFieldDefectsTogetherTests(unittest.TestCase):
    def test_structural_and_required_field_defects_reported_in_one_pass(self):
        verdict = _valid_verdict(
            references=[],
            dependencies_read=[
                {"symbol": "reticulate_splines", "file": "scripts/does_not_exist.py",
                 "behavior": "x"},
            ],
            findings=[{
                "id": "f1", "summary": "s", "kind": "sufficiency",
                "section": "Nonexistent Section Xyz", "evidence": "e",
                "proposed_amendment": "pa",
            }],
        )
        result = d.validate_verdict(
            verdict, ["a/b.py"], str(REPO_ROOT), ["Spec review", "Plan documents"], []
        )
        self.assertFalse(result.valid)
        # missing references entry (required-field-ish coverage check) + the
        # fabricated dependency + the nonexistent section: at least 3
        # independent defects surfaced together, not just the first found.
        self.assertGreaterEqual(len(result.defects), 3)

    def test_free_prose_fields_remain_blankness_only_not_verified(self):
        # evidence (x2), behavior, summary, proposed_amendment: none of
        # these are claims a structural check can verify — an arbitrary,
        # unverifiable-but-non-blank string must still pass.
        verdict = _valid_verdict(
            references=[{
                "ref": "a/b.py", "disposition": "intended-new",
                "evidence": "an opinion nobody could verify mechanically",
            }],
            dependencies_read=[{
                "symbol": "REPO_ROOT", "file": "scripts/forge_common.py",
                "behavior": "an unverifiable description of behavior",
            }],
            findings=[{
                "id": "f1", "summary": "an unverifiable summary",
                "kind": "sufficiency", "section": "Spec review",
                "evidence": "an unverifiable claim of evidence",
                "stake": "harm", "demonstration": "an unverifiable case",
                "proposed_amendment": "an unverifiable amendment",
            }],
        )
        result = d.validate_verdict(
            verdict, ["a/b.py"], str(REPO_ROOT), ["Spec review", "Plan documents"], []
        )
        self.assertTrue(result.valid, result.defects)


class ExtensionSetDerivedTests(TempGitRepoMixin, unittest.TestCase):
    """t36-t37: the path-shape extension set is derived from `git ls-files`
    at call time, never hardcoded."""

    def setUp(self):
        self._init_repo()

    def test_span_ending_in_newly_tracked_extension_classifies_as_path(self):
        self._track("widget.zzzqqqext123", "content\n")
        refs = d.extract_references("A span ending in `thing.zzzqqqext123`.", self.repo)
        self.assertEqual(refs[0].shape, "path")

    def test_hardcoding_the_extension_set_makes_that_check_fail(self):
        # Demonstrates the check has teeth: a hardcoded stand-in set (the
        # kind a lazy implementation would use, containing only common
        # extensions) does NOT contain our newly tracked one, so classifying
        # against it must fail the same assertion the real (derived) code
        # passes above — proof the derivation is load-bearing, not
        # incidental.
        self._track("widget.zzzqqqext123", "content\n")
        hardcoded = {".py", ".md", ".json", ".txt", ".sh"}
        with mock.patch.object(d, "_extension_set", return_value=hardcoded):
            refs = d.extract_references("A span ending in `thing.zzzqqqext123`.", self.repo)
        self.assertNotEqual(refs[0].shape, "path")


class ClassificationPrecisionTests(TempGitRepoMixin, unittest.TestCase):
    """t38-t44: template metavariables and punctuation-only spans are
    dropped; a bare basename or relative directory fragment resolves by
    unique tracked-path suffix, reported ambiguous rather than silently
    picked when more than one matches."""

    def setUp(self):
        self._init_repo()

    def test_metavariable_span_is_dropped_not_unresolved(self):
        refs = d.extract_references("Named `docs/specs/<system>.md` per system.", self.repo)
        self.assertEqual(refs[0].shape, "other")
        table = d.reference_table("Named `docs/specs/<system>.md` per system.", self.repo)
        self.assertEqual(table, [])

    def test_span_with_no_alphanumeric_character_is_dropped(self):
        table = d.reference_table("Syntax example: `/`", self.repo)
        self.assertEqual(table, [])

    def test_bare_basename_matching_exactly_one_tracked_path_resolves(self):
        self._track("skills/brainstorming/design-anti-patterns.md")
        refs = d.extract_references("See `design-anti-patterns.md` for the list.", self.repo)
        self.assertEqual(refs[0].shape, "path")
        self.assertTrue(refs[0].resolved)
        self.assertEqual(refs[0].found_at, "skills/brainstorming/design-anti-patterns.md")

    def test_relative_directory_fragment_matching_exactly_one_tracked_directory_resolves(self):
        self._track("docs/forge/specs/pipeline.md")
        refs = d.extract_references("See the `forge/specs` directory.", self.repo)
        self.assertEqual(refs[0].shape, "path")
        self.assertTrue(refs[0].resolved)
        self.assertEqual(refs[0].found_at, "docs/forge/specs")

    def test_bare_basename_matching_two_tracked_paths_is_ambiguous_never_a_silent_pick(self):
        self._track("docs/forge/specs/pipeline.md")
        self._track("tests/fixtures/specs/pipeline.md")
        refs = d.extract_references("See `pipeline.md` for details.", self.repo)
        self.assertEqual(refs[0].shape, "path")
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)
        self.assertIsNotNone(refs[0].ambiguous_matches)
        self.assertEqual(len(refs[0].ambiguous_matches), 2)

    def test_basename_matching_no_tracked_path_is_still_unresolved(self):
        self._track("docs/forge/specs/pipeline.md")
        refs = d.extract_references("See `nowhere-to-be-found.md` for details.", self.repo)
        self.assertEqual(refs[0].shape, "path")
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)
        self.assertIsNone(refs[0].ambiguous_matches)

    # --- f3a: word-boundary symbol matching, the reference-table caller
    # (the same `_resolve_symbol` the dependency check reuses — see
    # DependenciesReadStructuralTests for that caller) ---------------------

    def test_reference_table_symbol_substring_of_longer_identifier_does_not_resolve(self):
        self._track("scripts/example.py", content="LONGER_IDENTIFIER = 1\n")
        refs = d.extract_references("Calls `LONGER` somewhere.", self.repo)
        self.assertEqual(refs[0].shape, "symbol")
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)

    def test_reference_table_symbol_whole_identifier_still_resolves(self):
        self._track("scripts/example.py", content="LONGER_IDENTIFIER = 1\n")
        refs = d.extract_references("Calls `LONGER_IDENTIFIER` somewhere.", self.repo)
        self.assertEqual(refs[0].shape, "symbol")
        self.assertTrue(refs[0].resolved)
        self.assertIsNotNone(refs[0].found_at)


class BinaryFileMatchTests(TempGitRepoMixin, unittest.TestCase):
    """A spec never refers to bytes inside a binary file: a symbol matching
    one resolves against text files only, never crashing on git's
    `Binary file <path> matches` line."""

    def setUp(self):
        self._init_repo()

    def _track_bytes(self, relpath, data):
        with open(os.path.join(self.repo, relpath), "wb") as f:
            f.write(data)
        subprocess.run(["git", "add", relpath], cwd=self.repo, check=True,
                        capture_output=True, text=True)

    def test_symbol_matching_a_binary_listed_first_resolves_to_the_text_file(self):
        self._track_bytes("a.png", b"\x00\x01 rpm \x02")
        self._track("z.txt", content="the rpm value\n")
        refs = d.extract_references("Reads `rpm` from the sensor.", self.repo)
        self.assertEqual(refs[0].shape, "symbol")
        self.assertTrue(refs[0].resolved)
        self.assertEqual(refs[0].found_at, "z.txt:1")

    def test_symbol_matching_only_a_binary_is_unresolved(self):
        self._track_bytes("a.png", b"\x00\x01 rpm \x02")
        refs = d.extract_references("Reads `rpm` from the sensor.", self.repo)
        self.assertFalse(refs[0].resolved)
        self.assertIsNone(refs[0].found_at)

    def test_grep_output_line_not_shaped_path_line_text_raises_naming_it(self):
        # git grep -I cannot be made to emit another line shape on demand,
        # so the subprocess result is substituted (parsers-fail-loud).
        odd = subprocess.CompletedProcess([], 0, stdout="no colons here\n", stderr="")
        with mock.patch.object(d.subprocess, "run", return_value=odd):
            with self.assertRaises(RuntimeError) as ctx:
                d._resolve_symbol("rpm", self.repo)
        self.assertIn("no colons here", str(ctx.exception))


class HuntingListPathTests(TempGitRepoMixin, unittest.TestCase):
    """The reviewer runs in the repo under review, not the plugin: the
    packet names the hunting list by an absolute path under the plugin
    root, which a reviewer in any repo can open."""

    def setUp(self):
        self._init_repo()
        self._track("docs/spec.md", content="# Spec\n\nNothing referenced.\n")

    def test_packet_names_hunting_list_by_absolute_plugin_path(self):
        packet = d.build_packet(os.path.join(self.repo, "docs/spec.md"), self.repo, _empty_record())
        expected = REPO_ROOT / "skills" / "brainstorming" / "design-anti-patterns.md"
        self.assertTrue(expected.is_file())
        self.assertIn("@{} ".format(expected), packet)
        self.assertNotIn("@skills/", packet)


class PipelineSpecClassificationPrecisionTests(unittest.TestCase):
    """t44 — against the real repo (not the isolated fixture repo above):
    the measurement the Interface cites."""

    def test_pipeline_spec_yields_no_placeholder_punctuation_or_resolvable_basename_as_unresolved(self):
        # The real-world measurement the Interface cites: an unresolved
        # entry must never be a template metavariable, a punctuation-only
        # span, or the basename of a file that plainly exists.
        text = (pathlib.Path(REPO_ROOT) / "docs/forge/specs/pipeline.md").read_text(
            encoding="utf-8"
        )
        unresolved = [r.ref for r in d.reference_table(text, str(REPO_ROOT)) if not r.resolved]
        bad = [x for x in unresolved if "<" in x or not any(c.isalnum() for c in x)]
        self.assertEqual(bad, [])
        # design-anti-patterns.md and testing-anti-patterns.md are real,
        # uniquely-suffixed tracked files referenced by bare basename in
        # pipeline.md — must no longer show up unresolved.
        self.assertNotIn("design-anti-patterns.md", unresolved)
        self.assertNotIn("testing-anti-patterns.md", unresolved)


class OtherSpecsClassificationPrecisionTests(unittest.TestCase):
    """f2 (final review) — every earlier classification test exercised
    pipeline.md, the document the classifier was designed while staring at.
    These two findings were only found by running against specs the plan
    never touched: codex-runner.md and project-memory.md. Measures the
    three exact spans the final review named, on the real repo."""

    def _table_refs(self, relpath):
        text = (pathlib.Path(REPO_ROOT) / relpath).read_text(encoding="utf-8")
        return [r.ref for r in d.reference_table(text, str(REPO_ROOT))]

    def test_codex_runner_spec_drops_json_fragment_with_quotes_and_slash(self):
        refs = self._table_refs("docs/forge/specs/codex-runner.md")
        self.assertNotIn('source: {source: "local", path: "./"}', refs)

    def test_codex_runner_spec_drops_shell_command_with_whitespace_and_slash(self):
        refs = self._table_refs("docs/forge/specs/codex-runner.md")
        self.assertNotIn("sh .forge/watch", refs)

    def test_project_memory_spec_drops_shell_command_with_whitespace_and_slash(self):
        refs = self._table_refs("docs/forge/specs/project-memory.md")
        self.assertNotIn("gh issue create/close", refs)


class AmbiguousReferenceRenderingTests(TempGitRepoMixin, unittest.TestCase):
    """f2 (rework): an ambiguous entry (a bare basename/directory fragment
    matching more than one tracked path) must be visibly distinguishable in
    the packet from a plain unresolved one, and must name its candidates —
    computing ``ambiguous_matches`` and never rendering it left the reviewer
    unable to tell the two apart."""

    def setUp(self):
        self._init_repo()
        self._track("docs/one/dup.md")
        self._track("docs/two/dup.md")
        self.spec_path = os.path.join(self.repo, "spec.md")
        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write(
                "# Fixture spec\n\n"
                "See `dup.md` for the ambiguous case and "
                "`totally-nowhere.md` for the plain unresolved case.\n"
            )

    def test_reference_table_distinguishes_ambiguous_from_plain_unresolved(self):
        packet = d.build_packet(self.spec_path, self.repo, _empty_record())
        table_section = packet.split("# Reference table")[1].split("# Unresolved")[0]
        ambiguous_line = next(
            line for line in table_section.splitlines() if "`dup.md`" in line
        )
        plain_line = next(
            line for line in table_section.splitlines()
            if "`totally-nowhere.md`" in line
        )
        self.assertIn("ambiguous", ambiguous_line)
        self.assertNotIn("ambiguous", plain_line)
        self.assertIn("unresolved", plain_line)

    def test_ambiguous_entry_names_its_candidate_paths(self):
        packet = d.build_packet(self.spec_path, self.repo, _empty_record())
        table_section = packet.split("# Reference table")[1].split("# Unresolved")[0]
        ambiguous_line = next(
            line for line in table_section.splitlines() if "`dup.md`" in line
        )
        self.assertIn("docs/one/dup.md", ambiguous_line)
        self.assertIn("docs/two/dup.md", ambiguous_line)

    def test_unresolved_disposition_list_also_distinguishes_ambiguous(self):
        packet = d.build_packet(self.spec_path, self.repo, _empty_record())
        unresolved_section = packet.split("# Unresolved references")[1].split(
            "# Required verdict fields"
        )[0]
        ambiguous_line = next(
            line for line in unresolved_section.splitlines() if "`dup.md`" in line
        )
        plain_line = next(
            line for line in unresolved_section.splitlines()
            if "`totally-nowhere.md`" in line
        )
        self.assertIn("ambiguous", ambiguous_line)
        self.assertIn("docs/one/dup.md", ambiguous_line)
        self.assertIn("docs/two/dup.md", ambiguous_line)
        self.assertNotIn("ambiguous", plain_line)
        # Both are still owed a disposition — the reviewer's obligation is
        # unchanged, only the facts available to make it are.
        self.assertIn("dup.md", unresolved_section)
        self.assertIn("totally-nowhere.md", unresolved_section)


if __name__ == "__main__":
    unittest.main()


class RepoRootTests(unittest.TestCase):
    """Issue #125: installed as a plugin, forge_docreview.py resolved every
    reference against the plugin's own checkout (``forge_common.REPO_ROOT``)
    instead of the repository under review. ``--repo-root`` names the target
    repository; absent, it is the current working directory — the same
    default ``forge_lint.py`` and ``forge-run.py`` use. These run the real
    CLI from a directory that is *not* the target repo, so the script's own
    location and the target can never coincide the way they do in-repo."""

    # Built at runtime so this file's own tracked bytes never contain the
    # symbol — otherwise `git grep` against the forge checkout finds it here
    # and the test passes for the wrong reason.
    MARKER = "zq_target_only" + "_marker_fn"

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "target-repo")
        self.elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(os.path.join(self.repo, "pkg"))
        os.makedirs(self.elsewhere)
        with open(os.path.join(self.repo, "pkg", "thing.py"), "w", encoding="utf-8") as f:
            f.write("def {}():\n    pass\n".format(self.MARKER))
        subprocess.run(["git", "init", "-q"], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        self.spec_path = os.path.join(self.elsewhere, "spec.md")
        with open(self.spec_path, "w", encoding="utf-8") as f:
            f.write(
                "---\nsystem: spec\n---\n\n# Target\n\nUses `pkg/thing.py` and `{}`.\n"
                "".format(self.MARKER)
            )
        self.packet_path = os.path.join(self.elsewhere, "packet.md")

    def _run(self, *args, cwd):
        if "--spec" in args and "--record" not in args:
            args = args + ("--record", _waiver_record(self.tmp))
        return subprocess.run(
            [sys.executable, SCRIPT, *args], cwd=cwd, capture_output=True, text=True,
        )

    def _unresolved_section(self, packet):
        start = packet.index("# Unresolved references requiring disposition")
        end = packet.index("# Required verdict fields")
        return packet[start:end]

    def test_repo_root_flag_resolves_references_against_target_repo(self):
        proc = self._run(
            "--spec", self.spec_path, "--repo-root", self.repo, "--out", self.packet_path,
            cwd=self.elsewhere,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(self.packet_path, encoding="utf-8") as f:
            packet = f.read()
        self.assertIn("(none)", self._unresolved_section(packet))
        self.assertIn("`pkg/thing.py` (path, resolved", packet)
        self.assertIn("`{}` (symbol, resolved".format(self.MARKER), packet)

    def test_repo_root_defaults_to_current_directory(self):
        proc = self._run(
            "--spec", self.spec_path, "--out", self.packet_path, cwd=self.repo,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(self.packet_path, encoding="utf-8") as f:
            packet = f.read()
        self.assertIn("(none)", self._unresolved_section(packet))

    def test_verdict_dependency_in_target_repo_is_accepted(self):
        verdict_path = os.path.join(self.elsewhere, "verdict.json")
        with open(verdict_path, "w", encoding="utf-8") as f:
            json.dump({
                "verdict": "pass",
                "references": [],
                "dependencies_read": [
                    {"symbol": self.MARKER, "file": "pkg/thing.py", "behavior": "a stub"}
                ],
                "dependencies_waiver": None,
                "replaced_system": {"applies": False, "guarantees": []},
                "findings": [],
            }, f)
        proc = self._run(
            "--spec", self.spec_path, "--verdict", verdict_path, "--repo-root", self.repo,
            cwd=self.elsewhere,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)


class SpecReviewLintsReviewedSpecTests(unittest.TestCase):
    """Issue #142: spec review runs the living-spec lint rules on the spec
    under review, so a bad ``system`` id fails when the spec is written or
    amended — not later, when a multi-spec plan first declares it. Only the
    reviewed spec is linted, never the corpus."""

    VALID = (
        "---\nsystem: {stem}\n---\n\n# Fixture\n\n### Alpha\n\nText.\n"
    )

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="forge-docreview-lint-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.specs_dir = os.path.join(self.tmp, "docs", "forge", "specs")
        os.makedirs(self.specs_dir)
        subprocess.run(["git", "init", "-q"], cwd=self.tmp, check=True)
        self.out_path = os.path.join(self.tmp, "packet.md")

    def _write(self, name, content):
        path = os.path.join(self.specs_dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        return path

    def _run(self, *args):
        if "--spec" in args and "--record" not in args:
            args = args + ("--record", _waiver_record(self.tmp))
        return subprocess.run(
            [sys.executable, SCRIPT, *args, "--repo-root", self.tmp],
            cwd=self.tmp, capture_output=True, text=True,
        )

    def test_system_id_disagreeing_with_stem_fails_packet_build(self):
        spec = self._write("qc-005-api.md", self.VALID.format(stem="qc-005"))
        proc = self._run("--spec", spec, "--out", self.out_path)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("system 'qc-005' disagrees with filename stem 'qc-005-api'",
                      proc.stderr)
        self.assertFalse(os.path.exists(self.out_path))

    def test_every_lint_defect_is_reported_in_one_run(self):
        spec = self._write(
            "2026-11-02-qc-005-ui.md", "---\nsystem: qc-005\n---\n\n# Fixture\n",
        )
        proc = self._run("--spec", spec, "--out", self.out_path)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("disagrees with filename stem", proc.stderr)
        self.assertIn("YYYY-MM-DD prefix", proc.stderr)

    def test_malformed_frontmatter_fails_naming_the_file(self):
        spec = self._write("broken.md", "---\nsystem broken\n---\n\n# Fixture\n")
        proc = self._run("--spec", spec, "--out", self.out_path)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(spec, proc.stderr)
        self.assertIn("not a 'key: value' line", proc.stderr)
        self.assertNotIn("Traceback", proc.stderr)

    def test_verdict_validation_also_refuses_a_defective_spec(self):
        spec = self._write("qc-005-api.md", self.VALID.format(stem="qc-005"))
        verdict_path = os.path.join(self.tmp, "verdict.json")
        with open(verdict_path, "w", encoding="utf-8") as f:
            json.dump({"verdict": "pass", "references": [], "findings": []}, f)
        proc = self._run("--spec", spec, "--verdict", verdict_path)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("disagrees with filename stem", proc.stderr)

    def test_valid_spec_builds_its_packet(self):
        spec = self._write("qc-005-api.md", self.VALID.format(stem="qc-005-api"))
        proc = self._run("--spec", spec, "--out", self.out_path)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(self.out_path))

    def test_other_defective_specs_in_the_corpus_do_not_block_review(self):
        self._write("qc-003-model-usage.md", self.VALID.format(stem="qc-003"))
        spec = self._write("qc-005-api.md", self.VALID.format(stem="qc-005-api"))
        proc = self._run("--spec", spec, "--out", self.out_path)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class LegacyChangelogTests(unittest.TestCase):
    """Issue #156: a spec carries no history. Spec review stops on a legacy
    ``## Changelog`` until the user decides: ``--remove-changelog`` deletes
    the section, ``--keep-changelog`` reviews the spec without it."""

    BODY = "---\nsystem: qc-005\n---\n\n# Fixture\n\n## Alpha\n\nText.\n"
    LOG = "\n## Changelog\n\n2026-11-02: initial (`scripts/no_such_file.py`)\n"

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="forge-docreview-changelog-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        specs_dir = os.path.join(self.tmp, "docs", "forge", "specs")
        os.makedirs(specs_dir)
        subprocess.run(["git", "init", "-q"], cwd=self.tmp, check=True)
        self.spec = os.path.join(specs_dir, "qc-005.md")
        self.out = os.path.join(self.tmp, "packet.md")

    def _spec(self, text):
        with open(self.spec, "w", encoding="utf-8") as f:
            f.write(text)

    def _read(self, path):
        with open(path, encoding="utf-8") as f:
            return f.read()

    def _run(self, *args, record=True):
        if record:
            args = args + ("--record", _waiver_record(self.tmp))
        return subprocess.run(
            [sys.executable, SCRIPT, "--spec", self.spec, *args,
             "--repo-root", self.tmp],
            cwd=self.tmp, capture_output=True, text=True,
        )

    def _verdict(self):
        path = os.path.join(self.tmp, "verdict.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({
                "verdict": "pass",
                "references": [],
                "dependencies_read": [],
                "dependencies_waiver": "fixture reads no code",
                "replaced_system": {"applies": False, "guarantees": []},
                "findings": [],
            }, f)
        return path

    def test_a_changelog_stops_the_packet_naming_its_line_and_both_choices(self):
        self._spec(self.BODY + self.LOG)
        proc = self._run("--out", self.out)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("{}:11".format(self.spec), proc.stderr)
        self.assertIn("--remove-changelog", proc.stderr)
        self.assertIn("--keep-changelog", proc.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_a_changelog_stops_verdict_validation_too(self):
        self._spec(self.BODY + self.LOG)
        proc = self._run("--verdict", self._verdict())
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--remove-changelog", proc.stderr)

    def test_a_spec_without_a_changelog_builds_its_packet(self):
        self._spec(self.BODY)
        proc = self._run("--out", self.out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(os.path.exists(self.out))

    def test_remove_deletes_a_trailing_section_and_keeps_the_rest_exactly(self):
        self._spec(self.BODY + self.LOG)
        proc = self._run("--remove-changelog", record=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._read(self.spec), self.BODY)

    def test_remove_stops_at_the_next_level_two_heading(self):
        tail = "\n## Omega\n\nKept.\n"
        self._spec(self.BODY + self.LOG + tail)
        proc = self._run("--remove-changelog", record=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self._read(self.spec), self.BODY + tail)

    def test_remove_without_a_changelog_fails_naming_the_spec(self):
        self._spec(self.BODY)
        proc = self._run("--remove-changelog", record=False)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(self.spec, proc.stderr)
        self.assertEqual(self._read(self.spec), self.BODY)

    def test_keep_builds_a_packet_without_the_section(self):
        self._spec(self.BODY + self.LOG)
        proc = self._run("--keep-changelog", "--out", self.out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        packet = self._read(self.out)
        self.assertNotIn("Changelog", packet)
        self.assertNotIn("no_such_file", packet)
        self.assertEqual(self._read(self.spec), self.BODY + self.LOG)

    def test_keep_validates_the_verdict_against_the_spec_without_the_section(self):
        self._spec(self.BODY + self.LOG)
        proc = self._run("--keep-changelog", "--verdict", self._verdict())
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_remove_and_keep_together_is_refused(self):
        self._spec(self.BODY + self.LOG)
        proc = self._run("--remove-changelog", "--keep-changelog")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--remove-changelog", proc.stderr)
        self.assertEqual(self._read(self.spec), self.BODY + self.LOG)

    def test_either_flag_is_refused_by_plan_review(self):
        for flag in ("--remove-changelog", "--keep-changelog"):
            proc = subprocess.run(
                [sys.executable, SCRIPT, "--plan", self.spec, flag,
                 "--repo-root", self.tmp],
                cwd=self.tmp, capture_output=True, text=True,
            )
            self.assertEqual(proc.returncode, 1, flag)
            self.assertIn(flag, proc.stderr)


class DependencyRecordTests(TempGitRepoMixin, unittest.TestCase):
    """The author's dependency record: required with --spec, validated
    before any packet is built, carried in the packet's own section."""

    SYMBOL = "record_target_fn"

    def setUp(self):
        self._init_repo()
        self._track("pkg/mod.py", content="def {}():\n    pass\n".format(self.SYMBOL))
        self._track(
            "docs/spec.md",
            content="---\nsystem: spec\n---\n\n# Spec\n\nText.\n",
        )
        self.spec = os.path.join(self.repo, "docs/spec.md")
        self.out = os.path.join(self.repo, "packet.md")
        self.record_path = os.path.join(self.repo, "record.json")

    def _write_record(self, obj, raw=None):
        with open(self.record_path, "w", encoding="utf-8") as f:
            f.write(raw if raw is not None else json.dumps(obj))
        return self.record_path

    def _entry(self, **over):
        entry = {"symbol": self.SYMBOL, "file": "pkg/mod.py", "behavior": "does a thing"}
        entry.update(over)
        return entry

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, SCRIPT, *args, "--repo-root", self.repo],
            cwd=self.repo, capture_output=True, text=True,
        )

    def _load(self, obj):
        return d.load_record(self._write_record(obj), self.repo)

    def test_packet_build_without_record_exits_1_naming_the_record(self):
        proc = self._run("--spec", self.spec, "--out", self.out)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--record", proc.stderr)
        self.assertIn("missing", proc.stderr)
        self.assertFalse(os.path.exists(self.out))

    def test_verdict_validation_without_record_exits_1_naming_the_record(self):
        verdict = os.path.join(self.repo, "verdict.json")
        with open(verdict, "w", encoding="utf-8") as f:
            json.dump({"verdict": "pass"}, f)
        proc = self._run("--spec", self.spec, "--verdict", verdict)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--record", proc.stderr)

    def test_plan_with_record_exits_1_naming_record_as_not_taken(self):
        record = self._write_record({"dependencies": [], "waiver": "w"})
        proc = self._run("--plan", "plan.md", "--record", record)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--record", proc.stderr)
        self.assertIn("not taken by plan review", proc.stderr)

    def test_record_not_valid_json_is_contract_error_naming_the_file(self):
        path = self._write_record(None, raw="{not json")
        with self.assertRaises(d.RecordError) as ctx:
            d.load_record(path, self.repo)
        self.assertIn(path, str(ctx.exception))
        proc = self._run("--spec", self.spec, "--record", path, "--out", self.out)
        self.assertEqual(proc.returncode, 1)
        self.assertIn(path, proc.stderr)

    def test_record_without_dependencies_or_waiver_key_names_the_key(self):
        for obj, key in (
            ({"waiver": "w"}, "dependencies"),
            ({"dependencies": []}, "waiver"),
            ([], None),
        ):
            with self.subTest(obj=obj):
                with self.assertRaises(d.RecordError) as ctx:
                    self._load(obj)
                if key:
                    self.assertIn(key, str(ctx.exception))

    def test_empty_dependencies_with_null_waiver_is_contract_error(self):
        with self.assertRaises(d.RecordError) as ctx:
            self._load({"dependencies": [], "waiver": None})
        self.assertIn("waiver", str(ctx.exception))

    def test_non_string_waiver_is_contract_error_naming_waiver_and_type(self):
        for deps in ([], [self._entry()]):
            for bad in (5, True, ["x"], {"r": "x"}):
                with self.subTest(deps=len(deps), waiver=bad):
                    with self.assertRaises(d.RecordError) as ctx:
                        self._load({"dependencies": deps, "waiver": bad})
                    msg = str(ctx.exception)
                    self.assertIn("waiver", msg)
                    self.assertIn("string or null", msg)

    def test_empty_dependencies_with_waiver_loads_and_packet_states_reason(self):
        record = self._load({"dependencies": [], "waiver": "reads no code at all"})
        self.assertEqual(list(record), [])
        packet = d.build_packet(self.spec, self.repo, record)
        section = packet[packet.index("# Dependency record"):]
        self.assertIn("reads no code at all", section)

    def test_entry_missing_or_blank_field_names_entry_and_field(self):
        for field in ("symbol", "file", "behavior"):
            for how in ("missing", "blank"):
                entry = self._entry()
                if how == "missing":
                    del entry[field]
                else:
                    entry[field] = "  "
                with self.subTest(field=field, how=how):
                    with self.assertRaises(d.RecordError) as ctx:
                        self._load({"dependencies": [entry], "waiver": None})
                    self.assertIn(repr(field), str(ctx.exception))
                    if field != "symbol":
                        self.assertIn(self.SYMBOL, str(ctx.exception))

    def test_entry_with_untracked_file_names_entry_and_file(self):
        with self.assertRaises(d.RecordError) as ctx:
            self._load({"dependencies": [self._entry(file="pkg/nope.py")],
                        "waiver": None})
        self.assertIn(self.SYMBOL, str(ctx.exception))
        self.assertIn("pkg/nope.py", str(ctx.exception))

    def test_entry_with_symbol_absent_from_file_names_entry_and_symbol(self):
        with self.assertRaises(d.RecordError) as ctx:
            self._load({"dependencies": [self._entry(symbol="absent_fn_xyz")],
                        "waiver": None})
        self.assertIn("absent_fn_xyz", str(ctx.exception))
        self.assertIn("does not appear", str(ctx.exception))

    def test_entry_file_accepts_path_and_line_forms(self):
        for form in ("pkg/mod.py", "pkg/mod.py:2", "pkg/mod.py:1-2"):
            with self.subTest(form=form):
                record = self._load({"dependencies": [self._entry(file=form)],
                                     "waiver": None})
                self.assertEqual(record[0]["file"], form)

    def test_valid_record_entries_follow_the_reference_table_in_the_packet(self):
        record = self._load({"dependencies": [
            self._entry(),
            self._entry(symbol="def", file="pkg/mod.py:1", behavior="second"),
        ], "waiver": None})
        packet = d.build_packet(self.spec, self.repo, record)
        self.assertLess(packet.index("# Reference table"),
                        packet.index("# Dependency record"))
        section = packet[packet.index("# Dependency record"):]
        self.assertIn("`{}` in `pkg/mod.py`: does a thing".format(self.SYMBOL), section)
        self.assertIn("`def` in `pkg/mod.py:1`: second", section)

    def test_record_defect_reported_before_any_packet_and_lint_still_reported(self):
        bad = self._write_record({"dependencies": [self._entry(file="pkg/nope.py")],
                                  "waiver": None})
        proc = self._run("--spec", self.spec, "--record", bad, "--out", self.out)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("pkg/nope.py", proc.stderr)
        self.assertFalse(os.path.exists(self.out))
        # A valid record does not hide a spec lint defect.
        good = self._write_record({"dependencies": [self._entry()], "waiver": None})
        lint_spec = os.path.join(self.repo, "docs/qc-005-api.md")
        with open(lint_spec, "w", encoding="utf-8") as f:
            f.write("---\nsystem: qc-005\n---\n\n# Spec\n\nx\n")
        proc = self._run("--spec", lint_spec, "--record", good, "--out", self.out)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("disagrees with filename stem", proc.stderr)
        self.assertFalse(os.path.exists(self.out))


# --- Task 3: record coverage, demonstration, downgrade kind ------------------

_RECORD_ENTRY = {
    "symbol": "REPO_ROOT", "file": "scripts/forge_common.py",
    "behavior": "the repo root path",
}


def _validate_with_record(verdict, record):
    return d.validate_verdict(
        verdict, ["a/b.py"], str(REPO_ROOT), DEFAULT_SPEC_SECTIONS, record)


def _suff_finding(**over):
    f = {
        "id": "f1", "summary": "s", "kind": "sufficiency", "section": "sec",
        "evidence": "e", "citation": None, "demonstration": "the case",
        "stake": "harm", "proposed_amendment": "pa",
    }
    f.update(over)
    return f


class VerdictRecordCoverageTests(unittest.TestCase):
    def test_verdict_covering_every_record_entry_is_valid(self):
        result = _validate_with_record(_valid_verdict(), [dict(_RECORD_ENTRY)])
        self.assertTrue(result.valid, result.defects)

    def test_verdict_missing_a_record_entry_is_invalid_naming_it(self):
        record = [dict(_RECORD_ENTRY),
                  {"symbol": "uncoveredSym", "file": "scripts/forge_lint.py",
                   "behavior": "b"}]
        result = _validate_with_record(_valid_verdict(), record)
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "uncoveredSym" in defect and "scripts/forge_lint.py" in defect
            for defect in result.defects), result.defects)

    def test_record_entry_covered_by_same_file_with_different_line_suffix(self):
        record = [dict(_RECORD_ENTRY, file="scripts/forge_common.py:3-9")]
        verdict = _valid_verdict(dependencies_read=[
            dict(_REAL_DEPENDENCY, file="scripts/forge_common.py:40")])
        result = _validate_with_record(verdict, record)
        self.assertTrue(result.valid, result.defects)

    def test_record_entry_not_covered_by_same_symbol_in_other_file(self):
        verdict = _valid_verdict(dependencies_read=[
            dict(_REAL_DEPENDENCY, file="scripts/forge_docreview.py")])
        result = _validate_with_record(verdict, [dict(_RECORD_ENTRY)])
        # the entry may fail its own structural check too; the coverage
        # defect is the one under test
        self.assertFalse(result.valid)
        self.assertTrue(any(
            "record" in defect and "REPO_ROOT" in defect
            for defect in result.defects), result.defects)

    def test_dependencies_read_beyond_the_record_are_accepted(self):
        verdict = _valid_verdict(dependencies_read=[
            dict(_REAL_DEPENDENCY),
            {"symbol": "main", "file": "scripts/forge_docreview.py",
             "behavior": "the CLI"}])
        result = _validate_with_record(verdict, [dict(_RECORD_ENTRY)])
        self.assertTrue(result.valid, result.defects)

    def test_empty_record_with_empty_dependencies_read_needs_waiver(self):
        record = _empty_record()
        verdict = _valid_verdict(dependencies_read=[], dependencies_waiver=None)
        result = _validate_with_record(verdict, record)
        self.assertFalse(result.valid)
        self.assertTrue(any("dependencies_waiver" in x for x in result.defects))
        verdict = _valid_verdict(
            dependencies_read=[], dependencies_waiver="reads no code")
        result = _validate_with_record(verdict, record)
        self.assertTrue(result.valid, result.defects)


class DemonstrationTests(unittest.TestCase):
    def _check(self, finding):
        return _validate_with_record(_valid_verdict(findings=[finding]), [])

    def test_sufficiency_without_demonstration_is_invalid_naming_finding(self):
        f = _suff_finding(id="fSuff")
        del f["demonstration"]
        result = self._check(f)
        self.assertFalse(result.valid)
        self.assertTrue(any("fSuff" in x and "demonstration" in x
                            for x in result.defects), result.defects)

    def test_sufficiency_with_null_or_blank_demonstration_is_invalid(self):
        for value in (None, "", "   "):
            result = self._check(_suff_finding(id="fSuff", demonstration=value))
            self.assertFalse(result.valid, value)
            self.assertTrue(any("fSuff" in x and "demonstration" in x
                                for x in result.defects), result.defects)

    def test_sufficiency_with_demonstration_is_valid(self):
        result = self._check(_suff_finding())
        self.assertTrue(result.valid, result.defects)

    def test_groundedness_and_contradiction_need_no_demonstration(self):
        for kind in ("groundedness", "contradiction"):
            f = _suff_finding(kind=kind, citation="scripts/forge_common.py:1")
            del f["demonstration"]
            result = self._check(f)
            self.assertTrue(result.valid, (kind, result.defects))

    def test_downgraded_groundedness_validates_and_surfaces_with_original_kind(self):
        f = _suff_finding(kind="groundedness", citation=None)
        del f["demonstration"]
        result = self._check(f)
        self.assertTrue(result.valid, result.defects)
        disp = d.dispose(result.findings, str(REPO_ROOT))
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.surface[0]["kind"], "sufficiency")
        self.assertEqual(disp.surface[0]["original_kind"], "groundedness")

    def test_emitted_sufficiency_carries_no_original_kind(self):
        disp = d.dispose([_suff_finding()], str(REPO_ROOT))
        self.assertEqual(len(disp.surface), 1)
        self.assertNotIn("original_kind", disp.surface[0])


class RequiredFieldsPacketTextTests(unittest.TestCase):
    def test_required_fields_section_names_demonstration_and_coverage_rule(self):
        text = d._required_verdict_fields_text()
        self.assertIn("demonstration", text)
        self.assertIn("record", text)
        self.assertIn("must cover the dependency record", text)


class MalformedDependencyEntryTests(unittest.TestCase):
    def test_unhashable_symbol_or_file_yields_defects_never_raises(self):
        for entry in (
            {"symbol": 5, "file": ["x"], "behavior": "b"},
            {"symbol": {"a": 1}, "file": {"b": 2}, "behavior": "b"},
            {"symbol": ["s"], "file": "scripts/forge_common.py", "behavior": "b"},
        ):
            verdict = _valid_verdict(dependencies_read=[entry])
            result = _validate_with_record(verdict, [dict(_RECORD_ENTRY)])
            self.assertFalse(result.valid)
            self.assertTrue(any("dependencies_read" in x for x in result.defects))


class StakeTests(unittest.TestCase):
    """A sufficiency finding names its stake or is plan-scale: it goes to
    the plan as a test case and forces neither an amendment nor a round."""

    def _check(self, finding):
        return _validate_with_record(_valid_verdict(findings=[finding]), [])

    def test_sufficiency_without_stake_key_is_invalid_naming_finding(self):
        f = _suff_finding(id="fS")
        del f["stake"]
        result = self._check(f)
        self.assertFalse(result.valid)
        self.assertTrue(any("fS" in x and "stake" in x for x in result.defects),
                        result.defects)

    def test_sufficiency_with_each_stake_or_null_is_valid(self):
        for stake in ("harm", "contract", "misdirects", None):
            result = self._check(_suff_finding(stake=stake))
            self.assertTrue(result.valid, (stake, result.defects))

    def test_unknown_or_non_string_stake_is_invalid_on_any_kind(self):
        for kind in ("sufficiency", "contradiction"):
            for stake in ("big", "", 5, ["harm"]):
                result = self._check(_suff_finding(id="fS", kind=kind, stake=stake))
                self.assertFalse(result.valid, (kind, stake))
                self.assertTrue(
                    any("fS" in x and "stake" in x for x in result.defects),
                    result.defects)

    def test_other_kinds_need_no_stake_key(self):
        for kind in ("groundedness", "contradiction"):
            f = _suff_finding(kind=kind, citation="scripts/forge_common.py:1")
            del f["stake"]
            self.assertTrue(self._check(f).valid, kind)

    def test_sufficiency_with_null_stake_disposes_to_plan_only(self):
        disp = d.dispose([_suff_finding(stake=None)], str(REPO_ROOT))
        self.assertEqual([f["id"] for f in disp.plan], ["f1"])
        self.assertEqual(disp.surface, [])
        self.assertEqual(disp.amend, [])

    def test_sufficiency_with_a_stake_surfaces(self):
        for stake in ("harm", "contract", "misdirects"):
            disp = d.dispose([_suff_finding(stake=stake)], str(REPO_ROOT))
            self.assertEqual(len(disp.surface), 1, stake)
            self.assertEqual(disp.plan, [], stake)

    def test_contradiction_surfaces_whatever_its_stake(self):
        f = _suff_finding(kind="contradiction", stake=None)
        disp = d.dispose([f], str(REPO_ROOT))
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.plan, [])

    def test_downgraded_groundedness_surfaces_without_a_stake(self):
        f = _suff_finding(kind="groundedness", citation=None)
        del f["stake"]
        disp = d.dispose([f], str(REPO_ROOT))
        self.assertEqual(len(disp.surface), 1)
        self.assertEqual(disp.plan, [])

    def test_required_fields_text_names_stake_and_its_values(self):
        text = d._required_verdict_fields_text()
        for word in ("stake", "harm", "contract", "misdirects", "plan"):
            self.assertIn(word, text)


class ScopedReviewTests(TempGitRepoMixin, unittest.TestCase):
    """--prior-packet scopes a re-review to the sections amended since the
    previous round's packet, and lifts record coverage for that round."""

    SYMBOL = "scoped_target_fn"
    SPEC_V1 = (
        "---\nsystem: spec\n---\n\n# Spec\n\nIntro.\n\n"
        "## Alpha\n\nAlpha rule one.\n\n"
        "## Beta\n\nBeta rule one.\n"
    )

    def setUp(self):
        self._init_repo()
        self._track("pkg/mod.py", content="def {}():\n    pass\n".format(self.SYMBOL))
        self._track("docs/spec.md", content=self.SPEC_V1)
        self.spec = os.path.join(self.repo, "docs/spec.md")
        self.record = os.path.join(self.repo, "record.json")
        with open(self.record, "w", encoding="utf-8") as f:
            json.dump({"dependencies": [
                {"symbol": self.SYMBOL, "file": "pkg/mod.py", "behavior": "b"}],
                "waiver": None}, f)
        self.prior = os.path.join(self.repo, "packet1.md")
        proc = self._run("--spec", self.spec, "--record", self.record,
                         "--out", self.prior)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def _run(self, *args):
        return subprocess.run(
            [sys.executable, SCRIPT, *args, "--repo-root", self.repo],
            cwd=self.repo, capture_output=True, text=True,
        )

    def _amend(self, old, new):
        with open(self.spec, encoding="utf-8") as f:
            text = f.read()
        self.assertIn(old, text)
        with open(self.spec, "w", encoding="utf-8") as f:
            f.write(text.replace(old, new))

    def _scoped_packet(self, *extra):
        out = os.path.join(self.repo, "packet2.md")
        proc = self._run("--spec", self.spec, "--record", self.record,
                         "--prior-packet", self.prior, "--out", out, *extra)
        return proc, out

    def _verdict(self, **over):
        v = {
            "verdict": "pass", "references": [], "dependencies_read": [],
            "dependencies_waiver": "scoped round", "findings": [],
            "replaced_system": {"applies": False, "guarantees": []},
        }
        v.update(over)
        path = os.path.join(self.repo, "verdict.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(v, f)
        return path

    def test_whole_document_packet_has_no_review_scope_section(self):
        with open(self.prior, encoding="utf-8") as f:
            self.assertNotIn("# Review scope", f.read())

    def test_scoped_packet_names_only_the_amended_sections(self):
        self._amend("Beta rule one.", "Beta rule one, amended.")
        proc, out = self._scoped_packet()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as f:
            packet = f.read()
        scope = packet.split("# Review scope", 1)[1].split("\n# ", 1)[0]
        self.assertIn('"Beta"', scope)
        self.assertNotIn('"Alpha"', scope)
        # The whole spec still travels: cross-statements must be checkable.
        self.assertIn("Alpha rule one.", packet)

    def test_scoped_packet_names_a_section_added_since_the_prior_round(self):
        self._amend("Beta rule one.\n", "Beta rule one.\n\n## Gamma\n\nNew rule.\n")
        proc, out = self._scoped_packet()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as f:
            scope = f.read().split("# Review scope", 1)[1].split("\n# ", 1)[0]
        self.assertIn('"Gamma"', scope)

    def _scope_of(self, out):
        with open(out, encoding="utf-8") as f:
            return f.read().split("# Review scope", 1)[1].split("\n# ", 1)[0]

    def test_a_change_before_the_first_heading_is_in_the_scope(self):
        self._amend("---\n\n# Spec", "---\n\nA line above the title.\n\n# Spec")
        proc, out = self._scoped_packet()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        scope = self._scope_of(out)
        self.assertIn("before the first heading", scope)
        self.assertNotIn("(none)", scope)

    def test_a_removed_section_is_named_as_removed(self):
        self._amend("\n## Beta\n\nBeta rule one.\n", "")
        proc, out = self._scoped_packet()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        scope = self._scope_of(out)
        removed = scope.split("Removed sections", 1)[1]
        self.assertIn('"Beta"', removed)
        self.assertNotIn('"Alpha"', scope)

    def test_a_heading_level_change_is_an_amended_section(self):
        self._amend("## Beta", "### Beta")
        proc, out = self._scoped_packet()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('"Beta"', self._scope_of(out))

    def test_a_kept_legacy_changelog_alone_is_not_an_amended_section(self):
        self._amend("Beta rule one.\n", "Beta rule one.\n\n## Changelog\n\n2026-11-03: more\n")
        proc, out = self._scoped_packet("--keep-changelog")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no section", proc.stderr)
        self._amend("Beta rule one.", "Beta rule two.")
        proc, out = self._scoped_packet("--keep-changelog")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as f:
            scope = f.read().split("# Review scope", 1)[1].split("\n# ", 1)[0]
        self.assertNotIn('"Changelog"', scope)

    def test_scoped_packet_says_record_coverage_is_not_owed(self):
        self._amend("Beta rule one.", "Beta rule two.")
        proc, out = self._scoped_packet()
        with open(out, encoding="utf-8") as f:
            packet = f.read()
        fields = packet.split("# Required verdict fields", 1)[1]
        self.assertNotIn("must cover the dependency record", fields)
        self.assertIn("scoped", fields)

    def test_prior_packet_with_nothing_amended_is_a_contract_error(self):
        proc, out = self._scoped_packet()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("no section", proc.stderr)
        self.assertFalse(os.path.exists(out))

    def test_prior_packet_unreadable_or_not_a_packet_is_a_contract_error(self):
        self._amend("Beta rule one.", "Beta rule two.")
        for content in (None, "not a packet at all\n"):
            bad = os.path.join(self.repo, "bad.md")
            if content is None:
                bad = os.path.join(self.repo, "missing.md")
            else:
                with open(bad, "w", encoding="utf-8") as f:
                    f.write(content)
            out = os.path.join(self.repo, "p.md")
            proc = self._run("--spec", self.spec, "--record", self.record,
                             "--prior-packet", bad, "--out", out)
            self.assertEqual(proc.returncode, 1, content)
            self.assertIn("--prior-packet", proc.stderr)
            self.assertFalse(os.path.exists(out))

    def test_plan_with_prior_packet_is_a_contract_error(self):
        proc = self._run("--plan", "plan.md", "--prior-packet", self.prior)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("--prior-packet", proc.stderr)

    def test_whole_document_verdict_must_cover_the_record(self):
        proc = self._run("--spec", self.spec, "--record", self.record,
                         "--verdict", self._verdict())
        self.assertEqual(proc.returncode, 1)
        self.assertIn(self.SYMBOL, proc.stderr)

    def test_scoped_verdict_owes_no_record_coverage(self):
        self._amend("Beta rule one.", "Beta rule two.")
        proc = self._run("--spec", self.spec, "--record", self.record,
                         "--prior-packet", self.prior,
                         "--verdict", self._verdict())
        self.assertEqual(proc.returncode, 0, proc.stderr)


class DecisionOutcomeTests(TempGitRepoMixin, unittest.TestCase):
    """The decision states whether the round passed: plan-scale findings
    alone do not hold a spec open."""

    def setUp(self):
        self._init_repo()
        self._track(
            "docs/spec.md",
            content="---\nsystem: spec\n---\n\n# Spec\n\n## Alpha\n\nText.\n",
        )
        self.spec = os.path.join(self.repo, "docs/spec.md")
        self.record = _waiver_record(self.repo)

    def _decide(self, findings):
        verdict = {
            "verdict": "findings" if findings else "pass", "references": [],
            "dependencies_read": [], "dependencies_waiver": "none read",
            "replaced_system": {"applies": False, "guarantees": []},
            "findings": findings,
        }
        vpath = os.path.join(self.repo, "verdict.json")
        with open(vpath, "w", encoding="utf-8") as f:
            json.dump(verdict, f)
        out = os.path.join(self.repo, "decision.json")
        proc = subprocess.run(
            [sys.executable, SCRIPT, "--spec", self.spec, "--record", self.record,
             "--verdict", vpath, "--out", out, "--repo-root", self.repo],
            cwd=self.repo, capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with open(out, encoding="utf-8") as f:
            return json.load(f)

    def test_no_findings_passes(self):
        decision = self._decide([])
        self.assertIs(decision["pass"], True)
        self.assertEqual(decision["plan"], [])

    def test_only_plan_scale_findings_pass_and_are_listed(self):
        decision = self._decide([_suff_finding(section="Alpha", stake=None)])
        self.assertIs(decision["pass"], True)
        self.assertEqual([f["id"] for f in decision["plan"]], ["f1"])
        self.assertEqual(decision["surface"], [])

    def test_a_staked_finding_beside_a_plan_scale_one_does_not_pass(self):
        decision = self._decide([
            _suff_finding(id="f1", section="Alpha", stake=None),
            _suff_finding(id="f2", section="Alpha", stake="harm"),
        ])
        self.assertIs(decision["pass"], False)
        self.assertEqual([f["id"] for f in decision["surface"]], ["f2"])
        self.assertEqual([f["id"] for f in decision["plan"]], ["f1"])
