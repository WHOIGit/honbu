## Context

`image-classifier-dojo` will run sweeps through `dojo train`: a configuration with
an active sweep block shows its plan, asks for confirmation, prepares, then runs
every child as `dojo train --resolved <child> --resume` in its own process.
`--plan` stops after the plan; `--init` stops after preparation. Those two flags
are project spellings; the stages behind them are Honbu's.

## Goals / Non-Goals

**Goals**
- A sweep can be switched off without deleting it.
- Every preparation check can run without writing anything, and what it reports is
  what preparation then writes.
- Execution policy is declared with the sweep.
- Shared building blocks for the plan → confirm → init → run flow: preview,
  renderer, commands list, subprocess runner, sweep-dir detection, confirmation.

**Non-Goals**
- **Root-level group axes** (sweeping `@package _global_` overlays). Consumers are
  adopting schema-scoped groups — every group fills one schema block, and roots fix
  the problem (dataset, heads, objectives) — so existing group axes suffice.
- **Concurrency.** Children run one at a time. No `max_parallel` field until
  parallel execution exists (deferred features are absent, not stubbed).
- **`execution.mode`.** Deferred until a submitit/Slurm runner lands; until then the
  only runner is sequential and `commands.txt` covers manual execution.
- **`sweep.mode`.** Grid is implicit. Search-driven sweeping (Optuna) would add
  `mode` with default `grid`, building on grow-in-place preparation (one child per
  trial).
- Flag spellings for plan/init. Projects own them.

## Decisions

### 1. `SweepBlock` mirrors toggle semantics but does not inherit `ToggleBlock`
A disabled `ToggleBlock` discards its settings. A disabled sweep must *keep* its
axes: they are needed for the disabled-sweep warning and for re-enabling by
override, and the block is directive, so nothing it holds reaches a digest. So
`SweepBlock` adds `enabled: bool = True` and keeps everything; the "off is
inert" rule is shared, the discard is not.

The structural `sweep_is_active(composed)` reads `block.get("enabled", True)` so the
flow layer and the typed layer cannot disagree.

### 2. Disabled sweep in a single command
`resolve` sees an inactive block and proceeds. It emits one warning: `sweep is
disabled; running base values: optimizer.lr=0.0003, runtime.seed=123` (covariant
axes list each path they claim). The disabled block is dropped before validation, so
the resolved configuration carries only the project's empty default block — exactly
what a prepared child carries (it never contributes to digests); the composed
artifact keeps it.

`resolve(..., allow_sweep_block=True)` stays as the internal escape hatch used by
preparation, preview, and inspection commands that must resolve a base
configuration while the block is still present. It is documented as not for
ordinary producing commands.

### 3. `execution` sub-block
```python
class SweepExecution(StrictModel):
    on_error: Literal["stop", "continue"] = "stop"

class SweepBlock(StrictModel):
    enabled: bool = True
    gate: str | None = None
    axes: dict[str, Any] = ...
    covariant_axes: dict[str, Any] = ...
    execution: SweepExecution = Field(default_factory=SweepExecution)
```
`execute_sweep(..., on_error: ErrorPolicy | None = None)`: `None` reads the policy
the sweep was prepared with — `prepare_sweep` records the *validated* block's
`execution` in `config/index.json` (so a subclassed project default counts, not only
what was authored), falling back to the persisted `config/composed.yaml` block and
then `stop`; an explicit value wins.
Projects override the default by subclassing (`image-classifier-dojo` defaults to
`continue` for long unattended runs).

### 4. Preview is preparation minus writes
`preview_sweep` takes `prepare_sweep`'s arguments, shares its code path up to the
first write, and returns:

```python
@dataclass(frozen=True)
class PreviewChild:
    index: int
    values: Mapping[str, Any]
    gate_value: Any
    run_dir: Path
    disposition: Literal["new", "existing", "retired", "skipped"]
    state: str | None       # existing children: their manifest state
    reason: str | None      # skipped children: the validator message

@dataclass(frozen=True)
class SweepPreview:
    sweep_dir: Path
    sweep_id: str
    axes: tuple[Axis, ...]
    children: tuple[PreviewChild, ...]
    warnings: tuple[str, ...]
```
`prepare_sweep` is refactored to call the same planning core, so the "writes what
preview reported" property holds by construction. (`SweepPreview` also carries
`sweep_hash` and `gate`, and `PreviewChild.run_dir` is `None` for a skipped child,
which never resolved to a directory.) Group-axis composition is cached per distinct
selection, and a composition failure is re-raised naming the axis and option. `render_sweep_plan` produces a
plain-text table (index, axis values, gate, disposition) headed by counts
(`12 children: 12 new`).

