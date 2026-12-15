#!/usr/bin/env python3
"""forge-run.py — deterministic whole-plan task runner over ``codex exec``.

Scope: the sequential task loop (dependency order), worker dispatch via one
``codex exec`` process per task, direct acceptance-command execution, standard/
complex reviewer dispatch with a machine-parsed JSON verdict, the 2-iteration
rework cap enforced as a loop counter, mechanical halt on escalation, resume
(skip tasks already ``passed`` in the run-dir; a ``scope-decision`` halt freezes
the paused attempt and the next invocation resumes it against the human's fix,
carrying ``--resolve`` answers into the convergence decision), a plan-level
final review against the whole-plan diff + spec, JSON receipts, a ``run.json``
summary, and plan-checkbox ledger annotations.

Usage:
    forge-run.py <plan.md> [--spec <spec.md>] [--run-dir DIR] [--codex-bin PATH]

Exit codes:
    0  every task passed
    1  contract/usage error (malformed plan, brief generation failure,
       review-packet generation failure, unparseable reviewer verdict,
       reviewer process crash)
    2  halted on an escalated task

Structure: this module owns dispatch, review, the per-task rework loop, the plan
loop, and the CLI. Its supporting concerns live in sibling modules, imported
below and re-exported into this namespace (the test suite and ``codex-execution``
docs address them as ``forge_run.<name>``):
    forge_common    — dataclasses, tier/effort constants, ``eb``/``rp`` loaders
    forge_plan      — plan parsing, task ordering, effort-override parsing
    forge_git       — git helpers + review-packet assembly
    forge_receipts  — receipts, run.json, plan-checkbox ledger

Reuses ``extract-brief.py``/``review-packet.py`` (via forge_common) for all
plan/spec parsing and packet assembly — no duplicated heading grammar. Tier ->
model/effort mapping lives in exactly one table (``TIER_MAP``). All parse
failures raise loudly naming the cause (constraint: parsers-fail-loud);
``ultra`` reasoning effort is never emitted (spec:
docs/forge/specs/codex-runner.md).
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field


SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPTS_DIR)

# The helper modules are plain (underscore-named) siblings. Put SCRIPTS_DIR on
# the path so they import as normal modules — ``sys.modules`` then caches one
# instance of each (notably forge_common), so the shared dataclasses keep a
# single identity across every module and the test suite. (extract-brief.py /
# review-packet.py stay importlib-loaded inside forge_common: hyphenated names.)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import forge_checklist
import forge_common
import forge_dispose
import forge_git
import forge_lint
import forge_models
import forge_plan
import forge_receipts
import forge_status

# Re-export the sibling API into this namespace: the runner's own code below
# calls these by bare name, and tests/docs address them as ``forge_run.<name>``.
from forge_common import (  # noqa: F401
    ALLOWED_EFFORTS,
    AUTOFIX_MODES,
    CONTRACT_AGENT,
    DEFAULT_TIMEOUT,
    MAX_ATTEMPTS_BACKSTOP,
    REVIEW_VERDICT_INSTRUCTION,
    TIER_MAP,
    TIER_ORDER,
    AcceptanceResult,
    Finding,
    Task,
    TaskOutcome,
    Verdict,
    WorkerResult,
    eb,
    finding_to_dict,
    rp,
    run_json_teed,
    run_teed,
    verdict_to_dict,
)
from forge_dispose import (  # noqa: F401
    ConvergenceState,
    _finding_from_obj,
    _is_execution_failure,
    _parse_lines,
    _real_fix_canons,
    _verdict_from_obj,
    advance_state,
    classify_findings,
    convergence_decision,
    derive_disposition,
    diff_line_ranges,
    parse_verdict,
    validate_locations,
    verify_provenance,
)
from forge_git import (  # noqa: F401
    _final_packet,
    _git_commit_task,
    _git_diff,
    _git_head,
    _packet_for,
    named_spec_sections,
    _working_tree_dirty,
    freeze_attempt,
    freeze_diff,
    freeze_ref_name,
    freeze_stage_ref_name,
    restore_freeze,
)
from forge_plan import (  # noqa: F401
    order_tasks,
    outcome_met,
    parse_effort_overrides,
    parse_plan_tasks,
)
from forge_receipts import (  # noqa: F401
    _clear_task_receipts,
    _read_base_commit,
    _read_deferrals,
    _read_halt,
    _read_latest_receipt,
    _read_models,
    _read_run_tasks,
    _read_seeded_findings,
    _read_specs,
    _read_started_at,
    annotate_ledger,
    ensure_forge_gitignore,
    latest_status,
    strip_ledger_annotation,
    update_run_progress,
    utc_iso,
    write_final_review_halt,
    write_final_review_receipt,
    write_receipt,
    write_run_json,
    _read_approved,
    _read_unverified,
    _read_widenings,
    aggregate_widenings,
    write_watch_launcher,
)


# --- worker dispatch --------------------------------------------------------


def _agents_dir():
    return os.environ.get("FORGE_AGENTS_DIR") or os.path.join(REPO_ROOT, "agents")


def contract_preamble(tier):
    """Worker-contract text: agents/<tier-agent>.md body with YAML frontmatter
    stripped. Missing source raises (a worker with no contract is a silent
    degradation)."""
    agent = CONTRACT_AGENT[tier]
    path = os.path.join(_agents_dir(), agent + ".md")
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError as e:
        raise RuntimeError("worker contract source missing: {}: {}".format(path, e))
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            return parts[2].strip()
    return text.strip()


def _render_event_line(event):
    """Map one ``codex exec --json`` event to a plain-text ``task-N-live.log``
    line, or ``None`` for an event with no textual content to show. Only
    ``item.completed`` events carry renderable text (the terminal state of one
    output item — ``item.started``/``item.updated`` are progress deltas on the
    same item, and rendering those too would duplicate the same text); every
    other event type here (``thread.started``, ``turn.started``,
    ``turn.completed``, ``turn.failed``, and any other control/bookkeeping
    event) is control-only and renders nothing — that is how a JSONL event
    stream becomes a live log with **zero raw JSON object lines** (the parity
    bar this function exists to meet, not an improvement over the old
    human-readable stream it replaces)."""
    if not isinstance(event, dict):
        return None
    etype = event.get("type")
    if etype == "item.completed":
        item = event.get("item") or {}
        item_type = item.get("item_type") or item.get("type")
        if item_type == "command_execution":
            lines = []
            command = item.get("command")
            if command:
                lines.append("$ {}".format(command))
            output = item.get("aggregated_output")
            if output:
                lines.append(output.rstrip("\n"))
            return "\n".join(lines) if lines else None
        # agent_message, reasoning, file_change, and any other item type this
        # runner doesn't specifically special-case: fall back to its own `text`
        # field when present (still zero raw JSON — a text field is a string).
        text = item.get("text")
        return text if text else None
    if etype == "error":
        message = event.get("message")
        return "error: {}".format(message) if message else None
    return None


def _pinned(tier, models):
    """``(model, effort, supported_efforts)`` for ``tier`` from the run's
    resolved ``models`` map (``run.json``'s shape). The runner resolves once at
    run start and threads the map to every dispatcher; a dispatcher never
    resolves a family itself, so a missing map or tier is an error."""
    if not models or tier not in models:
        raise RuntimeError(
            "no resolved model for tier '{}': dispatchers take the run's "
            "resolved models and never resolve a family".format(tier))
    m = models[tier]
    return m["model"], m["effort"], m["supported_efforts"]


def _models_from_resolution(res):
    """A ``forge_models.Resolution`` as ``run.json``'s ``models`` map."""
    return {
        tier: {"model": model, "effort": effort,
               "supported_efforts": list(res.supported_efforts[tier])}
        for tier, (model, effort) in res.models.items()
    }


def _check_effort_override(task_number, model, effort, supported):
    """An effort override or escalation bump outside the model's recorded
    ``supported_efforts`` is a contract error naming task, model and effort —
    never a silent fallback to another effort."""
    if effort not in supported:
        raise RuntimeError(
            "task {}: model {} does not support effort '{}' (supported: {})"
            .format(task_number, model, effort, ", ".join(supported)))


def dispatch_worker(task, brief_path, codex_bin, run_dir, threads=None,
                     effort_override=None, timeout=DEFAULT_TIMEOUT,
                     resume_thread=None, models=None):
    """One ``codex exec`` worker process, tier-pinned model/effort (``effort_
    override`` replaces only the effort, never the model, for a per-task
    ``--effort N=LEVEL`` bump). Cold (``resume_thread=None``): prompt = contract
    preamble + brief. Resumed (``resume_thread`` set to a prior ``codex exec``
    thread id): prompt = ``brief_path``'s content verbatim, no preamble — the
    resumed worker already holds the contract and the original brief from its
    cold-spawn attempt (Session continuity spec), so the caller passes a
    findings-only prompt file on a rework resume rather than the full brief.
    Argv is ``codex exec resume --json --output-last-message <path> -m <model>
    -c 'model_reasoning_effort="<effort>"' <thread_id> <prompt>`` on resume —
    tier pinning and last-message capture preserved exactly as on a cold spawn.
    Returns the exit code, last message, and the exact argv emitted. A hung
    process is killed at ``timeout`` seconds and reported as ``timed_out=True``
    — the caller treats that exactly like a failed iteration, never hangs the
    run. Dispatched with ``--json`` (never ``--ephemeral``); the captured
    ``thread_id`` (Codex mechanics spec) is written into ``threads`` under this
    task's worker role and also carried on the returned ``WorkerResult``.
    ``threads`` is optional — omitted (or None), a fresh dict is used and the
    captured id is simply not persisted anywhere the caller can see."""
    if threads is None:
        threads = {}
    model, effort, supported = _pinned(task.tier, models)
    if effort_override is not None:
        effort = effort_override
        _check_effort_override(task.number, model, effort, supported)
    with open(brief_path, "r", encoding="utf-8") as f:
        brief = f.read()
    last_msg_path = os.path.join(run_dir, "task-{}-worker-last.txt".format(task.number))
    if resume_thread:
        prompt = brief
        argv = [
            codex_bin,
            "exec",
            "resume",
            "--json",
            *forge_common.CODEX_ISOLATION_ARGS,
            "--output-last-message",
            last_msg_path,
            "-m",
            model,
            "-c",
            'model_reasoning_effort="{}"'.format(effort),
            resume_thread,
        ]
    else:
        preamble = contract_preamble(task.tier)
        prompt = preamble + "\n\n" + brief
        argv = [
            codex_bin,
            "exec",
            "--json",
            *forge_common.CODEX_ISOLATION_ARGS,
            "-m",
            model,
            "-c",
            "model_reasoning_effort={}".format(effort),
            "--output-last-message",
            last_msg_path,
        ]
    live_path = os.path.join(run_dir, "task-{}-live.log".format(task.number))
    events_path = os.path.join(run_dir, "task-{}-worker-events.jsonl".format(task.number))
    header = "── worker · codex exec{} · {} · {} ──".format(
        " resume" if resume_thread else "", model, effort
    )
    result = run_json_teed(
        argv, timeout=timeout, live_path=live_path, events_path=events_path,
        header=header, render_line=_render_event_line, stdin_text=prompt,
    )
    role = "task-{}-worker".format(task.number)
    if result.thread_id:
        threads[role] = result.thread_id
    if result.timed_out:
        return WorkerResult(
            exit_code=None, last_message="", argv=argv, timed_out=True,
            thread_id=result.thread_id, prompt=prompt,
        )
    last_message = ""
    if os.path.exists(last_msg_path):
        with open(last_msg_path, "r", encoding="utf-8") as f:
            last_message = f.read()
    return WorkerResult(
        exit_code=result.exit_code, last_message=last_message, argv=argv,
        thread_id=result.thread_id, prompt=prompt,
    )


def run_acceptance(task, cwd, live_path=None):
    """Run each acceptance command directly (shell) in ``cwd``; capture exit code
    and an output tail. Output is tee'd to ``live_path`` (the task's live log) so
    the monitor sees acceptance output scroll; ``live_path=None`` (unit calls)
    tees to os.devnull, preserving the returned tail either way. A timed-out
    command meets no outcome. ``passed`` is whether the clause's stated outcome
    was met (``forge_plan.outcome_met``) against the full output."""
    lp = live_path or os.devnull
    results = []
    for check in task.acceptance_checks:
        cmd = check.command
        header = "── acceptance ──\n$ {}".format(cmd)
        result = run_teed(
            cmd, shell=True, cwd=cwd, timeout=DEFAULT_TIMEOUT, live_path=lp, header=header
        )
        results.append(
            AcceptanceResult(
                command=cmd,
                outcome=check.stated,
                exit_code=result.exit_code if not result.timed_out else -1,
                output_tail=result.tail,
                passed=outcome_met(
                    check, result.exit_code, result.output, result.timed_out
                ),
            )
        )
    return results


def _dispatch_review_call(model, effort, preamble, packet_path, codex_bin, last_msg_path,
                           live_path, events_path, header, role, threads,
                           timeout=DEFAULT_TIMEOUT, resume_thread=None, cwd=None):
    """Shared plumbing for per-task and final reviewers: one ``codex exec`` call,
    prompt = review preamble + verdict instruction + packet; returns the parsed
    Verdict. Fail-loud on a crashed reviewer, a timed-out reviewer, or an
    unparseable verdict — never silently trusts or reuses stale output (Halt
    spec; ``parse_verdict`` never retries silently). The last-message file is
    cleared before the call so a prior attempt's verdict can never be re-read,
    and the reviewer's own exit code is checked (unlike a worker crash, a
    reviewer crash yields no verdict to judge, so it halts the run rather than
    consuming a rework iteration). A reviewer that hangs past ``timeout`` is
    handled the same way — it also yields no verdict to judge. Dispatched with
    ``--json`` (never ``--ephemeral``); the captured ``thread_id`` (Codex
    mechanics spec) is written into ``threads`` under ``role``. ``resume_thread``
    (Session continuity spec), when set, resumes that prior ``codex exec``
    thread instead of spawning cold — argv becomes ``codex exec resume --json
    --output-last-message <path> -m <model> -c 'model_reasoning_effort=
    "<effort>"' <thread_id> <prompt>``, tier pinning and last-message capture
    preserved exactly as on a cold spawn. The prompt (preamble + verdict
    instruction + packet) is unchanged by resuming — only the dispatch
    mechanics differ; scoping the packet itself down for a resumed verification
    lap is a separate concern (Delta-scoped verification packets).

    No sandbox override (Reviewer write discipline): the repository is
    fingerprinted (``forge_git.repo_fingerprint`` of ``cwd``, default the
    process cwd the child inherits) before the spawn and again on EVERY exit —
    verdict, non-zero exit or timeout — and a mismatch raises
    ``RepositoryChangedError`` before any other failure is reported, carrying
    the pre-review fingerprint as ``before`` and the post-review one as
    ``after``. A ``FingerprintError`` (git failed) propagates untouched. Neither
    is a RuntimeError, so the resume wrappers' fallback never swallows them."""
    cwd = cwd or os.getcwd()
    with open(packet_path, "r", encoding="utf-8") as f:
        packet = f.read()
    prompt = preamble + "\n\n" + REVIEW_VERDICT_INSTRUCTION + "\n\n" + packet
    if resume_thread:
        argv = [
            codex_bin,
            "exec",
            "resume",
            "--json",
            *forge_common.CODEX_ISOLATION_ARGS,
            "--output-last-message",
            last_msg_path,
            "-m",
            model,
            "-c",
            'model_reasoning_effort="{}"'.format(effort),
            resume_thread,
        ]
    else:
        argv = [
            codex_bin,
            "exec",
            "--json",
            *forge_common.CODEX_ISOLATION_ARGS,
            "-m",
            model,
            "-c",
            "model_reasoning_effort={}".format(effort),
            "--output-last-message",
            last_msg_path,
        ]
    if os.path.exists(last_msg_path):
        os.remove(last_msg_path)  # never re-read a prior attempt's message
    before = forge_git.repo_fingerprint(cwd)
    result = run_json_teed(
        argv, timeout=timeout, live_path=live_path, events_path=events_path,
        header=header, render_line=_render_event_line, stdin_text=prompt,
    )
    after = forge_git.repo_fingerprint(cwd)
    if after != before:
        changed = forge_git.RepositoryChangedError(
            forge_git.fingerprint_diff(cwd, before, after)
        )
        changed.before = before
        changed.after = after
        raise changed
    if result.thread_id:
        threads[role] = result.thread_id
    if result.timed_out:
        raise RuntimeError(
            "reviewer process ({} at effort {}) timed out after {}s without a "
            "usable verdict".format(model, effort, timeout)
        )
    if result.exit_code != 0:
        # The raw-stream tail survives (a non-JSON line is still teed into it),
        # so a crashed reviewer still names its cause.
        stderr_tail = (result.tail or "").strip()[:300]
        raise RuntimeError(
            "reviewer process ({} at effort {}) exited {} without a usable "
            "verdict{}".format(
                model,
                effort,
                result.exit_code,
                ": " + stderr_tail if stderr_tail else "",
            )
        )
    last_message = ""
    if os.path.exists(last_msg_path):
        with open(last_msg_path, "r", encoding="utf-8") as f:
            last_message = f.read()
    return parse_verdict(last_message)


def dispatch_reviewer(task, packet_path, codex_bin, run_dir, threads=None,
                       timeout=DEFAULT_TIMEOUT, resume_thread=None, cwd=None,
                       models=None):
    """Per-task reviewer via ``codex exec`` — fresh context at the *same tier as
    the task it reviews* (routed by TIER_MAP[task.tier]; reviewer strength never
    escalates past the task's own tier). Preamble = the tier agent's review
    paragraph. Returns the parsed Verdict. ``threads`` is optional — omitted
    (or None), a fresh dict is used and the captured thread id is not
    persisted anywhere the caller can see. ``resume_thread`` (Session
    continuity spec), when set, resumes that prior thread instead of spawning
    cold — the caller is responsible for the discovery-cold /
    verification-resumed rule; this function only carries out whichever mode
    it is asked for. ``cwd`` is the repository fingerprinted around the
    dispatch (default: the process cwd)."""
    if threads is None:
        threads = {}
    model, effort, _ = _pinned(task.tier, models)
    preamble = contract_preamble(task.tier)
    last_msg_path = os.path.join(run_dir, "task-{}-review-last.txt".format(task.number))
    live_path = os.path.join(run_dir, "task-{}-live.log".format(task.number))
    events_path = os.path.join(run_dir, "task-{}-reviewer-events.jsonl".format(task.number))
    header = "── review · codex exec{} · {} · {} ──".format(
        " resume" if resume_thread else "", model, effort
    )
    return _dispatch_review_call(
        model, effort, preamble, packet_path, codex_bin, last_msg_path,
        live_path, events_path, header, "task-{}-reviewer".format(task.number),
        threads, timeout=timeout, resume_thread=resume_thread, cwd=cwd,
    )


def dispatch_final_review(packet_path, codex_bin, run_dir, tier, threads=None,
                          timeout=DEFAULT_TIMEOUT, resume_thread=None, cwd=None,
                          models=None):
    """Whole-plan final review: one ``codex exec`` call at ``tier`` (TIER_MAP[tier]
    — the plan's highest task tier, not a pinned ceiling) with that tier's
    contract preamble against the whole-plan diff + spec. Returns the parsed
    Verdict; the header records the resolved model+effort. ``threads`` is
    optional — omitted (or None), a fresh dict is used and the captured
    thread id is not persisted anywhere the caller can see. ``resume_thread``
    accepted for interface parity with ``dispatch_reviewer`` (Session
    continuity spec); wiring it into ``run_final_review_loop`` is a later
    task's concern — this runner still dispatches this call cold unless a
    caller explicitly passes one. ``cwd`` is the repository fingerprinted
    around the dispatch (default: the process cwd)."""
    if threads is None:
        threads = {}
    model, effort, _ = _pinned(tier, models)
    preamble = contract_preamble(tier)
    last_msg_path = os.path.join(run_dir, "final-review-last.txt")
    live_path = os.path.join(run_dir, "final-review-live.log")
    events_path = os.path.join(run_dir, "final-reviewer-events.jsonl")
    header = "── final review · codex exec{} · {} · {} ──".format(
        " resume" if resume_thread else "", model, effort
    )
    return _dispatch_review_call(
        model, effort, preamble, packet_path, codex_bin, last_msg_path,
        live_path, events_path, header, "final-reviewer", threads, timeout=timeout,
        resume_thread=resume_thread, cwd=cwd,
    )


# --- contract checklist + coverage retry ------------------------------------


def _checklist_or_skip(builder, *args):
    """Call a forge_checklist builder (build_task_checklist / build_final_
    checklist). An empty checklist is a *runner-level* skip, not an error: a
    task with no ``**Tests:**``, no plan ``**Global Constraints:**``, and only
    command-only ``**Acceptance:**`` clauses is a legal plan (both fields are
    optional; spec sections stopped being a task-checklist source in #60) with no contract material for a reviewer to cover — forcing an
    error there would make legal plans unexecutable (Contract checklist spec,
    2026-08-21 amendment). forge_checklist.py's own CLI/library contract is
    unchanged: it still raises on an empty checklist; this only catches that
    specific raise at the runner boundary. Any other RuntimeError (an
    unresolvable ``**Spec:**`` name, a task declaring ``**Spec:**`` with no
    ``--spec`` given) is a genuine contract error and still propagates
    fail-loud. Returns ``(checklist_or_None, skipped)``."""
    try:
        return builder(*args), False
    except RuntimeError as e:
        if "is empty" in str(e):
            return None, True
        raise


def _coverage_retry_packet_path(packet_path, defects, run_dir, label):
    """Build the coverage-retry packet: the original packet plus a defects
    note naming exactly what's missing/unbacked, so the re-dispatched
    reviewer fixes only its coverage array. Written to a distinct path so the
    original packet (and its receipt) are untouched."""
    with open(packet_path, "r", encoding="utf-8") as f:
        packet = f.read()
    lines = [
        "",
        "",
        "## Coverage retry — your prior verdict's coverage array was invalid",
        "",
        "Fix these defects and resubmit your full verdict (unchanged apart "
        "from the corrected coverage array, unless a defect requires a real "
        "correction):",
        "",
    ]
    lines.extend("- {}".format(d) for d in defects)
    packet = packet.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    path = os.path.join(run_dir, "{}-coverage-retry.md".format(label))
    with open(path, "w", encoding="utf-8") as f:
        f.write(packet)
    return path


def _retry_defects_path(defects, run_dir, label):
    """The resumed-retry prompt: the defect list and the instruction to
    resubmit the full verdict — no packet, since the resumed reviewer already
    holds it (Coverage validation spec)."""
    lines = [
        "## Verdict retry — your prior verdict was invalid",
        "",
        "Fix these defects and resubmit your full verdict, changing only what "
        "the defects require:",
        "",
    ]
    lines.extend("- {}".format(d) for d in defects)
    path = os.path.join(run_dir, "{}-retry-defects.md".format(label))
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return path


def _verdict_defects(verdict, checklist, review_kind="discovery", citable=None,
                     classify_ctx=None, due_paths=()):
    """Every verdict validation defect for one dispatched verdict: coverage
    defects against ``checklist`` (skipped when ``checklist`` is falsy — the
    empty-checklist skip case, Contract checklist spec — OR when
    ``review_kind`` is "verification": coverage is required on discovery
    verdicts only, omitted on verification verdicts, and a verification
    verdict that carries coverage anyway is not penalized for it — Coverage
    on discovery only spec) plus location defects (``validate_locations`` —
    always checked on BOTH kinds, checklist or not; a contract-breaking
    finding with an absent or unparseable location is a defect regardless of
    whether this task has a checklist or which review kind this is). Both
    defect kinds are plain human-readable strings in the same shape, so they
    share one retry-once-then-contract-error mechanism (Location parsing
    spec, 2026-08-21 — reuses Phase 13's coverage retry rather than adding a
    second one).

    ``validate_finding_ids`` is checked on the same always-on terms as
    locations: a verdict naming two findings with one id is malformed on
    every review kind, with or without a checklist, because the id is the
    runner's only handle on a finding (carried/resolved convergence
    tracking, and the staged deferrals `defer --finding-id` selects
    from).

    ``validate_contract_refs`` (Task 4) is likewise checked on both review
    kinds, not gated to discovery like the full coverage sweep. It validates
    against ``citable`` — the wider citable-refs set (coverage items plus
    declared spec sections; Contract checklist: covering and citing are
    different acts), not ``checklist`` — because a per-task checklist no
    longer carries spec items at all, yet a finding must still be able to
    name the spec section it breaks. ``citable`` defaults to ``checklist``
    when the caller has nothing wider to offer (the final review, where the
    two sets coincide since spec sections are coverage items there). The
    function itself is the presence gate: it returns no defects when
    ``citable`` is falsy, exactly like ``validate_coverage``'s
    empty-checklist skip, so calling it unconditionally here is safe on a
    checklist-less task too.

    ``validate_repair_tasks`` is checked on both kinds as well: a finding the
    runner will classify pre-existing x contract-breaking must carry its
    ``repair_task``. ``classify_ctx`` is a callable returning the keyword
    arguments ``classify_findings`` will be given (``diff_text``, ``run_diff``,
    ``carried_ids``), so the rule reads the runner-derived provenance rather
    than the reviewer's claim; without it the emitted provenance is used.

    ``due_paths`` are the widened paths the packet listed for a ruling (Scope
    widening); the verdict's ``widenings`` must rule on exactly those — a
    missing, extra or duplicated path, an unknown ruling or an empty reason is
    a defect on both review kinds, a pass verdict included."""
    defects = (
        list(forge_dispose.validate_coverage(verdict, checklist, citable))
        if checklist and review_kind == "discovery" else []
    )
    defects += forge_dispose.validate_locations(verdict)
    ctx = classify_ctx() if classify_ctx is not None else {}
    # A scoped carried_from outside the packet's prior findings is a defect on
    # its own; the repair-task probe classifies the verdict and would raise on
    # it, so that probe waits for the retry's corrected verdict.
    carried_defects = forge_dispose.validate_carried_from(
        verdict, ctx.get("prior_identities", frozenset()))
    defects += carried_defects
    if not carried_defects and not forge_dispose.malformed_id_defects(verdict):
        defects += forge_dispose.validate_repair_tasks(verdict, **ctx)
    defects += forge_dispose.validate_finding_ids(verdict)
    defects += forge_dispose.validate_contract_refs(
        verdict, citable if citable is not None else checklist
    )
    defects += forge_dispose.validate_widenings(verdict, due_paths)
    return defects


def _review_with_coverage(dispatch_call, packet_path, checklist, run_dir, label,
                           review_kind="discovery", citable=None,
                           arm_retry_resume=None, classify_ctx=None,
                           due_paths=()):
    """Dispatch a review and validate its verdict against ``checklist``
    (coverage, discovery only), its findings' locations (both kinds), and its
    findings' ``contract_ref`` membership against ``citable`` (both kinds;
    defaults to ``checklist`` — see ``_verdict_defects``) via ``_verdict_
    defects``. Validate the first verdict; on any defects, re-dispatch
    **exactly once** with the defects named in the retry packet's prompt; a
    second invalid verdict is a contract error (raised, uncaught — same class
    as an unparseable verdict, never a halt). This is not a rework attempt:
    the caller must not advance the convergence attempt counter or touch
    ConvergenceState for the retry. When ``arm_retry_resume`` is given, the
    retry **resumes the reviewer that emitted the invalid verdict** (Session
    continuity spec): it is called to point the dispatch closure at the thread
    the first dispatch recorded, and the retry prompt is the defect list alone
    (``<label>-retry-defects.md``); the full packet plus defects
    (``<label>-coverage-retry.md``) is passed as ``fallback_path`` and is sent
    only if that resume fails and the closure falls back to a cold spawn.
    Without it, the retry is a cold dispatch of the coverage-retry packet.
    ``due_paths`` are the widened paths the packet asked a ruling on (see
    ``_verdict_defects``); the retry packet inherits the packet's
    ``## Widened files`` section with the rest of it.
    Returns ``(verdict, retried)``."""
    verdict = dispatch_call(packet_path)
    defects = _verdict_defects(
        verdict, checklist, review_kind, citable, classify_ctx, due_paths
    )
    if not defects:
        return verdict, False
    retry_path = _coverage_retry_packet_path(packet_path, defects, run_dir, label)
    if arm_retry_resume is None:
        verdict = dispatch_call(retry_path)
    else:
        arm_retry_resume()
        verdict = dispatch_call(
            _retry_defects_path(defects, run_dir, label), fallback_path=retry_path
        )
    defects = _verdict_defects(
        verdict, checklist, review_kind, citable, classify_ctx, due_paths
    )
    if defects:
        raise RuntimeError(
            "reviewer verdict still invalid after one retry: {}".format(
                "; ".join(defects)
            )
        )
    return verdict, True


# --- per-task execution & plan loop -----------------------------------------


def _fenced_diff(diff):
    """A diff fenced with a dynamic-length fence, so a diff line that is
    itself a ``` fence cannot close the block early. An empty diff renders
    ``(no changes)`` rather than an empty block — the reader must be told the
    delta is empty, not left to wonder whether it was omitted. One
    implementation behind every prompt that pastes a diff (the doc-sync brief
    and the reconciliation brief)."""
    body = diff if diff and diff.strip() else "(no changes)\n"
    if not body.endswith("\n"):
        body += "\n"
    longest_run = max(
        (len(m.group(0)) for m in re.finditer(r"`+", body)), default=0
    )
    fence = "`" * max(3, longest_run + 1)
    return fence + "diff\n" + body + fence + "\n"


def _resolution_delta(cwd, freeze_base):
    """Everything that changed while the task was paused: ``git diff
    <freeze_base>`` — the checkpoint the freeze was taken against, through to
    the current tree (Halt resolution: the worker resumes holding the
    resolution delta).

    ``freeze_base`` is READ FROM THE HALT RECORD, never recomputed from a
    HEAD that has since moved: the human's fix is normally a commit on top of
    that checkpoint, so a base taken now would render the delta empty — the
    one thing the resumed worker most needs to see.

    Must be called BEFORE ``restore_freeze``: afterwards the working tree
    also carries the frozen attempt, which is the worker's own paused work,
    not part of what changed around it. Returns ``""`` when no base was
    recorded (nothing to diff against)."""
    if not freeze_base:
        return ""
    return _git_diff(cwd, freeze_base)


# Why the run stopped, per halt class, in the resumed worker's own terms — the
# no-resolution branch of `_reconcile_brief`. `scope-decision` is absent by
# design: it poses a human question and gets its own prose below, whose
# prohibitions are load-bearing (they are the only thing standing between a
# resumed worker and laundering a human scope decision into an auto-repair).
# The other classes pose no question — the human has already acted — and
# telling their worker that clearing the halt "is not your job" would forbid
# exactly the work the resume exists to let it do.
HALT_CAUSE_FOR_WORKER = {
    "regression": "The run stopped on a `regression` halt: the acceptance "
                  "command went from green to red, or a widening already "
                  "resolved was rejected again.",
    "stuck": "The run stopped on a `stuck` halt: either a rework lap resolved "
             "nothing — the outstanding findings came back unchanged — or "
             "the same acceptance command failed first on two consecutive "
             "attempts.",
    "backstop": "The run stopped on a `backstop` halt: the attempt count "
                "reached the ceiling before the findings cleared.",
    "gate": "The run stopped on a `gate` halt: this run is in gate mode, "
            "where any reviewer finding stops it for a human rather than "
            "being auto-fixed.",
    # Legacy key: read from halt records written before Scope widening; no
    # code emits it any more.
    "repair-out-of-scope": "The run stopped on a `repair-out-of-scope` halt: "
                           "a repair modified or deleted a file outside this "
                           "task's own diff. Fix only files the task already "
                           "touched, or create new ones.",
    "scope-delete": "The run stopped on a `scope-delete` halt: a worker turn "
                    "deleted an existing file outside this task's declared "
                    "`**Files:**`. The human has restored the path or "
                    "approved the deletion. Never delete a file outside the "
                    "task's own files.",
    "worker-committed": "The run stopped on a `worker-committed` halt: a "
                        "worker turn committed, reset, amended, switched "
                        "branch or detached HEAD. Workers never commit; the "
                        "human has kept, rewritten or dropped what the "
                        "worker left, and the commits that remain are part "
                        "of the checkpoint you are resuming from. Never "
                        "commit.",
    "reviewer-wrote": "The run stopped on a `reviewer-wrote` halt: the "
                      "reviewer changed the repository during its review, so "
                      "its verdict was discarded. The tree you are resuming "
                      "holds only your own earlier work; nothing the "
                      "reviewer wrote was kept.",
}


def _reconcile_brief(task, run_dir, restored, resolution_delta, frozen_diff,
                     finding, halt_reason=None):
    """The reconciliation section appended to a resumed halted task's first
    worker brief (Halt resolution: the paused task resumes against the fixed
    tree rather than restarting from scratch).

    ``restored`` is ``restore_freeze``'s own return value, never a guess from
    which files changed: ``True`` states the frozen work is back in the
    working tree and the worker decides whether to keep, adjust, or discard
    it; ``False`` means the replay conflicted (or there was nothing to
    freeze) and the task restarts from the clean checkpoint, with
    ``frozen_diff`` supplied as reference text that is explicitly NOT
    applied. A conflict is the signal that the fix invalidated the work, not
    an error, and the runner never resolves one.

    ``finding`` is the halt record entry — or a list of them, or a bare
    summary string — that the human ACTUALLY resolved, each stamped with its
    ``resolution`` (``repair`` | ``defer``); naming it is what tells the
    worker which question was answered. It must never be handed the record's
    whole finding list: a resume can carry no ``--resolve`` at all (the
    exemption is opt-in), and listing an unanswered scope finding as resolved
    would tell the worker the tree was fixed for a question nobody answered.
    An empty list is therefore a real state, and says so.

    That empty case is CLASS-AWARE (``halt_reason``). On a
    ``scope-decision`` halt it names the consequence — this task will halt
    again — and stops there. It must never offer a way out of that halt: the
    only way a worker could clear a pre-existing scope finding is to edit
    code the plan never claimed, which would reclassify the finding as
    in-diff, flip its disposition from ``halt`` to ``fix``, and launder the
    human's scope decision into an auto-repair through the rework loop. The
    runner dispatches no repair of its own — the decision and the edit both
    stay with the human (Halt resolution) — so the brief says so outright,
    and the ``repair``/``defer`` glosses are prohibitions for the same
    reason.

    Every other class freezes and resumes the same way but poses no scope
    question, so that text is false for it in every clause — and its "this
    task will halt on them again / clearing it is not your job" would forbid
    the work the resume exists to let the worker do. Those get
    ``HALT_CAUSE_FOR_WORKER``'s truthful one-liner instead. An absent or
    unrecognized ``halt_reason`` (a halt record written before the class was
    persisted) falls back to the scope-decision text: over-restricting a
    worker costs a lap, while wrongly licensing the pre-existing edit costs
    the human's decision. ``resolution_delta`` rides every path.

    The section is also written to ``run_dir`` as ``task-<N>-reconcile.md``,
    like ``_resume_findings_prompt``'s prompt file, so the run dir records
    what the resumed worker was actually told. Returns the section text."""
    findings = finding if isinstance(finding, (list, tuple)) else [finding]
    resolved_lines = []
    for entry in findings:
        if entry is None:
            continue
        if isinstance(entry, dict):
            gloss = {
                "repair": " — the human has already made this fix. Do not "
                          "make it again and do not extend it: check that it "
                          "holds, and work only the task as written",
                "defer": " — the human has filed this for later. Do not fix "
                         "it: leave it exactly as it stands",
            }.get(entry.get("resolution"), "")
            resolved_lines.append(
                "- {} ({}) — {}{}".format(
                    entry.get("identity") or entry.get("id", "?"),
                    entry.get("resolution", "resolved"),
                    entry.get("summary", ""), gloss,
                )
            )
        else:
            resolved_lines.append("- {}".format(entry))
    lines = ["## Resumed after a halt — reconcile before continuing", ""]
    if resolved_lines:
        lines.extend([
            "This task was paused for a human decision. The decision has been "
            "made and the run is resuming; nothing about the task's own "
            "contract above has changed.",
            "",
            "### Resolved finding(s)",
            "",
        ])
        lines.extend(resolved_lines)
        lines.append("")
    elif halt_reason in HALT_CAUSE_FOR_WORKER:
        lines.extend([
            "{} The human has acted on it and the run is resuming — the "
            "tree, the plan, or this task's routing may have changed while "
            "it was paused. Work the task as written; nothing about its "
            "contract above has changed.".format(
                HALT_CAUSE_FOR_WORKER[halt_reason]
            ),
            "",
        ])
    else:
        lines.extend([
            "This task was paused for a human decision, and the run is "
            "resuming with NO finding resolved — nothing was passed to "
            "`--resolve` this invocation. The review's scope findings still "
            "stand, and this task will halt on them again. That halt is the "
            "correct outcome and clearing it is not your job. Do not edit "
            "pre-existing code the plan never claimed: the decision to make "
            "that edit, and the edit itself, belong to the human. Work the "
            "task as written; nothing about its contract above has changed.",
            "",
        ])
    if restored:
        lines.extend([
            "### Your paused work — RESTORED to the working tree",
            "",
            "The attempt you were part-way through has been replayed onto the "
            "current checkpoint and is in the working tree now. Read it, then "
            "decide: proceed unchanged, adjust it, or discard and rebuild. "
            "That judgment is yours to make and is a proposal, not a verdict "
            "— this task's own review still runs against the result.",
            "",
        ])
    elif frozen_diff and frozen_diff.strip():
        lines.extend([
            "### Your paused work — NOT restored (reference only)",
            "",
            "The paused attempt did not replay cleanly onto the fixed tree, "
            "so it was not applied: the working tree is at the last committed "
            "checkpoint. A conflict is the signal that the fix invalidated "
            "the work, not an error. The attempt is reproduced below as "
            "reference — reuse what still holds, and rebuild the rest.",
            "",
            _fenced_diff(frozen_diff),
        ])
    else:
        lines.extend([
            "### Your paused work — nothing was frozen",
            "",
            "The paused attempt had made no change to the tree, so there was "
            "nothing to freeze. Start the task from the checkpoint.",
            "",
        ])
    lines.extend([
        "### Resolution delta — what changed while this task was paused",
        "",
        _fenced_diff(resolution_delta),
    ])
    section = "\n".join(lines).rstrip("\n") + "\n"
    path = os.path.join(run_dir, "task-{}-reconcile.md".format(task.number))
    with open(path, "w", encoding="utf-8") as f:
        f.write(section)
    return section


@dataclass
class HaltResume:
    """What a resumed ``scope-decision`` halt hands ``execute_task``: the
    replay outcome (``restored`` — ``restore_freeze``'s own return value),
    the two texts the reconciliation brief is built from, the halt record's
    outstanding findings, and the convergence state to continue from.

    ``attempt`` is the attempt number the halt happened on, so the resumed
    task continues the count instead of restarting it — a halt must not
    silently reset the attempt backstop. ``state`` is the halt record's
    deserialized ConvergenceState, so the regression rule still sees the
    resolved ids recorded before the pause. ``findings`` holds only the
    record entries the human RESOLVED this invocation, each stamped with its
    ``resolution`` — never the record's whole finding list (see
    ``_reconcile_brief``).

    ``halt_reason`` is the halt record's class, carried so the reconciliation
    brief can tell the worker the truth about why it was paused: every class
    freezes and resumes, but only ``scope-decision`` poses a question, and
    only its brief may forbid clearing the halt (see
    ``HALT_CAUSE_FOR_WORKER``)."""

    restored: bool
    resolution_delta: str
    frozen_diff: str
    findings: list = field(default_factory=list)
    attempt: int = 0
    state: ConvergenceState = field(default_factory=ConvergenceState)
    halt_reason: str | None = None


def _in_git_work_tree(cwd):
    """True inside a git work tree, False when ``cwd`` is not a repository
    (or git is absent) — the one case where widening detection does not
    apply. Any other git failure raises RuntimeError naming the cause."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--is-inside-work-tree"], cwd=cwd,
            capture_output=True, text=True)
    except OSError:
        return False
    if proc.returncode == 0:
        return proc.stdout.strip() == "true"
    if "not a git repository" in proc.stderr:
        return False
    raise RuntimeError(
        "widening detection: git rev-parse --is-inside-work-tree failed in "
        "{}: {}".format(cwd, proc.stderr.strip()))


def _git_out(cwd, args, what, ok_codes=(0,)):
    """``(returncode, stdout)`` of ``git <args>`` in ``cwd``; RuntimeError
    naming ``what`` and the cause when git cannot run or exits with a code
    outside ``ok_codes`` — a git failure inside the checkpoint machinery is a
    contract error, never a skipped check."""
    try:
        proc = subprocess.run(
            ["git", *args], cwd=cwd, capture_output=True, text=True)
    except OSError as e:
        raise RuntimeError("{}: failed to invoke git: {}".format(what, e))
    if proc.returncode not in ok_codes:
        raise RuntimeError("{}: git {} failed in {}: {}".format(
            what, " ".join(args), cwd, proc.stderr.strip()))
    return proc.returncode, proc.stdout


def _current_branch(cwd, what):
    """The full ref ``HEAD`` is attached to (``refs/heads/<name>``), or None
    for a detached ``HEAD``."""
    code, out = _git_out(
        cwd, ["symbolic-ref", "--quiet", "HEAD"], what, ok_codes=(0, 1))
    return out.strip() if code == 0 else None


def _carry_task_timing(prior_summary):
    """``(first_started_at, active_secs)`` for a task a resumed invocation
    starts again: the first start survives, and the prior invocation's closed
    segment (``started_at``..``ended_at``) is added to the active time it
    already carried. A segment with no ``ended_at`` (the process died
    mid-task) has no known end and adds nothing."""
    first = prior_summary.get("first_started_at") or prior_summary.get("started_at")
    active = prior_summary.get("active_secs") or 0
    start = _parse_utc_iso(prior_summary.get("started_at"))
    end = _parse_utc_iso(prior_summary.get("ended_at"))
    if start is not None and end is not None and end >= start:
        active += int(end - start)
    return first, active


def _parse_utc_iso(value):
    """Seconds since the epoch for a run.json ``...Z`` timestamp, or None."""
    if not value:
        return None
    return datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(
        tzinfo=datetime.timezone.utc).timestamp()


def _record_checkpoint(cwd, plan_path=None):
    """The stage checkpoint (Scope widening, The checkpoint): ``HEAD`` — its
    commit sha and the branch it is attached to — recorded once per stage per
    invocation, just before the stage's first worker dispatch. ``None`` outside
    a git work tree, where there is nothing to compare against. Detection and
    the worker-commit check use this value for every later turn of the stage;
    ``HEAD`` is never re-read for detection. With ``plan_path``, an in-repo
    plan absent at the checkpoint (ignored, untracked, deleted) is a contract
    error raised here, before any worker is dispatched."""
    if not _in_git_work_tree(cwd):
        return None
    sha = _git_head(cwd)
    if sha is None:
        raise RuntimeError(
            "widening detection: cannot read HEAD in {} — a git failure "
            "inside a repository is never a skipped check".format(cwd))
    if plan_path is not None:
        forge_dispose.require_plan_at_checkpoint(cwd, plan_path, sha)
    return {"sha": sha,
            "branch": _current_branch(cwd, "recording the checkpoint")}


def _worker_commit_check(cwd, checkpoint):
    """After a worker turn: ``None`` when ``HEAD`` is the stage's checkpoint on
    the branch it was recorded on, else the ``worker_committed`` halt-record
    block — the recorded and current ``HEAD`` and branch and every commit
    between them (A worker commit halts). Covers an added commit, a reset, an
    amend, a branch switch and a detached ``HEAD``. Moves no ref."""
    what = "worker-commit check"
    _, out = _git_out(cwd, ["rev-parse", "HEAD"], what)
    head = out.strip()
    branch = _current_branch(cwd, what)
    if head == checkpoint["sha"] and branch == checkpoint["branch"]:
        return None
    _, out = _git_out(
        cwd, ["rev-list", "--reverse", "{}..{}".format(checkpoint["sha"], head)],
        what)
    return {
        "recorded_head": checkpoint["sha"],
        "recorded_branch": checkpoint["branch"],
        "current_head": head,
        "current_branch": branch,
        "commits": out.split(),
    }


def _worker_committed_guidance(record, who):
    """The halt's one-line cause and the human's next step."""
    def where(branch):
        return branch if branch else "a detached HEAD"
    commits = ", ".join(record["commits"]) or "(none: HEAD was moved back)"
    return (
        "worker-committed: {} changed the repository's history — HEAD was "
        "{} on {} and is now {} on {}; commits between them: {}. Workers "
        "never commit. Nothing was moved or discarded: keep, rewrite or drop "
        "the commit(s), then re-invoke — the resumed run records a fresh "
        "checkpoint that contains whatever you keep.".format(
            who, record["recorded_head"], where(record["recorded_branch"]),
            record["current_head"], where(record["current_branch"]), commits))


def _widenings_record(run_dir, task_number=None):
    """The worker's widening record path (Scope widening, The worker's record):
    ``task-<N>/widenings.json`` in the run dir, or ``final/widenings.json`` for
    the final-review fixer. Absolute, because a worker runs in the repository,
    not the run dir's parent; its directory is created here so a worker can
    simply write the file."""
    scope_dir = "final" if task_number is None else "task-{}".format(task_number)
    path = os.path.join(os.path.abspath(run_dir), scope_dir, "widenings.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def _is_widen_finding(finding):
    """True for the fix finding the runner raises for a rejected widening
    (identity ``<scope>:widen:<path>``)."""
    return _local_id(finding.identity or "").startswith("widen:")


def _rework_line(finding, record_path):
    """One outstanding finding as the worker is told it. A rejected
    widening's own summary is only the reviewer's reason, so it is framed with
    the path and the two ways out (Scope widening, Rulings); every other
    finding is its summary."""
    if _is_widen_finding(finding):
        return (
            "Widening of `{}` was rejected: {} — revert the edit and solve "
            "the need inside the task's files, or keep it and state a better "
            "justification in your widenings record ({}).".format(
                finding.file, finding.summary, record_path)
        )
    return finding.summary


def _scope_delete_guidance(paths, scope_label):
    """The halt text for a ``scope-delete`` halt: the deleted paths, and what
    the human does before re-invoking. ``--resolve`` is not accepted."""
    return (
        "scope-delete: {} deleted existing file(s) outside its declared "
        "files: {}. The human restores the path(s) or approves the deletion "
        "before re-invoking; `--resolve` does not apply to this halt.".format(
            scope_label, ", ".join(paths))
    )


def _widening_defect_finding(defects, record_path):
    """A widening-record defect as the turn's execution failure, naming every
    defective entry (Scope widening, The worker's record)."""
    return _execution_failure_finding(
        "The widenings record at {} is defective, so this turn was not "
        "reviewed — fix it and resubmit: {}".format(
            record_path, "; ".join(defects)))


def _brief_for(task, plan_path, spec_path, run_dir, attempt, findings,
               reconcile=None):
    """Write the worker brief for one attempt and return its path + SHA-256. On a
    rework attempt (findings non-empty) the outstanding findings are appended so
    the re-dispatched worker sees exactly what to fix; the SHA covers that text.

    ``reconcile`` (``_reconcile_brief``'s section, or None) is appended the
    same way on the first attempt of a task resumed from a ``scope-decision``
    halt. It is appended to the FULL brief rather than replacing it: a
    resumed run never carries a thread across invocations, so this worker is
    a cold spawn that holds none of the task's contract yet (Halt
    resolution / Session continuity)."""
    brief = eb.build_brief(
        plan_path, task.number, spec_path,
        widenings_record=_widenings_record(run_dir, task.number))
    if findings:
        lines = ["", "", "## Rework — address these findings before resubmitting", ""]
        lines.extend("- {}".format(f) for f in findings)
        brief = brief.rstrip("\n") + "\n" + "\n".join(lines) + "\n"
    if reconcile:
        brief = brief.rstrip("\n") + "\n\n\n" + reconcile
    brief_path = os.path.join(
        run_dir, "task-{}-attempt-{}-brief.md".format(task.number, attempt)
    )
    with open(brief_path, "w", encoding="utf-8") as f:
        f.write(brief)
    sha = hashlib.sha256(brief.encode("utf-8")).hexdigest()
    return brief_path, sha


def _resume_findings_prompt(findings, run_dir, task, attempt):
    """Rework-resume prompt: the outstanding findings **only** — no brief
    re-paste, no spec (Session continuity spec). The resumed worker already
    holds the full brief and contract preamble from its cold-spawn attempt; a
    fixer with memory fixes the cause instead of patching the symptom, and
    re-pasting the brief here would defeat that. Overwritten fresh each
    resumed attempt, like ``_brief_for``'s brief."""
    lines = ["## Rework — address these findings before resubmitting", ""]
    lines.extend("- {}".format(f) for f in findings)
    prompt = "\n".join(lines) + "\n"
    # Every worker brief names its record path, resumed ones included.
    prompt += eb.widenings_section(_widenings_record(run_dir, task.number))
    path = os.path.join(
        run_dir, "task-{}-attempt-{}-resume-prompt.md".format(task.number, attempt)
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(prompt)
    return path


def _execution_failure_finding(detail):
    """An execution failure (worker crash/timeout, acceptance non-zero) as an
    implicit fix-retry finding: disposition ``fix`` so the attempt cannot converge
    to pass, but no provenance/impact so it never defers, scope-halts, or counts as
    a carried (stuck) review finding — only the regression (green->red) and
    backstop rules apply (Rework loop & convergence). ``detail`` is the reattempt
    guidance appended to the next brief and surfaced as the outstanding finding."""
    return Finding(
        id="exec-failure", summary=detail, file=None, lines=None,
        provenance=None, impact=None, disposition="fix",
        identity="exec-failure",
    )


def _seed_record(finding):
    """The shape of a prior finding placed in any review packet — a seed on
    the final discovery lap, an outstanding finding on a verification lap:
    its ``finding_to_dict`` with ``id`` set to the runner-stamped identity and
    ``carried_from`` cleared. The reviewer sees the identity as the prior id,
    so a finding it carries from that one keeps the identity (and any
    approval) it was raised under."""
    record = finding_to_dict(finding)
    record["id"] = finding.identity
    record["carried_from"] = None
    return record


def _prior_identities(prior_findings):
    """The ``identity`` of every prior finding dict placed in a review packet —
    the only scoped ``carried_from`` values the review may keep. Raises
    ValueError naming the entry when one lacks it (parsers-fail-loud: seeds and
    outstanding findings are both stamped, so a missing identity is a caller
    bug, never something to guess)."""
    identities = set()
    for entry in prior_findings or []:
        identity = entry.get("identity") if isinstance(entry, dict) else None
        if not identity:
            raise ValueError(
                "prior finding {!r} has no `identity`".format(
                    entry.get("id") if isinstance(entry, dict) else entry))
        identities.add(identity)
    return frozenset(identities)


def _local_id(identity):
    """The reviewer-local part of a ``<scope>:<id>`` identity."""
    return identity.partition(":")[2]


def _resolve_identity(name, outstanding):
    """Resolve a ``--resolve`` name to an outstanding finding identity: ``name``
    itself when it is one, else the one identity whose local part is ``name``.
    Raises RuntimeError listing the outstanding identities when nothing
    matches, and naming each candidate when several do — never guesses a
    scope."""
    outstanding = list(outstanding)
    if name in outstanding:
        return name
    matches = [i for i in outstanding if _local_id(i) == name]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise RuntimeError(
            "--resolve names {} that no halt record carries — outstanding "
            "identities: {}".format(name, ", ".join(sorted(outstanding)) or "(none)"))
    raise RuntimeError(
        "--resolve {} is ambiguous: {} all carry it — name one by its full "
        "identity".format(name, ", ".join(sorted(matches))))


def _check_halt_identities(halt_record, run_dir):
    """A halt record whose findings lack ``identity`` predates the scoped-id
    rule; resuming against it raises naming run.json rather than guessing a
    scope (parsers-fail-loud)."""
    for f in (halt_record or {}).get("findings") or []:
        if not (isinstance(f, dict) and f.get("identity")):
            raise RuntimeError(
                "{}: the halt record's finding {!r} has no `identity` — it "
                "was written before findings were review-scoped, so its scope "
                "cannot be guessed; re-run the halted task from a fresh run "
                "directory".format(
                    os.path.join(run_dir, "run.json"),
                    f.get("id") if isinstance(f, dict) else f))


def execute_task(task, plan_path, spec_path, run_dir, codex_bin, cwd, threads,
                  effort_override=None, timeout=DEFAULT_TIMEOUT, autofix_mode="auto",
                  run_base=None, seeded_findings=None, approved_ids=frozenset(),
                  resume=None, halt_out=None, checkpoint=None, models=None):
    """Run one task through the convergence rework loop: worker -> acceptance ->
    (standard/complex) reviewer -> classify -> convergence_decision, backed by a
    per-task ConvergenceState. Each attempt yields ``pass`` (done), ``rework``
    (re-dispatch the worker with the outstanding fix findings appended to the
    brief and carried into the re-review packet), or ``halt`` (escalate with a
    halt reason + any drafted repair task). An execution failure (worker
    crash/timeout, acceptance non-zero) preempts the reviewer and is treated as an
    implicit fix-retry finding — never defers or scope-halts, but counts for
    regression (green->red) and the backstop. ``autofix_mode`` ``gate``
    short-circuits any reviewer finding to a halt. ``effort_override`` (from a
    per-task ``--effort N=LEVEL`` CLI flag) replaces only this task's worker
    effort, never the reviewer's. ``threads`` is the run-wide per-role
    ``codex exec`` session-id map (Codex mechanics spec); this task's worker
    and reviewer dispatches write their captured thread ids into it in
    place. ``run_base`` (the run-start HEAD, optional) lets each review's
    classify_findings call compute the run's cumulative diff
    (``git diff <run_base>``) alongside this review's own diff, so provenance
    is three-way (in-diff/in-run/pre-existing; In-run provenance and the seed
    disposition spec) — omitted (None), provenance stays exactly the two-way
    classification from before that spec. ``carried_ids=state.carried_ids`` is
    passed on every classify_findings call (the prior attempt's outstanding
    fix-finding set, read before this attempt's ``advance_state`` runs) so a
    reviewer-labeled ``convergence: "resolved"`` finding against a tracked id
    is honored (Convergence label honored spec) instead of being silently
    re-dispositioned. ``seeded_findings`` (optional; a list the caller
    accumulates across every task in the run) receives one
    ``finding_to_dict`` entry per ``seed``-dispositioned finding this task's
    review produces — logged, never reworked, never halted on.

    ``approved_ids`` (finding identities a human resolved with
    ``--resolve``) threads into every ``convergence_decision`` call, exempting
    those findings from the scope-decision halt for the remainder of the run
    — and from that step alone: gate mode and the regression rule still see
    them (Halt resolution: approved findings).

    ``resume`` (a ``HaltResume``, or None) resumes this task from a frozen
    ``scope-decision`` halt: the attempt counter and ConvergenceState
    continue from the record rather than restarting, and the first attempt's
    brief carries ``_reconcile_brief``'s section. Continuity decisions
    (worker/reviewer session resume, the pre-repair snapshot) key off the
    LAP within this invocation, not the absolute attempt number: a resumed
    run holds no session from the halted one, so its first lap is a cold
    spawn exactly like any other first attempt, and its review is a cold
    discovery review that is never told the work was frozen
    (``discovery-review-is-cold``).

    ``halt_out`` (a dict, or None) is filled in on a halt with the record the
    caller needs to freeze and persist: ``attempt``, ``halt_reason``, the
    outstanding findings as dicts, the drafted ``repair_task``, and the
    serialized ConvergenceState as of this attempt. An out-parameter for the
    same reason ``threads``/``seeded_findings`` are: the caller owns run.json,
    and TaskOutcome is the loop's summary shape, not a run-state record.

    ``checkpoint`` (``_record_checkpoint``'s value, or None to record it now,
    before the first worker dispatch) is the stage checkpoint: the task's
    review base, the origin of every widening comparison, and the ``HEAD`` every
    worker turn must leave untouched (``worker-committed``). It is held across
    every rework lap and never re-read."""
    model, effort, _ = _pinned(task.tier, models)
    if effort_override is not None:
        effort = effort_override
    # The stage checkpoint: HEAD (sha and branch) recorded once, before the
    # first worker dispatch, and held across every rework lap. A task's
    # checkpoint is its review base — the prior task's commit, the run-start
    # commit for task 1 — so `git diff <review_base>` isolates this task's own
    # changes — and the origin of every widening comparison (Scope widening).
    # None outside a git repo, where neither applies.
    if checkpoint is None:
        checkpoint = _record_checkpoint(cwd, plan_path)
    review_base = (
        checkpoint["sha"] if checkpoint and task.tier != "trivial" else None)
    detect_base = checkpoint["sha"] if checkpoint else None
    widen_record = _widenings_record(run_dir, task.number)
    scope = "t{}".format(task.number)
    state = resume.state if resume is not None else ConvergenceState()
    # Attempts already spent before a halt: the resumed task continues the
    # count so the backstop is not reset by the pause (Halt resolution).
    attempt_offset = resume.attempt if resume is not None else 0
    findings_carry = []     # outstanding fix-finding summaries -> next brief
    prior_findings = []     # outstanding fix findings (dicts) -> next re-review packet
    live_path = os.path.join(run_dir, "task-{}-live.log".format(task.number))
    worker_role = "task-{}-worker".format(task.number)
    reviewer_role = "task-{}-reviewer".format(task.number)
    review_attempts = 0     # count of REVIEWS actually dispatched (may lag `attempt`
                             # when an execution failure preempted a review) — this,
                             # not `attempt`, decides discovery (0) vs verification (>0)

    attempt = attempt_offset
    while True:
        attempt += 1
        lap = attempt - attempt_offset   # 1-based within THIS invocation
        reconcile = None
        if resume is not None and lap == 1:
            reconcile = _reconcile_brief(
                task, run_dir, resume.restored, resume.resolution_delta,
                resume.frozen_diff, resume.findings,
                halt_reason=resume.halt_reason,
            )
        brief_path, brief_sha = _brief_for(
            task, plan_path, spec_path, run_dir, attempt, findings_carry,
            reconcile=reconcile,
        )
        update_run_progress(run_dir, task.number, "worker")
        # Rework laps (attempt > 1) resume the worker with the outstanding
        # findings alone (Session continuity spec) — a fixer with memory fixes
        # the cause instead of patching the symptom. A missing thread id (the
        # cold spawn never captured one) or a resume that fails outright
        # (non-zero exit, missing session, context overflow) falls back to
        # exactly one cold spawn with the full brief; the fallback is recorded
        # on this attempt's receipt, never fatal (Continuity scope and failure).
        worker_resume_thread = threads.get(worker_role) if lap > 1 else None
        worker_resume_fallback = lap > 1 and worker_resume_thread is None
        # Pre-repair snapshot (Delta-scoped verification packets spec): every
        # rework lap dispatches a repair (resumed worker, or its cold
        # fallback below) — snapshot the tree just before that dispatch so a
        # later verification packet's delta is `forge_git.repair_delta` against
        # the snapshot, scoped to this repair alone rather than the task's whole
        # accumulated diff. Never taken on attempt 1 (nothing has repaired
        # anything yet); never mutates the working tree.
        repair_snapshot = forge_git.snapshot_tree(cwd) if lap > 1 else None
        if worker_resume_thread:
            resume_prompt_path = _resume_findings_prompt(
                findings_carry, run_dir, task, attempt
            )
            worker = dispatch_worker(
                task, resume_prompt_path, codex_bin, run_dir, threads,
                effort_override=effort_override, timeout=timeout,
                resume_thread=worker_resume_thread, models=models,
            )
            if worker.timed_out or worker.exit_code != 0:
                worker_resume_fallback = True
                threads.pop(worker_role, None)  # stale session; don't retry it later
                worker = dispatch_worker(
                    task, brief_path, codex_bin, run_dir, threads,
                    effort_override=effort_override, timeout=timeout,
                    models=models,
                )
        else:
            worker = dispatch_worker(
                task, brief_path, codex_bin, run_dir, threads,
                effort_override=effort_override, timeout=timeout, models=models,
            )
        # After every worker turn, before detection: HEAD must still be the
        # stage's checkpoint on the branch it was recorded on, else the task
        # halts `worker-committed` (Scope widening, A worker commit halts).
        worker_committed = (
            _worker_commit_check(cwd, checkpoint) if checkpoint else None)
        # Widening detection (Scope widening) runs after every worker turn,
        # whether or not it crashed or its acceptance passes, and before
        # either is acted on — through the one implementation, from the
        # checkpoint. A git failure raises RuntimeError (a contract error),
        # never a skipped check.
        widen = None
        if detect_base is not None and worker_committed is None:
            widen = forge_dispose.scope_widenings(
                cwd, plan_path, spec_path, scope, detect_base, detect_base,
                state, widen_record)
            forge_dispose.prune_accepted_widenings(state, widen)
        deleted = list(widen.deleted) if widen else []

        if worker_committed is not None:
            acceptance = []   # the tree is not the attempt a commit hides
        else:
            update_run_progress(run_dir, task.number, "acceptance")
            acceptance = run_acceptance(task, cwd, live_path)

        worker_ok = worker.exit_code == 0 and not worker.timed_out
        acc_ok = all(r.passed for r in acceptance)

        review_verdict = None
        findings = []       # classified Finding objects for this attempt
        cause = None        # short human-readable cause for an execution failure
        coverage_skipped = None  # None: no review this attempt (unchanged)
        coverage_retry = False
        reviewer_resume_fallback = False
        reviewer_wrote = None  # RepositoryChangedError when the reviewer wrote
        rejected = []       # fix findings raised for rejected widenings
        failed_acceptance = None  # first failing clause's command, when acceptance is the execution failure

        if worker_committed is not None:
            # A worker commit halts before detection, acceptance or review.
            # No finding: the halt is the whole outcome.
            cause = _worker_committed_guidance(
                worker_committed, "task {}'s worker".format(task.number))
        elif deleted:
            # An out-of-scope deletion halts here, before any rework or
            # review, whatever else the turn did (Scope widening, Deletion
            # halts). No finding: the halt is the whole outcome.
            cause = _scope_delete_guidance(deleted, "task {}".format(task.number))
        elif worker.timed_out:
            cause = "worker timed out after {}s".format(timeout)
            findings = [_execution_failure_finding(
                "Prior worker attempt timed out after {}s with no usable result — "
                "reattempt the task.".format(timeout))]
        elif not worker_ok:
            cause = "worker exited {}".format(worker.exit_code)
            findings = [_execution_failure_finding(
                "Prior worker attempt exited {} with no usable result — reattempt "
                "the task.".format(worker.exit_code))]
        elif not acc_ok:
            failed = next(r for r in acceptance if not r.passed)
            failed_acceptance = failed.command
            cause = "acceptance failed: {}".format(failed.command)
            findings = [_execution_failure_finding(
                "Acceptance command `{}` did not meet its stated outcome `{}` "
                "(exit {}). Output tail:\n{}".format(
                    failed.command, failed.outcome, failed.exit_code,
                    failed.output_tail))]
        elif widen is not None and widen.record_defects:
            cause = "widenings record defective: {}".format(
                "; ".join(widen.record_defects))
            findings = [_widening_defect_finding(widen.record_defects, widen_record)]
        elif task.tier != "trivial":
            # Trivial tier: acceptance is the whole verification. Standard/complex:
            # a reviewer judges the diff against the spec, and the runner verifies
            # provenance against that same diff and derives each finding's
            # disposition (the matrix) — the reviewer proposes, the runner decides.
            if review_base is None:
                raise RuntimeError(
                    "cannot generate review packet for task {}: cwd is not a git "
                    "repository".format(task.number)
                )
            update_run_progress(run_dir, task.number, "review")
            checklist, coverage_skipped = _checklist_or_skip(
                forge_checklist.build_task_checklist, plan_path, spec_path,
                task.number,
            )
            # citable_refs is wider than checklist: this task's coverage
            # items plus the spec:<heading> id of every section its **Spec:**
            # line names — a finding may cite a spec section it must never
            # be asked to render coverage on (Contract checklist: covering
            # and citing are different acts). Never raises "is empty" (no
            # skip semantics needed — validate_contract_refs already treats
            # a falsy citable set as nothing to check).
            citable = forge_checklist.citable_refs(
                plan_path, spec_path, task.number,
            )
            # The widenings due a ruling this lap ride in the packet; the
            # verdict must rule on exactly those paths.
            widened_text = forge_dispose.render_widened_section(widen) if widen else ""
            due_paths = [w.path for w in widen.due] if widen else []
            # Discovery (this task's first review) is always cold — an
            # independent first read is the entire justification for a
            # separate reviewer (constraint: discovery-review-is-cold);
            # resuming it would hand the review to an agent that already
            # holds the worker's reasoning. Verification (every review after) resumes
            # the reviewer thread, with the same missing-id/failed-resume
            # cold fallback as the worker (Session continuity /
            # Continuity scope and failure specs). Once a fallback happens
            # within this attempt, the coverage-retry call (if any) also
            # stays cold rather than re-attempting a session already known bad.
            is_verification = review_attempts > 0
            # The packet actually built (not just is_verification) decides
            # which verdict contract applies: a stateful edge case
            # (review_attempts > 0 but no repair_snapshot) still falls
            # through to the discovery-shaped packet below, so coverage
            # validation must track the packet, not the flag.
            packet_review_kind = (
                "verification" if is_verification and repair_snapshot is not None
                else "discovery"
            )
            if is_verification and repair_snapshot is not None:
                # Delta-scoped verification packet (Delta-scoped verification
                # packets spec): the resumed reviewer already holds the task
                # block, the full spec, and the whole-plan diff in session —
                # re-sending them is exactly the waste this phase removes.
                # Packet = outstanding findings + this repair's own delta
                # (`git diff <repair_snapshot>`) + the reduced checklist
                # (only items an outstanding finding's contract_ref names).
                # `checklist` is reassigned to that same reduced list so the
                # coverage validation below judges the verdict against
                # exactly what the reviewer was shown — validating against
                # the full checklist here would demand coverage of items the
                # packet never mentioned, forcing a spurious retry-then-error
                # on every verification lap of any multi-item checklist
                # (fixed 2026-08-21; the spec's own words: "Verification laps
                # carry the reduced checklist ... not the full one").
                delta_diff = forge_git.repair_delta(cwd, repair_snapshot)
                checklist = (
                    forge_checklist.reduce_checklist(checklist, prior_findings)
                    if checklist else checklist
                )
                packet_text = rp.build_verification_packet(
                    prior_findings, delta_diff, checklist, citable=citable,
                    widened=widened_text,
                )
                packet_path = os.path.join(
                    run_dir, "task-{}-review.md".format(task.number)
                )
                with open(packet_path, "w", encoding="utf-8") as f:
                    f.write(packet_text)
            else:
                packet_path = _packet_for(
                    task, plan_path, run_dir, review_base, cwd,
                    prior_findings=prior_findings or None, checklist=checklist,
                    spec_path=spec_path,
                    citable=citable,
                    acceptance_results=[asdict(r) for r in acceptance],
                    widened=widened_text,
                )
            # A scoped carried_from is kept only when it names a prior finding
            # this packet carried, whichever packet shape was built: the
            # packet embeds `prior_findings` whenever there are any.
            packet_prior_identities = _prior_identities(prior_findings)
            review_resume_state = {
                "thread": threads.get(reviewer_role) if is_verification else None,
            }
            reviewer_resume_fallback = is_verification and review_resume_state["thread"] is None

            def _arm_reviewer_retry_resume():
                review_resume_state["thread"] = threads.get(reviewer_role)

            def _reviewer_dispatch_call(p, fallback_path=None):
                nonlocal reviewer_resume_fallback
                resume_thread = review_resume_state["thread"]
                if resume_thread:
                    try:
                        return dispatch_reviewer(
                            task, p, codex_bin, run_dir, threads, timeout=timeout,
                            resume_thread=resume_thread, cwd=cwd, models=models,
                        )
                    except RuntimeError:
                        reviewer_resume_fallback = True
                        threads.pop(reviewer_role, None)
                        review_resume_state["thread"] = None
                if fallback_path:
                    reviewer_resume_fallback = True
                return dispatch_reviewer(
                    task, fallback_path or p, codex_bin, run_dir, threads,
                    timeout=timeout, cwd=cwd, models=models,
                )

            # A reviewer that changed the repository is a `reviewer-wrote` halt
            # (Reviewer write discipline): the verdict is discarded unread and
            # nothing below classifies, advances state or dispatches again.
            # RepositoryChangedError is deliberately not a RuntimeError, so the
            # resume fallback and the coverage retry never see it.
            try:
                verdict, coverage_retry = _review_with_coverage(
                    _reviewer_dispatch_call,
                    packet_path, checklist, run_dir, "task-{}".format(task.number),
                    review_kind=packet_review_kind, citable=citable,
                    arm_retry_resume=_arm_reviewer_retry_resume,
                    classify_ctx=lambda: {
                        "diff_text": _git_diff(cwd, review_base),
                        "run_diff": _git_diff(cwd, run_base) if run_base else None,
                        "carried_ids": state.carried_ids,
                        "scope": "t{}".format(task.number),
                        "prior_identities": packet_prior_identities,
                    },
                    due_paths=due_paths,
                )
            except forge_git.RepositoryChangedError as e:
                reviewer_wrote = e
            else:
                review_attempts += 1
                run_diff_text = _git_diff(cwd, run_base) if run_base else None
                classify_findings(
                    verdict, _git_diff(cwd, review_base),
                    "t{}".format(task.number), run_diff=run_diff_text,
                    carried_ids=state.carried_ids,
                    prior_identities=packet_prior_identities,
                )
                review_verdict = verdict_to_dict(verdict)
                # The rulings fold into the state; a rejected widening is a
                # fix finding the runner raises (Scope widening, Rulings).
                rejected = (
                    forge_dispose.apply_widening_rulings(
                        verdict, widen.due, scope, state, cwd)
                    if widen is not None else []
                )
                findings = list(verdict.findings) + rejected
                if seeded_findings is not None:
                    seeded_findings.extend(
                        _seed_record(f) for f in findings if f.disposition == "seed"
                    )

        if worker_committed is not None:
            # Not a convergence class either: no review or execution signal
            # was produced, the state is not advanced.
            action, halt_reason = "halt", "worker-committed"
        elif reviewer_wrote is not None:
            # Not a convergence class: the attempt's verdict was discarded, so
            # the state is not advanced and no finding exists to disposition.
            action, halt_reason = "halt", "reviewer-wrote"
        else:
            action, halt_reason = convergence_decision(
                findings, state, acc_ok, attempt, autofix_mode,
                approved_ids=approved_ids, failed_acceptance=failed_acceptance,
                deleted=deleted,
            )
            if not deleted:
                # A scope-delete halt produced no review or execution signal;
                # the state the halt record carries stays as the prior lap
                # left it.
                advance_state(state, findings, acc_ok, failed_acceptance)

        fix_findings = [f for f in findings if f.disposition == "fix"]
        deferrals = [finding_to_dict(f) for f in findings if f.disposition == "defer"]
        # An approved id's disposition stays "halt" regardless — approved_ids
        # only exempts it from convergence_decision's step-2 halt-reason
        # check, never from the disposition matrix — so it must be filtered
        # out here too: otherwise a LATER non-scope halt this same attempt
        # (e.g. `regression`) would surface this already-human-actioned
        # finding's repair_task under a halt reason that carries none (Halt
        # resolution: repair_task is null on halt classes that draft none).
        halted = [
            f for f in findings
            if f.disposition == "halt" and f.identity not in approved_ids
        ]
        repair_task = halted[0].repair_task if halted else None
        status = {"pass": "passed", "rework": "rework", "halt": "escalated"}[action]
        outstanding = [f.summary for f in findings] if action == "halt" else []
        if reviewer_wrote is not None:
            outstanding = list(reviewer_wrote.changes)
        elif worker_committed is not None or deleted:
            outstanding = [cause]

        # The review's `widenings` block (decision.json's shape); a trivial
        # task's, which no reviewer ruled on, ride as `unarbitrated`.
        widen_block = None
        unarbitrated = []
        if widen is not None:
            widen_block = forge_dispose.widenings_block(
                state, widen.widened, rejected, deleted)
            if task.tier == "trivial":
                unarbitrated = [
                    {"path": w.path, "added": w.added, "removed": w.removed,
                     "reason": w.reason, "serves": w.serves}
                    for w in widen.widened
                ]
                widen_block["unarbitrated"] = unarbitrated

        receipt = {
            "task_number": task.number,
            "title": task.title,
            "tier": task.tier,
            "model": model,
            "effort": effort,
            "brief_path": os.path.abspath(brief_path),
            "brief_sha256": brief_sha,
            "worker_exit_code": worker.exit_code,
            "acceptance_results": [asdict(r) for r in acceptance],
            "review_verdict": review_verdict,
            "attempt": attempt,
            "status": status,
            "halt_reason": halt_reason,
            "outstanding_findings": outstanding,
            "repair_task": repair_task,
            "coverage_skipped": coverage_skipped,
            "coverage_retry": coverage_retry,
            "resume_fallback": worker_resume_fallback or reviewer_resume_fallback,
            "widenings": widen_block,
            # The reconciliation outcome, on the attempt that resumed a frozen
            # halt (Halt resolution: the reconciliation outcome is recorded on
            # the receipt). None on every other attempt.
            "reconcile": (
                {
                    "restored": resume.restored,
                    "resumed_from_attempt": attempt_offset,
                    "resolved": [
                        f.get("identity") or f.get("id") for f in resume.findings
                        if isinstance(f, dict)
                    ],
                }
                if reconcile else None
            ),
        }
        write_receipt(run_dir, task, attempt, receipt)

        if action == "pass":
            # No reviewer for a trivial task: its widenings, with the
            # record's justification, go to the close-out list unarbitrated.
            # The task is checked once, against its own Files (a batch of one).
            return TaskOutcome(
                status="passed", attempts=attempt, summary="",
                deferrals=deferrals,
                widenings=[dict(u, tasks=[task.number]) for u in unarbitrated])
        if action == "halt":
            if halt_out is not None:
                # Everything the caller needs to freeze this attempt and write
                # the halt record. The state is serialized AFTER advance_state,
                # so a resume continues from what this attempt actually
                # established rather than from the attempt before it.
                halt_out.update({
                    "attempt": attempt,
                    "halt_reason": halt_reason,
                    "findings": [finding_to_dict(f) for f in findings],
                    "repair_task": repair_task,
                    "convergence_state": state.to_dict(),
                })
                if deleted:
                    halt_out["deleted"] = deleted
                if worker_committed is not None:
                    halt_out["worker_committed"] = worker_committed
                if reviewer_wrote is not None:
                    halt_out["reviewer_wrote"] = _reviewer_wrote_record(reviewer_wrote)
            return TaskOutcome(
                status="escalated",
                attempts=attempt,
                summary=cause or "{}: {}".format(
                    halt_reason, "; ".join(outstanding) or "(unspecified)"),
                findings=outstanding,
                halt_reason=halt_reason,
                deferrals=deferrals,
                repair_task=repair_task,
            )
        # rework: carry the outstanding fix findings into the next brief (an
        # execution-failure retry finding included — its summary is reattempt
        # guidance) and the real reviewer fix findings into the next re-review
        # packet (the implicit crash marker carries no review identity).
        findings_carry = [_rework_line(f, widen_record) for f in fix_findings]
        # A rejected widening reaches the next reviewer only through
        # `## Widened files`, never as a prior finding (Scope widening).
        prior_findings = [
            _seed_record(f) for f in fix_findings
            if f.impact is not None and not _is_widen_finding(f)
        ]


# --- final review: whole-plan review through the same convergence loop -----


def _final_review_fix_brief(findings, run_dir, attempt, checklist=None):
    """Write the cold-spawn final-review fix-dispatch prompt: the outstanding
    ``fix`` findings + the files they're located at + the spec sections their
    ``contract_ref`` names (Session continuity spec: "brief carries findings
    + affected paths only"). The full spec and the whole-plan diff are never
    pasted — the fixer reads the repo itself, the same principle as the
    per-task rework-resume prompt (``_resume_findings_prompt``).
    ``checklist`` (the final contract checklist, or None — the empty-
    checklist skip case, or a caller with no plan) is narrowed via
    ``forge_checklist.reduce_checklist`` against ``findings``' contract_ref
    values; only its ``source == "spec"`` items are rendered (already
    whitespace-collapsed prose text, straight from ``forge_checklist.
    _spec_items`` — never fenced code, so no fence-safety is needed here,
    unlike the whole-plan diff this replaces). Overwritten fresh each
    attempt, like the per-task rework brief."""
    record_path = _widenings_record(run_dir)
    lines = ["## Final-review fix — resolve these findings", ""]
    for finding in findings:
        loc = " ({}:{})".format(finding.file, finding.lines) if finding.file else ""
        lines.append("- {}{}".format(_rework_line(finding, record_path), loc))

    files = sorted({finding.file for finding in findings if finding.file})
    if files:
        lines.append("")
        lines.append("## Affected files")
        lines.append("")
        lines.extend("- {}".format(f) for f in files)

    if checklist:
        spec_items = [
            it for it in forge_checklist.reduce_checklist(checklist, findings)
            if it.source == "spec"
        ]
        if spec_items:
            lines.append("")
            lines.append("## Referenced spec sections")
            for it in spec_items:
                lines.append("")
                lines.append("### {}".format(it.id))
                lines.append("")
                lines.append(it.text)

    brief = "\n".join(lines).rstrip("\n") + "\n"
    brief += eb.widenings_section(record_path)
    brief_path = os.path.join(
        run_dir, "final-review-fix-attempt-{}-brief.md".format(attempt)
    )
    with open(brief_path, "w", encoding="utf-8") as f:
        f.write(brief)
    return brief_path


def _final_review_fix_resume_prompt(findings, run_dir, attempt):
    """Final-review fix resume prompt: the new outstanding findings **only**
    (Session continuity spec: "subsequent repairs resume it with the new
    findings only") — no affected-files/spec-sections re-paste, mirroring
    ``_resume_findings_prompt``'s per-task rework-resume prompt. The resumed
    fixer already holds the brief, spec sections, and affected paths from its
    cold-spawn attempt. Overwritten fresh each resumed attempt."""
    record_path = _widenings_record(run_dir)
    lines = ["## Final-review fix — resolve these findings", ""]
    for finding in findings:
        loc = " ({}:{})".format(finding.file, finding.lines) if finding.file else ""
        lines.append("- {}{}".format(_rework_line(finding, record_path), loc))
    prompt = "\n".join(lines) + "\n"
    # Every worker brief names its record path, resumed ones included.
    prompt += eb.widenings_section(record_path)
    path = os.path.join(
        run_dir, "final-review-fix-attempt-{}-resume-prompt.md".format(attempt)
    )
    with open(path, "w", encoding="utf-8") as f:
        f.write(prompt)
    return path


def dispatch_final_review_fix(brief_path, codex_bin, run_dir, tier, attempt, threads=None,
                              timeout=DEFAULT_TIMEOUT, resume_thread=None,
                              models=None):
    """Final-review fix dispatch: one ``codex exec`` call scoped to the
    outstanding ``fix`` findings — the final-review "worker" (Final review
    spec), never a full task brief re-dispatch. Same call shape as
    ``dispatch_worker`` (contract preamble + prompt, --output-last-message,
    timeout-bounded); tier = the plan's highest task tier. Cold
    (``resume_thread=None``): prompt = contract preamble + ``brief_path``'s
    content. Resumed (``resume_thread`` set to the persisted ``final-fixer``
    thread): prompt = ``brief_path``'s content verbatim, no preamble — the
    resumed fixer already holds the contract from its cold-spawn attempt
    (Session continuity spec: "cold once, then resume"). Argv on resume is
    ``codex exec resume --json --output-last-message <path> -m <model> -c
    'model_reasoning_effort="<effort>"' <thread_id> <prompt>`` — tier pinning
    and last-message capture preserved exactly as on a cold spawn. Dispatched
    with ``--json`` (never ``--ephemeral``); the captured ``thread_id`` is
    written into ``threads`` under the ``final-fixer`` role either way, so a
    later attempt keeps resuming the same thread. ``threads`` is optional —
    omitted (or None), a fresh dict is used and the captured id is not
    persisted anywhere the caller can see."""
    if threads is None:
        threads = {}
    model, effort, _ = _pinned(tier, models)
    with open(brief_path, "r", encoding="utf-8") as f:
        brief = f.read()
    last_msg_path = os.path.join(
        run_dir, "final-review-fix-attempt-{}-last.txt".format(attempt)
    )
    if resume_thread:
        argv = [
            codex_bin,
            "exec",
            "resume",
            "--json",
            *forge_common.CODEX_ISOLATION_ARGS,
            "--output-last-message",
            last_msg_path,
            "-m",
            model,
            "-c",
            'model_reasoning_effort="{}"'.format(effort),
            resume_thread,
        ]
        prompt = brief
    else:
        preamble = contract_preamble(tier)
        prompt = preamble + "\n\n" + brief
        argv = [
            codex_bin,
            "exec",
            "--json",
            *forge_common.CODEX_ISOLATION_ARGS,
            "-m",
            model,
            "-c",
            "model_reasoning_effort={}".format(effort),
            "--output-last-message",
            last_msg_path,
        ]
    live_path = os.path.join(run_dir, "final-review-live.log")
    events_path = os.path.join(run_dir, "final-fixer-events.jsonl")
    header = "── final-review fix · codex exec{} · {} · {} ──".format(
        " resume" if resume_thread else "", model, effort
    )
    result = run_json_teed(
        argv, timeout=timeout, live_path=live_path, events_path=events_path,
        header=header, render_line=_render_event_line, stdin_text=prompt,
    )
    if result.thread_id:
        threads["final-fixer"] = result.thread_id
    if result.timed_out:
        return WorkerResult(
            exit_code=None, last_message="", argv=argv, timed_out=True,
            thread_id=result.thread_id, prompt=prompt,
        )
    last_message = ""
    if os.path.exists(last_msg_path):
        with open(last_msg_path, "r", encoding="utf-8") as f:
            last_message = f.read()
    return WorkerResult(
        exit_code=result.exit_code, last_message=last_message, argv=argv,
        thread_id=result.thread_id, prompt=prompt,
    )


def _git_commit_final_review_fixes(cwd):
    """Commit every final-review fix-dispatch edit as one ``fix: final-review``
    commit, once the loop converges to pass — regardless of how many fix-dispatch
    attempts it took (Commit discipline: a single commit, not one per attempt).
    Returns the new HEAD SHA, or None when nothing was staged (the fix
    dispatch(es) made no net change) or ``cwd`` is not a git repo. Mirrors
    ``_git_commit_task``'s empty-commit guard; kept local rather than added to
    forge_git.py since there is no Task to key a per-task message off — the
    commit message here is fixed, not derived."""
    if _git_head(cwd) is None:
        return None
    add = subprocess.run(["git", "add", "-A"], cwd=cwd, capture_output=True, text=True)
    if add.returncode != 0:
        raise RuntimeError(
            "git add -A for final-review fix failed in {}: {}".format(
                cwd, add.stderr.strip()
            )
        )
    staged = subprocess.run(
        ["git", "diff", "--cached", "--quiet"], cwd=cwd, capture_output=True, text=True
    )
    if staged.returncode == 0:
        return None  # nothing staged -> skip, no empty commit
    commit = subprocess.run(
        ["git", "commit", "-m", "fix: final-review"], cwd=cwd,
        capture_output=True, text=True,
    )
    if commit.returncode != 0:
        raise RuntimeError(
            "git commit for final-review fix failed in {}: {}".format(
                cwd, commit.stderr.strip()
            )
        )
    return _git_head(cwd)


def _reviewer_wrote_record(error):
    """The halt-record fields a ``RepositoryChangedError`` contributes: the
    fingerprint diff lines (``changes``), the pre- and post-review
    fingerprints (``before``/``after``, which the freeze and the ref restore
    consume and which are not persisted) and ``reviewer_head`` — the sha HEAD
    held after the review when the reviewer moved it (a commit or branch
    switch), else None. The commit stays unreachable once the refs are
    restored; naming it here is how a human finds it."""
    after_head = error.after["head"]
    return {
        "changes": list(error.changes),
        "before": error.before,
        "after": error.after,
        "reviewer_head": (
            after_head if after_head != error.before["head"] else None
        ),
    }


def _require_ignored_run_dir(cwd, run_dir):
    """Refuse a ``--run-dir`` inside the repository that git does not ignore
    (Reviewer write discipline): the runner's own receipt, event and
    last-message files would change the fingerprint, so the first review would
    halt as a false `reviewer-wrote` and the freeze would then clean the run
    files out of the tree. The default ``.forge/`` is exempt (its own
    ``.gitignore`` is written next); a directory outside the repository, or a
    cwd that is not a repository, is unaffected. Raises RuntimeError naming the
    path and the fix."""
    abs_cwd = os.path.realpath(cwd)
    abs_run = os.path.realpath(run_dir)
    try:
        rel = os.path.relpath(abs_run, abs_cwd)
    except ValueError:
        return
    if rel == os.pardir or rel.startswith(os.pardir + os.sep) or rel == ".":
        return
    if rel.split(os.sep)[0] == ".forge":
        return
    try:
        proc = subprocess.run(
            ["git", "check-ignore", "-q", "--", os.path.join(rel, "run.json")],
            cwd=cwd, capture_output=True, text=True,
        )
    except OSError:
        return
    if proc.returncode == 1:
        raise RuntimeError(
            "--run-dir {} is inside the repository and not git-ignored, so the "
            "runner's own files would change the repository fingerprint and "
            "halt the first review as a false reviewer-wrote; use the default "
            ".forge/ run dir or add the directory to .gitignore".format(run_dir)
        )


def _freeze_reviewer_wrote(cwd, ref_name, record, record_halt=None):
    """The `reviewer-wrote` halt path (Reviewer write discipline): the one
    place the runner moves a ref. Point the recorded branch back at the
    recorded HEAD sha and re-attach HEAD (``restore_refs`` first — the freeze's
    ``reset --hard`` moves whatever HEAD is attached to), then commit the
    PRE-REVIEW capture under ``ref_name`` parented on the recorded HEAD and
    return the working tree to that checkpoint (``freeze_tree``). Returns the
    freeze sha, or None when the pre-review tree equals the recorded HEAD's
    (nothing to freeze). The reviewer's own changes are in ``record['changes']`` and
    are discarded from the tree; a reviewer-made commit is left unreachable,
    never deleted.

    ``record_halt(freeze_error)`` writes the halt record (class
    ``reviewer-wrote``, the changed paths) to run.json. It is called BEFORE
    any git command runs, so a failure part-way leaves the record behind, and
    again with the failure text. A git failure is re-raised as one contract
    error naming both the reviewer write and the failed command: the tree may
    then hold the worker's edits and the reviewer's changes together, and the
    record is how the human learns that."""
    before = record["before"]
    if record_halt is not None:
        record_halt("freeze not completed")
    try:
        return forge_git.freeze_checkpoint(cwd, before, ref_name)
    except RuntimeError as e:
        if record_halt is not None:
            record_halt(str(e))
        raise RuntimeError(
            "the reviewer changed the repository ({}) and freezing the "
            "pre-review tree then failed ({}); the working tree may hold both "
            "the worker's edits and the reviewer's changes, and the halt "
            "record in run.json (class reviewer-wrote) lists the changed "
            "paths".format("; ".join(record["changes"]), e)
        )


def _freeze_stage_halt(cwd, run_dir, stage, halt_reason, reviewer_wrote=None,
                       write_halt=None, worker_committed=None):
    """Freeze a halted whole-run stage (``final-review`` | ``doc-sync``) and
    return its halt record.

    The two terminal stages halt with edits in the tree that nothing commits:
    the ``fix: final-review`` commit lands only on a pass, and a doc-sync
    contradiction returns before ``_git_commit_doc_sync``. Left there, those
    edits are a dirty tree at exit, and the clean-tree precondition — which
    must stay unbypassable — refuses the very next invocation. So they freeze
    exactly as a halted task's attempt does (Halt resolution: "no run ever
    accepts a dirty tree"), parked off the mainline under a forge-owned ref,
    with the tree returned to the last committed checkpoint.

    The record is stage-keyed, not task-keyed: it carries ``stage`` where a
    task record carries ``task``, so the resume loop's ``task`` match never
    claims it and no task is ever resumed from a stage's freeze. Unlike a
    task freeze it is NOT replayed — the stage re-runs from scratch on the
    committed diff, which is the state a human resolving the halt edits
    against — so the ref is how the discarded edits stay recoverable rather
    than a resume mechanism. A freeze failure is fail-loud here for the same
    reason it is on the task path, and a null ``freeze_commit`` means the
    tree already equalled the checkpoint (a halt that edited nothing)."""
    run_id = os.path.basename(os.path.normpath(run_dir))
    if reviewer_wrote is not None:
        # `reviewer-wrote` (``halt_out['reviewer_wrote']`` from the loop): the
        # freeze is the pre-review capture, not whatever the tree holds now.
        def stage_record(freeze_commit, freeze_error=None):
            rec = {
                "stage": stage,
                "freeze_commit": freeze_commit,
                "freeze_base": reviewer_wrote["before"]["head"],
                "halt_reason": halt_reason,
                "changes": reviewer_wrote["changes"],
                "reviewer_head": reviewer_wrote["reviewer_head"],
            }
            if freeze_error is not None:
                rec["freeze_error"] = freeze_error
            return rec

        record_halt = None
        if write_halt is not None:
            def record_halt(err):
                write_halt(stage_record(None, err))
        freeze_commit = _freeze_reviewer_wrote(
            cwd, freeze_stage_ref_name(run_id, stage), reviewer_wrote,
            record_halt=record_halt,
        )
        return stage_record(freeze_commit)
    freeze_base = _git_head(cwd)
    freeze_commit = freeze_attempt(cwd, freeze_stage_ref_name(run_id, stage))
    record = {
        "stage": stage,
        "freeze_commit": freeze_commit,
        "freeze_base": freeze_base,
        "halt_reason": halt_reason,
    }
    if worker_committed is not None:
        # The ordinary freeze: it moved no ref, so the commits stay where the
        # fixer left them for the human to keep, rewrite or drop.
        record["worker_committed"] = worker_committed
    return record


def _collect_unverified(verdict):
    """The unverified entries one final-review verdict contributes: every
    ``seed``-disposition finding (``kind: "finding"``, its identity, the
    reviewer's summary as the reason) and every coverage entry whose status is
    ``unverifiable`` (``kind: "coverage"``, the checklist id, the evidence as
    the reason — that status needs no backing finding, so without this entry
    the obligation would vanish on a ``pass``). Each carries ``call: None``
    until the human answers it. Call after ``classify_findings``."""
    entries = []
    for f in verdict.findings:
        if f.disposition == "seed":
            entries.append({
                "kind": "finding", "id": f.identity, "reason": f.summary,
                "call": None,
            })
    for c in verdict.coverage:
        if c.status == "unverifiable":
            entries.append({
                "kind": "coverage", "id": c.id, "reason": c.evidence,
                "call": None,
            })
    return entries


def _merge_unverified(existing, new):
    """``existing`` plus the entries of ``new`` whose ``(kind, id)`` it lacks,
    in order. Accumulation is by kind and id — a reviewer's finding id may
    equal a checklist coverage id, and neither entry may displace the other —
    and an existing entry always wins, so a call the human already recorded
    survives a later attempt or invocation that re-reports the same entry;
    nothing is ever dropped."""
    merged = [dict(e) for e in existing]
    known = {(e["kind"], e["id"]) for e in merged}
    for e in new:
        key = (e["kind"], e["id"])
        if key not in known:
            merged.append(dict(e))
            known.add(key)
    return merged


def _describe_halt(halt_record):
    """Words naming a halt record's actual stage or task and class, for an
    error that must say what the run is halted on."""
    if halt_record is None:
        return "absent (no halt record)"
    reason = halt_record.get("halt_reason") or "no class"
    if halt_record.get("stage"):
        return "the {} stage halt ({})".format(halt_record["stage"], reason)
    return "task {}'s halt ({})".format(halt_record.get("task"), reason)


def _open_unverified(unverified):
    """The entries still lacking a human call."""
    return [e for e in unverified if e.get("call") is None]


def run_final_review_loop(spec_paths, run_base, run_dir, codex_bin, cwd, tier,
                          autofix_mode, threads=None, timeout=DEFAULT_TIMEOUT,
                          plan_path=None, seeded_findings=None,
                          named_sections=None, halt_out=None,
                          approved_ids=frozenset(), unverified=None,
                          checkpoint=None, models=None):
    """Whole-plan final review through the same convergence loop as
    ``execute_task`` (Final review spec: "now runs the same loop"). Diff base is
    always ``run_base`` (run-start HEAD) across every attempt — a fix dispatch's
    edits are left uncommitted, so each re-review's diff simply accumulates them;
    a single ``fix: final-review`` commit lands once the loop converges to pass,
    only if a fix was ever applied (Commit discipline). ``threads`` is the
    run-wide per-role session-id map; the final reviewer and fix dispatches
    write their captured thread ids into it in place. Optional — omitted (or
    None), a fresh dict is used and no caller can see the captured ids. Attempt
    1 is review-only (nothing to fix yet); from attempt 2 on, the "worker" is a
    dispatch_final_review_fix call scoped to the outstanding ``fix`` findings — a
    fix-dispatch crash/timeout preempts the re-review as an implicit
    execution-failure finding, exactly like ``execute_task``. Halt carries the
    drafted ``repair_task``. ``approved_ids`` (the run-level human-approved
    finding identities) threads into every ``convergence_decision`` call, so
    a final reviewer re-raising an answered scope finding does not halt the run
    again. ``plan_path`` (optional; omitted -> no checklist
    generated, coverage validation skipped) is required to build the final
    contract checklist (the union of every task's Spec/acceptance clauses +
    integration items) — built once up front (the plan/spec don't change
    mid-run) and reused by every attempt's fixer brief and reviewer packet —
    a caller with no plan handy (e.g. a unit test exercising the loop in
    isolation) still gets the loop's pre-Task-4 behavior unchanged.

    Session continuity (Session continuity / Delta-scoped verification
    packets specs): the final reviewer is cold at discovery (attempt 1) and
    resumed for every verification lap (a later attempt whose review follows
    a repair), against that repair's own delta — ``git diff <pre-repair
    snapshot>`` — plus the reduced checklist, never the whole-plan diff or
    full spec again. The final-review fixer is a cold spawn on its first
    repair and resumed on every later repair, with a findings-only resume
    prompt. Either resume failing (missing thread, non-zero exit, timeout)
    falls back to exactly one cold spawn with the full packet/brief and is
    recorded as ``resume_fallback`` on the final-review receipt — degraded,
    never fatal. ``seeded_findings`` (optional; the run-wide accumulator
    ``execute_task`` appended ``seed``-disposition findings into) pre-seeds
    the discovery packet's prior-findings section — the final reviewer sees
    every task's seeded findings as pre-seeded prior findings and labels each
    current finding resolved/carried/new against them (In-run provenance and
    the seed disposition spec). Only the discovery packet (attempt 1) is
    seeded this way; every later verification packet carries only that lap's
    own outstanding fix findings, exactly as before this parameter existed —
    the seed values are naturally dropped from ``prior_findings`` once the
    loop's own bottom-of-loop reassignment runs after attempt 1. In the final
    review ``run_base`` **is** the diff base, so a caller never needs a
    separate ``run_diff`` — ``in-run`` is unreachable here by construction
    (In-run provenance and the seed disposition spec).

    A reviewer that changed the repository ends the loop at once as an
    ``escalated`` outcome with ``halt_reason`` ``reviewer-wrote`` (Reviewer
    write discipline) — no further dispatch, no commit; ``halt_out`` (a dict,
    or None) receives ``reviewer_wrote`` (``_reviewer_wrote_record``) so the
    caller can freeze the pre-review capture under the stage ref.

    ``unverified`` (the entries read back from run.json) seeds the loop's
    accumulator of terminal unverified entries (The disposition matrix): every
    attempt adds its seed-disposition findings and ``unverifiable`` coverage
    entries by id, an entry already present — with whatever human call it
    carries — is never replaced, and a verification lap that omits one never
    clears it. The merged list rides the final-review receipt and every
    returned outcome's ``unverified``; deciding whether any entry still needs
    a call is the caller's, after the loop.

    ``checkpoint`` (``_record_checkpoint``'s value, or None to record it now,
    before the first fixer dispatch) is the stage checkpoint: the final scope's
    upper bound, the origin of every widening comparison, and the ``HEAD`` every
    fixer turn must leave untouched — a fixer that commits halts
    ``worker-committed`` (``halt_out['worker_committed']`` carries the record).
    It is held across every lap and never re-read."""
    if threads is None:
        threads = {}
    if checkpoint is None:
        checkpoint = _record_checkpoint(cwd, plan_path)
    unverified = [dict(e) for e in unverified or []]
    state = ConvergenceState()
    fix_findings = []  # outstanding fix findings -> next attempt's fix dispatch
    # Discovery-only seed: pre-populate with every seed found across the run so
    # far, so the first (and only the first) packet presents them as prior
    # findings; every later round overwrites this with that round's own
    # outstanding fix findings (see the bottom of the loop below).
    prior_findings = list(seeded_findings) if seeded_findings else []
    applied_fix = False
    coverage_retry = False
    review_attempts = 0     # count of REVIEWS actually dispatched (may lag `attempt`
                             # when a fix-dispatch crash preempted one) — decides
                             # discovery (0) vs verification (>0), like execute_task
    reviewer_role = "final-reviewer"
    fixer_role = "final-fixer"
    widen_record = _widenings_record(run_dir)
    # Whole-plan scope detection needs the plan; a caller with none (a unit
    # test exercising the loop alone) has no scope to widen against.
    legacy_spec = _checklist_spec(plan_path, spec_paths) if plan_path else None

    checklist = None
    coverage_skipped = None
    # The whole-plan citable set, computed ONCE and passed on every lap — the
    # same treatment the per-task path gives `citable_refs` (see execute_task).
    # It must not be re-derived from the packet's checklist: a verification
    # lap's packet carries the REDUCED checklist, so falling back to it would
    # reject a legitimate whole-plan ref (a `spec:<heading>`, or a `t<N>`
    # integration item) no outstanding finding happened to name. It is also
    # wider than the final checklist by every task's `t<N>.t<M>` id, so a
    # seeded per-task finding replayed into the discovery packet can re-cite
    # the test case it was raised against (final_citable_refs).
    final_citable = None
    if plan_path is not None:
        checklist, coverage_skipped = _checklist_or_skip(
            forge_checklist.build_final_checklist, plan_path,
            _checklist_spec(plan_path, spec_paths),
        )
        final_citable = forge_checklist.final_citable_refs(
            plan_path, _checklist_spec(plan_path, spec_paths),
        )

    # The widenings of the latest detection: a lap with no fixer turn runs
    # none, and the content an earlier lap accepted still holds then.
    final_widened = []
    final_deleted = []
    attempt = 0
    while True:
        attempt += 1
        exec_ok = True
        findings = []
        rejected = []   # fix findings raised for rejected widenings this lap
        # Pre-repair snapshot (Delta-scoped verification packets spec): taken
        # just before this attempt's fix dispatch so a later verification
        # packet's delta is `forge_git.repair_delta` against the snapshot, scoped to this
        # repair alone rather than the whole run's accumulated diff. Never
        # set outside a fix-dispatch attempt.
        repair_snapshot = None
        fixer_resume_fallback = False
        reviewer_resume_fallback = False
        widen = None

        if fix_findings:
            update_run_progress(run_dir, None, "final-review-fix")
            repair_snapshot = forge_git.snapshot_tree(cwd)
            # The first repair is deliberately cold (Session continuity spec:
            # "cold once, then resume") — `applied_fix` is only True once a
            # prior repair has actually been dispatched, so a missing thread
            # on the FIRST repair is the intended cold start, not a fallback;
            # a missing thread on any later repair (one was expected to
            # exist) is a genuine fallback.
            fixer_resume_thread = threads.get(fixer_role)
            fixer_resume_fallback = applied_fix and fixer_resume_thread is None
            if fixer_resume_thread:
                resume_prompt_path = _final_review_fix_resume_prompt(
                    fix_findings, run_dir, attempt
                )
                worker = dispatch_final_review_fix(
                    resume_prompt_path, codex_bin, run_dir, tier, attempt, threads,
                    timeout=timeout, resume_thread=fixer_resume_thread,
                    models=models,
                )
                if worker.timed_out or worker.exit_code != 0:
                    fixer_resume_fallback = True
                    threads.pop(fixer_role, None)  # stale session; don't retry it later
                    brief_path = _final_review_fix_brief(
                        fix_findings, run_dir, attempt, checklist
                    )
                    worker = dispatch_final_review_fix(
                        brief_path, codex_bin, run_dir, tier, attempt, threads,
                        timeout=timeout, models=models,
                    )
            else:
                brief_path = _final_review_fix_brief(
                    fix_findings, run_dir, attempt, checklist
                )
                worker = dispatch_final_review_fix(
                    brief_path, codex_bin, run_dir, tier, attempt, threads,
                    timeout=timeout, models=models,
                )
            applied_fix = True
            # After the fixer turn, before detection: HEAD must still be the
            # stage's checkpoint on the branch it was recorded on (Scope
            # widening, A worker commit halts).
            committed = (
                _worker_commit_check(cwd, checkpoint) if checkpoint else None)
            if committed is not None:
                guidance = _worker_committed_guidance(
                    committed, "the final-review fixer")
                write_final_review_halt(run_dir, "worker-committed", [guidance])
                if halt_out is not None:
                    halt_out["worker_committed"] = committed
                return TaskOutcome(
                    status="escalated", attempts=attempt, summary=guidance,
                    findings=[guidance], halt_reason="worker-committed",
                    unverified=unverified,
                )
            # Widening detection after the fixer turn, crashed or not, before
            # either is acted on (Scope widening, Detection): the final scope
            # is every task's Files plus every path the run changed up to the
            # checkpoint.
            if plan_path is not None:
                widen = forge_dispose.scope_widenings(
                    cwd, plan_path, legacy_spec, "final", run_base,
                    checkpoint["sha"] if checkpoint else run_base, state,
                    widen_record)
                forge_dispose.prune_accepted_widenings(state, widen)
                final_widened, final_deleted = widen.widened, widen.deleted
            if widen is not None and widen.deleted:
                guidance = _scope_delete_guidance(widen.deleted, "the final-review fixer")
                write_final_review_halt(run_dir, "scope-delete", [guidance])
                return TaskOutcome(
                    status="escalated", attempts=attempt, summary=guidance,
                    findings=[guidance], halt_reason="scope-delete",
                    unverified=unverified,
                )
            if worker.timed_out:
                exec_ok = False
                findings = [_execution_failure_finding(
                    "Prior final-review fix dispatch timed out after {}s with no "
                    "usable result — reattempt.".format(timeout))]
            elif worker.exit_code != 0:
                exec_ok = False
                findings = [_execution_failure_finding(
                    "Prior final-review fix dispatch exited {} with no usable "
                    "result — reattempt.".format(worker.exit_code))]
            elif widen is not None and widen.record_defects:
                exec_ok = False
                findings = [_widening_defect_finding(
                    widen.record_defects, widen_record)]

        if exec_ok:
            update_run_progress(run_dir, None, "final-review")
            diff = _git_diff(cwd, run_base)
            # Discovery (this loop's first review) is always cold — same
            # justification as the per-task reviewer (constraint:
            # discovery-review-is-cold). Verification (every review after a
            # repair) resumes the final-reviewer thread against the repair
            # delta + reduced checklist (Delta-scoped verification packets
            # spec) — the
            # resumed reviewer already holds the full spec and whole-plan
            # diff in session, so re-sending them is exactly the waste this
            # phase removes.
            widened_text = forge_dispose.render_widened_section(widen) if widen else ""
            due_paths = [w.path for w in widen.due] if widen else []
            is_verification = review_attempts > 0
            # Track the packet actually built, not just the flag (same edge
            # case as the per-task reviewer above).
            packet_review_kind = (
                "verification" if is_verification and repair_snapshot is not None
                else "discovery"
            )
            if is_verification and repair_snapshot is not None:
                delta_diff = forge_git.repair_delta(cwd, repair_snapshot)
                packet_checklist = (
                    forge_checklist.reduce_checklist(checklist, prior_findings)
                    if checklist else checklist
                )
                packet_text = rp.build_verification_packet(
                    prior_findings, delta_diff, packet_checklist,
                    citable=final_citable, widened=widened_text,
                )
                packet_path = os.path.join(run_dir, "final-review.md")
                with open(packet_path, "w", encoding="utf-8") as f:
                    f.write(packet_text)
            else:
                packet_checklist = checklist
                packet_path = _final_packet(
                    spec_paths, run_base, diff, run_dir,
                    prior_findings=prior_findings or None, checklist=checklist,
                    citable=final_citable, named_sections=named_sections,
                    widened=widened_text,
                )

            review_resume_state = {
                "thread": threads.get(reviewer_role) if is_verification else None,
            }
            reviewer_resume_fallback = (
                is_verification and review_resume_state["thread"] is None
            )
            # The seeds on the discovery lap, the outstanding findings on a
            # verification lap: exactly the prior findings the packet carried.
            packet_prior_identities = _prior_identities(prior_findings)

            def _arm_final_reviewer_retry_resume():
                review_resume_state["thread"] = threads.get(reviewer_role)

            def _final_reviewer_dispatch_call(p, fallback_path=None):
                nonlocal reviewer_resume_fallback
                resume_thread = review_resume_state["thread"]
                if resume_thread:
                    try:
                        return dispatch_final_review(
                            p, codex_bin, run_dir, tier, threads, timeout=timeout,
                            resume_thread=resume_thread, cwd=cwd, models=models,
                        )
                    except RuntimeError:
                        reviewer_resume_fallback = True
                        threads.pop(reviewer_role, None)
                        review_resume_state["thread"] = None
                if fallback_path:
                    reviewer_resume_fallback = True
                return dispatch_final_review(
                    fallback_path or p, codex_bin, run_dir, tier, threads,
                    timeout=timeout, cwd=cwd, models=models,
                )

            try:
                verdict, coverage_retry = _review_with_coverage(
                    _final_reviewer_dispatch_call,
                    packet_path, packet_checklist, run_dir, "final",
                    review_kind=packet_review_kind, citable=final_citable,
                    arm_retry_resume=_arm_final_reviewer_retry_resume,
                    classify_ctx=lambda: {
                        "diff_text": diff, "run_diff": diff,
                        "carried_ids": state.carried_ids, "scope": "final",
                        "prior_identities": packet_prior_identities,
                    },
                    due_paths=due_paths,
                )
            except forge_git.RepositoryChangedError as e:
                # Verdict discarded; the stage freezes the pre-review capture.
                record = _reviewer_wrote_record(e)
                if halt_out is not None:
                    halt_out["reviewer_wrote"] = record
                # --status and the monitor banner read the class and the
                # changed paths from this receipt; it replaces any receipt an
                # earlier lap left, which would otherwise be read instead.
                write_final_review_halt(
                    run_dir, "reviewer-wrote", list(record["changes"]))
                return TaskOutcome(
                    status="escalated",
                    attempts=attempt,
                    summary="reviewer-wrote: {}".format("; ".join(record["changes"])),
                    findings=list(record["changes"]),
                    halt_reason="reviewer-wrote",
                    unverified=unverified,
                )
            review_attempts += 1
            # run_diff=diff: the final review's own diff base *is* the run
            # base, so in-run is unreachable here (In-run provenance and the
            # seed disposition spec) — passed anyway so both classify_findings
            # call sites in the runner are wired identically.
            classify_findings(
                verdict, diff, "final", run_diff=diff,
                carried_ids=state.carried_ids,
                prior_identities=packet_prior_identities,
            )
            rejected = (
                forge_dispose.apply_widening_rulings(
                    verdict, widen.due, "final", state, cwd)
                if widen is not None else []
            )
            findings = list(verdict.findings) + rejected
            unverified = _merge_unverified(unverified, _collect_unverified(verdict))

        # The final review has no acceptance command that can regress, so the
        # acceptance signal is always green: a fix-dispatch crash is an implicit
        # fix-retry finding (rework to backstop), exactly like execute_task's
        # worker crash — never a spurious green->red regression (regression here
        # is only a resolved widening rejected again).
        action, halt_reason = convergence_decision(
            findings, state, True, attempt, autofix_mode,
            approved_ids=approved_ids,
        )
        advance_state(state, findings, True)

        fix_findings = [f for f in findings if f.disposition == "fix"]
        # Carry only real reviewer fix findings (not the execution-failure
        # marker, which has no review identity) into the next re-review packet.
        prior_findings = [
            _seed_record(f) for f in fix_findings
            if f.impact is not None and not _is_widen_finding(f)
        ]
        deferrals = [finding_to_dict(f) for f in findings if f.disposition == "defer"]
        # An approved identity stays disposition "halt" but was already
        # actioned by a human; filter it as execute_task does so its
        # repair_task never rides on a later non-scope halt.
        halted = [
            f for f in findings
            if f.disposition == "halt" and f.identity not in approved_ids
        ]
        repair_task = halted[0].repair_task if halted else None
        outstanding = [f.summary for f in findings] if action == "halt" else []

        # Persist this attempt's state onto the final-review receipt
        # unconditionally — including an `exec_ok=False` attempt whose fix
        # dispatch itself crashed/timed out (no review this attempt) — matching
        # execute_task's unconditional per-attempt receipt write (Receipts
        # spec). `verdict` is always bound by here: attempt 1 never has
        # fix_findings so it always runs the `exec_ok` branch that sets it;
        # only a later fix-dispatch attempt can hit `exec_ok=False`, and it
        # carries the prior attempt's verdict forward.
        write_final_review_receipt(
            run_dir, verdict, halt_reason=halt_reason if action == "halt" else None,
            coverage_skipped=coverage_skipped, coverage_retry=coverage_retry,
            resume_fallback=fixer_resume_fallback or reviewer_resume_fallback,
            unverified=unverified or None,
            widenings=(
                forge_dispose.widenings_block(
                    state, final_widened, rejected, final_deleted)
                if plan_path is not None else None),
        )

        if action == "pass":
            if applied_fix:
                _git_commit_final_review_fixes(cwd)
            return TaskOutcome(
                status="passed", attempts=attempt, summary="", deferrals=deferrals,
                unverified=unverified,
            )
        if action == "halt":
            return TaskOutcome(
                status="escalated",
                attempts=attempt,
                summary="{}: {}".format(
                    halt_reason, "; ".join(outstanding) or "(unspecified)"),
                findings=outstanding,
                halt_reason=halt_reason,
                deferrals=deferrals,
                repair_task=repair_task,
                unverified=unverified,
            )
        # rework: fix_findings (set above) drives the next attempt's fix dispatch.


# --- terminal doc-sync stage ------------------------------------------------


# Reconcile-only instruction for the doc-sync worker. Kept here (not in the
# agents/*.md contract) because the doc_sync verdict shape is a runner concern,
# mirroring REVIEW_VERDICT_INSTRUCTION's split.
DOC_SYNC_INSTRUCTION = (
    "Reconcile EXISTING documentation to the shipped whole-plan diff below: "
    "update stale references and changed signatures/behavior that the diff "
    "made inaccurate. Edit only docs "
    "that already exist and that the diff affects — never author new "
    "documentation, never touch code, and never reconcile issue status. If "
    "you find a documentation/contract "
    "contradiction you cannot mechanically reconcile (a doc asserts something "
    "the shipped code now contradicts, and choosing the correct side is a human "
    "decision), make no edit and end your message with exactly one JSON object "
    'and nothing after it: {"doc_sync": "contradiction", "contradiction": '
    '"<what conflicts>"}. Otherwise make the edits directly and end with '
    '{"doc_sync": "reconciled"} (or {"doc_sync": "clean"} when nothing needed '
    "changing). Emit nothing parseable as JSON after that object."
)


@dataclass
class DocSyncResult:
    """Outcome of the terminal doc-sync stage. ``status`` is ``reconciled`` (docs
    were stale; the edits landed as one ``docs: sync`` commit), ``clean`` (no doc
    drift, no commit), or ``halt`` (an unreconcilable doc/contract contradiction —
    or a dispatch that produced no usable result — so the run stops for a human,
    no commit). ``commit`` is the ``docs: sync`` SHA when one landed; ``reconciled``
    the doc paths it touched; ``contradiction`` the named conflict/cause on a
    halt."""

    status: str
    commit: str | None = None
    reconciled: list = field(default_factory=list)
    contradiction: str | None = None


def _doc_sync_brief(spec_paths, diff, run_dir, named_sections=None):
    """Write the doc-sync prompt: the spec listing (paths and the section
    labels the plan names, never spec text — the worker opens the files itself)
    + reconcile-only instruction + the shipped whole-plan ``diff`` fenced with a
    dynamic-length fence (like _final_review_fix_brief, so a diff line that is
    itself a ``` fence can't close the block early). A plan with no spec lists
    none. Overwritten fresh; there is exactly one doc-sync stage."""
    spec_text = rp.build_spec_files_section(spec_paths, named_sections) + "\n"
    diff_section = _fenced_diff(diff)
    brief = (
        spec_text
        + DOC_SYNC_INSTRUCTION + "\n\n"
        + "## Whole-plan diff\n\n" + diff_section
    )
    brief_path = os.path.join(run_dir, "doc-sync-brief.md")
    with open(brief_path, "w", encoding="utf-8") as f:
        f.write(brief)
    return brief_path


def _parse_doc_sync(last_message):
    """The doc-sync worker's verdict: the last parseable JSON object carrying a
    ``doc_sync`` key (``reconciled`` | ``clean`` | ``contradiction``), or None when
    it emitted none. Same last-object-wins scan as parse_verdict, keyed on a
    different field. A missing verdict is *not* a contract error here — git is the
    authoritative record of what changed (the commit decision reads the staged
    tree, not this verdict); the verdict only signals an unreconcilable
    contradiction that must halt."""
    decoder = json.JSONDecoder()
    found = None
    i = 0
    n = len(last_message)
    while i < n:
        if last_message[i] != "{":
            i += 1
            continue
        try:
            obj, end = decoder.raw_decode(last_message, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict) and "doc_sync" in obj:
            found = obj
        i = end
    return found


def _git_commit_doc_sync(cwd):
    """Stage and commit the doc-sync worker's edits as one ``docs: sync`` commit
    (Commit discipline). Returns ``(sha, reconciled_paths)``, or ``(None, [])``
    when nothing was staged (the worker changed no doc) or ``cwd`` is not a git
    repo. Mirrors _git_commit_final_review_fixes' empty-stage guard; the
    reconciled list is the staged path set (``git diff --cached --name-only``) —
    authoritative over any worker self-report."""
    if _git_head(cwd) is None:
        return None, []
    add = subprocess.run(["git", "add", "-A"], cwd=cwd, capture_output=True, text=True)
    if add.returncode != 0:
        raise RuntimeError(
            "git add -A for doc-sync failed in {}: {}".format(cwd, add.stderr.strip())
        )
    names = subprocess.run(
        ["git", "diff", "--cached", "--name-only"], cwd=cwd,
        capture_output=True, text=True,
    )
    reconciled = [p for p in names.stdout.splitlines() if p.strip()]
    if not reconciled:
        return None, []  # nothing staged -> skip, no empty commit
    commit = subprocess.run(
        ["git", "commit", "-m", "docs: sync"], cwd=cwd, capture_output=True, text=True,
    )
    if commit.returncode != 0:
        raise RuntimeError(
            "git commit for doc-sync failed in {}: {}".format(cwd, commit.stderr.strip())
        )
    return _git_head(cwd), reconciled


def dispatch_doc_sync(spec_paths, run_base, diff, run_dir, tier, codex_bin, cwd,
                      timeout=DEFAULT_TIMEOUT, named_sections=None, models=None):
    """Terminal doc-sync stage (Terminal doc-sync stage spec): one ``codex exec``
    dispatch that reconciles EXISTING documentation to the shipped whole-plan
    ``diff`` — stale references and changed signatures/behavior —
    never authoring new docs, never touching code, and never reconciling issue
    status. Runs only
    after final review passes (the caller's guard). Returns a DocSyncResult:

    - the worker names an unreconcilable doc/contract contradiction -> ``halt``
      (no commit; the run stops for a human, the conflict named);
    - the worker edited an existing doc -> ``reconciled``, committed ``docs: sync``;
    - nothing changed -> ``clean``, no commit.

    A dispatch that crashes or times out also halts with the cause named — it
    produced no usable result, and silently treating that as "no drift" would
    mask the failure (fail-loud, like a reviewer crash). Dispatched with
    ``--json`` (never ``--ephemeral``) like every other stage; the doc-sync
    stage has no role in ``run.json``'s ``threads`` map (Interface: worker |
    reviewer | final-reviewer | final-fixer only) — it is terminal and never
    resumed, so its captured thread id is discarded rather than persisted."""
    model, effort, _ = _pinned(tier, models)
    preamble = contract_preamble(tier)
    brief_path = _doc_sync_brief(spec_paths, diff, run_dir, named_sections)
    with open(brief_path, "r", encoding="utf-8") as f:
        brief = f.read()
    prompt = preamble + "\n\n" + brief
    last_msg_path = os.path.join(run_dir, "doc-sync-last.txt")
    argv = [
        codex_bin,
        "exec",
        "--json",
        *forge_common.CODEX_ISOLATION_ARGS,
        "-m",
        model,
        "-c",
        "model_reasoning_effort={}".format(effort),
        "--output-last-message",
        last_msg_path,
    ]
    if os.path.exists(last_msg_path):
        os.remove(last_msg_path)  # never re-read a prior stage's message
    live_path = os.path.join(run_dir, "doc-sync-live.log")
    events_path = os.path.join(run_dir, "doc-sync-events.jsonl")
    header = "── doc-sync · codex exec · {} · {} ──".format(model, effort)
    update_run_progress(run_dir, None, "doc-sync")
    result = run_json_teed(
        argv, timeout=timeout, live_path=live_path, events_path=events_path,
        header=header, render_line=_render_event_line, stdin_text=prompt,
    )
    if result.timed_out:
        return DocSyncResult(
            status="halt",
            contradiction="doc-sync dispatch timed out after {}s without a "
            "usable result".format(timeout),
        )
    if result.exit_code != 0:
        tail = (result.tail or "").strip()[:300]
        return DocSyncResult(
            status="halt",
            contradiction="doc-sync dispatch exited {}{}".format(
                result.exit_code, ": " + tail if tail else ""),
        )
    last_message = ""
    if os.path.exists(last_msg_path):
        with open(last_msg_path, "r", encoding="utf-8") as f:
            last_message = f.read()
    verdict = _parse_doc_sync(last_message)
    if verdict is not None and verdict.get("doc_sync") == "contradiction":
        return DocSyncResult(
            status="halt",
            contradiction=verdict.get("contradiction") or "(unspecified contradiction)",
        )
    sha, reconciled = _git_commit_doc_sync(cwd)
    if sha is None:
        return DocSyncResult(status="clean")
    return DocSyncResult(status="reconciled", commit=sha, reconciled=reconciled)


def _deferral_stage_key(entry):
    """Identity of a staged deferral across invocations: the stage that
    produced it plus the reviewer's finding id."""
    return (entry.get("task_number"), entry.get("stage"), entry.get("id"))


def deferral_stage_keys(staged):
    """The ``_deferral_stage_key`` set for a deferral list read back from a
    prior invocation's ``run.json`` — what ``stage_deferrals`` refuses to
    stage a second time. Built once, before this invocation stages anything,
    so it names exactly the entries an EARLIER invocation left behind."""
    return {_deferral_stage_key(e) for e in staged}


def stage_deferrals(staged, findings, *, task_number=None, stage=None,
                    carried=frozenset()):
    """Append ``findings`` (``defer``-disposition finding dicts) to a run's
    ``staged`` deferral list, stamping each with the stage that produced it,
    and return ``staged``.

    The stamp is the whole point. ``from`` is specified as plan path PLUS task
    number, and a finding dict (``forge_common.finding_to_dict``) carries no
    task number of its own; nothing downstream can recover which task produced
    a finding, so it is recorded HERE, at staging time, or the contract is
    unreachable. ``forge_status.deferral_provenance`` is the reader.

    A per-task finding gets ``task_number``. A final-review finding belongs to
    no single task, so it gets ``stage: "final-review"`` instead and no task
    number is invented for it — its provenance reads ``"<plan>, final review"``.

    Staging is LOSSLESS: every finding handed to one call is appended. The
    spec's guarantee is that a deferral, once staged, is never lost, and
    collapsing two findings a verdict actually raised would be exactly the
    loss staging exists to prevent — even though ``validate_finding_ids``
    now rejects a verdict that names one id twice, this must not be the
    thing quietly depending on it.

    ``carried`` is the ONE narrow exception, and it is a cross-invocation
    one: the ``_deferral_stage_key`` set of the deferrals read back from the
    prior ``run.json`` (``deferral_stage_keys``). A resumed run re-executes
    its escalated task, whose review legitimately re-reports the same
    deferrable finding; appending that again would file one deferral twice
    and shift every later ``--occurrence`` ordinal onto the wrong entry. The
    already-staged copy wins, keeping list order — and therefore those
    ordinals — stable, along with any ``issue`` already recorded on it.
    Within a single invocation nothing is skipped.

    Each finding is copied before stamping: the same dicts are already
    persisted on the task's own attempt receipt, which records what the
    reviewer said, not the runner's staging bookkeeping."""
    for finding in findings:
        entry = dict(finding)
        if task_number is not None:
            entry["task_number"] = task_number
        if stage is not None:
            entry["stage"] = stage
        if _deferral_stage_key(entry) in carried:
            continue
        staged.append(entry)
    return staged


def _checklist_spec(plan_path, spec_paths):
    """The spec argument ``forge_checklist`` takes: a plan declaring
    ``**Spec files:**`` reads its specs itself and takes none; a legacy plan
    takes its one ``--spec`` file, which is ``spec_paths[0]`` when it has one."""
    if eb.parse_spec_files(eb.read_lines(plan_path)):
        return None
    return spec_paths[0] if spec_paths else None


def _check_spec_set(recorded, current):
    """A resumed run's spec set must equal the recorded one. Compared as sets of
    real paths, so order and spelling never differ; a difference raises naming
    the added and removed paths."""
    rec = {os.path.realpath(p): p for p in recorded}
    cur = {os.path.realpath(p): p for p in current}
    if set(rec) == set(cur):
        return
    added = sorted(cur[r] for r in set(cur) - set(rec))
    removed = sorted(rec[r] for r in set(rec) - set(cur))
    raise RuntimeError(
        "this run's spec set differs from the one recorded in run.json — "
        "added: {}; removed: {}".format(
            ", ".join(added) or "none", ", ".join(removed) or "none"
        )
    )


def run_plan(plan_path, spec_path, run_dir, codex_bin, cwd, effort_overrides=None,
             timeout=DEFAULT_TIMEOUT, autofix_mode="auto", resolve=None):
    """Sequential whole-plan loop. Every invocation first lints the plan (+ spec)
    against documented grammar (Plan lint spec): any error defect is a contract
    error before the run dir exists or anything dispatches, naming every defect;
    a warning-only plan proceeds. Tasks already ``passed`` in this run-dir (a
    resume) are skipped; the rest run through execute_task in dependency order.
    Halts on the first escalation. After every task passes, one plan-level final
    review runs against the whole-plan diff + spec (git repo required), and — once
    that passes — a terminal doc-sync stage reconciles existing docs to the
    shipped diff. ``autofix_mode`` (``auto`` | ``gate``, chosen at the execution
    offer) threads into every per-task and final-review convergence decision:
    ``auto`` runs the disposition matrix, ``gate`` halts on any finding.
    Defer-disposition findings from every task and the final review aggregate into
    ``run.json`` under ``deferrals``, each stamped with the task number (or the
    ``final-review`` stage) that produced it and read back across a resume so
    nothing already staged — or already filed — is lost (``stage_deferrals``);
    the runner writes no durable record of its own — filing happens later, at
    the close-out review gate, via ``forge_memory.py defer``. ``seed``-disposition findings (in-run x
    contract-breaking — a finding against an earlier task's already-committed
    work) similarly aggregate into ``run.json`` under ``seeded_findings``: logged,
    the task's own run is never halted or reworked over them, and they seed the
    final review's discovery packet as pre-seeded prior findings (In-run
    provenance and the seed disposition spec). ``effort_overrides`` (``{task_number:
    level}``, from repeatable ``--effort N=LEVEL``) must reference only task
    numbers present in the plan — an unknown number raises naming the cause.
    ``timeout`` bounds every worker and reviewer ``codex exec`` call.
    ``run.json``'s ``threads`` map (Codex mechanics / Receipts spec) is reset to
    empty at the start of every invocation — including a resume — since a
    persisted session may be stale once a halt lets a human hand-edit code; a
    thread id is never carried across runner invocations, only within one.
    ``seeded_findings``, unlike ``threads``, IS read back from a prior
    invocation's run.json so a seed logged before a resume point is preserved.

    ``resolve`` (``{finding_id: "repair" | "defer"}``, from repeatable
    ``--resolve``) carries a human's answer to a prior ``scope-decision``
    halt into this invocation (Halt resolution). Each id must name a finding
    on the halt record — an id that does not raises, since silently ignoring
    it would resume straight back into the halt the human thought they had
    answered. Resolutions accumulate onto the record's ``approved`` map
    across resumes, exempt those findings from the scope-decision halt for
    the rest of the run, and a ``defer`` resolution is staged through the
    ordinary ``stage_deferrals`` path. The runner applies no fix of its own:
    ``repair`` means the human already made it."""
    # Clean-tree precondition (every invocation, first run and resume): commit
    # discipline only yields clean per-task/whole-plan boundaries if the tree
    # starts clean. Checked before creating the run dir or `.forge/` gitignore so
    # neither perturbs the check. A non-repo cwd (None) skips the precondition.
    dirty = _working_tree_dirty(cwd)
    if dirty:
        raise RuntimeError(
            "working tree not clean at run start — commit or discard before "
            "re-invoking:\n{}".format("\n".join(dirty))
        )
    # Plan lint (Plan lint spec): every documented-grammar defect, before any
    # dispatch — a document defect can never be classified in-diff (a task's
    # diff is code, not the plan/spec specifying it), so surfacing it here as
    # a two-second contract error replaces what would otherwise become a
    # pre-existing x contract-breaking halt mid-run. Every defect (error and
    # warning) is printed; an error defect fails the run before the run dir is
    # created or anything dispatches, naming every defect in the raised
    # message too. A warning-only plan (e.g. a legal empty checklist) prints
    # and proceeds.
    lint_defects = forge_lint.lint_plan(plan_path, spec_path, repo_root=cwd)
    lint_lines = [
        "[{}] {}: {}".format(d.severity, d.where, d.message) for d in lint_defects
    ]
    for line in lint_lines:
        print(line, flush=True)
    if any(d.severity == "error" for d in lint_defects):
        raise RuntimeError("plan lint failed:\n" + "\n".join(lint_lines))
    # The plan's spec set: its `**Spec files:**`, or the legacy `--spec`. A
    # resumed run's set must match the recorded one — checked before the run
    # dir is touched or anything dispatches.
    spec_paths = [
        os.path.abspath(f.path) for f in eb.load_spec_set(plan_path, spec_path)
    ]
    named_sections = named_spec_sections(plan_path, spec_path)
    recorded_specs = _read_specs(run_dir)
    if recorded_specs is not None:
        _check_spec_set(recorded_specs, spec_paths)
    # Parse and validate the plan BEFORE creating the run dir: an unparseable
    # plan (or an --effort pointing at a missing task) is a contract error that
    # must leave no run.json — the spec surfaces it via stderr only.
    # Neither call depends on the run dir.
    tasks = parse_plan_tasks(plan_path)
    order = order_tasks(tasks)
    effort_overrides = effort_overrides or {}
    unknown = sorted(set(effort_overrides) - {t.number for t in tasks})
    if unknown:
        raise RuntimeError(
            "--effort references unknown task number(s) {} — plan has task(s) "
            "{}".format(
                ", ".join(str(n) for n in unknown),
                ", ".join(str(t.number) for t in tasks),
            )
        )
    # Model resolution (codex-runner: Model resolution): one run, one set of
    # models. A resumed run reuses run.json's `models` and reads neither the
    # catalog nor the override file; a first run or a run dir written before
    # the field existed resolves here — a first run before the run dir exists,
    # so a resolution error leaves no run.json, and a legacy resume's error
    # reaches main's contract-error write.
    models = _read_models(run_dir)
    if models is None:
        try:
            resolution = forge_models.resolve(
                TIER_MAP, forge_models.catalog_path(), forge_models.override_path())
        except forge_models.ResolutionError as e:
            raise RuntimeError(str(e))
        models = _models_from_resolution(resolution)
        for warning in resolution.warnings:
            print(warning, file=sys.stderr, flush=True)
        tier_of = {t.number: t.tier for t in tasks}
        for number, effort in sorted(effort_overrides.items()):
            pinned = models[tier_of[number]]
            _check_effort_override(
                number, pinned["model"], effort, pinned["supported_efforts"])
    _require_ignored_run_dir(cwd, run_dir)
    os.makedirs(run_dir, exist_ok=True)
    ensure_forge_gitignore(cwd)
    # The halt record is read FIRST, before every other run.json reader: it is
    # the one reader that raises on malformed JSON (its five siblings catch
    # ValueError and return None), so reading it first turns a corrupt run.json
    # into one clear error rather than a confusing partial read that would look
    # like a fresh run starting against a frozen tree (_read_halt).
    halt_record = _read_halt(run_dir)
    _check_halt_identities(halt_record, run_dir)
    # `halt_state` is what this invocation PERSISTS: the record carried
    # forward while the halted task is unresolved, cleared the moment it
    # resolves, replaced when a new scope-decision halt freezes. It rides
    # every run.json write below, so a crash mid-resume still leaves a
    # resumable run rather than a run whose freeze nothing points at.
    halt_state = halt_record
    resolve = dict(resolve or {})
    # The final review's accumulated unverified entries are read back like
    # `seeded_findings` and `deferrals`: a call a human recorded on an earlier
    # invocation survives every merge below.
    unverified = _read_unverified(run_dir)
    unverified_deferrals = []
    approved = dict((halt_record or {}).get("approved") or {})
    # Only the halt record's own approvals count as already-answered for
    # `--resolve` validation: a run-level-only id has no outstanding question
    # left to resolve, so naming it later (no halt record) must still raise.
    record_approved = frozenset(approved)
    # The run-level `approved` ids outlive the halt record (cleared when the
    # reconciled task passes), so they are read back on every invocation and
    # merged under the record's richer id -> resolution map. An id known only
    # at run level has no resolution to restate; it stays an exemption.
    for approved_id in _read_approved(run_dir):
        approved.setdefault(approved_id, "approved")
    if resolve and (halt_record or {}).get("halt_reason") in (
            "scope-delete", "worker-committed"):
        # A `scope-delete` or `worker-committed` halt poses no question for
        # `--resolve` to answer: the human restores the path or approves the
        # deletion (Scope widening, Deletion halts), or keeps, rewrites or
        # drops the worker's commits (A worker commit halts), in the tree.
        raise RuntimeError(
            "--resolve {}: {} takes no --resolve — act on the tree (restore "
            "the deleted path(s) or approve the deletion; keep, rewrite or "
            "drop the worker's commits), then re-invoke without "
            "it".format(", ".join(sorted(resolve)), _describe_halt(halt_record)))
    unverified_halt = (
        halt_record is not None
        and halt_record.get("stage") == "final-review"
        and halt_record.get("halt_reason") == "unverified"
    )
    if resolve and unverified_halt:
        # An `unverified` stage halt asks one question per open entry; the id
        # is the entry's, never a finding's scope exemption, so nothing here
        # reaches `approved`. Validated whole before any call is written.
        open_keys = [
            (o.get("kind"), o.get("id"))
            for o in halt_record.get("outstanding") or []
        ]
        listing = ", ".join(
            "{}:{}".format(k, i) for k, i in sorted(open_keys)) or "(none)"
        by_key = {(e["kind"], e["id"]): e for e in unverified}
        targets = {}
        for name, resolution in resolve.items():
            # `ID` addresses the one open entry with that id; `KIND:ID`
            # (kind = finding | coverage) addresses it when two share one.
            # A finding entry's id is its identity, so a bare local id also
            # reaches it; a bare id carried by several open entries is
            # ambiguous and raises listing them, never guessed.
            kind, sep, bare = name.partition(":")
            if sep and kind in ("finding", "coverage"):
                matches = [
                    k for k in open_keys
                    if k[0] == kind and (
                        k[1] == bare
                        or (kind == "finding" and _local_id(k[1]) == bare))
                ]
            else:
                matches = [
                    k for k in open_keys
                    if k[1] == name
                    or (k[0] == "finding" and _local_id(k[1]) == name)
                ]
            if not matches:
                raise RuntimeError(
                    "--resolve names {} that the unverified halt record in "
                    "{} does not list — open entries: {}".format(
                        name, run_dir, listing))
            if len(matches) > 1:
                raise RuntimeError(
                    "--resolve {} is ambiguous: {} are all open entries — "
                    "name one as <kind>:<id> (finding:<identity> or "
                    "coverage:<id>)".format(
                        name, " and ".join("{}:{}".format(*m) for m in matches)))
            key = matches[0]
            if key in targets:
                raise RuntimeError(
                    "--resolve names the entry {}:{} twice".format(*key))
            if key not in by_key:
                raise RuntimeError(
                    "--resolve names {}:{}, which the halt record lists but "
                    "run.json in {} carries no unverified entry for".format(
                        key[0], key[1], run_dir))
            targets[key] = resolution
        for key, resolution in targets.items():
            entry = by_key[key]
            verb, _, evidence = resolution.partition(":")
            entry["call"] = {
                "verb": verb, "evidence": evidence if verb == "accept" else None,
            }
            if verb == "defer":
                unverified_deferrals.append({
                    "id": entry["id"],
                    "summary": "unverified {} {}: {}".format(
                        entry["kind"], entry["id"], entry["reason"]),
                })
        resolve = {}
    accepted = sorted(i for i, r in resolve.items() if r.startswith("accept:"))
    if accepted:
        # `accept` answers an unverified entry and nothing else; against any
        # other halt — a scope-decision id above all — it is a contract error.
        raise RuntimeError(
            "--resolve {}: `accept:<evidence>` answers an unverified "
            "final-review entry only, and this run's halt is {} — use "
            "`ID=repair` or `ID=defer` for a scope-decision finding".format(
                ", ".join("{}=accept:".format(i) for i in accepted),
                _describe_halt(halt_record)))
    if resolve:
        # Identities (`t<N>:<id>` / `final:<id>`) — the key
        # convergence_decision matches on and `--status` prints; a bare local
        # id resolves only when exactly one outstanding identity carries it.
        # `--resolve` and the approved-finding exemption are scope-decision-only (Halt
        # resolution): a halt record from any other class contributes no
        # known ids here, so an id it carries is rejected exactly like an
        # unknown one — the other classes pose no scope question for
        # --resolve to answer.
        record_findings = (
            (halt_record or {}).get("findings") or []
            if (halt_record or {}).get("halt_reason") == "scope-decision"
            else []
        )
        known = {f["identity"]: f for f in record_findings}
        outstanding = [i for i in known if i not in record_approved]
        resolved_by_identity = {}
        for name, resolution in resolve.items():
            # An identity the record already approved is accepted again (an
            # idempotent restatement); anything else resolves against the
            # outstanding identities.
            identity = (
                name if name in known or name in record_approved
                else _resolve_identity(name, outstanding)
            )
            if identity in resolved_by_identity:
                raise RuntimeError(
                    "--resolve names the finding {} twice".format(identity))
            resolved_by_identity[identity] = resolution
        resolve = resolved_by_identity
        approved.update(resolve)
    if halt_record is not None:
        halt_record["approved"] = approved  # accumulates across resumes
    approved_ids = frozenset(approved)
    # Whole-plan final-review diff base: the run-start HEAD, captured once and
    # persisted in run.json so a resume reuses it rather than a HEAD that has
    # advanced past already-committed tasks.
    run_base = _read_base_commit(run_dir) or _git_head(cwd)
    prior_task_list = _read_run_tasks(run_dir) or []
    prior_commits = {t.get("number"): t.get("commit") for t in prior_task_list}
    prior_tasks = {t.get("number"): t for t in prior_task_list}
    # Run start time survives a resume so the monitor's elapsed doesn't reset; pid
    # is the current process (a liveness hint the monitor/--status can probe).
    run_started = _read_started_at(run_dir) or utc_iso()
    run_pid = os.getpid()

    # Seed the full task roster (dependency order) as `queued` so run.json is a
    # complete, self-contained record the monitor renders — queued tasks included —
    # then update each entry in place as it runs. summary_by_num indexes the same
    # dict objects for O(1) update.
    task_summaries = [
        {
            "number": t.number,
            "title": t.title,
            "tier": t.tier,
            "status": "queued",
            "attempts": 0,
            "commit": None,
            "started_at": None,
            "ended_at": None,
            "first_started_at": None,
            "active_secs": 0,
        }
        for t in order
    ]
    summary_by_num = {s["number"]: s for s in task_summaries}
    overall = "passed"
    escalated = False
    # Defer-disposition findings aggregate here across every task and the final
    # review; surfaced in the terminal run.json. The runner writes no durable
    # record of its own — filing happens later, at the close-out review gate,
    # via forge_memory.py defer.
    # Staged deferrals — like seeded_findings below, and unlike `threads`,
    # this READS BACK the prior run.json: a resume `continue`s past every
    # already-passed task before its findings are aggregated, so an
    # accumulator that started empty would have the terminal write erase
    # every earlier staged deferral and the `issue` numbers already filed
    # against them (_read_deferrals). Order is preserved because prior
    # entries keep their positions and this invocation's only ever append —
    # forge_memory.py's `--occurrence` is an ordinal into this list.
    # `carried_deferrals` names exactly what the PRIOR invocation staged, so
    # a re-executed task re-reporting the same finding is not staged twice;
    # within this invocation staging is lossless (stage_deferrals).
    deferrals = list(_read_deferrals(run_dir) or [])
    carried_deferrals = deferral_stage_keys(deferrals)
    # A `defer` resolution is a human answering the scope question with "file
    # it for later" — the same disposition a deferrable finding would have
    # reached on its own, so it stages through the ordinary path (stamped with
    # the halted task, deduplicated against what a prior invocation staged).
    if halt_record is not None:
        stage_deferrals(
            deferrals,
            [g for g in halt_record.get("findings") or []
             if approved.get(g["identity"]) == "defer"],
            task_number=halt_record.get("task"), carried=carried_deferrals,
        )
    # A `defer` call on an unverified entry stages like any other deferral,
    # stamped with the stage that raised it.
    stage_deferrals(deferrals, unverified_deferrals, stage="final-review",
                    carried=carried_deferrals)
    doc_sync_record = None
    # Per-role codex exec session-id map (Codex mechanics spec) — cleared here at
    # invocation start (never read back from a prior run.json), populated in
    # place by dispatch_worker/_dispatch_review_call/dispatch_final_review_fix as
    # the run proceeds, and rewritten into run.json alongside every other field.
    threads = {}
    # seed-disposition findings (in-run x contract-breaking; In-run provenance
    # and the seed disposition spec) — unlike threads, this DOES read back a
    # prior invocation's run.json, so a seed logged by an already-passed task
    # is never lost when this invocation's own accumulator starts fresh; every
    # task still executed this invocation appends its own seeds in place.
    seeded_findings = list(_read_seeded_findings(run_dir) or [])
    # Widenings aggregate from passing receipts (Receipts and run state) and
    # are read back like `deferrals`: a passed task is skipped on resume, so
    # an accumulator that started empty would erase its entries.
    widenings = _read_widenings(run_dir)

    # Incremental run.json: write `running` before the first task so --status/the
    # monitor can distinguish an in-progress run from a dead one, and rewrite after
    # each passed task so live per-task progress is visible. base_commit rides
    # along so a resume still reads it; started_at/pid feed the monitor.
    write_run_json(run_dir, plan_path, spec_paths, "running", task_summaries, run_base,
                   started_at=run_started, pid=run_pid, threads=threads,
                   seeded_findings=seeded_findings or None, halt=halt_state,
                   deferrals=deferrals or None, approved=approved_ids or None,
                   unverified=unverified or None,
                   widenings=widenings or None, models=models)
    # Drop a short launcher for the standing monitor and print a one-token command
    # (a long absolute path line-wraps in the session and is hard to run).
    write_watch_launcher(cwd, os.path.join(SCRIPTS_DIR, "forge-monitor.py"))
    print("monitor: sh .forge/watch   (if not already watching)", flush=True)

    # order_tasks yields dependency order (each dependency before its dependents)
    # and the loop breaks on the first escalation, so a dependent is never reached
    # unless every dependency already passed — no separate depends-on guard needed.
    for task in order:
        summary = summary_by_num[task.number]
        if latest_status(run_dir, task.number) == "passed":
            # Resume: a prior invocation already completed this task.
            prior = _read_latest_receipt(run_dir, task.number) or {}
            prior_summary = prior_tasks.get(task.number, {})
            summary.update({
                "status": "passed",
                "attempts": prior.get("attempt", 1),
                "commit": prior_commits.get(task.number),
                "started_at": prior_summary.get("started_at"),
                "ended_at": prior_summary.get("ended_at"),
                "first_started_at": prior_summary.get("first_started_at"),
                "active_secs": prior_summary.get("active_secs") or 0,
            })
            continue

        _clear_task_receipts(run_dir, task.number)
        print("task {}: {} — starting".format(task.number, task.title), flush=True)
        task_started = utc_iso()
        # Mark the task `running` with its start time so the monitor lights the row
        # and shows live per-task elapsed (its summary is otherwise `queued` until
        # it completes).
        first_started, active_secs = _carry_task_timing(
            prior_tasks.get(task.number, {}))
        summary.update({"status": "running", "started_at": task_started,
                        "first_started_at": first_started or task_started,
                        "active_secs": active_secs})
        write_run_json(run_dir, plan_path, spec_paths, "running", task_summaries,
                       run_base, started_at=run_started, pid=run_pid, threads=threads,
                       seeded_findings=seeded_findings or None, halt=halt_state,
                       deferrals=deferrals or None, approved=approved_ids or None,
                       unverified=unverified or None,
                       widenings=widenings or None, models=models)
        # Resume a frozen scope-decision halt on the task it names: replay the
        # paused attempt onto the fixed tree, then hand execute_task the
        # reconciliation context. `restore_freeze`'s own return value decides
        # restore-versus-reference — never a heuristic about which files
        # changed — and a freeze commit that no longer resolves raises naming
        # the sha rather than silently dropping the human's paused work.
        resume_ctx = None
        if halt_record is not None and halt_record.get("task") == task.number:
            freeze_commit = halt_record.get("freeze_commit")
            # Computed BEFORE the replay: afterwards the tree also carries the
            # paused attempt, which is the worker's own work, not part of what
            # changed around it while it was paused.
            resolution_delta = _resolution_delta(
                cwd, halt_record.get("freeze_base")
            )
            frozen = ""
            restored = False
            if freeze_commit:
                restored = restore_freeze(cwd, freeze_commit)
                if not restored:
                    frozen = freeze_diff(cwd, freeze_commit)
            # The freeze carries the plan file's `escalated: ...` annotation
            # (written before the freeze so the halt is recorded alongside the
            # work it paused), and the replay puts it back in the working
            # tree, where it would ride into this task's review diff. Take it
            # back off: the resumed task's reviewer is a fresh agent that is
            # never told the work was frozen (`discovery-review-is-cold`).
            # Its counterpart guard is in `_packet_for`, which strips the same
            # annotation out of the extracted task block.
            strip_ledger_annotation(plan_path, task)
            # ONLY the findings this human actually resolved reach the
            # reconciliation brief, each stamped with its resolution: the
            # record's other findings are still open questions, and a brief
            # that listed them as resolved would tell the worker the tree was
            # fixed for something nobody answered (the exemption is opt-in —
            # a resume with no --resolve resolves nothing at all).
            resolved_entries = []
            for entry in halt_record.get("findings") or []:
                if entry["identity"] in approved:
                    resolved_entries.append(
                        dict(entry, resolution=approved[entry["identity"]])
                    )
            resume_ctx = HaltResume(
                restored=restored,
                resolution_delta=resolution_delta,
                frozen_diff=frozen,
                findings=resolved_entries,
                attempt=halt_record.get("attempt") or 0,
                state=ConvergenceState.from_dict(
                    halt_record.get("convergence_state")
                ),
                halt_reason=halt_record.get("halt_reason"),
            )
        halt_out = {}
        # The task's checkpoint, recorded once for this invocation just before
        # its first worker dispatch — after a resumed task's frozen work is
        # replayed (HEAD is unaffected by it), so a fix the human committed
        # before re-invoking is inside it (Scope widening, The checkpoint).
        outcome = execute_task(
            task, plan_path, spec_path, run_dir, codex_bin, cwd, threads,
            effort_override=effort_overrides.get(task.number), timeout=timeout,
            autofix_mode=autofix_mode, run_base=run_base,
            seeded_findings=seeded_findings, approved_ids=approved_ids,
            resume=resume_ctx, halt_out=halt_out,
            checkpoint=_record_checkpoint(cwd, plan_path), models=models,
        )
        stage_deferrals(deferrals, outcome.deferrals,
                        task_number=task.number, carried=carried_deferrals)
        print("task {}: {} ({} attempt(s))".format(
            task.number, outcome.status, outcome.attempts), flush=True)
        summary.update({
            "status": outcome.status,
            "attempts": outcome.attempts,
            "ended_at": utc_iso(),
        })
        if outcome.status == "passed":
            # The passing receipt, and only a passing one, carries the
            # widenings this task adds to the run's close-out list.
            widenings = aggregate_widenings(
                widenings, "t{}".format(task.number),
                (_read_latest_receipt(run_dir, task.number) or {}).get(
                    "widenings"))
            annotate_ledger(
                plan_path, task, "passed, {} attempt(s)".format(outcome.attempts)
            )
            # Commit this task's slice (ledger annotation included); records the
            # SHA, or None when the task changed nothing (no empty commit).
            summary["commit"] = _git_commit_task(cwd, task)
            if halt_state is not None and halt_state.get("task") == task.number:
                # The frozen halt is answered and its work is committed; the
                # record must not outlive it, or the next invocation would
                # replay a freeze that is already in the mainline.
                halt_state = None
            write_run_json(
                run_dir, plan_path, spec_paths, "running", task_summaries, run_base,
                started_at=run_started, pid=run_pid, threads=threads,
                seeded_findings=seeded_findings or None, halt=halt_state,
                deferrals=deferrals or None, approved=approved_ids or None,
                unverified=unverified or None,
                widenings=widenings or None, models=models,
            )
        else:
            reviewer_wrote = halt_out.get("reviewer_wrote")
            if reviewer_wrote is None:
                annotate_ledger(
                    plan_path, task, "escalated: {}".format(outcome.summary)
                )
            # A `reviewer-wrote` halt writes no ledger annotation: its freeze
            # is the pre-review capture, which cannot carry an edit made after
            # the review, and an annotation left in the tree would be the one
            # dirty path at exit. The receipt and halt record carry the halt.
            # Every halt class freezes the paused attempt under a
            # forge-owned ref, leaving the tree at the checkpoint, so the
            # human's fix (or re-tier, or defer, or --gate reconsideration)
            # lands on the same base the resumed task will be reviewed
            # against and the clean-tree precondition needs no exception
            # (Halt resolution / Commit discipline). Each of the resolutions
            # a halt invites is followed by a re-invocation, so
            # `regression`/`stuck`/`backstop`/`gate` need the frozen tree for
            # exactly the reason `scope-decision` does — freezing only one
            # class would leave the others dirty-and-unrecorded, and a
            # resumed run that then halted on a different class would strand
            # its restored work in a ref nothing points at. Only
            # `scope-decision` poses a human resolution question that
            # `--resolve`/the approved-finding exemption answers; that stays
            # scope-only below. The ledger annotation is written FIRST, so it
            # rides inside the freeze rather than being left behind as the
            # one dirty path that would refuse the very resume this exists
            # to enable — the freeze commit is where the halt stays recorded
            # next to the work it paused. The resume replays it with the rest
            # of the freeze and then strips it back off
            # (`strip_ledger_annotation`, above): the resumed task's reviewer
            # is a cold discovery reviewer and is never told the work was
            # frozen (`discovery-review-is-cold`). A later pass writes the
            # `passed` annotation in its place.
            #
            # A freeze failure is fail-loud, never a silent "nothing to
            # freeze": freeze_attempt raises (an untracked nested repo cannot
            # be captured and must not be cleaned away), and a null
            # freeze_commit — the tree already equals the checkpoint — is a
            # different state entirely.
            run_id = os.path.basename(os.path.normpath(run_dir))
            if reviewer_wrote is not None:
                freeze_base = reviewer_wrote["before"]["head"]

                def record_halt(freeze_error):
                    # Written before the freeze runs (and again if it fails),
                    # so a git failure cannot leave a dirty tree unrecorded.
                    write_run_json(
                        run_dir, plan_path, spec_paths, "running",
                        task_summaries, run_base, started_at=run_started,
                        pid=run_pid, threads=threads,
                        seeded_findings=seeded_findings or None,
                        halt={
                            "task": task.number,
                            "attempt": halt_out.get("attempt", outcome.attempts),
                            "freeze_commit": None,
                            "freeze_base": freeze_base,
                            "convergence_state": halt_out.get("convergence_state") or {},
                            "halt_reason": outcome.halt_reason,
                            "findings": halt_out.get("findings") or [],
                            "repair_task": outcome.repair_task,
                            "approved": approved,
                            "changes": reviewer_wrote["changes"],
                            "reviewer_head": reviewer_wrote["reviewer_head"],
                            "freeze_error": freeze_error,
                        },
                        deferrals=deferrals or None,
                        approved=approved_ids or None,
                        unverified=unverified or None,
                        widenings=widenings or None, models=models,
                    )

                freeze_commit = _freeze_reviewer_wrote(
                    cwd, freeze_ref_name(run_id, task.number), reviewer_wrote,
                    record_halt=record_halt,
                )
            else:
                freeze_base = _git_head(cwd)
                freeze_commit = freeze_attempt(
                    cwd, freeze_ref_name(run_id, task.number)
                )
            halt_state = {
                "task": task.number,
                "attempt": halt_out.get("attempt", outcome.attempts),
                "freeze_commit": freeze_commit,
                "freeze_base": freeze_base,
                "convergence_state": halt_out.get("convergence_state") or {},
                "halt_reason": outcome.halt_reason,
                "findings": halt_out.get("findings") or [],
                "repair_task": outcome.repair_task,
                "approved": approved,
            }
            if reviewer_wrote is not None:
                halt_state["changes"] = reviewer_wrote["changes"]
                halt_state["reviewer_head"] = reviewer_wrote["reviewer_head"]
            if halt_out.get("deleted"):
                halt_state["deleted"] = halt_out["deleted"]
            if halt_out.get("worker_committed"):
                halt_state["worker_committed"] = halt_out["worker_committed"]
            overall = "escalated"
            escalated = True
            break

    if not escalated and halt_state is not None and halt_state.get("stage"):
        # A stage halt record carried in from a prior invocation describes a
        # stage this invocation is about to re-run from scratch (a stage
        # freeze is never replayed). Clear it before that re-run, exactly as
        # the task loop clears a task record once its task passes, so a
        # resolved stage halt does not outlive itself in run.json.
        halt_state = None

    # Resuming a run where every remaining task was already `passed` skips the
    # loop's own write_run_json calls entirely (each iteration just `continue`s),
    # leaving run.json's tasks stamped `queued` from the seed write above for the
    # whole final-review phase. Flush the corrected summaries before entering it.
    if not escalated:
        write_run_json(run_dir, plan_path, spec_paths, "running", task_summaries,
                       run_base, started_at=run_started, pid=run_pid, threads=threads,
                       seeded_findings=seeded_findings or None, halt=halt_state,
                       deferrals=deferrals or None, approved=approved_ids or None,
                       unverified=unverified or None,
                       widenings=widenings or None, models=models)

    if not escalated and run_base is not None:
        # Final broad review: whole-plan diff + spec, one reviewer at the plan's
        # highest task tier (not a pinned ceiling), now run through the same
        # convergence loop as a per-task review (Final review spec) — a fix
        # dispatch reworks in-diff/contract-breaking findings in-loop, and only a
        # genuine scope decision (or --gate, wired in Task 7) halts. Skipped when
        # the diff is empty (nothing to review) or cwd is not a git repo (no
        # baseline).
        diff = _git_diff(cwd, run_base)
        if diff.strip():
            final_tier = max(tasks, key=lambda t: TIER_ORDER.index(t.tier)).tier
            final_halt_out = {}
            # The final stage's checkpoint: HEAD now, after the last task's
            # commit (or its skipped commit — HEAD exists either way).
            final_outcome = run_final_review_loop(
                spec_paths, run_base, run_dir,
                codex_bin, cwd, final_tier,
                autofix_mode, threads, timeout=timeout, plan_path=plan_path,
                seeded_findings=seeded_findings, named_sections=named_sections,
                halt_out=final_halt_out, approved_ids=approved_ids,
                unverified=unverified,
                checkpoint=_record_checkpoint(cwd, plan_path),
                models=models,
            )
            unverified = final_outcome.unverified
            if final_outcome.status == "passed":
                try:
                    with open(os.path.join(run_dir, "final-review.json"),
                              encoding="utf-8") as f:
                        final_block = json.load(f).get("widenings")
                except (OSError, ValueError) as e:
                    raise RuntimeError(
                        "cannot read the final review receipt: {}".format(e))
                widenings = aggregate_widenings(widenings, "final", final_block)
            stage_deferrals(deferrals, final_outcome.deferrals,
                            stage="final-review", carried=carried_deferrals)
            if final_outcome.status == "escalated":
                overall = "escalated-final-review"
                # An applied fix dispatch's edits are still in the tree here
                # (the `fix: final-review` commit lands only on a pass) —
                # freeze them so the run exits clean and the next invocation
                # is not refused by the clean-tree precondition.
                halt_state = _freeze_stage_halt(
                    cwd, run_dir, "final-review", final_outcome.halt_reason,
                    reviewer_wrote=final_halt_out.get("reviewer_wrote"),
                    worker_committed=final_halt_out.get("worker_committed"),
                    write_halt=lambda rec: write_run_json(
                        run_dir, plan_path, spec_paths, "escalated-final-review",
                        task_summaries, run_base, started_at=run_started,
                        pid=run_pid, threads=threads,
                        seeded_findings=seeded_findings or None, halt=rec,
                        deferrals=deferrals or None,
                        approved=approved_ids or None,
                        unverified=unverified or None,
                        widenings=widenings or None, models=models,
                    ),
                )
            elif _open_unverified(unverified):
                # The review passed but an unverified entry has no human call
                # (The disposition matrix): a stage halt of class
                # `unverified`, frozen like any stage halt (nothing is left
                # to freeze after a pass; the helper runs all the same), with
                # doc-sync not run. The open entries are the payload: the
                # presentation, and what `--resolve` ids are checked against.
                overall = "escalated-final-review"
                halt_state = _freeze_stage_halt(
                    cwd, run_dir, "final-review", "unverified")
                halt_state["outstanding"] = [
                    {"kind": e["kind"], "id": e["id"], "reason": e["reason"]}
                    for e in _open_unverified(unverified)
                ]
            else:
                # Terminal doc-sync: reconcile existing docs to the shipped diff,
                # only now that every code gate is green (never masks a code
                # defect as drift). The diff is recomputed so it includes any
                # `fix: final-review` commit the loop just landed. A doc/contract
                # contradiction it cannot mechanically reconcile halts the run.
                doc_sync = dispatch_doc_sync(
                    spec_paths, run_base,
                    _git_diff(cwd, run_base), run_dir,
                    final_tier, codex_bin, cwd, timeout=timeout,
                    named_sections=named_sections, models=models,
                )
                doc_sync_record = {
                    "status": doc_sync.status,
                    "commit": doc_sync.commit,
                    "reconciled": doc_sync.reconciled,
                }
                if doc_sync.contradiction:
                    doc_sync_record["contradiction"] = doc_sync.contradiction
                if doc_sync.status == "halt":
                    overall = "escalated-doc-sync"
                    # Same reason as the final-review halt above: a doc-sync
                    # that edited before it halted (or was killed mid-edit)
                    # returns before `_git_commit_doc_sync`, so nothing else
                    # takes those edits out of the tree.
                    halt_state = _freeze_stage_halt(
                        cwd, run_dir, "doc-sync", None
                    )

    # Terminal write: no current_task/current_phase, so the pointer is cleared —
    # the monitor stops the spinner and paints the terminal-state banner. The
    # autonomy record (autofix_mode always; deferrals/doc_sync when present) rides
    # the final write for --status and the orchestrator's completion summary.
    write_run_json(run_dir, plan_path, spec_paths, overall, task_summaries, run_base,
                   started_at=run_started, pid=run_pid,
                   deferrals=deferrals or None, autofix_mode=autofix_mode,
                   doc_sync=doc_sync_record, threads=threads,
                   seeded_findings=seeded_findings or None, halt=halt_state,
                   approved=approved_ids or None,
                   unverified=unverified or None,
                   widenings=widenings or None, models=models)
    return 0 if overall == "passed" else 2


def resume(plan_path, spec_path, run_dir):
    """Re-invoke over an existing ``run_dir``: tasks whose latest receipt status is
    ``passed`` are skipped (not re-dispatched); execution resumes at the first
    incomplete/escalated task. Receipts + plan checkboxes are the only resume
    state (Resume spec). A thin, documented alias over ``run_plan`` — whose
    skip-passed logic already makes every invocation resumable — using the
    production defaults: ``codex`` on PATH and the current working directory."""
    return run_plan(plan_path, spec_path, run_dir, "codex", os.getcwd())


RESOLUTIONS = ("repair", "defer")
ACCEPT_PREFIX = "accept:"


def parse_resolutions(entries):
    """``--resolve ID=repair|defer|accept:<evidence>`` entries ->
    ``{id: resolution}`` with the resolution kept as written (``"repair"``,
    ``"defer"`` or ``"accept:<evidence>"``, evidence stripped).

    ``repair`` is "I fixed it", ``defer`` is "file it for later"; both answer
    a ``scope-decision`` halt or an ``unverified`` entry (Halt resolution).
    ``accept:<evidence>`` answers an unverified entry only and requires
    non-empty evidence. Raises RuntimeError naming the entry on a malformed
    one, an unknown resolution, ``accept`` without evidence, ``repair`` or
    ``defer`` carrying evidence text, or one id given two different
    resolutions — never guesses at what was meant (parsers-fail-loud), because
    a misread resolution either re-halts a run the human thought they had
    answered or waves through a decision they never made."""
    out = {}
    for entry in entries or []:
        if "=" not in entry:
            raise RuntimeError(
                "--resolve expects ID=repair|defer|accept:EVIDENCE, "
                "got {!r}".format(entry)
            )
        finding_id, _, resolution = entry.partition("=")
        finding_id = finding_id.strip()
        resolution = resolution.strip()
        if not finding_id:
            raise RuntimeError(
                "--resolve entry {!r} names no finding id".format(entry)
            )
        verb, colon, evidence = resolution.partition(":")
        if verb == "accept":
            if not colon or not evidence.strip():
                raise RuntimeError(
                    "--resolve {!r}: accept requires non-empty evidence — "
                    "write {}=accept:<what you checked>".format(
                        entry, finding_id)
                )
            resolution = ACCEPT_PREFIX + evidence.strip()
        elif verb in RESOLUTIONS:
            if colon:
                raise RuntimeError(
                    "--resolve {!r}: {} takes no evidence text — only "
                    "accept:<evidence> does".format(entry, verb)
                )
        else:
            raise RuntimeError(
                "--resolve {}: resolution must be one of {}, got {!r}".format(
                    finding_id,
                    ", ".join(RESOLUTIONS + ("accept:<evidence>",)),
                    resolution,
                )
            )
        if finding_id in out and out[finding_id] != resolution:
            raise RuntimeError(
                "--resolve names finding {} twice, as {} and {}".format(
                    finding_id, out[finding_id], resolution
                )
            )
        out[finding_id] = resolution
    return out


def _default_run_dir():
    stamp = datetime.datetime.now().strftime("%Y%m%dT%H%M%S")
    return os.path.join(".forge", "runs", stamp)


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="forge-run.py",
        description="Deterministic whole-plan task runner over `codex exec`.",
    )
    parser.add_argument("plan", nargs="?", help="approved plan markdown file")
    parser.add_argument(
        "--spec",
        help="design spec markdown file, for a legacy plan with no "
        "**Spec files:** header",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="read-only: print the run summary for --run-dir and exit; "
        "dispatches nothing (plan/--spec not required)",
    )
    parser.add_argument(
        "--run-dir",
        default=None,
        help="receipt directory (default: .forge/runs/<timestamp>/)",
    )
    parser.add_argument(
        "--codex-bin",
        default="codex",
        help="path to the codex executable (test seam; default: codex on PATH)",
    )
    parser.add_argument(
        "--effort",
        action="append",
        default=[],
        metavar="N=LEVEL",
        help="per-task worker reasoning-effort override (repeatable); LEVEL in "
        "{}; applies to that task's worker dispatch only, never the "
        "reviewer".format(", ".join(ALLOWED_EFFORTS)),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help="seconds before a worker/reviewer codex subprocess is killed "
        "(default: {})".format(DEFAULT_TIMEOUT),
    )
    parser.add_argument(
        "--resolve",
        action="append",
        default=[],
        metavar="ID=repair|defer|accept:EVIDENCE",
        help="carry a human resolution into this resumed invocation "
        "(repeatable): `repair` = I already fixed it, `defer` = file it for "
        "later. On a scope-decision halt it exempts that finding for the rest "
        "of the run; on an unverified final-review halt the id is an open "
        "entry's and `accept:EVIDENCE` records your own evidence (required, "
        "non-empty). The runner applies no fix of its own",
    )
    parser.add_argument(
        "--autofix",
        choices=AUTOFIX_MODES,
        default="auto",
        help="review-finding autonomy (chosen at the execution offer): `auto` "
        "runs the disposition matrix (fix in-diff contract-breaking, defer "
        "improvements, halt a pre-existing scope decision); `gate` halts on any "
        "finding (default: auto)",
    )
    args = parser.parse_args(argv)

    # Read-only status mode: print the run summary from run.json + receipts and
    # exit. Dispatches nothing; plan/--spec are not required.
    if args.status:
        if not args.run_dir:
            parser.error("--status requires --run-dir")
        state = forge_status.read_run_state(args.run_dir)
        if state is None:
            print("no run at {}".format(args.run_dir))
        else:
            print(forge_status.render_status(state))
        return 0

    if not args.plan:
        parser.error("plan is required (or use --status --run-dir)")

    run_dir = args.run_dir or _default_run_dir()
    try:
        effort_overrides = parse_effort_overrides(args.effort)
        return run_plan(
            args.plan, args.spec, run_dir, args.codex_bin, os.getcwd(),
            effort_overrides=effort_overrides, timeout=args.timeout,
            autofix_mode=args.autofix, resolve=parse_resolutions(args.resolve),
        )
    except (RuntimeError, forge_git.FingerprintError) as e:
        # A FingerprintError (a git call inside a fingerprint, snapshot or
        # delta capture failed) is a packet-generation-class contract error:
        # its message names the git command. It is not a RuntimeError so the
        # resume fallbacks never absorb it; it is caught here and nowhere else.
        print("error: {}".format(e), file=sys.stderr)
        # Persist a contract-error marker when the run dir already exists, so
        # --status reports it. Errors before the run dir exists (dirty tree,
        # unparseable plan) leave no run.json — stderr is the only signal.
        # Preserve any base_commit/tasks already persisted so a later resume is
        # unaffected (the error may have struck mid-run, after tasks committed).
        if os.path.isdir(run_dir):
            try:
                # Preserve the run's started_at (monitor elapsed) and record the
                # current pid; omitting current_task/current_phase clears the live
                # pointer so the monitor paints the contract-error banner and stops
                # the spinner rather than freezing a task mid-flight.
                # A halt record survives a contract error: each write
                # rebuilds run.json from scratch, so omitting it here would
                # erase the freeze pointer and make a resumable run
                # unresumable — a bad --resolve id would cost the human their
                # paused work. Read tolerantly: _read_halt raises on a
                # malformed run.json, which is itself one of the errors that
                # can land here.
                try:
                    prior_halt = _read_halt(run_dir)
                except RuntimeError:
                    prior_halt = None
                # A malformed `approved` value must not discard the halt
                # record read above, so the two reads are separate.
                try:
                    prior_approved = _read_approved(run_dir)
                except RuntimeError:
                    prior_approved = []
                # The recorded spec set is preserved, not replaced by this
                # invocation's: a spec-set mismatch is itself a contract error,
                # and overwriting the record with the mismatching set would let
                # the next resume pass the check.
                # A first invocation has no recorded set, so it records the
                # plan's own; if that cannot be determined it records none,
                # which a later invocation's check treats as no prior run.
                # Same for the final review's unverified entries and their
                # calls: this rebuild would otherwise erase what the human
                # already answered.
                try:
                    prior_unverified = _read_unverified(run_dir)
                except RuntimeError:
                    prior_unverified = []
                try:
                    prior_widenings = _read_widenings(run_dir)
                except RuntimeError:
                    prior_widenings = []
                try:
                    prior_models = _read_models(run_dir)
                except RuntimeError:
                    prior_models = None
                specs = _read_specs(run_dir)
                if specs is None:
                    try:
                        specs = [
                            os.path.abspath(f.path)
                            for f in eb.load_spec_set(args.plan, args.spec)
                        ]
                    except (RuntimeError, OSError):
                        specs = None
                write_run_json(
                    run_dir, args.plan, specs,
                    "contract-error",
                    _read_run_tasks(run_dir) or [], _read_base_commit(run_dir),
                    contract_error=str(e),
                    started_at=_read_started_at(run_dir), pid=os.getpid(),
                    halt=prior_halt, approved=prior_approved or None,
                    unverified=prior_unverified or None,
                    widenings=prior_widenings or None,
                    models=prior_models,
                )
            except OSError:
                pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
