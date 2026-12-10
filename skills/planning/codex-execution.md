# Codex execution (no Workflow tool)

Codex CLI has no Workflow tool to spawn/track parallel workers. Execution
**mode** is chosen *before* the harness branch, per the planning skill's
Execution section: inline when accumulated context is an asset (few tasks,
later tasks build on earlier output, the change is simple); dispatch
otherwise. Inline is the same act on both harnesses; only the dispatch
mechanism is Codex-specific (the runner below).

**Inline (mode = inline):** the Codex session executes the plan task-by-task
itself — the **tdd** skill (test first, then implementation), an orchestrator
**self-review** before each commit that **disposes of findings by the inline
finding-handling canon in the planning skill's `SKILL.md`** (the four-quadrant
disposition matrix, convergence-based rework, and the draft-a-disposition-then-
surface halt gate — not silent resolution), and a commit per task, on a clean
working tree. Inline does **not** invoke the runner and does **not** dispatch a
separate reviewer — TDD + acceptance commands are the objective check. The
finding-handling canon is shared, so Codex inline follows the **same** process
Claude inline does. Use it for the low end (simple edits, doc updates,
mechanical changes, small plans) that never needed the runner.

**Dispatch (mode = dispatch):** plan execution runs through
`scripts/forge-run.py` — a deterministic runner that drives one fresh
`codex exec` process per task instead of in-session subagent dispatch. The
process boundary is what makes it deterministic: no parent-model inheritance,
no child-thread quota accumulation. Every dispatch — worker, task reviewer, final
reviewer, final-review fixer, doc-sync; cold and resume alike — carries
`-c agents.enabled=false --disable multi_agent_v2 --disable memories`
(`CODEX_ISOLATION_ARGS` in `forge_common`): no in-worker subagents (either
backend; `agents.enabled=false` rather than `--disable multi_agent` because
the model catalog's multi-agent setting outranks that feature flag, which
codex ignores) and no memories carried across tasks. No dispatch carries a sandbox override, reviewers included: they run under the
`codex exec` default (workspace-write, network off) so a test harness can run, and
they verify in a scratch copy they make themselves. The guarantee is enforced by the runner, not
the sandbox: a repository fingerprint (`forge_git.repo_fingerprint`) before every reviewer
dispatch and again on every exit, where a mismatch is a `reviewer-wrote` halt (task or stage
escalation, exit 2) that freezes the pre-review capture and restores HEAD and the branch, and a
fingerprint failure is a contract error (exit 1) — `execution` spec: Reviewer write
discipline. Other user config still applies. The rest of this document specifies the
runner (the dispatch branch). The disposition-matrix and convergence decision
logic described below (Convergence stop) lives in shared `scripts/forge_dispose.py`
(Phase 12b) — the runner calls it in-process; the Claude dispatch path (planning
skill `SKILL.md`) calls the identical logic via its CLI. One tested decision, two
callers, so the two harnesses' rework/halt rules can't drift apart.

**Invocation:** after the execution approval gate, the orchestrator runs the runner in the **foreground** (not backgrounded) so a halt surfaces in the conversation the instant it happens (see Session awareness):

```bash
python3 "$CLAUDE_PLUGIN_ROOT/scripts/forge-run.py" <plan.md> [--spec <spec.md>] \
  --run-dir .forge/runs/<name> --autofix auto \
  [--resolve <id>=repair|defer|accept:<evidence> ...]
```

**`--spec <spec.md>`** is optional and only for a legacy plan with no `**Spec files:**` header. The plan's specs come from that header, and every brief, checklist, packet and lint call the runner makes uses that set. Passing `--spec` alongside a header is a plan lint error (contract error, exit 1). A plan with neither has no spec.

**`--resolve <id>=repair|defer|accept:<evidence>`** (repeatable, resume-only): carries the human's
resolution of a halt's open question into the re-invocation. `<id>` is the finding's review-scoped identity (`t<N>:<id>` or `final:<id>`) as `--status` prints it; a bare local id is accepted when exactly one outstanding identity carries it and raises listing the candidates otherwise. Two halts take it.
- **`scope-decision`** (the drafted `repair_task`): `repair` means the human fixed it, `defer` files it for later; either exempts that finding id from the `scope-decision` halt for the rest of the run. An id from any other halt class, or an id the runner never raised, is a contract error naming it.
- **`unverified`** (the final review left an open seed finding or `unverifiable` coverage entry): one call per open entry — `accept:<evidence>` (the evidence text is recorded), `defer` or `repair`. A bare id that is both a finding and a coverage entry raises as ambiguous; qualify it `finding:ID` or `coverage:ID`, e.g. `--resolve coverage:C3=accept:ran it by hand`.

