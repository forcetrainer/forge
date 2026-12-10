# Model-family routing Implementation Plan

> **For agentic workers:** Execute task-by-task following the Execution section
> of the planning skill, with strict TDD per task. Checkboxes track progress.

**Goal:** Route Codex tiers by model family resolved from Codex's catalog at run start, with a user-level family override, a lag warning, and per-run pinned models.
**Architecture:** A new stdlib unit `scripts/forge_models.py` resolves `forge_common.TIER_MAP` families against `models_cache.json` and an optional override file, and exposes a one-tier CLI. `forge-run.py` resolves once per run, records `models` in `run.json`, reuses them on resume, and passes resolved slugs to every dispatcher. The planning skill's mirrors and the Codex document-review procedure move to families and a two-step resolver-then-`codex exec` form.
**Tech stack:** Python 3 standard library, pytest with xdist.
**Global Constraints:**
- Scripts use the Python 3 standard library only.
- No test reads the real `~/.codex` or `~/.config/forge`.
**Spec files:**
- docs/forge/specs/codex-runner.md
- docs/forge/specs/execution.md
- docs/forge/specs/pipeline.md

### Task 1: Model resolution unit and CLI
- [x] Done — passed, 1 attempt

**Files:**
- Create: `scripts/forge_models.py`
- Create: `tests/test_forge_models.py`
- Create: `tests/fixtures/codex/models_cache.json` (a fixture catalog: listed luna 6, sol 6.1 and 6.2, terra 6.1, a hidden non-candidate missing `supported_reasoning_levels`, a non-family slug)

**Spec:** [codex-runner] Model resolution

