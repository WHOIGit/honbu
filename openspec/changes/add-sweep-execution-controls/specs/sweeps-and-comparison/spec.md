## MODIFIED Requirements

### Requirement: A gate alone declares no sweep
A sweep SHALL be recognized by its axes and its enable switch, not by the presence
of the block. A block SHALL be active only when it is enabled and declares axes or
covariant axes. A block carrying a gate and no axes SHALL be inert, and an ordinary
command SHALL run normally in its presence.

Projects set a default gate in the base configuration so that a sweep declared
entirely in overrides inherits one; if a gate alone counted as a sweep, that
default would refuse every ordinary run.

The typed check on the block and the structural check on a composed mapping SHALL
agree, reading an absent enable switch as enabled, so that composition and
validation never disagree about whether a configuration is a sweep.

#### Scenario: Gate without axes
- **WHEN** a configuration carries a sweep block whose axes are empty
- **THEN** an ordinary command runs normally and the block is ignored

#### Scenario: Absent switch means enabled
- **WHEN** a sweep block declares axes and no `enabled` key
- **THEN** both the typed and the structural check report it active

### Requirement: Sequential sweep execution policies
The sweep block SHALL carry an `execution` sub-block whose `on_error` is
`"stop"` or `"continue"`, defaulting to `"stop"`; projects MAY change the default
by extending the block. `execute_sweep` SHALL accept `on_error` as an optional
argument: when omitted it SHALL use the policy recorded in the sweep's persisted
definition, and an explicit argument SHALL win. Under `"continue"`, per-child
exceptions SHALL be recorded in `ExecutionResult.failed` while `KeyboardInterrupt`
and `SystemExit` always propagate. `execute_sweep(..., only=...)` SHALL accept child
indices or gate values and SHALL refuse unknown selectors rather than silently
running zero children.

Children SHALL run one at a time. No concurrency setting SHALL exist until parallel
execution is implemented.

#### Scenario: Policy declared with the sweep
- **WHEN** a sweep is prepared with `sweep.execution.on_error=continue` and executed
  without an explicit `on_error`
- **THEN** remaining children still run after one raises, and the failure is
  recorded in `ExecutionResult.failed`

#### Scenario: Explicit argument wins
- **WHEN** the persisted policy is `continue` and `execute_sweep` is called with
  `on_error="stop"`
- **THEN** execution stops at the first failing child

#### Scenario: Continue past a single child failure
- **WHEN** `execute_sweep(..., on_error="continue")` runs and one child raises an
  exception
- **THEN** remaining outstanding children still run, the failure is recorded in
  `ExecutionResult.failed`, and the progress cache is refreshed

#### Scenario: Interrupt always stops execution
- **WHEN** `KeyboardInterrupt` occurs during `execute_sweep(..., on_error="continue")`
- **THEN** the loop stops immediately, refreshes the progress cache, and
  propagates the interrupt

#### Scenario: Unknown selector in only is refused
- **WHEN** `execute_sweep` is given an index or gate value not present among
  active children
- **THEN** it refuses naming the unknown selector

### Requirement: Built-in group-axis composition
`plan_sweep` and `prepare_sweep` SHALL accept optional `compose_spec` and
`extra_dirs` to build per-child and group-shadow composition automatically —
forwarding non-sweep overrides and translating group axis paths to Hydra group
override keys. A path declared in `ComposeSpec.group_paths` SHALL use its declared
override key (`model.image_input.backbone` → `backbone=<option>` and `~backbone`);
an undeclared nested dotted path SHALL use slash syntax (`a.b` → `a/b` and
`~a/b`). `honbu.sweeps` SHALL also export `sweep_composers` and preserve explicit
`compose_child` / `compose_without` callbacks as escape hatches.

#### Scenario: Group axis forwards non-sweep overrides and extra dirs
- **WHEN** `prepare_sweep` runs with `compose_spec`, `extra_dirs`, non-sweep
  overrides, and a group axis
- **THEN** every child composes with its selected group option plus all non-sweep
  overrides and `extra_dirs`, and the group-shadow check runs automatically

#### Scenario: Nested group path translates to slash syntax
- **WHEN** a group axis targets a nested model path such as `model.head` that
  `group_paths` does not declare
- **THEN** group selection and shadow checking pass `model/head=<option>` and
  `~model/head` to Hydra

#### Scenario: Declared group path uses its override key
- **WHEN** `group_paths` maps `model.image_input.backbone` to `backbone` and a
  sweep declares `model.image_input.backbone: [timm/convnext_tiny,
  torchvision/efficientnet_b0]`
- **THEN** children compose with `backbone=timm/convnext_tiny` and
  `backbone=torchvision/efficientnet_b0`, each child's recorded axis value is the
  option name, and the shadow check composes with `~backbone`