Parser rules: `accept` requires non-empty evidence; `repair` and `defer` reject evidence text; `accept` against any halt that is not `unverified` is a contract error. The runner applies no fix of its own.

**`--autofix auto|gate`** (chosen at the execution offer, alongside the disclosed tier routing; default `auto`): `auto` runs the fix/defer/halt disposition matrix (below) so the runner reworks its own in-diff, contract-breaking findings without stopping; `gate` is the conservative escape hatch — any reviewer finding halts, no auto-fix, matching pre-Phase-7 behavior. Disclose the chosen mode in the offer alongside tier routing.

**Precondition — clean working tree:** every invocation (first run and resume) requires `git status --porcelain` to be empty, with `.forge/` self-ignored. A dirty tree causes a contract error (exit 1) naming the dirty paths; the human must commit or discard those changes before re-invoking. This is not the halted-run path: every halt freezes before the runner exits and returns the tree to the last committed checkpoint — a task halt freezes the in-progress attempt, and a final-review or doc-sync halt freezes the uncommitted edits that stage was holding — so a resume finds a clean tree with no human git work required. The precondition still refuses a tree left dirty for an unrelated reason — no flag bypasses it. The runner never resets or stashes user work.

**Plan lint (`run_plan`, right after the clean-tree check, before the run dir is created or anything dispatches):** `forge_lint.lint_plan` validates the plan and its declared specs (the legacy `--spec` path stands in for a plan with no header) against documented grammar only — task headings, `Tier:`, `Goal:`, `Spec:`, `Depends on:`, `Acceptance:`, `Tests:` grammar, every changed spec section claimed by some task, and checklist generation for every task and `--final` — and reports every defect in one run, not the first. Every defect line (`[error]`/`[warning]`) prints; any `error` raises a contract error (exit 1) naming the full list, before `run.json` exists. An empty checklist is a `warning` only — it never fails the run.

That single call is whole-plan scope. The runner owns the task loop
(`Depends on` order, sequential, one worker at a time — no pipelining, no
worktree isolation), brief generation, worker dispatch, acceptance-command
execution, review dispatch, the convergence-based rework loop, receipts, and
plan-checkbox ledger annotations. It reuses `extract-brief.py` and
`review-packet.py` for all plan/spec parsing — no duplicated heading grammar.

**The review diff includes untracked files.** Every diff the runner hands a reviewer or feeds the finding classifier — the per-task discovery packet, the repair delta on verification laps, the final-review packet and its fix loop, `forge_dispose.py`'s own recomputed diff, and the standalone `review-packet.py` CLI — comes from one helper, `review-packet.py`'s `git_diff(cwd, base)`: `git diff <base>` followed by a `git diff --no-index /dev/null <path>` new-file hunk for each untracked, non-ignored file (`git ls-files --others --exclude-standard`, so the gitignored `.forge/` never leaks in). Plain `git diff` never looks at untracked files, and the runner only stages a task's work in the commit *after* its review passes, so before 0.10.3 a task whose whole implementation was new files reviewed as "no changes" and a finding on a new file classified as pre-existing. The helper is read-only — nothing is staged, the index is never touched — so the single-commit discipline is undisturbed. The verification lap's repair delta is a different capture: the pre-repair state is a tree object recorded through a temporary index (tracked and untracked non-ignored files alike), and the delta is that tree against a fresh capture of the working tree, tree against tree. An unchanged new file therefore yields no hunk, and an addition or deletion the repair made appears exactly once (this closes DEFERRALS 2026-09-02).

**Commit discipline:** after each task reaches `passed` and its ledger checkbox is annotated, the runner stages all changes and commits with message `forge: task N — <title>`. Nothing staged (e.g., uncommitted changes from a human pre-fix on resume) means the commit is skipped; no empty commits are created. The `.forge/` directory is never staged; the ledger annotation rides in the task's commit. A task that halts freezes instead: the in-progress attempt — untracked files included — is captured as a commit under a forge-owned ref off the mainline, never stacked on it, and the working tree returns to the last committed checkpoint. The two terminal stages freeze the same way when they halt: a final-review halt after an applied fix dispatch, and a doc-sync halt that had already edited, both leave edits nothing commits, so each is parked under `refs/forge/freeze/<run-id>/<stage>` and the tree returns to the checkpoint. A stage freeze is recoverable, not replayed — the stage re-runs from scratch on the committed diff. This establishes a clean checkpoint after every passed task and after every halt alike, so HEAD is a reliable base for per-task review and resume.

