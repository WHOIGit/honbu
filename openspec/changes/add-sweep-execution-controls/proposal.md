## Why

Designing sweeps for `image-classifier-dojo` (and, by parity, `sati`) settled on a
single entry point: the project's ordinary producing command (`dojo train`) runs a
sweep whenever the configuration carries an active sweep block, after showing the
plan and asking for confirmation. That flow — **plan → confirm → init → run** — is
not project-specific, but Honbu today only offers prepare-and-write and execute:

1. There is no way to switch a sweep off. A sweep file run as a single configuration
   must have its block deleted (`~sweep`), and `resolve` refuses any block with axes.
2. There is no preview: every check (gate, collisions, contested overrides,
   validator skips) runs only inside `prepare_sweep`, which writes.
3. `on_error` is an argument of `execute_sweep`, so execution policy cannot be
   declared with the sweep.
4. Prepared-but-unrun sweeps have no ready list of commands for manual or scheduler
   execution, every project re-implements "run a child in a fresh process", and
   nothing tells a project whether `--resolved <dir>` names a sweep or a run.
5. Confirmation prompts are needed by every consumer and must never hang when
   stdin is not a terminal.

## What Changes

- **`SweepBlock.enabled: bool = True`.** A sweep is active only when enabled and it
  declares axes. `SweepBlock.is_active()` and `honbu.flow.sweep_is_active()` agree,
  so `resolve` refuses only active blocks. A disabled sweep that still declares axes
  runs once from base values, with one warning naming each swept path and the base
  value used; the resolved run carries no sweep block.
- **`SweepBlock.execution.on_error`** (`stop` | `continue`, default `stop`), read by
  `execute_sweep` when its `on_error` argument is omitted.
- **`preview_sweep(...)` → `SweepPreview`** and **`render_sweep_plan(preview)`**:
  every preparation check, no writes. `prepare_sweep` writes exactly what preview
  reports for the same inputs.
- **`commands.txt`**: `prepare_sweep(..., argv_prefix=[...])` writes one
  shell-quoted resume command per outstanding child.
- **`subprocess_runner(argv_prefix, ...)`**: a `RunChild` running each child in a
  fresh process.
- **`is_sweep_dir(path)`**: whether a directory is a prepared sweep.
- **Child `sweep_hash` provenance**: `prepare_sweep` persists `sweep_hash` alongside
  `sweep_id` in each child's `config/sweep.json` and `sweep:member` manifest event so
  isolated child subprocesses can stamp full sweep provenance without reading the
  parent sweep index.
- **Read-only `compare_sweep(..., refresh=False)`**: `compare_sweep` accepts
  `refresh: bool = True`; `refresh=False` uses `scan_sweep` instead of
  `refresh_sweep` so read-only inspection commands never write `manifest.json`.
- **`honbu.cli.confirm(question, *, yes)`** and the **`YesOpt`** preset
  (`--yes` / `-y`) in `CONVENTIONAL_FLAGS`.

- **`ComposeSpec.group_paths`**: an optional project declaration mapping a config
  path to the Hydra group override key that fills it (e.g.
  `model.image_input.backbone` → `backbone`). Group axes, the shadow check, and the
  contested-override check use it instead of assuming the group directory equals
  the path; undeclared paths keep the slash translation. Motivated by Dojo moving
  its backbones into one `backbone` group whose files carry
  `# @package model.image_input.backbone`.

## Capabilities

### New Capabilities

_None._

### Modified Capabilities

- `sweeps-and-comparison`: enable switch, execution policy in the block, preview,
  commands list, subprocess runner, sweep-directory detection.
- `config-and-cli`: `confirm` helper and `YesOpt` preset.

## Impact

- `honbu.sweeps.definitions`, `.prepare`, `.progress`; `honbu.flow.compose`,
  `honbu.flow.resolve`; `honbu.cli.helpers`, `honbu.cli.presets`.
- Backward compatible: blocks without `enabled` are enabled; `execute_sweep` keeps
  its explicit `on_error` argument.