### 5. `commands.txt` via `prepare_sweep(argv_prefix=...)`
Chosen over a separate writer so the list is always regenerated with the index it
describes. When `argv_prefix` is given, preparation writes
`<sweep_dir>/commands.txt`: one `shlex.join(argv_prefix + child_argv(child))` line
per active child not yet complete, in index order, using the same
`resolved_flag`/`resume_flag` parameters as `child_argv`. Omitted when
`argv_prefix` is not given. Re-preparing rewrites it.

### 6. `subprocess_runner`
```python
def subprocess_runner(argv_prefix, *, resolved_flag="--resolved",
                      resume_flag="--resume", env=None, cwd=None) -> RunChild
```
Runs `argv_prefix + child_argv(child, ...)` with inherited stdout/stderr; a non-zero
exit raises `ChildFailed(child, returncode)` so `on_error` applies. On
`KeyboardInterrupt` it terminates the child (then kills after a grace period) and
re-raises. One process per child isolates GPU memory and worker processes between
children.

### 7. `is_sweep_dir`
True when `<path>/config/index.json` exists. Exported from `honbu.sweeps` so a
project can route `--resolved <dir>` to sweep execution instead of single-run
replay.

### 8. `confirm` and `YesOpt`
`honbu.cli.confirm(question, *, yes: bool) -> bool` (no CLI-library import):
- `yes=True` → `True` without prompting;
- stdin not a TTY and `yes=False` → `RefusalError` ("pass --yes to proceed
  non-interactively"), never blocking;
- otherwise prompts `"{question} [y/N] "`, default No.

`CONVENTIONAL_FLAGS["yes"] = "--yes"`; `honbu.cli.presets` gains `yes_option` /
`YesOpt` (`-y`, `--yes`). `--plan` and `--init` remain project flags.

### 9. Declared group override keys (`ComposeSpec.group_paths`)

A group axis is recognized from the schema (a block-typed path listing option
names), but composing a child needs the Hydra *override key* of the group that
fills that path. Until now Honbu assumed the key is the path with dots replaced by
slashes. That fails whenever a group's directory differs from where it lands: a
file with a `# @package model.image_input.backbone` header in group `backbone`, or
a defaults-list mount `backbone/torchvision@model.image_input.backbone`.

Decision: projects declare the mapping (`group_paths`); undeclared paths keep the
slash translation. The mapping is used for child selection (`key=option`), the
shadow check (`~key`), and contested-override detection (a `key=…` or `~key`
override is treated as addressing the mapped path).

*Alternative rejected:* inferring the mapping from Hydra's defaults tree or from
`@package` headers. Hydra records chosen options but not header packages; reading
them means private Hydra APIs or parsing files, both fragile across Hydra versions.

*Risk:* a stale declaration (group renamed, mapping not). It fails at preview —
Hydra cannot find the group — before anything is written.

### 10. Child `sweep_hash` provenance
`_write_child` records `sweep_hash` (`plan.digest`) alongside `sweep_id` in both
`<child>/config/sweep.json` and the child's `sweep:member` manifest event. Isolated
child subprocesses (`dojo train --resolved <child> --resume`) can therefore stamp
both `sweep_id` and `sweep_hash` into result tables and sidecars directly from their
own directory without assuming `<child>/../config/index.json` exists or stayed
unchanged after sweep growth.

### 11. Read-only `compare_sweep(..., refresh=False)`
`compare_sweep` adds `refresh: bool = True` (default preserves existing cache-refresh
behavior). Passing `refresh=False` scans via `scan_sweep` instead of `refresh_sweep`,
so read-only CLI inspection commands (`dojo inspect sweep --compare`) never write or
update `<sweep_dir>/manifest.json`.

## Risks / Trade-offs

- [A disabled sweep silently runs base values] → the warning names each swept path
  and its base value.
- [`commands.txt` goes stale as children finish] → every line is a resume, which is
  safe for any state; re-preparing regenerates it.
- [Default `on_error` differs between Honbu and projects] → projects subclass and
  document their default.