**Orchestrator's role is reduced to four things:** invoke the runner, relay
escalation receipts to the user verbatim, hold the human gates (execution
approval before invoking, resolution decisions on halt), and never absorb
work inline. If a `codex exec` call inside the runner fails or halts, the
fix is a human decision and a re-invocation — not the orchestrator editing
source files or reasoning through the fix itself.

**Disposition matrix (`--autofix auto`):** every reviewer finding is classified on two runner-verified axes — provenance (checked against the actual diff, never trusted from the reviewer) × contract impact (`contract-breaking` only when the reviewer's `contract_ref` names a citable ref for the review — a coverage item or a declared `spec:<heading>` section; a null or non-citable ref downgrades to `improvement` regardless of the reviewer's label; `unverifiable` is its own third value). every verifiable `in-diff` finding → **fix** (reworked in-loop, whatever its impact label — provenance, not the reviewer's severity call, makes it this task's to repair); off the diff, `improvement` → **defer** (logged, never fixed); `in-run` × `contract-breaking` → **seed**; `pre-existing` × `contract-breaking` → **halt** (a real scope decision, carries a drafted repair task); `unverifiable` findings (any provenance) → **seed**, logged and carried into the final review rather than fixed, deferred, or halted — reporting is unconditional on provenance, so an unverifiable finding is never withheld for want of a diff-side answer. **Widenings:** after every worker turn the runner detects, in-process through `forge_dispose.scope_widenings`, each existing file outside the task's `**Files:**` that the turn modified; the worker justifies each in its record, the reviewer rules on each, and a rejected widening is a fix finding (`<scope>:widen:<path>`) that reworks like any other. `--autofix gate` skips the matrix: any finding at all halts.

**Provenance is three-way; `in-run` seeds instead of halting.** `verify_provenance` (`forge_dispose.py`) takes both the task's own review diff and the run's cumulative diff from run-start HEAD (`run_base`): `in-diff` when the finding's parsed location intersects the review diff; else `in-run` when it intersects the run diff instead (code this run wrote, in an earlier already-committed task, not this task's own changes); else `pre-existing`. `derive_disposition` gains one cell: `in-run` × `contract-breaking` → **seed** — the task is *not* reworked and does *not* halt; the finding is classified, logged into the run's `seeded_findings` accumulator, and the task's own loop proceeds as if it weren't there. Rationale: reworking a task over another task's already-committed diff would edit history outside that task's own vertical slice, breaking the linear per-task review-base invariant (`git diff <prior commit>`). `run_plan` threads `seeded_findings` through every task call and into the final review's `prior_findings` seed, so seeded findings surface in the final review's discovery packet as pre-classified prior findings, not raw diff. `run.json`'s `seeded_findings` (read via `_read_seeded_findings`) is populated across tasks and, deliberately unlike `threads`, **is read back on resume** — a seeded finding names a defect in shipped code, and dropping it on resume would silently ship what it names, where a stale thread id would only cost a cold respawn. In a final review, `run_base` *is* the review's own diff base, so `in-diff`/`in-run` coincide and `seed` never fires there — `classify_findings` needs no special case.

**`convergence: "resolved"` is honored, guarded.** `classify_findings` takes the prior attempt's `carried_ids` (the runner's own outstanding-fix-finding identity set) and drops any finding whose `identity` is in that set and whose `convergence` is `"resolved"`, before disposition — a listed resolved finding behaves exactly like an omitted one. An identity the runner never tracked is not dropped — it is dispositioned normally, closing the self-labeling escape hatch a reviewer could otherwise use to dismiss any finding. `convergence_decision` is unmodified; a dropped finding never reaches it, and a falsely-resolved defect a later review raises again is an ordinary fix finding and reworks.

**Location parsing and validation.** `_parse_lines` now accepts a comma-separated list of ranges (`"12-20,45,60-62"`), not just one bare number or range; a finding is `in-diff`/`in-run` when **any** parsed range intersects. `validate_locations` (`forge_dispose.py`) runs in `_verdict_defects` alongside coverage validation, on **every** verdict regardless of review kind or checklist presence: a `contract-breaking` finding with an absent or unparseable `location.lines` is a defect. It shares the existing coverage-defect retry path exactly — `_review_with_coverage` re-dispatches once naming the defect (not a rework lap, no attempt-counter or convergence-state advance), then a second invalid verdict is a contract error. An `improvement` finding with no location is never flagged — it defers regardless of provenance.

