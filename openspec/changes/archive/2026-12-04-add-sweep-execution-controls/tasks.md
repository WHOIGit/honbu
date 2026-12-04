## 1. Enable switch

- [x] 1.1 Add `enabled: bool = True` to `SweepBlock`; `is_active()` requires it
- [x] 1.2 Make `honbu.flow.compose.sweep_is_active` read `enabled` (default true)
- [x] 1.3 In `resolve`, for an inactive block that declares axes: one warning naming
  each swept path and its base value; strip the block from the resolved
  configuration; keep it in composed
- [x] 1.4 Document `allow_sweep_block` as internal to preparation/preview/inspection
- [x] 1.5 Verify: `pytest tests/test_sweep.py tests/test_resolve.py tests/test_compose.py tests/test_prepare.py`
  (the enable-switch and disabled-run scenarios live in `test_prepare.py` beside the
  sweep fixtures)

## 2. Execution policy in the block

- [x] 2.1 Add `SweepExecution` (`on_error`, default `stop`) and `SweepBlock.execution`
- [x] 2.2 `execute_sweep(on_error=None)` reads the persisted block's policy; explicit
  argument wins
- [x] 2.3 Verify: `pytest tests/test_sweep_progress.py`

## 3. Preview and plan rendering

- [x] 3.1 Factor `prepare_sweep` into a shared planning core and a writer
- [x] 3.2 Add `preview_sweep`, `SweepPreview`, `PreviewChild`, `render_sweep_plan`
- [x] 3.3 Verify: `pytest tests/test_prepare.py tests/test_gate.py` covering no
  writes, every refusal raised identically to prepare, dispositions (new, existing
  with state, retired, skipped with reason), and prepare matching preview

## 4. Commands list, subprocess runner, sweep-dir detection

- [x] 4.1 `prepare_sweep(argv_prefix=..., resolved_flag=..., resume_flag=...)`
  writes `commands.txt` for outstanding active children
- [x] 4.2 Add `subprocess_runner` and `ChildFailed`
- [x] 4.3 Add `is_sweep_dir`; persist `sweep_hash` in `<child>/config/sweep.json`
  and the `sweep:member` manifest event; add `refresh: bool = True` to
  `compare_sweep` (`refresh=False` scans via `scan_sweep` without writing
  `manifest.json`); export all new names from `honbu.sweeps`
- [x] 4.4 Verify: `pytest tests/test_prepare.py tests/test_sweep_progress.py tests/test_compare_runs.py`
  covering file contents and quoting, non-zero exit under both policies, interrupt
  propagation, detection of sweep vs run directories, child `sweep_hash` in
  `sweep.json`, and `compare_sweep(..., refresh=False)` leaving the sweep dir untouched

## 5. Confirmation

- [x] 5.1 Add `honbu.cli.confirm` and `CONVENTIONAL_FLAGS["yes"]`
- [x] 5.2 Add `yes_option` / `YesOpt` to `honbu.cli.presets`
- [x] 5.3 Verify: `pytest tests/test_cli.py` covering `yes=True`, non-TTY refusal,
  and default-No prompting

## 6. Declared group override keys

- [x] 6.1 Add `ComposeSpec.group_paths` (default empty); validate keys against the
  root schema in `ProjectSpec.__post_init__`
- [x] 6.2 `sweep_composers` and the shadow check use the declared key, falling back
  to slash syntax
- [x] 6.3 `check_no_override_contests_an_axis` maps `key=option` / `~key`
  overrides to their declared path
- [x] 6.4 Verify: `pytest tests/test_sweep.py tests/test_prepare.py
  tests/test_compose.py` covering declared-key child composition, shadow refusal,
  contest refusal via `key=` and `~key`, unknown option, invalid declaration at
  import, and unchanged slash translation when undeclared

## 7. Documentation

- [x] 7.1 Update `docs/how-to/sweeps.md`, `docs/reference/cli.md`,
  `docs/reference/api.md`, `docs/reference/glossary.md`, `README.md`
- [x] 7.2 Verify: `mkdocs build --strict`
