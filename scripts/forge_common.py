"""forge_common — shared foundation for forge-run.py and its helper modules.

Holds the runner's dataclasses, the tier/effort/contract constants (each with a
single update point), and the two hyphenated sibling scripts (``extract-brief``,
``review-packet``) loaded once via importlib and re-exported as ``eb``/``rp`` so
every module shares one instance. Imported as a plain module (``import
forge_common``) so ``sys.modules`` caches a single object — dataclass identity is
preserved across forge_plan/forge_git/forge_receipts and the test suite.
"""
import importlib.util
import json
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field


SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(SCRIPTS_DIR)


def _load_sibling(mod_name, filename):
    """Load a sibling script by path (its filename is hyphenated, so it cannot be
    a normal import). One instance, shared via re-export."""
    spec = importlib.util.spec_from_file_location(
        mod_name, os.path.join(SCRIPTS_DIR, filename)
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Reuse extract-brief.py for plan/spec parsing and review-packet.py for reviewer
# packets — no duplicated heading grammar or packet assembly.
eb = _load_sibling("forge_run_extract_brief", "extract-brief.py")
rp = _load_sibling("forge_run_review_packet", "review-packet.py")


# Tier -> (family, model_reasoning_effort). A family is the <family> part of a
# catalog slug gpt-<version>-<family>; forge_models.py resolves each to the
# newest model at run start. Single update point on tier churn.
TIER_MAP = {
    "trivial": ("luna", "high"),
    "standard": ("sol", "medium"),
    "complex": ("sol", "high"),
}
# Argument groups for every `codex exec` the runner spawns, cold and resume
# alike. Single update point, as TIER_MAP is for models: subagents and memories
# are off whatever the user's Codex config says. No dispatch carries a sandbox
# override, reviewers included: the write guarantee is the runner's
# unchanged-repository check, not a sandbox. agents.enabled=false, not
# `--disable multi_agent`: the model catalog's multi-agent setting outranks
# that feature flag (codex-cli 0.154.0), so the flag alone is ignored.
CODEX_ISOLATION_ARGS = (
    "-c", "agents.enabled=false",
    "--disable", "multi_agent_v2",
    "--disable", "memories",
)
TIER_ORDER = ("trivial", "standard", "complex")  # ascending; index gives rank
# Reviewer routing reads TIER_MAP directly (reviewer tier = task tier; the
# once-separate reviewer table is retired to remove the stale-drift hazard of
# two tier tables silently diverging on a model-churn edit).
# Worker contract source per tier — agents/*.md body (frontmatter stripped),
# single source shared with the Claude Code harness.
CONTRACT_AGENT = {
    "trivial": "forge-light",
    "standard": "forge-standard",
    "complex": "forge-deep",
}

_ACC_TAIL_CHARS = 2000

# Backstop against slow non-convergence, not a target cap — the convergence
# loop decides pass/rework/halt on per-attempt progress; this is only a
# seatbelt, raised from the old 2-iteration cap (spec:
# docs/forge/specs/execution.md: every prior halt at 2 resolved on one more
# manual run, i.e. the cap was tripping on converging work, not a considered
# gate).
MAX_ATTEMPTS_BACKSTOP = 5

# --autofix modes: "auto" applies the disposition matrix (default, fixes the
# in-diff x contract-breaking quadrant in-loop); "gate" halts on any finding
# regardless of quadrant — the conservative escape hatch (spec:
# docs/forge/specs/execution.md).
AUTOFIX_MODES = ("auto", "gate")

# Halt reasons surfaced on an escalated TaskOutcome / final review (Disposition
# matrix + Rework loop & convergence specs).
HALT_REASONS = ("scope-decision", "regression", "stuck", "backstop", "gate",
                "scope-delete")

# Halt reasons only ever read from a halt record written before Scope widening
# replaced the repair-scope check. No new code emits one; a persisted record
# carrying it still resumes like any halt class.
LEGACY_HALT_REASONS = ("repair-out-of-scope",)

# Default subprocess timeout (seconds) for worker and reviewer `codex exec`
# calls; overridable via --timeout. A hung worker/reviewer must not hang the
# runner forever (final-review finding).
DEFAULT_TIMEOUT = 3600

# Allowed --effort override levels (per-task worker dispatch only). `ultra` is
# deliberately excluded — it is prohibited at every tier (spec:
# docs/forge/specs/codex-runner.md).
ALLOWED_EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Reviewer verdict contract — the machine-readable half the runner parses. Kept
# here (not agents/*.md) because the JSON shape is a runner concern; the
# reviewer's judgement rules live in the agents/*.md review paragraph (preamble).
REVIEW_VERDICT_INSTRUCTION = (
    "End your message with your verdict as exactly one JSON object and nothing "
    "after it: {\"verdict\": \"pass\", \"coverage\": [ ... ]} when the diff "
    "satisfies the spec and the task, or {\"verdict\": \"findings\", "
    "\"coverage\": [ ... ], \"findings\": [ ... ]} listing every issue as a "
    "finding object: {\"id\": \"f1\", \"summary\": \"one line\", "
    "\"location\": {\"file\": \"path\", \"lines\": \"12-20\"}, \"provenance\": "
    "\"in-diff\" | \"pre-existing\", \"impact\": \"contract-breaking\" | "
    "\"improvement\" | \"unverifiable\", \"contract_ref\": \"a ref "
    "copied verbatim from the '## Citable refs' list in this review's packet\" "
    "| null, \"convergence\": \"resolved\" | \"carried\" "
    "| \"new\" | null, \"carried_from\": \"prior finding id\" | null, "
    "\"repair_task\": {\"title\": ..., \"files\": [...], \"spec\": ..., "
    "\"tests\": [...], \"acceptance\": [...], \"tier\": ...} | null}. "
    "coverage is required on every DISCOVERY verdict, pass included, and "
    "OMITTED on VERIFICATION verdicts — the packet's '## Review kind' marker "
    "names which one this review is; a verification verdict that includes "
    "coverage anyway is also accepted. On a discovery verdict: one entry per "
    "checklist id supplied in the packet, each {\"id\": \"<checklist id>\", "
    "\"status\": \"satisfied\" | \"violated\" | \"n/a\" | \"unverifiable\", "
    "\"evidence\": "
    "\"file:line, hunk, or reason\", \"finding\": \"f1\"} — evidence must "
    "be non-empty on every entry, and \"n/a\" requires a reason in evidence (why the diff cannot "
    "touch that item), never a rubber-stamped satisfied. "
    "\"unverifiable\" requires a reason in evidence and obliges no backing "
    "finding — unlike \"violated\", which does require one: a "
    "\"violated\" entry must carry \"finding\", the id of a finding in this "
    "same verdict whose impact is \"contract-breaking\" and whose "
    "contract_ref is non-null and cited from this review's packet; several "
    "violated entries may name the same finding, whose single contract_ref "
    "need not equal each violated id. \"finding\" is omitted or null on "
    "every other status. "
    "location.lines accepts a single line (\"12\"), a single range "
    "(\"12-20\"), or a comma-separated list of either (\"12-20,45,60-62\") — "
    "a finding is in-diff when any one of those ranges falls inside the "
    "diff. "
    "Classification rules: label impact \"contract-breaking\" only when "
    "contract_ref is copied verbatim from the '## Citable refs' list in this "
    "review's packet — a contract-breaking finding "
    "with no contract_ref, or one naming anything outside that list, is "
    "treated as "
    "improvement; a contract-breaking finding must carry a parseable "
    "location.lines — an absent or unparseable location on a contract-"
    "breaking finding is rejected and re-dispatched, never silently treated "
    "as pre-existing; a finding whose location falls outside this review's "
    "diff is pre-existing, never in-diff, regardless of how it reads; "
    "repair_task is "
    "required only when the finding is pre-existing and contract-breaking, "
    "optional otherwise; a finding with impact \"unverifiable\" requires a "
    "reason in its summary; a finding with impact \"unverifiable\" carries "
    "no repair_task. Every finding you see is reported regardless of "
    "provenance — the runner derives the disposition; never withhold a "
    "finding on the grounds that the code predates this diff. Set "
    "convergence and carried_from only on a re-review, "
    "labeling each current finding resolved, carried, or new against the prior "
    "attempt's findings supplied in the packet — omit both on a first review. "
    "When the packet lists a '## Widened files' section, add a \"widenings\" "
    "array to the same object, on a pass verdict too: one ruling per path "
    "listed there, each path copied verbatim, and no others — "
    "{\"path\": \"a path from '## Widened files'\", \"ruling\": "
    "\"accepted\" | \"rejected\", \"reason\": \"why the change was or was "
    "not needed, and minimal\"}. \"accepted\" means the change was needed for "
    "what it serves and no larger than that; \"rejected\" means either is "
    "false. The worker's justification is a claim to check against the diff, "
    "never evidence in itself. A missing, extra or duplicated path, an unknown "
    "ruling, or an empty reason is rejected and re-dispatched. Omit "
    "\"widenings\" or leave it [] when the packet lists none. Rulings never "
    "change the verdict value, which speaks for findings alone. "
    "The runner parses the last JSON object in your message; emit nothing "
    "parseable as JSON after it."
)


# The four legal acceptance outcomes, as quoted in error messages (spec:
# pipeline, Acceptance clause grammar).
ACCEPTANCE_OUTCOMES = ("passes", "exits <N>", "prints nothing", "prints `<text>`")


@dataclass
class AcceptanceCheck:
    """One command clause of an ``**Acceptance:**`` field. ``outcome`` is one of
    ``passes``/``exits``/``prints-nothing``/``prints``; ``expected`` is the int
    for ``exits``, the literal text for ``prints``, else None; ``stated`` is the
    outcome as written in the plan (e.g. ``exits 1``)."""
    command: str
    outcome: str
    expected: int | str | None
    stated: str


@dataclass
class Task:
    number: int
    title: str
    tier: str
    tier_justification: str | None = None
    depends_on: list = field(default_factory=list)
    acceptance_checks: list = field(default_factory=list)
    checkbox_line: int = -1
    # Declared repo-relative paths (Create/Modify/Test), plan order, deduped.
    files: list = field(default_factory=list)


@dataclass
class AcceptanceResult:
    command: str
    outcome: str  # the stated outcome, as written in the plan
    exit_code: int
    output_tail: str
    passed: bool


@dataclass
class WorkerResult:
    exit_code: int
    last_message: str
    argv: list
    timed_out: bool = False
    thread_id: "str | None" = None
    # The dispatched prompt. It is deliberately NOT in ``argv`` — it travels on
    # the child's stdin so it is not bounded by ARG_MAX — but callers and tests
    # still need to see exactly what was sent.
    prompt: str = ""


@dataclass
class Finding:
    id: str
    summary: str
    file: str
    lines: str  # "12-20" or "12"
    provenance: str  # "in-diff" | "pre-existing" (reviewer-proposed)
    impact: str  # "contract-breaking" | "improvement" | "unverifiable"
    contract_ref: str | None = None
    convergence: str | None = None  # "resolved" | "carried" | "new" | None
    carried_from: str | None = None
    repair_task: dict | None = None
    disposition: str | None = None  # "fix" | "defer" | "halt" — set by the runner
    identity: str | None = None  # "<scope>:<canonical id>" — set by the runner, never the reviewer


@dataclass
class CoverageEntry:
    id: str
    status: str  # "satisfied" | "violated" | "n/a" | "unverifiable"
    evidence: str
    finding: str | None = None  # id of the backing finding; "violated" only


@dataclass
class Verdict:
    kind: str  # "pass" | "findings"
    findings: list = field(default_factory=list)  # list[Finding]
    coverage: list = field(default_factory=list)  # list[CoverageEntry]
    # [{"path", "ruling", "reason"}] as emitted (Reviewer verdict contract);
    # forge_dispose.validate_widenings checks the shape.
    widenings: list = field(default_factory=list)


@dataclass
class TaskOutcome:
    status: str  # "passed" | "escalated"
    attempts: int
    summary: str
    findings: list = field(default_factory=list)
    halt_reason: str | None = None
    deferrals: list = field(default_factory=list)
    repair_task: dict | None = None
    # The final review's accumulated unverified entries (kind/id/reason/call),
    # merged with the set read back from run.json. Empty on a per-task outcome.
    unverified: list = field(default_factory=list)
    # A trivial-tier task's widenings, which no reviewer ruled on (Scope
    # widening): {"tasks": [N], "path", "added", "removed", "reason", "serves"}.
    # Empty on every reviewed outcome.
    widenings: list = field(default_factory=list)


def finding_to_dict(finding):
    """Serialize one Finding for a receipt / run.json — mirrors the reviewer's
    own wire schema (nested ``location``) so a persisted finding can also be
    replayed straight into review-packet.py's ``--prior-findings`` input.
    Passes a bare string through unchanged: forge-run.py's verdict parser
    still emits the pre-Task-2 ``list[str]`` shape until the classification
    engine (Task 2) rewrites it to build Finding objects."""
    if not isinstance(finding, Finding):
        return finding
    return {
        "id": finding.id,
        "summary": finding.summary,
        "location": {"file": finding.file, "lines": finding.lines},
        "provenance": finding.provenance,
        "impact": finding.impact,
        "contract_ref": finding.contract_ref,
        "convergence": finding.convergence,
        "carried_from": finding.carried_from,
        "repair_task": finding.repair_task,
        "disposition": finding.disposition,
        "identity": finding.identity,
    }


def verdict_to_dict(verdict):
    if verdict.kind == "pass":
        return {"verdict": "pass"}
    return {
        "verdict": "findings",
        "findings": [finding_to_dict(f) for f in verdict.findings],
    }


@dataclass
class TeeResult:
    exit_code: "int | None"  # None when timed out
    timed_out: bool
    tail: str  # last _ACC_TAIL_CHARS of merged stdout+stderr
    output: str  # the full merged stdout+stderr


@dataclass
class JsonTeeResult:
    exit_code: "int | None"  # None when timed out
    timed_out: bool
    tail: str  # last _ACC_TAIL_CHARS of merged stdout+stderr (raw, pre-render)
    thread_id: "str | None"  # from the first `thread.started` event, or None


def _spawn_and_pump(argv, *, cwd, shell, timeout, pump_line, stdin_text=None):
    """Spawn ``argv``, calling ``pump_line(line)`` for each merged stdout+stderr
    line as it arrives, and return ``(exit_code_or_None, timed_out)``. Shared
    plumbing between ``run_teed`` and ``run_json_teed`` — the process
    spawn/kill/timeout handling is identical; only what happens per line differs.
    A child that outlives ``timeout`` is killed (whole process group) and
    reported as ``timed_out`` — never hangs the run. ``start_new_session`` puts
    the child in its own group so ``shell=True`` command trees die with it.

    ``stdin_text``, when set, is written to the child's stdin and the pipe is
    then closed (signalling EOF). This is how prompts reach ``codex exec``:
    argv is capped by ``ARG_MAX`` (1 MiB on darwin, shared with the environment
    block), which is far below the model's usable context, so a large review
    packet passed as an argument fails the *spawn* with ``E2BIG``. The write
    runs on its own daemon thread — a child that never drains stdin would
    otherwise block the caller once the ~64 KiB pipe buffer filled, before
    ``proc.wait(timeout)`` could bound it."""
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        shell=shell,
        # DEVNULL, never inherited: a dispatched child that reads stdin must
        # get immediate EOF rather than block on the runner's terminal.
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        start_new_session=True,
    )

    writer = None
    if stdin_text is not None:
        def _feed():
            try:
                proc.stdin.write(stdin_text)
                proc.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass  # child exited or closed stdin early; its exit code decides
            finally:
                try:
                    proc.stdin.close()
                except (BrokenPipeError, OSError, ValueError):
                    pass

        writer = threading.Thread(target=_feed, daemon=True)
        writer.start()

    def _pump():
        for line in proc.stdout:
            pump_line(line)

    reader = threading.Thread(target=_pump, daemon=True)
    reader.start()

    timed_out = False
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
        proc.wait()
    reader.join(timeout=5)
    if writer is not None:
        writer.join(timeout=5)
    # Close the pipe once the reader is done with it. Popen only closes it on
    # GC, so without this every dispatch leaks a file object and CPython emits
    # a ResourceWarning under `-W error` / unittest's warning capture. Guarded:
    # a killed child can leave the reader blocked past its join, and closing
    # under it would raise inside the pump thread.
    if not reader.is_alive():
        try:
            proc.stdout.close()
        except (OSError, ValueError):
            pass

    return (None if timed_out else proc.returncode), timed_out