**Convergence stop (replaces the old 2-iteration cap):** each attempt re-runs worker → acceptance → reviewer → classify, and the runner picks deterministically: any **halt**-disposition finding stops the run (reason `scope-decision`); a **regression** (acceptance goes green→red, or a resolved widening is rejected again; a reviewer-authored id matching a resolved one is not a regression) stops the run (reason `regression`); a **stuck** fix finding carried across two consecutive attempts stops the run (reason `stuck`), as does **acceptance-stuck** — the same first-failing command clause (identical command text) on two consecutive acceptance failures (reason `stuck`, surfacing the clause, its stated outcome and the output tail; the runner passes the failing command to `convergence_decision` in-process); no fix findings left and acceptance green → pass; otherwise rework. Net progress each round isn't required — a round may resolve one finding and surface a new one and still rework, not halt. A `MAX_ATTEMPTS_BACKSTOP` of **5** (raised from the old 2) is a seatbelt against slow non-convergence only, halting with reason `backstop`. Final review (below) runs the same loop.

**Session continuity (Codex mechanics):** every `codex exec` dispatch runs with `--json` (never `--ephemeral` — it defeats persistence). The runner parses the first `{"type":"thread.started","thread_id":...}` event and persists `thread_id` into a per-role `threads` map (`task-N-worker`, `task-N-reviewer`, `final-reviewer`, `final-fixer`); the map is cleared at the start of every invocation, including a resume, and never read back from a prior `run.json`, so a stale thread id can never leak across runs. `~/.codex/sessions` is never inspected and `--last` is never used (wrong-session hazard). Resume form: `codex exec resume --json --output-last-message <path> -m <model> -c 'model_reasoning_effort="<effort>"' <thread_id>` — tier pinning and last-message verdict capture are preserved on resume. **The prompt is never an argv element, cold or resumed:** it is written to the child's stdin, which `codex exec` reads whenever no PROMPT argument is given. argv is bounded by `ARG_MAX` (1 MiB on darwin, shared with the environment block) — far below the model's usable context — so a large brief or review packet passed as an argument fails the *spawn* with `E2BIG`. A PROMPT argument must not be passed alongside piped stdin: `codex exec` then appends stdin as a separate `<stdin>` block, duplicating the whole packet. Workers and reviewers are cold on lap 1; on rework laps the worker resumes with the findings-only prompt as its brief, and the task/final reviewer resumes **only for verification** — discovery review (a task's first review, and the final review's first pass) stays **cold on both harnesses**, deliberately: independence is the entire justification for a separate reviewer (constraint: discovery-review-is-cold), and this is a qualification of the fresh-context rule, not an exception to it. A failed resume (missing thread, non-zero exit before any event) falls back to a cold spawn with the full packet, recorded as `resume_fallback` on the task's receipt — degraded, never fatal. Resume is scoped to **one runner invocation**: a halted run's re-invocation always spawns cold, since a human may have hand-edited code in between and the persisted session's context would then be stale and misleading.

**Coverage checklist:** before each review dispatch, the runner generates the checklist via `scripts/forge_checklist.py` (a task checklist for a task review, a final checklist for the final review) and folds it into the review packet; the reviewer's verdict must carry a `coverage` array satisfying it (Reviewer verdict contract, planning skill `SKILL.md`). A task's checklist is its own promises — `**Tests:**` cases, `**Acceptance:**` clauses, `**Global Constraints:**` — never a `**Spec:**`-named section; those are final-review-only coverage items and, per task, travel into the packet as context, not something the reviewer verdicts on. The **citable** set the runner hands the reviewer is wider than that checklist: coverage items plus the task's declared `spec:<heading>` sections, printed in the packet as a `## Citable refs` section (every `contract_ref` is copied from it verbatim; a near-miss id is a defect), and only membership in that set — not a non-null `contract_ref` — makes a finding `contract-breaking`. At the **final** review the citable set is the whole plan's — every final-checklist id plus every task's `t<N>.t<M>` test-case id — computed once from the plan and passed on **every** lap, so neither a verification lap's reduced checklist nor the final checklist's omission of task-only test ids can reject a legitimate reference (a seeded per-task finding is replayed into the final packet still citing the test case it was raised against). Verification laps get the **reduced** checklist — only items referenced by the outstanding findings' `contract_ref` — not the full one. An empty checklist is a runner-level **SKIP**, not an error: the review dispatches without a coverage requirement and the receipt records `coverage_skipped`; `forge_checklist.py` invoked directly still raises on an empty checklist, since the tolerance belongs to the runner, not the generator. `forge_dispose.py` validates the coverage array (missing/unknown ids, an unbacked `violated` id, empty evidence, a `contract_ref` outside the citable set) alongside the verdict parse; an invalid array gets **one retry** naming the specific defect, which resumes the reviewer's thread with the defect list alone (a failed resume falls back to a cold spawn of the full packet plus defects, recorded as `resume_fallback`) and does not advance the attempt counter or convergence state, then a contract error on a second invalid verdict.

