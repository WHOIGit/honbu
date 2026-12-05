# Sweep configurations

A sweep is not a hidden multirun mode. It is a set of ordinary runs, prepared before
any of them starts, each one indistinguishable from the same configuration invoked by
hand.

That property is the design: a sweep child's digest equals the digest of that
configuration run alone, so a child can be compared against a hand-run baseline
without the comparison knowing it came from a sweep.

## Declare the block

```python
from honbu.sweeps import SweepBlock, SweepDeclaration

class RootConfig(StrictModel):
    ...
    sweep: SweepDeclaration = Field(default_factory=SweepBlock)
```

`SweepDeclaration` carries the `DIRECTIVE` marker, which keeps the whole block out of
every digest. The marker is not optional and Honbu verifies it rather than trusting
it: forgetting it fails silently — every run succeeds, and only the identities are
wrong.

A project may **extend** the block with fields of its own (or include a
`SweepOutputBlock` so Honbu resolves the sweep directory itself), and Honbu reads it
through the type you declared:

```python
from honbu.sweeps import SweepBlock, SweepOutputBlock

class ProjectSweep(SweepBlock):
    name: str = "default"
    outputs: SweepOutputBlock = Field(default_factory=SweepOutputBlock)

class RootConfig(StrictModel):
    sweep: Annotated[ProjectSweep, DIRECTIVE] = Field(default_factory=ProjectSweep)
```

## Declare the axes

```yaml
sweep:
  enabled: true            # default; false runs the base values once
  gate: runtime.config_id
  axes:
    training.epochs: [10, 20]
  covariant_axes:
    resolution:
      - {training.image_size: 320, training.batch: 16}
      - {training.image_size: 640, training.batch: 8}
  execution:
    on_error: continue     # default stop
```

Every axis contributes exactly **one dimension**, whatever its kind, so that is
2 × 2 = 4 children.

`axes`
:   A configuration path to the values it takes (at least one value; empty lists are
    refused). A path naming a block-typed field with a list of names is a *group*
    axis and selects whole files during composition.

    By default the group is assumed to live in a directory matching the path
    (`model.head` → group `model/head`). When it doesn't — a group whose files
    carry `# @package model.image_input.backbone`, or a defaults-list mount — declare
    the override key on the compose spec:

    ```python
    ComposeSpec(packaged="yourproject.config_defaults",
                group_paths={"model.image_input.backbone": "backbone"})
    ```

    Then `model.image_input.backbone: [timm/convnext_tiny, torchvision/resnet50]`
    selects `backbone=<option>` per child, and a caller's own `backbone=…` or
    `~backbone` override is refused as contesting the axis.

`covariant_axes`
:   A label to options (at least two non-empty mappings with identical key sets) that
    each assign several paths at once. Two parameters that must move together
    describe a diagonal, and the diagonal of a grid is a different object than the
    grid — as separate axes, the example above would be four combinations, two
    unasked-for and one that runs out of memory.

Axes can also be declared entirely on the command line, with no addition prefix:

```bash
yourproject train sweep.axes.training.epochs=[10,20]
```

## Switch a sweep off

A block is a sweep only while it is **active**: `enabled` (default `true`) and at
least one axis. Set `sweep.enabled=false` to run a sweep file once, from its base
values, without deleting the block:

```bash
yourproject train -c lr.sweep.yaml sweep.enabled=false
```