#### Scenario: Unknown option of a declared group
- **WHEN** a declared group axis lists an option with no matching file
- **THEN** preview refuses before writing, naming the axis and the option

#### Scenario: Custom callback escape hatch
- **WHEN** a caller composes from an external file or custom loader and passes
  explicit `compose_child` / `compose_without` callbacks
- **THEN** `plan_sweep` and `prepare_sweep` use those callbacks directly

### Requirement: An override may not contest a swept path
An override addressing a path the sweep block sweeps SHALL be refused, directing
the caller to express it as an axis. Such an override is otherwise a no-op — the
axis assigns that path per child regardless — so accepting it would silently
discard what the caller asked for.

An override addressing a path *below* a swept one SHALL be refused on the same
grounds. For a group axis this is the substantive case rather than an edge one:
because a group is merged rather than substituted, such an override survives every
selection and reaches all children, which is the command-line form of the shadowed
group above.

A group selection or deletion override (`key=option`, `~key`) whose key is the
Hydra override key of a swept group axis — including a key declared in
`ComposeSpec.group_paths` — SHALL be treated as addressing that axis's path and
refused the same way, because every child would otherwise receive two selections
for the same group.

An override addressing any other path SHALL compose normally and join the base
configuration for every child, which is how a sweep is re-run against a different
input or output location.

Overrides addressing the sweep block itself SHALL redefine the sweep.

#### Scenario: Override contests an axis
- **WHEN** an override assigns a path that the sweep block declares as an axis
- **THEN** it is refused, naming the path and the axis form to use instead

#### Scenario: Override below a swept group
- **WHEN** an override assigns a path below one a group axis sweeps
- **THEN** it is refused, because merging would carry it into every child

#### Scenario: Group-name override contests a declared group axis
- **WHEN** `group_paths` maps `model.image_input.backbone` to `backbone`, the
  sweep declares an axis on `model.image_input.backbone`, and the caller also
  passes `backbone=timm/convnext_tiny` or `~backbone`
- **THEN** it is refused, naming `model.image_input.backbone` and the axis form

#### Scenario: Override outside the swept set
- **WHEN** an override assigns a path no axis claims
- **THEN** it applies to every child

#### Scenario: Override redefines the sweep
- **WHEN** an override addresses the sweep block
- **THEN** it changes the sweep definition rather than being refused

## ADDED Requirements

### Requirement: A sweep can be switched off
The sweep block SHALL carry `enabled: bool = True`. A disabled block SHALL keep its
axes — it is directive, so nothing it holds reaches a digest, and keeping them lets
the sweep be re-enabled by a single override.

A producing command given a disabled sweep that still declares axes SHALL run once
from the base configuration's values. It SHALL emit one warning naming each swept
path (every path a covariant axis claims) and the base value used. The resolved
configuration SHALL carry no sweep block; the composed configuration SHALL keep it.

Resolution's `allow_sweep_block` switch SHALL remain available to preparation,
preview, and inspection, which must resolve a base configuration while an active
block is present, and SHALL be documented as not for ordinary producing commands.

#### Scenario: Disabled sweep runs base values
- **WHEN** a configuration declaring axes on `optimizer.lr` is run by a producing
  command with `sweep.enabled=false`
- **THEN** one run is produced from the base `optimizer.lr`, and one warning names
  `optimizer.lr` and its base value

#### Scenario: Disabled sweep leaves the resolved configuration clean
- **WHEN** a run is produced from a configuration with a disabled sweep block
- **THEN** its resolved configuration has no sweep block and its composed
  configuration keeps it

#### Scenario: Re-enabling by override
- **WHEN** an authored file sets `sweep.enabled: false` and is invoked with the
  override `sweep.enabled=true`
- **THEN** the sweep is active and its axes are those authored

### Requirement: Preview runs every preparation check and writes nothing
The framework SHALL provide `preview_sweep`, accepting the same inputs as
`prepare_sweep`, which expands the matrix, resolves every child, and runs every
check preparation runs — axis paths, well-formedness, group shadowing, contested
overrides, gate stability and distinction, distinct child directories, and
cross-field validator skips — raising the same refusals, and writes nothing.