def run_teed(argv, *, cwd=None, shell=False, timeout, live_path, header,
             stdin_text=None):
    """Run a subprocess, streaming its merged stdout+stderr line-by-line into
    ``live_path`` (append) under a ``header`` line, while returning the exit code,
    a timed-out flag, and the output tail the runner loop needs.

    A behavior-preserving replacement for ``subprocess.run(capture_output=True)``:
    the returned ``tail`` matches the old ``combined[-_ACC_TAIL_CHARS:]``. The
    live file is flushed per line so a tailing monitor sees output as it
    happens."""
    with open(live_path, "a", encoding="utf-8") as live:
        live.write(header + "\n")
        live.flush()
        buf = []

        def _pump_line(line):
            live.write(line)
            live.flush()
            buf.append(line)

        exit_code, timed_out = _spawn_and_pump(
            argv, cwd=cwd, shell=shell, timeout=timeout, pump_line=_pump_line,
            stdin_text=stdin_text,
        )

    merged = "".join(buf)
    return TeeResult(
        exit_code=exit_code, timed_out=timed_out, tail=merged[-_ACC_TAIL_CHARS:],
        output=merged,
    )


def run_json_teed(argv, *, cwd=None, timeout, live_path, events_path, header,
                   render_line, stdin_text=None):
    """Run a ``codex exec --json`` child: each stdout line is one JSONL event.
    Raw JSONL is appended to ``events_path`` (thread capture + debugging); each
    event is translated via ``render_line(event) -> str | None`` into a plain-
    text line appended to ``live_path`` under ``header`` — ``None`` emits nothing,
    so control/progress events produce no live-log noise (parity with the old
    human-readable stream, never raw JSON). A merged-stream line that fails to
    parse as JSON (stray stderr text, not an event) is teed to ``live_path``
    verbatim instead — fail-open, matching ``run_teed``'s behavior for that line
    — and is not written to ``events_path``. The child's ``thread_id`` is
    captured from the first ``{"type": "thread.started", "thread_id": ...}``
    event seen; absent from the stream, it stays ``None`` without raising."""
    with open(live_path, "a", encoding="utf-8") as live, \
         open(events_path, "a", encoding="utf-8") as events:
        live.write(header + "\n")
        live.flush()
        buf = []
        thread_id = None

        def _pump_line(line):
            nonlocal thread_id
            buf.append(line)
            stripped = line.rstrip("\n")
            if not stripped:
                return
            try:
                event = json.loads(stripped)
            except ValueError:
                live.write(line)
                live.flush()
                return
            events.write(stripped + "\n")
            events.flush()
            if (
                thread_id is None
                and isinstance(event, dict)
                and event.get("type") == "thread.started"
            ):
                thread_id = event.get("thread_id")
            rendered = render_line(event) if isinstance(event, dict) else None
            if rendered is not None:
                live.write(rendered if rendered.endswith("\n") else rendered + "\n")
                live.flush()

        exit_code, timed_out = _spawn_and_pump(
            argv, cwd=cwd, shell=False, timeout=timeout, pump_line=_pump_line,
            stdin_text=stdin_text,
        )

    merged = "".join(buf)
    return JsonTeeResult(
        exit_code=exit_code,
        timed_out=timed_out,
        tail=merged[-_ACC_TAIL_CHARS:],
        thread_id=thread_id,
    )


# The worker-record instruction both harnesses put in every worker brief, cold
# and resumed (Scope widening, The worker's record). One string, shared verbatim.
WIDENING_INSTRUCTION = (
    "If your work edits an existing file that this task's **Files:** does not "
    "declare, say why. Write your whole current set of such edits to the "
    "widenings record path named above, as a JSON array, rewriting the whole "
    "file every turn: "
    '[{"path": "<repo-relative path>", "reason": "<why the edit was needed>", '
    '"serves": "<a ref or finding identity>" or null}]. '
    "Every entry must carry all three keys, `path`, `reason` and `serves`; "
    "`serves` may be null but is never omitted. "
    "`path` must be a file you edited that the task does not declare; "
    "`reason` must be non-empty; `serves` is a ref from the review checklist "
    "or the identity of an outstanding finding this turn repairs, or null "
    "when the edit serves neither. A path the record names that is not an "
    "undeclared edit, a duplicate path, an empty reason, or an unknown "
    "`serves` fails the turn. Never delete a file the task does not declare; "
    "a deletion halts the run. Creating new files needs no entry."
)