Honbu warns once, naming each swept path and the base value used. The disabled
block is dropped before validation, so the run's `resolved.yaml` carries no sweep
(only the project's empty default block, exactly as a prepared child does); its
`composed.yaml` keeps what you wrote. The axes stay
in the block, so `sweep.enabled=true` turns it back on. A gate alone is never a
sweep, which is why a project can set a default gate in its base configuration.

An active block reaching an ordinary `resolve` is refused: one command, one target.
Preparation, preview and inspection pass `allow_sweep_block=True` to resolve the
base while the block is present; ordinary producing commands should not.

## Choose the gate

The **gate** is the configuration path whose value distinguishes children, and it must
appear in the child output template. Honbu checks three things before writing
anything:

- that the gate (and the resolved child target directory) is **stable** — it resolves
  the same under two different invocations differing in clock and entropy, so a value
  minted per invocation is refused;
- that it **distinguishes** every pair of children, naming the colliding children and
  the axes whose values differ between them when it does not;
- that child run directories, enabled output leaves, and declared step scopes are
  disjoint across children. A shared directory, nested directories, and symlinks
  into another child’s outputs are refused. Disjoint external child outputs are
  supported. The check includes saved outputs of existing and retired children.

`runtime.config_id` is the usual answer: a name for the configuration digest, so it
differs exactly when the children differ.

**The ordinary output template will not do.** A template naming `{runtime.run_id}` is
fresh per invocation, so preparation would put children somewhere new every time and
the sweep could be neither resumed nor grown.

## Plan, confirm, prepare, run

The usual flow has four stages, and a project typically drives all of them from its
ordinary producing command — `yourproject train` on a configuration with an active
sweep. Honbu provides the stages; the prompt and the flag spellings are yours.

1. **Plan.** `preview_sweep(...)` takes `prepare_sweep`'s arguments and runs every
   check preparation runs — axis paths, well-formedness, shadowed groups, contested
   overrides, the gate, distinct child directories, validator skips — and writes
   nothing. Each child is reported `new`, `existing` (with its state), `retired`, or
   `skipped` (with the reason). `render_sweep_plan(preview)` prints it.
2. **Confirm.** `honbu.cli.confirm("Run 12 children?", yes=args.yes)`, refusing
   rather than hanging when stdin is not a terminal and `--yes` was not passed.
3. **Prepare.** `prepare_sweep(...)` writes exactly what the preview reported.
4. **Run.** `execute_sweep(...)` runs the outstanding children one at a time.

Stopping after stage 1 or 3 is a natural pair of project flags (for example
`--plan` and `--init`). Running the same command again later resumes from the
prepared directories.

```python
from honbu.cli import confirm
from honbu.sweeps import (
    execute_sweep, prepare_sweep, preview_sweep, render_sweep_plan, subprocess_runner,
)

preview = preview_sweep(composed, sweep_target=SWEEP_TARGET, project=PROJECT,
                        command=TRAIN, overrides=overrides)
print(render_sweep_plan(preview))
if plan_only or not confirm(f"Prepare {len(preview.children)} children?", yes=yes):
    return
preparation = prepare_sweep(composed, sweep_target=SWEEP_TARGET, project=PROJECT,
                            command=TRAIN, overrides=overrides,
                            argv_prefix=["yourproject", "train"])
if init_only:
    return
execute_sweep(preparation.sweep_dir, subprocess_runner(["yourproject", "train"]))
```

`subprocess_runner` runs each child as a fresh process
(`yourproject train --resolved <child> --resume`), so memory a child holds — a GPU's,
a worker pool's — is released before the next starts. A non-zero exit raises, so
the sweep's `on_error` applies; an interrupt terminates the child and propagates.

With `argv_prefix`, preparation also writes `commands.txt` in the sweep directory:
one shell-quoted resume command per child not yet complete. Run them by hand, or
hand the file to a scheduler array. Every line is a resume, so a stale file is still
safe; preparing again rewrites it.

`is_sweep_dir(path)` tells a sweep directory from a run directory, so
`--resolved <dir>` can continue a sweep as naturally as it replays a run.

Each prepared child records `sweep_id` **and** `sweep_hash` in its own
`config/sweep.json` (and in its `sweep:member` manifest event), so a child running in
its own process can stamp full sweep provenance on what it writes without reading the
parent sweep's index — which may have grown since the child was prepared.

The execution policy is recorded in `config/index.json` from the *validated* block,
so a project that subclasses `SweepExecution` to default `on_error` to `continue`
gets that default when `execute_sweep` is called without `on_error`.

## Prepare, then execute (lower level)

Pass `project=PROJECT` (or `compose_spec=CONFIG` plus `root_type` and `hashes`) so
group axes compose automatically with your non-sweep overrides and `extra_dirs`
forwarded, and either pass an explicit `sweep_dir` or let `sweep_target` resolve a
`SweepOutputBlock`:

```python
from honbu.flow import TargetSpec
from honbu.sweeps import prepare_sweep, execute_sweep, child_argv

preparation = prepare_sweep(
    composed,
    sweep_target=TargetSpec(
        template="sweep.outputs.dir_template",
        resolved="sweep.outputs.dir",
        root="output_root",
    ),
    # or explicit: sweep_dir=sweep_dir,
    project=PROJECT,
    command=TRAIN,
    overrides=overrides,
)

result = execute_sweep(
    preparation.sweep_dir,
    lambda child: run_train_cli(child_argv(child)),
    # on_error omitted: the block's sweep.execution.on_error applies;
    # an explicit "stop" / "continue" wins. KeyboardInterrupt always propagates.
)
```

Preparation expands the matrix, resolves every child, skips combinations rejected by
cross-field `@model_validator` rules (recording them in `preparation.skipped` and
`config/index.json`, while still refusing field-level typos and zero-valid sweeps),
checks the gate across all valid children, and only then writes each child's run
directory in the `initialized` state.

Execution then runs every outstanding child one at a time (or a validated subset via `only=`, which
accepts child indices or gate values). `child_argv(child)` builds the uniform
invocation for every child — `["--resolved", "<child>", "--resume"]` by default, with
customizable `resolved_flag` and `resume_flag` if your CLI spells them differently.

## Resume, and grow

The driver holds no state. Each child's own manifest says whether it completed, so
re-invoking skips what is done and resumes what was interrupted — after a crash, a
reboot, or a deliberate "stop, I need the GPU".

A sweep is identified by its **directory**, never by its definition. Add a value to an
axis and prepare again: only the child you gained is written, everything existing
stays where it is, and the sweep keeps its identity. Remove a value and nothing is
deleted — the child is retained, marked outside the current definition (`retired` /
`retired_missing` in `SweepStatus`), so results that exist stay reachable.

Each child resolves under its own template context (the invocation's seed
extended by its index), so per-invocation identities such as
`runtime.run_id = "{:coolname}"` differ between children; an existing child keeps
the identities its manifest records. A child's target that already holds a run
which is not this sweep's child — a hand run, another sweep's child — is refused
at preview rather than adopted. Reuse also requires the same behavioral
configuration. For example, with an epoch-count gate, changing the learning
rate can leave the gate and directory unchanged. Preview and preparation
both refuse that collision. They use the project's configured configuration
hash, or Honbu's behavioral projection when the command supplies no such hash.
Older children without either digest can be checked against their saved
configuration. If a file reference could have pointed to local weights, its
original bytes cannot be verified from the saved name alone. Use a new sweep
directory in that case.

## Aggregating results

Use `honbu.compare.compare_sweep` to gate child compatibility and rank children over
their recorded `best.metrics` (pass `refresh=False` from read-only inspection
commands: it scans the children without rewriting the sweep's `manifest.json`), or read each child's manifest directly if your project
computes a custom multi-epoch summary. See [Compare configurations and runs](compare.md)
and [Record an objective](objective.md).