**Interface:**
- `catalog_path() -> str` and `override_path() -> str`, honouring `$CODEX_HOME` and `$XDG_CONFIG_HOME`.
- `resolve(tier_map, catalog_path, override_path) -> Resolution`, resolving every tier.
- `resolve_tier(tier_map, tier, catalog_path, override_path) -> Resolution`, resolving and validating only `tier` (the CLI's path).
- `Resolution.models: {tier: (model_slug, effort)}`, `Resolution.warnings: [str]`, and `Resolution.supported_efforts: {tier: [str]}` (copied from the catalog entry, for `run.json`).
- `ResolutionError(Exception)`, message naming what the Errors table requires.
- CLI `python3 scripts/forge_models.py model <tier>`: slug on stdout, warnings on stderr, exit 0; error on stderr, empty stdout, exit 1.
- `main(argv, tier_map=None) -> int`: the CLI entry; `tier_map` defaults to `forge_common.TIER_MAP`, and Task 1's CLI tests pass a family map, since `TIER_MAP` becomes families only in Task 3.

**Tests:**
- resolves each tier to the highest-version listed candidate of its family (sol → 6.2, luna → 6)
- compares versions as integer tuples so 6.10 outranks 6.9
- ignores hidden entries and slugs without a family suffix without error, even when they lack `supported_reasoning_levels`
- rejects an entry missing string `slug` or `visibility`, naming the file and entry index
- rejects a candidate whose `supported_reasoning_levels` is not a list of objects with string `effort`, naming the entry index
- rejects a catalog that is not an object with a `models` list, naming "top level"
- a missing catalog errors naming its path and "run codex once to create it"
- a catalog that is not parseable JSON errors naming its path
- an absent override file yields the shipped families
- a partial override changes only the listed tiers
- an override with an unknown key, a non-string value, a value not matching `^[a-z]+$`, or unparseable JSON errors naming the file and key
- a family with no candidate errors naming tier, family and catalog path, plus the override path when the family came from it
- a tier effort missing from the resolved model's supported efforts errors naming tier, model and effort
- the lag warning fires for an overridden tier behind the newest version of any family, including an override naming luna while sol 6.2 exists
- no lag warning for a tier using its shipped family
- the CLI prints only the slug on stdout and exits 0
- the CLI exits 1 with empty stdout and the error on stderr when the named tier fails
- the CLI succeeds for `standard` while the override breaks `trivial`
- the CLI prints only the named tier's lag warning

**Acceptance:**
- `.venv/bin/python -m pytest -q tests/test_forge_models.py` passes

**Tier:** standard

**Depends on:** nothing.

### Task 2: Test harness isolates the catalog and override
- [x] Done — passed, 1 attempt

**Files:**
- Create: `tests/conftest.py` (autouse fixture setting `CODEX_HOME` to `tests/fixtures/codex` and `XDG_CONFIG_HOME` to an empty per-test temp dir)

**Tests:** none — harness setup; its effect is asserted by Task 3's suite running against the fixture catalog

**Acceptance:**
- `.venv/bin/python -m pytest -q` passes
- Every test process sees `CODEX_HOME` pointing at the fixture catalog, so no test can read the real `~/.codex`.

**Tier:** standard

**Depends on:** Task 1

### Task 3: Runner resolves families once per run; mirrors follow
- [x] Done — passed, 3 attempts

**Files:**
- Modify: `scripts/forge_common.py` (`TIER_MAP` becomes `{tier: (family, effort)}` with luna·high, sol·medium, sol·high)
- Modify: `scripts/forge-run.py` (resolve at run start, thread resolved models to every dispatcher, effort-override checks, `run.json` `models`, contract-error handler preserves `models`)
- Modify: `scripts/forge_receipts.py` (`write_run_json` takes `models`; a reader for persisted `models`)
- Modify: `skills/planning/SKILL.md` (routing table Codex column `family · effort`; mirror sentence)
- Modify: `skills/planning/codex-execution.md` (Document reviews on Codex as resolver step then `codex exec -m <model>`; stop rule; reviewer routing prose)
- Modify: `skills/brainstorming/SKILL.md` (step 5 checker uses the whole Document reviews on Codex section, resolver step included)
- Test: `tests/test_forge_dispatch.py`, `tests/test_forge_review.py`, `tests/test_forge_resume.py`, `tests/test_forge_final_review.py`, `tests/test_forge_loop.py`, `tests/test_forge_docs.py`

**Spec:** [codex-runner] Tier mapping, [codex-runner] Model resolution, [codex-runner] Receipts and run state, [codex-runner] Resume, [codex-runner] Live logs, [codex-runner] Monitor, [execution] Routing — model and effort per tier, [pipeline] Spec review, [pipeline] Spec authoring

**Interface:**
- `forge_receipts.write_run_json(..., models=...)`; `forge_receipts._read_models(run_dir) -> dict | None`.
- `run.json` `models`: `{tier: {"model": str, "effort": str, "supported_efforts": [str]}}`.

**Tests:**
- worker, reviewer, final review, final-review fix and doc-sync argv carry the resolved slug, never a family
- the receipt's `model` is the resolved slug
- live-log stage headers name the resolved slug and effort, as the Live logs and Monitor banners show
- a first run writes `models` for every tier with the first `running` write
- a later phase write and a contract-error write both keep `models`
- a resume reuses recorded `models` and never reads the catalog (catalog removed before resume still resumes)
- a resume of a run dir without `models` resolves and records them
- a resume of a run dir without `models` whose resolution fails writes `contract-error` and keeps the prior `run.json` fields
- a resume of a run dir without `models` prints the lag warning for an overridden lagging tier
- on a first run, an `--effort` override the resolved model does not support fails before the run dir exists, naming task, model and effort
- on a resume, an unsupported `--effort` bump fails at dispatch against the recorded `supported_efforts` and writes `contract-error` to `run.json`
- a resolution error on a first run exits 1 and writes no `run.json`
- the lag warning prints to stderr at first-run resolution and not on a resume that reuses `models`
- a per-task effort override changes the effort but never the model
- the planning skill's routing table Codex column equals `TIER_MAP` as `family · effort`
- the execution spec's routing table Codex column equals `TIER_MAP` as `family · effort`
- the Document reviews on Codex section carries the resolver command, the stop-on-non-zero rule, and `-m <model>`
- that section's effort literal equals `TIER_MAP["standard"]`'s effort
- that section names no `gpt-` slug
- the brainstorming skill's checker instruction references the resolver step

**Acceptance:**
- `.venv/bin/python -m pytest -q` passes
- `env CODEX_HOME=tests/fixtures/codex XDG_CONFIG_HOME=/nonexistent python3 scripts/forge_models.py model standard` prints `gpt-6.2-sol`
- `grep -rn "gpt-6" skills/` exits 1
- `.venv/bin/python -c "import sys; sys.path.insert(0,'scripts'); import forge_common as f; assert f.TIER_MAP == {'trivial': ('luna','high'), 'standard': ('sol','medium'), 'complex': ('sol','high')}"` passes

**Tier:** standard

**Depends on:** Task 1, Task 2