**Coverage is discovery-only.** Every review packet is built with a `packet_review_kind` — `"discovery"` on a task's first review and any stateful edge case that falls back to the full packet shape, `"verification"` only when the reviewer is resumed *and* a delta-scoped repair packet was actually built — and `build_review_kind_section` embeds a `## Review kind` marker in the packet text so the reviewer sees which contract applies. `_verdict_defects(verdict, checklist, review_kind)` gates coverage validation on that marker: coverage defects are checked only when `checklist` is truthy **and** `review_kind == "discovery"`; a verification packet's verdict is never faulted for omitting `coverage`, and one that includes it anyway is not penalized. `validate_locations` is unconditional — it runs on every verdict, both kinds, checklist or not. Both defect lists share the one retry-then-contract-error path in `_review_with_coverage`.

**Halt / escalation:** the runner halts mechanically at the points below, with
distinct semantics:

- **Task or final-review escalation (exit 2)** — the convergence loop above
  stopped for one of `scope-decision` | `regression` | `stuck` | `backstop` |
  `gate`. A receipt is written with outstanding findings and the halt-reason
  class (`scope-decision` also carries a drafted `repair_task`); the
  orchestrator relays the receipt's contents to the user verbatim, and
  execution stops.

- **Contract error (exit 1)** — malformed plan, brief/review-packet generation
  failure, unparseable reviewer verdict, or reviewer process crash. The runner
  fails loudly to stderr naming the cause (fail-loud contracts, no guess). No
  receipt is written at this stage; the orchestrator relays the stderr cause.

- **`scope-delete` and `worker-committed` halts (exit 2)** — a worker turn deleted an
  existing file outside its task's `**Files:**` (`scope-delete`, naming every such
  path), or left `HEAD` anywhere but the stage's recorded checkpoint on its recorded
  branch (`worker-committed`: an added commit, a reset, an amend, a branch switch; the
  halt names the recorded and current `HEAD` and branch and the commits between).
  Both are ordinary freezes and **refuse `--resolve`**; the human restores the deleted
  file or keeps, rewrites or drops the commits, then re-invokes, and the resumed run
  records a fresh checkpoint that contains whatever was kept. The orchestrator relays
  the halt text verbatim.

In every halt and contract-error case, the runner stops before starting the next task. The
orchestrator's only job at that point is relaying information to the user —
not summarizing, not softening, not attempting the fix itself.

**Resume:** re-invoke the same command with the same `--run-dir` after the
human has resolved the halt. The runner skips every task whose latest
receipt status is `passed` and resumes at the escalated task. Since passed
tasks are already committed, the clean working tree precondition at resume
start is the normal state. The escalated task's frozen attempt is replayed
onto current HEAD: if it applies cleanly, it is restored to the working tree
and the worker's reconciliation brief carries the resolution delta —
everything that changed while the task was paused — plus the resolved
finding, and the worker decides whether to keep it, adjust it, or discard and
rebuild. If it conflicts, it is not restored; the task restarts from the
clean checkpoint with the frozen diff supplied as reference text alongside
the resolution delta. The runner never resolves a conflict itself.

If `--run-dir` was not specified on first invocation, it defaults to
`.forge/runs/<timestamp>/` where the timestamp matches the run start time
(format: YYYYMMDDTHHmmss); the operator can find it by checking `ls -t .forge/runs/`
or by inspecting the `run.json` file there. Alternatively, specify `--run-dir`
explicitly on first invocation to control the path. Resolution before re-invoking
is a human decision among:

- amend the brief source (plan or spec) to correct what the reviewer flagged;
- re-tier the task (trivial/standard/complex) if routing was wrong for the work;
- bump the escalated task to `max` reasoning effort for one re-run — a
  human-only escalation, never a default, and never `ultra` at any tier
  (prohibited everywhere because it spawns subagents inside the worker,
  breaking brief isolation);
- resolve the halt's drafted `repair_task` (a `scope-decision` halt only — the
  disposition matrix already auto-defers harmless improvement findings, so
  anything reaching a human halt is by construction a real
  pre-existing/contract-breaking call): fix the code directly and pass
  `--resolve <finding-id>=repair` on resume, or pass
  `--resolve <finding-id>=defer` to file it for later instead — either exempts
  that finding from the `scope-decision` halt for the rest of the run (an
  `unverified` halt is answered per entry instead, as above). The
  runner applies no fix of its own.