It SHALL return a preview naming the sweep directory, sweep identity, axes,
warnings, and for each child its index, realized axis values, gate value, run
directory, and disposition: `new`, `existing` (with its manifest state), `retired`,
or `skipped` (with the validator's reason).

For identical inputs, preparation SHALL write exactly the children the preview
reported as new and leave the rest as reported.

The framework SHALL provide `render_sweep_plan`, rendering a preview as plain text
headed by its child counts per disposition.

#### Scenario: Nothing is written
- **WHEN** a sweep is previewed
- **THEN** no file or directory is created or modified

#### Scenario: Same refusals as preparation
- **WHEN** a sweep whose gate does not distinguish two children is previewed
- **THEN** preview refuses with the same message preparation would

#### Scenario: Preview of a partly run sweep
- **WHEN** a sweep with three completed children gains an axis value and is
  previewed
- **THEN** the three report `existing` with state `completed` and the gained child
  reports `new`

#### Scenario: Preparation matches the preview
- **WHEN** a sweep is previewed and then prepared with identical inputs
- **THEN** preparation creates exactly the children reported `new`

### Requirement: Prepared sweeps list their commands
`prepare_sweep` SHALL accept an optional argument-vector prefix and the same flag
spellings `child_argv` accepts. When a prefix is given, preparation SHALL write
`commands.txt` in the sweep directory: one shell-quoted command per active child
that is not complete, in index order, each the prefix followed by that child's
uniform invocation. Re-preparing SHALL rewrite it. Without a prefix, no file SHALL
be written.

#### Scenario: Commands for a prepared sweep
- **WHEN** a sweep of four children is prepared with prefix `["dojo", "train"]`
- **THEN** `commands.txt` holds four lines of the form
  `dojo train --resolved <child_run_dir> --resume`

#### Scenario: Paths needing quoting
- **WHEN** a child run directory contains a space
- **THEN** its line quotes the path so the shell reads it as one argument

#### Scenario: Completed children are omitted
- **WHEN** a sweep with two completed children is prepared again
- **THEN** `commands.txt` lists only the children not complete

### Requirement: Children can run in their own processes
The framework SHALL provide `subprocess_runner`, which builds a runner callback that
executes each child as a fresh process from an argument-vector prefix followed by
the child's uniform invocation, with parameterized flag spellings, an optional
environment and working directory, and inherited standard output and error.

A non-zero exit SHALL raise, so the sweep's error policy applies. An interrupt SHALL
terminate the child process and propagate.

#### Scenario: Failing child under continue
- **WHEN** a child process exits non-zero under `on_error="continue"`
- **THEN** it is recorded as failed and the next child starts in a new process

#### Scenario: Interrupt during a child
- **WHEN** the driver is interrupted while a child process runs
- **THEN** the child process is terminated and the interrupt propagates

### Requirement: A sweep directory is recognizable
The framework SHALL provide `is_sweep_dir`, true exactly when a directory holds a
prepared sweep's index, so a project can route a directory given as a replay source
to sweep execution rather than single-run replay.

#### Scenario: Sweep versus run directory
- **WHEN** `is_sweep_dir` is given a prepared sweep directory and a run directory
- **THEN** it returns true for the sweep and false for the run

### Requirement: Prepared children carry sweep hash provenance
`prepare_sweep` SHALL write `sweep_hash` alongside `sweep_id` into each newly
initialized child's `config/sweep.json` and `sweep:member` manifest event so child
processes can record full sweep provenance without consulting the parent sweep index.

#### Scenario: Child bundle carries sweep_hash
- **WHEN** `prepare_sweep` initializes a child
- **THEN** `<child>/config/sweep.json` and the child's `sweep:member` event both
  record the preparation's `sweep_hash` alongside `sweep_id`

### Requirement: Read-only sweep comparison
`compare_sweep` SHALL accept `refresh: bool = True`. When `refresh=False`, it SHALL
read child states via `scan_sweep` without writing or modifying `<sweep_dir>/manifest.json`.

#### Scenario: Read-only comparison writes nothing
- **WHEN** `compare_sweep(sweep_dir, refresh=False)` runs on a sweep directory without
  a progress cache
- **THEN** ranking succeeds and `<sweep_dir>/manifest.json` is not created

### Requirement: Projects declare group override keys for config paths
`ComposeSpec` SHALL accept an optional `group_paths` mapping from a dotted
configuration path to the Hydra group override key that fills it (for example
`{"model.image_input.backbone": "backbone"}`, or a mounted key such as
`"backbone@model.aux.backbone"`). It SHALL default to empty, leaving existing
behaviour unchanged. `ProjectSpec` SHALL validate at construction that every key
names a block-typed field of the root schema, refusing an unknown or non-block
path. Honbu SHALL NOT infer these keys from Hydra internals or file headers.

#### Scenario: Declaration validated at import
- **WHEN** a project declares `group_paths={"model.imgae_input.backbone": "backbone"}`
- **THEN** constructing the `ProjectSpec` fails, naming the unknown path

#### Scenario: Undeclared projects unchanged
- **WHEN** a project declares no `group_paths`
- **THEN** group axes translate with slash syntax exactly as before
