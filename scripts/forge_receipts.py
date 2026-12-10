"""forge_receipts — JSON receipts, run.json summary, and plan-checkbox ledger.

The receipts are the only resume state (Resume spec): per-task attempt receipts,
the ``base_commit``/``tasks`` carried in ``run.json``, the final-review receipt,
the self-ignoring ``.forge/.gitignore``, and the plan-checkbox annotations that
double as the durable ledger.
"""
import datetime
import json
import os
import re

from forge_common import eb, verdict_to_dict


def utc_iso():
    """Current UTC time as an ISO-8601 ``...Z`` string (run.json timestamps)."""
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def update_run_progress(run_dir, current_task, current_phase):
    """Partial-update run.json's live pointer (``current_task``/``current_phase``/
    ``updated_at``) at a phase transition, preserving every other field, so the
    monitor's top panel tracks the in-flight task and phase. Silent no-op if
    run.json is missing or unreadable — a progress ping must never break a run."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    data["current_task"] = current_task
    data["current_phase"] = current_phase
    data["updated_at"] = utc_iso()
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def write_receipt(run_dir, task, attempt, receipt_dict):
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, "task-{}-attempt-{}.json".format(task.number, attempt))
    with open(path, "w", encoding="utf-8") as f:
        json.dump(receipt_dict, f, indent=2)
    return path


def _read_base_commit(run_dir):
    """The ``base_commit`` persisted in an existing ``run.json`` (first-invocation
    HEAD, the whole-plan final-review diff base), or ``None`` when there is no
    prior run.json — so a resume reuses the original base rather than a HEAD that
    has advanced past already-committed tasks."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("base_commit")
    except (OSError, ValueError):
        return None


def read_run_specs(run):
    """The spec paths recorded in a loaded ``run.json`` dict: its ``specs``
    list, or a one-element list from the single ``spec`` string a run
    directory written before the spec set existed carries, or ``[]``."""
    if not isinstance(run, dict):
        return []
    if "specs" in run:
        return list(run["specs"])
    if run.get("spec"):
        return [run["spec"]]
    return []


def _read_models(run_dir):
    """The ``models`` map persisted in an existing ``run.json`` —
    ``{tier: {"model", "effort", "supported_efforts"}}`` — or ``None`` when
    there is no readable run.json or it carries none (a run written before the
    field existed), so the caller resolves and records them. A present but
    malformed map raises, naming run.json and the defect."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            run = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(run, dict) or "models" not in run:
        return None
    models = run["models"]
    where = "{}: 'models'".format(path)
    if not isinstance(models, dict):
        raise RuntimeError("{} must be an object of tier -> entry".format(where))
    from forge_common import TIER_MAP
    for tier in TIER_MAP:
        entry = models.get(tier)
        if not isinstance(entry, dict):
            raise RuntimeError("{} has no entry for tier '{}'".format(where, tier))
        for key in ("model", "effort"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise RuntimeError(
                    "{} tier '{}': '{}' must be a non-empty string".format(
                        where, tier, key))
        sup = entry.get("supported_efforts")
        if not isinstance(sup, list) or not all(isinstance(x, str) for x in sup):
            raise RuntimeError(
                "{} tier '{}': 'supported_efforts' must be a list of strings"
                .format(where, tier))
    return models


def _read_specs(run_dir):
    """The spec set recorded in an existing ``run.json``, or None when there is
    no readable prior run or it recorded none (a fresh run has nothing to
    match). A top-level that is not a JSON object reads as unreadable."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            run = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(run, dict) or ("specs" not in run and "spec" not in run):
        return None
    return read_run_specs(run)