**Tier routing:** unchanged in substance from the pipelined path — trivial
tasks skip reviewer dispatch (acceptance commands are the whole
verification), standard and complex tasks get a reviewer dispatched via
`codex exec` after acceptance passes. Model/effort per tier lives in
`forge-run.py`'s `TIER_MAP`, as a family and an effort; the runner resolves each family to the newest model in Codex's catalog once, at run start, and pins that model in every dispatch. Reviewer dispatch is at the **task's own tier**
with fresh context, reading `TIER_MAP` directly — the reviewer's value is an
independent pass, not a stronger model. The formerly-separate reviewer-model
table is retired outright. The one other copy of these values is the Codex
column of the routing table in `SKILL.md` and the effort in the command under
Document reviews on Codex, below; a test fails if either differs from
`TIER_MAP`, so neither can go silently stale on a tier edit.

**Final review:** once every task passes, the runner dispatches one more
`codex exec` call, at the model/effort for the **plan's highest task tier**
(read from `TIER_MAP` and resolved to the run's model — not a pinned sol/high), against the whole-plan diff
and the plan's specs — integration issues a per-task review can't see. Its packet lists each declared spec's path and the sections the tasks name, never spec text; the reviewer reads the files itself. It now runs
through the **same disposition matrix + convergence loop** as a per-task
review: a fix dispatch reworks its own in-diff/contract-breaking findings,
committing a single `fix: final-review` commit when it applied any; only a
genuine `scope-decision`/`regression`/`stuck`/`backstop`/`--gate` halt stops
the run, with `escalated-final-review` status. The fix dispatch is **cold on its
first repair, then resumed on every subsequent repair** — not cold every
attempt — with a findings-only resume prompt carrying the new outstanding
findings and affected paths, never the spec and whole-plan diff re-pasted;
the same missing-thread/failed-resume fallback and `resume_fallback` receipt
field apply.

**Terminal doc-sync stage:** once final review passes, the runner dispatches
one more `codex exec` call that reconciles **existing** documentation to the
shipped whole-plan diff (its brief lists spec paths and named sections, not spec text) — stale references and changed signatures/behavior. It never authors new docs (that would be new scope the run
never takes on unasked), never touches code, and never
reconciles issue status — closing an issue is planning's job, not doc-sync's.
Landed edits commit as `docs: sync`; no drift found → no commit. A
doc/contract contradiction it can't mechanically reconcile halts the run for
a human decision, named in `run.json`'s `doc_sync.contradiction`.

**Receipts:** ephemeral, `.forge/runs/<timestamp>/` (or an explicit
`--run-dir`), one JSON receipt per task attempt plus a `run.json` summary.
The runner self-manages `.forge/`'s gitignore on first write — no
target-repo setup required. Plan-file checkboxes remain the durable,
human-readable record (`— passed, N attempt(s)` / `— escalated: <one-liner>`).
Receipts also carry each finding's classification (provenance, impact,
disposition) and, on an escalated receipt, the halt-reason class and any
drafted `repair_task`. `run.json` aggregates every task's and the final
review's defer-disposition findings under `deferrals`, plus `autofix_mode`
and the terminal `doc_sync` record; `--status` surfaces the deferrals
count/list and the halt-reason class alongside the existing per-task summary.

**Widenings at close-out.** `run.json` also aggregates under `widenings` every accepted widening (from a passing receipt only, never an escalated one) and every trivial-tier one marked not reviewed; a trivial batch's are tagged with the batch's task numbers. `--status` lists them beside the deferrals — task, path, lines added and removed, the worker's `reason` and `serves`, the reviewer's `reason` — informational: no per-entry call, nothing filed. An edit later reverted, discarded at reconcile or never replayed is not listed.

**Stage-and-emit contract:** the runner never files a deferral itself — it
has no `gh` invocation anywhere and writes no durable record beyond
`run.json`'s `deferrals` list, aggregated through the run as findings are
classified. Filing is a close-out step: a **still-running** run cannot file (nothing
should write into `run.json` while the runner itself is still writing it),
but a **halted** run is terminal too and its staged deferrals can be filed
just the same — a halt doesn't discard the findings a run already
collected. On a **terminal** run — any status `forge_status.is_terminal`
accepts, i.e. anything but a run still in progress — `forge-run.py --status`
stages and emits: for each staged deferral it prints the finding id, its
full untruncated summary, and — unless the entry already carries a recorded
`issue` (meaning `forge_memory.py defer --run ... --finding-id ...` already
filed it) — a **fill-in-the-blanks** command template, not a ready-to-run
command:

```
forge_memory.py defer --title <title> --why <why> --by agent \
  --from <plan path[, Task N]> --run <run.json> --finding-id <id> [--occurrence N]
```

`<title>` and `<why>` are emitted literally, as visible placeholders; this
module never fabricates them — a reviewer summary runs 100–200 chars against
the deferral schema's 80-char title budget, and budget overrun is an error,
not a truncation, so authoring within budget takes judgment the runner
doesn't have. **The command as emitted does not run**: `<title>` and `<why>`
are not values. A human or an agent replaces those two placeholders with
authored text and then runs it; every other flag is already filled in with a
real value and must be left alone. Running it invokes `forge_memory.py
defer`, which files the issue and records the resulting issue number back
into that finding's `run.json` entry (via `--run`/`--finding-id`), so a
repeated close-out never double-files.

**Staged deferrals survive a resume.** Like `seeded_findings` and unlike
`threads`, `run.json`'s `deferrals` list **is read back** at the start of
every invocation (`_read_deferrals`) and only ever appended to. A resume
skips past every already-passed task before its findings are aggregated, so
an accumulator that started empty would have the terminal write replace the
list with just this invocation's entries — erasing earlier staged deferrals
and the `issue` numbers already filed against them, which would re-emit a
filed deferral as unfiled and file it twice. That read-back is the ONLY
thing the dedupe covers: an entry is skipped when the PRIOR invocation
already staged one with the same key — `(task_number, stage, id)`, so
task 1's `F1` and task 2's `F1` are two different deferrals and both are
kept. Within a single invocation staging is lossless: every `defer`
finding a verdict raised is appended, none collapsed. This is also what
makes `--occurrence` sound: positions are append-only, so an ordinal names
the same entry on every re-run.

**Duplicate finding ids are a malformed verdict.** `validate_finding_ids`
(`forge_dispose.py`) rejects a verdict naming two findings with one id, on
every review kind and with or without a checklist, through the same
retry-once-then-contract-error path as coverage and location defects. The
id is the runner's only handle on a finding — `carried_ids`/`resolved_ids`
convergence tracking, `convergence: "resolved"` matching, and the staged
deferral `defer --finding-id` selects — so a collision inside one verdict
makes all of them ambiguous. Ids stay deliberately un-namespaced ACROSS a
run; only within one verdict must they be unique.

`--from` is emitted filled in, carrying the run's own provenance: the plan
path, plus the stage that produced the finding — `, Task N` for a per-task
finding, and `, final review` for a final-review one, which belongs to no
single task and is never given an invented task number. The runner stamps
that stage onto the entry at staging time (`stage_deferrals`), because a
reviewer finding dict carries no task of its own and nothing downstream can
recover which task produced it. A bare
`defer` defaults `from` to `user` — the value reserved for a deferral a
human asked for directly, which deliberately skips this review gate — so a
runner-staged deferral must never be filed under it. `defer --run` derives
the same provenance itself when `--from` is omitted, through the one
function that renders it here (`forge_status.deferral_provenance`), so what
the template advertises and what a filing records cannot drift apart.

`--occurrence N` appears only when two or more staged deferrals share one
finding id. Reviewer finding ids are authored per review and are not
namespaced across a run, so `F1` can legitimately name two entries; the
ordinal says which one a command means, so both can be filed and neither is
attributed to the other's finding. Filing an ambiguous id without it is
refused, loudly and by name — never resolved by guessing.

`--by agent` is fixed in the template, not derived: everything `--status`
emits is a finding a reviewer raised during the run, so the issue it becomes
is one an agent noticed. `--by` is required on every `defer` and is never
defaulted. The **kind** label (`feature`/`defect`/`debt`/`risk`) is
deliberately absent — a human applies it in the GitHub UI after the issue
exists; the runner has no flag for it and never guesses one.
An autonomous Codex run that reaches a terminal state ends with its
deferrals **staged, not filed** — that is deliberate; an unreviewed
auto-deferral must not become a permanent issue.

**Session awareness — run in the foreground:** the runner is run in the foreground, not backgrounded. Foreground is what makes a halt visible: the orchestrator is blocked on the command, so the instant the runner exits non-zero (escalation exit 2, contract error exit 1) control returns to the orchestrator, which reads the receipt/stderr and **relays the halt to the human in the conversation** — "task N escalated: <findings>, needs your decision." A halt that hands control straight back to a waiting orchestrator can't go silent; that is the entire mechanism. No notifications, no hook, no `ps`.