def _read_started_at(run_dir):
    """The ``started_at`` persisted in an existing ``run.json``, or None — so a
    resume keeps the original run start (and elapsed) rather than resetting it."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("started_at")
    except (OSError, ValueError):
        return None


def _read_run_tasks(run_dir):
    """The ``tasks`` list from an existing ``run.json`` (used on resume to carry
    a passed task's recorded commit SHA forward), or ``None`` when absent."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("tasks")
    except (OSError, ValueError):
        return None


def _read_seeded_findings(run_dir):
    """The ``seeded_findings`` list from an existing ``run.json`` (used on
    resume so a seed logged by an already-passed task's review is not lost
    when this invocation's in-memory accumulator starts fresh), or ``None``
    when absent — a brand-new run dir (fresh invocation) has no prior
    run.json, so its caller's accumulator starts empty either way."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("seeded_findings")
    except (OSError, ValueError):
        return None


def _read_deferrals(run_dir):
    """The ``deferrals`` list from an existing ``run.json``, or ``None`` when
    absent — the resume counterpart of ``_read_seeded_findings``, and required
    for the same reason plus a stronger one.

    ``run_plan``'s deferral accumulator starts empty every invocation, and a
    resume ``continue``s past an already-passed task before that task's
    findings are ever aggregated, so the terminal write would otherwise
    replace ``deferrals`` with only the current invocation's entries. That
    erases earlier staged deferrals outright, and with them any ``issue``
    numbers ``forge_memory.py defer --run`` already recorded onto them — so a
    filed deferral would come back as unfiled and be filed a second time.

    Reading the prior list back and appending to it is also what makes
    ``forge_memory.py defer --occurrence`` sound: that selector is an ORDINAL
    into this list, so the list has to name the same entries in the same order
    on every invocation, not merely be written once."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f).get("deferrals")
    except (OSError, ValueError):
        return None


def _read_halt(run_dir):
    """The ``halt`` record from an existing ``run.json`` (used on resume to
    continue a frozen task against the human's fix rather than restarting
    into the same halt), or ``None`` when there is no prior run.json or its
    ``halt`` key is absent.

    Unlike its siblings (``_read_base_commit`` and friends), a run.json that
    exists but fails to parse is not treated as "no prior state" here: a halt
    record is exactly what a scope-decision resume needs to proceed safely,
    so silently returning ``None`` for corrupt JSON would resume into a fresh
    task run against a frozen tree instead of surfacing the corruption. This
    raises, naming the file, on malformed JSON (parsers-fail-loud); a missing
    file is not malformed, so it still returns ``None``."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return None
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RuntimeError("{}: malformed JSON ({})".format(path, e))
    return data.get("halt")


def _read_approved(run_dir):
    """The run-level ``approved`` finding ids from an existing ``run.json``
    (every human resolution so far), or ``[]`` when there is no run.json or
    no such key. It lives beside, never inside, ``halt``: the halt record is
    cleared when the reconciled task passes, and an approval must outlive
    that. Unlike its tolerant siblings, a present-but-malformed value raises
    naming the file (parsers-fail-loud) — silently dropping an approval would
    halt the run again on a question the human already answered."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RuntimeError("{}: malformed JSON ({})".format(path, e))
    approved = data.get("approved")
    if approved is None:
        return []
    if (not isinstance(approved, list)
            or not all(isinstance(i, str) and i for i in approved)):
        raise RuntimeError(
            "{}: `approved` must be a list of finding id strings, got "
            "{!r}".format(path, approved)
        )
    return list(approved)


UNVERIFIED_KINDS = ("finding", "coverage")
UNVERIFIED_VERBS = ("accept", "defer", "repair")


def _check_unverified(entries, path):
    """Validate a loaded ``unverified`` value; raises naming ``path`` on any
    malformed entry (parsers-fail-loud). Each entry is ``{kind, id, reason,
    call}`` with ``call`` null or ``{verb, evidence}``."""
    if not isinstance(entries, list):
        raise RuntimeError(
            "{}: `unverified` must be a list of entries, got {!r}".format(
                path, entries))
    for e in entries:
        ok = (
            isinstance(e, dict)
            and e.get("kind") in UNVERIFIED_KINDS
            and isinstance(e.get("id"), str) and e["id"]
            and isinstance(e.get("reason"), str)
            and "call" in e
        )
        call = e.get("call") if isinstance(e, dict) else None
        if ok and call is not None:
            ok = (
                isinstance(call, dict)
                and call.get("verb") in UNVERIFIED_VERBS
                and (call.get("evidence") is None
                     or isinstance(call.get("evidence"), str))
            )
        if not ok:
            raise RuntimeError(
                "{}: malformed `unverified` entry {!r} — expected {{kind: "
                "finding|coverage, id, reason, call: null|{{verb: accept|"
                "defer|repair, evidence}}}}".format(path, e))
    return entries


def _read_unverified(run_dir):
    """The final review's accumulated ``unverified`` entries from an existing
    ``run.json`` (read back on resume, like ``deferrals``), or ``[]`` when
    there is no run.json or no such key. A present-but-malformed value raises
    naming the file — silently dropping an entry would let a run complete
    with an unverified finding nobody looked at."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RuntimeError("{}: malformed JSON ({})".format(path, e))
    entries = data.get("unverified")
    if entries is None:
        return []
    return list(_check_unverified(entries, path))


def _check_widenings(entries, path):
    """Validate a loaded ``widenings`` value; raises naming ``path`` on any
    malformed entry (parsers-fail-loud). Each entry is ``{scope, path, added,
    removed, reason, serves, ruling_reason, unarbitrated}``."""
    if not isinstance(entries, list):
        raise RuntimeError(
            "{}: `widenings` must be a list of entries, got {!r}".format(
                path, entries))
    for e in entries:
        ok = (
            isinstance(e, dict)
            and isinstance(e.get("scope"), str) and e["scope"]
            and isinstance(e.get("path"), str) and e["path"]
            and isinstance(e.get("added"), int)
            and isinstance(e.get("removed"), int)
            and isinstance(e.get("unarbitrated"), bool)
            and "reason" in e and "serves" in e and "ruling_reason" in e
        )
        if not ok:
            raise RuntimeError(
                "{}: malformed `widenings` entry {!r} — expected {{scope, "
                "path, added, removed, reason, serves, ruling_reason, "
                "unarbitrated}}".format(path, e))
    return entries


def _read_widenings(run_dir):
    """The ``widenings`` aggregate from an existing ``run.json`` (read back on
    resume, like ``deferrals``), or ``[]`` when there is no run.json or no
    such key. A present-but-malformed value raises naming the file — silently
    dropping an entry would leave a widening off the close-out list."""
    path = os.path.join(run_dir, "run.json")
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
    except OSError:
        return []
    try:
        data = json.loads(text)
    except ValueError as e:
        raise RuntimeError("{}: malformed JSON ({})".format(path, e))
    entries = data.get("widenings")
    if entries is None:
        return []
    return list(_check_widenings(entries, path))


def aggregate_widenings(existing, scope, block):
    """``existing`` (the run's ``widenings`` list) with the entries of one
    passing receipt's ``widenings`` block appended, each tagged with its review
    ``scope`` (``t<N>`` or ``final``): the accepted entries, then the
    ``unarbitrated`` ones (a trivial task's, no reviewer having ruled) marked
    so. Any entry the list already holds for ``scope`` is replaced, so
    aggregating a scope twice never lists it twice. A receipt with no block
    adds nothing."""
    out = [e for e in existing if e.get("scope") != scope]
    block = block or {}
    for e in block.get("accepted") or []:
        out.append({
            "scope": scope, "path": e["path"], "added": e["added"],
            "removed": e["removed"], "reason": e.get("reason"),
            "serves": e.get("serves"),
            "ruling_reason": e.get("ruling_reason"), "unarbitrated": False,
        })
    for e in block.get("unarbitrated") or []:
        out.append({
            "scope": scope, "path": e["path"], "added": e["added"],
            "removed": e["removed"], "reason": e.get("reason"),
            "serves": e.get("serves"), "ruling_reason": None,
            "unarbitrated": True,
        })
    return out


def write_run_json(run_dir, plan_path, spec_paths, status, task_summaries, base_commit,
                   contract_error=None, current_task=None, current_phase=None,
                   started_at=None, updated_at=None, pid=None,
                   deferrals=None, autofix_mode=None, doc_sync=None, threads=None,
                   seeded_findings=None, halt=None, approved=None,
                   unverified=None, widenings=None, models=None):
    """Write ``run.json``. ``spec_paths`` is the run's spec set (a list of
    paths, possibly empty), recorded absolute under ``specs``; None records
    nothing, for a caller that could not determine the set. The progress
    fields (``current_task``/``current_phase``/
    ``started_at``/``updated_at``/``pid``) and the scope-autonomy fields
    (``deferrals``/``autofix_mode``/``doc_sync``/``seeded_findings``) are
    additive and optional — omitted when None, so an old run.json shape and a
    caller that passes none both stay valid. Per-task ``started_at``/``ended_at``
    ride inside the caller's task summaries. ``deferrals`` is the aggregated
    defer-disposition finding list (Deferral handling spec); ``autofix_mode``
    is ``"auto"`` | ``"gate"``; ``doc_sync`` is the terminal reconcile-stage
    record. ``seeded_findings`` is the aggregated seed-disposition finding list
    (in-run x contract-breaking; Task 4's ``seed`` disposition) — it persists
    across a resume and is what the end-of-plan summary surfaces, and what the
    final review's discovery packet is pre-seeded from, whether or not that
    review later confirms each one (wiring a runner-computed value into this
    parameter is Task 5's job; this function only carries it through).
    ``threads`` is the per-role ``codex exec`` session-id map (``task-N-worker``
    | ``task-N-reviewer`` | ``final-reviewer`` | ``final-fixer`` -> thread id),
    reset by the caller at the start of every invocation — never carried across
    a resume — so it is written whenever the caller passes even an empty dict
    (unlike the other optional fields, which omit on None: an empty ``threads``
    on resume must overwrite a prior invocation's stale map, not be skipped).
    ``halt`` is the scope-decision freeze record (Receipts and run state spec)
    — task/attempt, the freeze commit and its base, the serialized convergence
    state, the halt reason, the outstanding findings with their drafted
    ``repair_task``, and the accumulated human-approved finding ids. Like
    ``deferrals``/``seeded_findings`` it omits on None and is read back on
    resume; unlike ``threads`` it is *not* forced onto every call, so a
    resumed run's terminal write that passes ``halt=None`` after the human's
    fix has been folded in correctly clears the record rather than preserving
    it — each call rebuilds ``run.json`` from scratch, so omitting the key is
    already sufficient to erase a prior invocation's value. ``approved`` is the
    run-level set of human-approved finding identities (any iterable of ids,
    e.g. the ``{id: resolution}`` map's keys), written as a sorted list and
    omitted on None. Every write must pass it: each call rebuilds ``run.json``,
    so a write that omitted it would drop approvals the human already gave.
    ``unverified`` is the final review's accumulated list of ``{kind, id,
    reason, call}`` entries (``call`` null until the human answers); omitted
    on None, read back on resume, and — like ``approved`` — passed by every
    write, because each call rebuilds ``run.json``.
    ``widenings`` is the aggregate of every passing review's accepted
    widenings and every trivial task's unarbitrated ones
    (``aggregate_widenings``); omitted on None, read back on resume, and —
    like ``unverified`` — passed by every write.
    ``models`` is the run's resolved model map, ``{tier: {"model", "effort",
    "supported_efforts"}}``: written with the first ``running`` write and — like
    ``base_commit`` — passed by every later write, the contract-error handler
    reading it back with ``_read_models``; omitted on None (a run dir that
    predates the field)."""
    os.makedirs(run_dir, exist_ok=True)
    data = {
        "plan": os.path.abspath(plan_path),
        "status": status,
        "base_commit": base_commit,
        "tasks": task_summaries,
    }
    if spec_paths is not None:
        data["specs"] = [os.path.abspath(p) for p in spec_paths]
    if contract_error is not None:
        data["contract_error"] = contract_error
    if threads is not None:
        data["threads"] = threads
    for key, value in (
        ("current_task", current_task),
        ("current_phase", current_phase),
        ("started_at", started_at),
        ("updated_at", updated_at),
        ("pid", pid),
        ("deferrals", deferrals),
        ("autofix_mode", autofix_mode),
        ("doc_sync", doc_sync),
        ("seeded_findings", seeded_findings),
        ("halt", halt),
        ("unverified", unverified),
        ("widenings", widenings),
        ("models", models),
    ):
        if value is not None:
            data[key] = value
    if approved is not None:
        data["approved"] = sorted(approved)
    path = os.path.join(run_dir, "run.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return path


def write_final_review_receipt(run_dir, verdict, halt_reason=None,
                                coverage_skipped=None, coverage_retry=None,
                                resume_fallback=None, unverified=None,
                                widenings=None):
    """Persist the plan-level final-review verdict alongside the task receipts.
    ``halt_reason`` (the convergence loop's disposition-matrix class —
    scope-decision | regression | stuck | backstop | gate) is additive and
    optional, like the per-task receipt's field of the same name — omitted
    when None so an in-progress or passed final review's receipt is unchanged,
    and read back by `forge_status.read_run_state` for an
    ``escalated-final-review`` run's halt class. ``coverage_skipped``/
    ``coverage_retry`` mirror the per-task receipt's contract-checklist
    fields (Contract checklist spec) — both additive and optional, omitted
    when None so a caller that doesn't pass them leaves the receipt
    unchanged. ``resume_fallback`` mirrors the per-task receipt's field of
    the same name (Session continuity / Continuity scope and failure specs)
    — True when a final-reviewer or final-review-fixer resume fell back to a
    cold spawn this attempt; additive and optional, omitted when None.
    ``unverified`` is the loop's accumulated unverified entries (kind, id,
    reason, call); omitted when None. ``widenings`` is the final review's
    ``widenings`` block (accepted, rejected, deleted); omitted when None."""
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, "final-review.json")
    data = verdict_to_dict(verdict)
    if halt_reason is not None:
        data["halt_reason"] = halt_reason
    if coverage_skipped is not None:
        data["coverage_skipped"] = coverage_skipped
    if coverage_retry is not None:
        data["coverage_retry"] = coverage_retry
    if resume_fallback is not None:
        data["resume_fallback"] = resume_fallback
    if unverified is not None:
        data["unverified"] = unverified
    if widenings is not None:
        data["widenings"] = widenings
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    return path


def write_final_review_halt(run_dir, halt_reason, findings):
    """The final-review receipt of a halt that discarded the verdict (a
    `reviewer-wrote` halt): no verdict was usable, so the receipt carries the
    class and ``findings`` — bare strings, the changed paths — which is where
    ``forge_status`` reads the halt class and the monitor banner reads its
    detail line. Replaces whatever receipt an earlier lap left."""
    os.makedirs(run_dir, exist_ok=True)
    path = os.path.join(run_dir, "final-review.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({
            "verdict": "findings",
            "findings": ["; ".join(findings)] if findings else [],
            "halt_reason": halt_reason,
        }, f, indent=2)
    return path


_ATTEMPT_RE = re.compile(r"^task-(\d+)-attempt-(\d+)\.json$")


def _read_latest_receipt(run_dir, task_number):
    """The highest-attempt receipt dict for a task in ``run_dir``, or None. The
    receipts are the only resume state — no separate store (Resume spec)."""
    if not os.path.isdir(run_dir):
        return None
    best_attempt = -1
    best_name = None
    for name in os.listdir(run_dir):
        m = _ATTEMPT_RE.match(name)
        if m and int(m.group(1)) == task_number and int(m.group(2)) > best_attempt:
            best_attempt = int(m.group(2))
            best_name = name
    if best_name is None:
        return None
    with open(os.path.join(run_dir, best_name), "r", encoding="utf-8") as f:
        return json.load(f)


def latest_status(run_dir, task_number):
    """Latest receipt status for a task (``passed`` | ``rework`` | ``escalated``),
    or None when the task has no receipt yet."""
    receipt = _read_latest_receipt(run_dir, task_number)
    return receipt.get("status") if receipt else None


def _clear_task_receipts(run_dir, task_number):
    """Remove a task's prior receipts, plus its stale reviewer last-message file,
    so a re-run writes a clean attempt sequence (attempt-1, attempt-2) and can
    never re-read a prior run's verdict — the reviewer call also clears the file,
    this closes the gap on resume when the reviewer is never reached."""
    if not os.path.isdir(run_dir):
        return
    for name in os.listdir(run_dir):
        m = _ATTEMPT_RE.match(name)
        if m and int(m.group(1)) == task_number:
            os.remove(os.path.join(run_dir, name))
    stale_review = os.path.join(run_dir, "task-{}-review-last.txt".format(task_number))
    if os.path.exists(stale_review):
        os.remove(stale_review)


def ensure_forge_gitignore(cwd):
    """Self-ignoring ``.forge/.gitignore`` containing ``*`` — no target-repo
    setup required (Receipts spec, 2026-07-13 amendment). Idempotent: only
    written if absent."""
    forge_dir = os.path.join(cwd, ".forge")
    os.makedirs(forge_dir, exist_ok=True)
    path = os.path.join(forge_dir, ".gitignore")
    if not os.path.exists(path):
        with open(path, "w", encoding="utf-8") as f:
            f.write("*\n")
    return path


def write_watch_launcher(cwd, monitor_path):
    """Write ``.forge/watch`` — a one-line launcher for the standing monitor
    (`forge-monitor.py --follow`) with the monitor's absolute path baked in, so the
    runner can print a short `sh .forge/watch` instead of a long plugin path that
    line-wraps in the session and is hard to click/copy. Idempotent; `.forge/` is
    gitignored, so the launcher never dirties the tree."""
    forge_dir = os.path.join(cwd or ".", ".forge")
    os.makedirs(forge_dir, exist_ok=True)
    path = os.path.join(forge_dir, "watch")
    with open(path, "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\nexec python3 "{}" --follow "$@"\n'.format(monitor_path))
    try:
        os.chmod(path, 0o755)
    except OSError:
        pass
    return path


# A ledger annotation is exactly what `annotate_ledger` appends: ` — <status>`
# on a task's checkbox line. One regex, used to write it and to take it back
# off again, so the two can never drift.
_LEDGER_CHECKBOX_RE = re.compile(r"^\s*[-*]\s*\[[ xX]\]")
_LEDGER_ANNOTATION_RE = re.compile(r"\s+—\s.*$")


def strip_ledger_annotations(text):
    """``text`` with the ledger annotation removed from every checkbox line
    outside a fence — the inverse of ``annotate_ledger``, at text level.

    Used to keep a halted task's ``escalated: ...`` annotation out of a cold
    discovery reviewer's task block (``discovery-review-is-cold``: the
    reviewer of a resumed task is never told the work was frozen). Fenced
    lines are skipped for the same reason ``extract_task_block`` skips them:
    a checkbox inside a fenced example is illustrative text, not a ledger
    entry.

    An em-dash suffix a human wrote on a checkbox line is removed too —
    ``annotate_ledger`` already overwrites one on every annotation, so the
    checkbox line's text after ``—`` is the runner's field, not the plan
    author's."""
    lines = text.splitlines(keepends=True)
    mask = eb.fence_mask(lines)
    for i, line in enumerate(lines):
        if mask[i] or not _LEDGER_CHECKBOX_RE.match(line):
            continue
        nl = line[len(line.rstrip("\r\n")):]
        lines[i] = _LEDGER_ANNOTATION_RE.sub("", line[: len(line) - len(nl)]) + nl
    return "".join(lines)


def strip_ledger_annotation(plan_path, task):
    """Remove the ledger annotation from ``task``'s checkbox line in the plan
    file, in place. Idempotent, and a no-op when the task has no checkbox line
    or no annotation.

    Called on resume once the freeze is replayed: the ``escalated: ...``
    annotation is written before the freeze so it rides inside the freeze
    commit (which is where the halt stays durably recorded next to the work
    it paused), and `restore_freeze` replays it into the working tree along
    with everything else. Left there it would reach the resumed task's cold
    reviewer twice over — in the extracted task block and as a plan-file hunk
    in the review diff — which is exactly the independence
    ``discovery-review-is-cold`` exists to protect."""
    if task.checkbox_line < 0:
        return
    with open(plan_path, "r", encoding="utf-8") as f:
        lines = f.read().splitlines(keepends=True)
    if task.checkbox_line >= len(lines):
        return
    raw = lines[task.checkbox_line]
    nl = raw[len(raw.rstrip("\r\n")):]
    body = raw[: len(raw) - len(nl)]
    stripped = _LEDGER_ANNOTATION_RE.sub("", body)
    if stripped == body:
        return
    lines[task.checkbox_line] = stripped + nl
    with open(plan_path, "w", encoding="utf-8") as f:
        f.write("".join(lines))


def annotate_ledger(plan_path, task, status_line):
    """Append ``— <status_line>`` to the task's plan checkbox line. Only a
    passed outcome checks the box (``[x] ... — passed, N attempt(s)``); an
    escalated outcome (``status_line`` starting with ``escalated``) leaves the
    checkbox unchecked. Idempotent: replaces any prior annotation and prior
    check state."""
    if task.checkbox_line < 0:
        return
    with open(plan_path, "r", encoding="utf-8") as f:
        content = f.read()
    lines = content.splitlines(keepends=True)
    raw = lines[task.checkbox_line]
    nl = "\n" if raw.endswith("\n") else ""
    body = raw[: len(raw) - len(nl)] if nl else raw
    box = "[ ]" if status_line.startswith("escalated") else "[x]"
    body = re.sub(r"\[[ xX]\]", box, body, count=1)
    body = re.sub(r"\s+—\s.*$", "", body)
    lines[task.checkbox_line] = body + " — " + status_line + nl
    with open(plan_path, "w", encoding="utf-8") as f:
        f.write("".join(lines))