- **A hung task can't sit forever:** `--timeout SECONDS` (default 3600, `DEFAULT_TIMEOUT`) bounds every worker/reviewer `codex exec` call. A genuinely stuck task is killed at the timeout, counts as a failed iteration, and escalates — so even a hang becomes a loud, relayed halt rather than silence. The runner's stdout is a per-task progress narrative (`task N: <title> — starting` / `task N: passed`) streamed live in the Codex TUI; a stalled stream on the last "starting" line tells you where it is.
- **Never background-and-walk-away.** Backgrounding (`… &`) is what reintroduces blindness — the orchestrator fires and moves on, and the halt's exit code is caught by nobody. If a plan is long enough that foregrounding is genuinely painful, that is a signal to split the plan, not to background it.
- **On-demand state** without touching a run:

  ```bash
  python3 "$CLAUDE_PLUGIN_ROOT/scripts/forge-run.py" --status --run-dir .forge/runs/<name>
  ```

  Prints the run state (`RUNNING` | `COMPLETED` | `HALTED — <reason> (<halt-reason class>)` | `CONTRACT-ERROR — <cause>`), one line per task, and a `deferrals: N — <summaries>` line when any were collected, from `run.json` + receipts; dispatches nothing, exits 0.
- **Live monitor** (optional, second terminal): a full-screen `rich` TUI — the plan ledger with the in-flight task lit and its `codex exec` stream scrolling, plus a terminal-state banner on completion/halt. Best used as a **standing monitor**: leave it open once and it attaches to every run. The runner writes a `.forge/watch` launcher and prints a short command at start:

  ```bash
  sh .forge/watch      # forge-monitor.py --follow — newest run, auto-attaches to each new run
  ```

  One-shot forms: `--latest` (newest run, then exit) or `--run-dir .forge/runs/<name>`. Read-only over the run dir (dispatches nothing); needs `rich` (`pip install rich`). A killed runner renders as `stalled?` (heartbeat + pid), not a stuck spinner. This is a passive view — it does **not** replace foreground halt-relay; the orchestrator still runs the runner in the foreground.

**In-session Codex subagents remain acceptable outside plan execution** —
ad-hoc exploration, one-off review, anything that isn't dispatched by the
runner. No forge machinery spawns them; the runner's `codex exec` calls are
the only dispatch path a plan ever goes through.

## Document reviews on Codex

Spec review (brainstorming skill, step 8) and plan review (planning skill) each need a cold reviewer. `forge-run.py` does not start it — the session does, in two steps. Use them as written; never pick a model from the Claude columns of the routing table.

**Step 1 — resolve the model.** Run:

```bash
python3 "$CLAUDE_PLUGIN_ROOT/scripts/forge_models.py" model standard
```

A non-zero exit means the cold reviewer cannot be started: stop, relay the script's stderr to the user, and never run `codex exec`. On exit 0 the printed slug is `<model>` below.

**Step 2 — run the reviewer.** Pass the slug as `-m <model>`:

```bash
codex exec -c agents.enabled=false --disable multi_agent_v2 --disable memories \
  -m <model> -c model_reasoning_effort=medium \
  -c 'sandbox_mode="read-only"' \
  --output-last-message <verdict-file> \
  "Your review packet is the file <packet-path>. Read it and follow it exactly. Reply with the verdict JSON object and nothing else." \
  < /dev/null
```

- **`< /dev/null` is required.** With a prompt argument and an open standard input, `codex exec` waits for more input and never starts; closing it is what lets the command run unattended.
- **The authoring checker** (brainstorming skill, step 5) uses these same two steps, resolver included, with this prompt in place of the packet prompt: "Your material is the file <material-path>. Read it and follow it exactly. Reply with the unmet conditions — per item the condition, the place in the draft and the evidence — or state that none is unmet." Its reply is taken from the last message; no script validates it.
- **Model and effort** are the standard tier's: the model is the slug step 1 printed, the effort the literal above, which a test keeps equal to `TIER_MAP`'s standard effort.
- **The verdict** is the reviewer's last message: `--output-last-message` writes it to `<verdict-file>`, which is the file `forge_docreview.py --verdict` validates. The reviewer is read-only (this document-review command, not a runner dispatch) and writes no file itself.
- **Scripts** live at the plugin root: `../../scripts/` from this skill directory. Do not search the working repo for them.
- **An invalid verdict** gets one retry: run the command again, adding the defect list `forge_docreview.py` printed to the prompt after the packet path. A second invalid verdict is a contract error. Codex has no handle on the first reviewer to resume, so the retry is the fresh-reviewer form the skills name as the fallback.
- **A re-review after an amendment** is the same two steps on the rebuilt packet.
- **If either step fails to start a reviewer** — a non-zero resolver exit, an unsupported model, a rejected flag, a non-zero exit with no verdict — stop and tell the user what failed. Do not retry with a different model, and never substitute a self-review: a first review is cold, or it has not happened.

