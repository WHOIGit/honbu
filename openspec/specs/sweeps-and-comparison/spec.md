# sweeps-and-comparison Specification

## Purpose

Defines config-driven parameter sweeps (ordinary, group, and covariant axes, child-distinguishing gates, extensible sweep directories with `SweepOutputBlock`, manifest-derived stoppable sequential execution) and manifest-backed N-way run comparison, version-aware hash reconciliation, objective ranking, and reusable run compatibility gating.

## Requirements

### Requirement: The sweep block is the single sweep definition
Sweep axes SHALL be declared in one top-level sweep block and nowhere else. A
field SHALL NOT carry its own sweep declaration, because a strict schema cannot
hold one: a field typed as an integer cannot also hold a list of integers without
being retyped as a union, which would admit a sweep specification into validation
and into every digest, and on a genuinely list-valued field the two readings are
indistinguishable.

The block SHALL be settable both in authored configuration and by ordinary
overrides, requiring no new grammar and no dedicated option — the axis container
SHALL be an open mapping in the root schema so that an override addressing a path
inside it needs no addition prefix.

The compositor composes in struct mode, where assigning a key that does not
already exist is an error. Since every key under the axis container is open by
construction, the framework SHALL supply the addition prefix itself rather than
require it: otherwise the prefix would depend on whether some previous sweep
happened to use that key, which is a fact about the authored file and not about
what the caller meant. The supplied form SHALL also replace, so redeclaring an
axis behaves like any other override instead of failing as a duplicate. An
explicitly prefixed token SHALL be left as written.

#### Scenario: Axes authored in configuration
- **WHEN** a configuration carries a sweep block with axes
- **THEN** preparation expands them

#### Scenario: Axes supplied as overrides
- **WHEN** axes are supplied as overrides addressing paths inside the axis
  container
- **THEN** they are expanded identically to authored axes, with no addition prefix
  required

#### Scenario: An axis is redeclared
- **WHEN** an override declares an axis the base configuration already sets
- **THEN** it replaces that axis rather than failing as a duplicate key

#### Scenario: A field-level sweep declaration is refused
- **WHEN** a configuration supplies a list where the schema declares a scalar
- **THEN** it fails strict validation, because sweeps are not expressed on the field

### Requirement: Axis normalization is recorded, not inferred
Axis keys SHALL normalize to flat dotted target paths before validation, whether
authored as flat dotted paths or arriving nested from overrides.
Each child SHALL record its own realized axis values in its configuration
directory, so the desugared form is legible without re-deriving it.

#### Scenario: Nested override normalizes to a target path
- **WHEN** an override addresses a nested path inside the axis container
- **THEN** it normalizes to the same target path as the equivalent flat dotted key

#### Scenario: Realized values are recorded per child
- **WHEN** a child is prepared
- **THEN** its configuration directory records the axis values that produced it

### Requirement: The sweep block declares a gate, axes, and covariant axes
A sweep block SHALL carry three things: a **gate** naming the configuration path
that distinguishes children, an **axes** mapping of target path to values, and an
optional **covariant_axes** mapping of label to options, where each option assigns
several paths at once.

Every axis SHALL contribute exactly one dimension to the cartesian product,
including a covariant axis, whose length is its number of options. Children SHALL
be the product of every dimension.

A covariant axis SHALL be a distinct construct rather than an option on an ordinary
axis, because a product cannot express co-variance: two parameters that must move
together yield a diagonal, and asking for the diagonal of a grid is a different
operation. Ordinary axes and covariant axes SHALL compose freely.

#### Scenario: Cartesian product
- **WHEN** a sweep declares axes of length two and three
- **THEN** six children are prepared

#### Scenario: Covariant axis
- **WHEN** a sweep declares a covariant axis of two options
- **THEN** two children are prepared, not one per assigned path

#### Scenario: Covariant axis inside a product
- **WHEN** a covariant axis of two options is combined with an axis of length three
- **THEN** six children are prepared, and every child's covarying paths come from
  one option

### Requirement: Group axes and covariant axes reach different places
An axis whose values name configuration-group options SHALL select whole group
files, applied during composition. A covariant axis SHALL assign dotted paths
directly, applied after composition.

Which of the two an axis is SHALL follow from the schema rather than from a
separate declaration: an axis whose path names a block-typed field and whose
values are names SHALL be read as a group axis, because assigning a name to a
block-typed field could not validate — that is the same refusal arriving later and
per child. Every other axis SHALL be a path axis, including one whose values are
whole sub-trees, which assigns rather than selects.

A consequence SHALL be documented: a group whose package path names no field of
the root schema — a group promoted to the root by a global package header — cannot
be recognized this way, and its axis SHALL be refused by path validation rather
than guessed at. Inferring a group axis from a path the schema does not know would
reinterpret a misspelled path as a group selection, which is exactly the mistake
axis-path validation exists to catch.

The two SHALL NOT be treated as interchangeable, because a group file's package
path is static: it cannot target a location whose key the configuration chose, such
as a field inside a mapping keyed by a name. Any path below such a container is
therefore reachable only by an ordinary or covariant axis, and the framework SHALL
document this rather than leaving it to be discovered.

A configuration-group axis SHALL require that the base configuration does not also
supply values at the group's package path. A group is merged rather than
substituted, so a base that defines the same location yields the union of both and
an ablation silently fails to ablate.

This check SHALL be made by composing with the group dropped from the defaults
list, because after composition the package path holds the merged product and
carries no record of where each key came from. What remains at the package path
with the group dropped is exactly what the base supplies. Comparing the composed
options against one another would not do: a key every option happens to set
identically is indistinguishable from one the base set.

#### Scenario: Group axis selects whole files
- **WHEN** an axis's values name options of a configuration group
- **THEN** each child composes with that option selected

#### Scenario: An axis assigning whole sub-trees is not a group axis
- **WHEN** an axis over a block-typed field lists mappings rather than names
- **THEN** it assigns those sub-trees after composition rather than selecting files

#### Scenario: Group axis cannot reach inside a container
- **WHEN** a bundle of settings must be applied at a configuration-chosen key
- **THEN** it is expressed as a covariant axis, because no group file can name that
  package path

#### Scenario: Base configuration shadows a swept group
- **WHEN** the base configuration supplies values at a swept group's package path
- **THEN** preparation refuses, naming the path, because merging would give every
  child the union rather than the selected option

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

### Requirement: Axis paths are validated against the schema and the configuration
Every axis and covariant-axis path SHALL be validated at preparation, before any
child is resolved, by two checks that catch different mistakes.

The **schema** check SHALL confirm the path names a real field, traversing a
mapping wherever the following segment is a concrete key, so that a path below a
configuration-keyed container is validatable at all. A container step SHALL be
traversable wherever it occurs, not only at the first one.

The **data** check SHALL confirm every concrete container key on the path is
present in the composed configuration. This is not redundant: a mapping's schema
admits any key, so a misspelled container key passes the schema check and would
otherwise fabricate a new entry — failing later, per child, as an invalid
combination, which is the wrong error at the wrong time.

A path failing either check SHALL be refused, naming the path and which check
failed. It SHALL NOT be recorded as a skipped combination; skipping is for
combinations a project validator rejects, and a bad path would skip every child
while reporting a sweep that merely found nothing.

#### Scenario: Misspelled leaf
- **WHEN** an axis path names a field the schema does not declare
- **THEN** preparation refuses, naming the path

#### Scenario: Misspelled container key
- **WHEN** an axis path names a container key absent from the composed
  configuration
- **THEN** preparation refuses, rather than creating an entry under that key

#### Scenario: Path below a container is valid
- **WHEN** an axis path descends through a concrete mapping key into a nested block
- **THEN** it validates, and the axis expands

#### Scenario: A bad path is not a skipped combination
- **WHEN** an axis path is invalid
- **THEN** preparation refuses outright rather than preparing zero children

### Requirement: The sweep block is well-formed before it is expanded
At preparation, every option of a covariant axis SHALL assign the same non-empty
set of paths, no path SHALL be claimed twice across the block, a covariant axis
SHALL declare at least two options, and an ordinary axis SHALL declare at least
one value (refusing empty lists and empty nested mappings while allowing
single-value ordinary axes for CLI pinning).

#### Scenario: Ragged covariant options
- **WHEN** one option of a covariant axis omits a path its siblings assign
- **THEN** preparation refuses, naming the path and the option

#### Scenario: Path claimed twice
- **WHEN** a path appears in an axis and also in a covariant axis
- **THEN** preparation refuses, naming the path and both claimants

#### Scenario: Single-option covariant axis
- **WHEN** a covariant axis declares one option
- **THEN** preparation refuses, directing the value to the base configuration

#### Scenario: Empty ordinary axis or empty covariant option
- **WHEN** an ordinary axis lists `[]`, an empty nested mapping, or a covariant
  option assigns `{}`
- **THEN** preparation refuses cleanly before expansion rather than producing zero
  children

#### Scenario: Single-value ordinary axis allowed
- **WHEN** an ordinary axis lists a single value such as `sweep.axes.epochs=[10]`
- **THEN** preparation accepts it as a length-1 dimension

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

### Requirement: An axis overrides the composed value, and says so
An axis SHALL win over a value the composed configuration already sets at that
path, for every child, and preparation SHALL warn once per such axis — naming the
axis and the value it displaces.

There SHALL be no policy governing this. A stricter alternative, refusing until the
base configuration stops setting the path, was considered and rejected: it is
incompatible with configuration-group axes, whose package path is *always* set by
the base defaults list; the mistake it chiefly guarded against — a misspelled path
— is caught precisely by axis-path validation; and its remedy pressures an author
to delete a default that is meaningful when the configuration is run alone.

The warning SHALL be emitted once per axis rather than once per child, so a large
sweep does not bury it.

#### Scenario: Axis displaces a base value
- **WHEN** an axis assigns a path the composed configuration sets
- **THEN** every child takes the axis value, and one warning names the displaced one

#### Scenario: Warning does not scale with the sweep
- **WHEN** a sweep of many children displaces one base value
- **THEN** the warning is emitted once

### Requirement: A sweep declares the value that distinguishes its children
A sweep SHALL declare the configuration path whose value identifies a child, and
preparation SHALL refuse when two children share that value. The gate SHALL be
checked across all children before any child directory is written, so a collision
is reported at setup rather than discovered when a later child overwrites an
earlier one.

The declared value SHALL depend only on the configuration and not on the
invocation, and the framework SHALL verify this rather than trust it: a value that
is freshly generated per invocation can never collide and so gates nothing, while
appearing to pass. Verification SHALL be by resolving one configuration under two
invocation contexts and requiring the value to be stable.

The declared value SHALL appear in the child output template, and a swept command
SHALL name its children by template rather than by a literal directory, which would
put every child in one place.

The template rule is not sufficient on its own, and the resolved child output
directories SHALL therefore also be required distinct. The rule can ask whether the
gate's *path* is read; it cannot ask what the reading renders to, and a template
function may be lossy — a slug maps `reef v3` and `reef-v3` to one segment, so two
children hold distinct gate values, satisfy the rule, and still land in one
directory.

The two checks SHALL therefore be separate and both made: distinct gate values are
the claim that these are different experiments, distinct directories the guarantee
that neither will overwrite the other. The template rule is what usually makes the
second follow from the first; the directory check is what happens when it does not.

A refusal SHALL name the colliding children and the axes that failed to
distinguish them, and SHALL direct the caller either to widen what the gate reads
so it covers those axes or to choose a gate path that varies across every
colliding axis.

#### Scenario: Colliding identifiers
- **WHEN** two expanded children resolve to the same declared identifier
- **THEN** preparation refuses before writing anything, naming both children

#### Scenario: Invocation-derived identifier
- **WHEN** the declared identifier is freshly generated per invocation
- **THEN** preparation refuses, because such a value cannot detect a collision

#### Scenario: Identifier absent from the output template
- **WHEN** the declared identifier does not appear in the child output template
- **THEN** preparation refuses, because distinct children could share a directory

#### Scenario: Swept command naming a literal directory
- **WHEN** a swept command's output block pins a directory instead of a template
- **THEN** preparation refuses, because every child would resolve to one place

#### Scenario: A lossy template function collapses distinct children
- **WHEN** two children hold distinct gate values that the output template renders
  to one directory
- **THEN** preparation refuses, naming the directory and the children claiming it,
  even though the gate itself passed every check

#### Scenario: Shared or nested writable directories
- **WHEN** one child would write into another child's run, enabled output leaf,
  or declared step scope, including one retained in an earlier configuration
- **THEN** preview and preparation refuse before writing child or sweep artifacts
- **AND** disjoint external output paths remain valid

#### Scenario: Identifier reached through a template
- **WHEN** the declared identifier is a template-valued field
- **THEN** it is checked after rendering, against the value that will be used

#### Scenario: Unstable child output template
- **WHEN** the declared gate is stable but the child output template also
  references a fresh per-invocation token (such as `{runtime.run_id}` or
  `{:timestamp}`)
- **THEN** stability checking refuses before writing because re-preparation would
  resolve children to new directories and orphan completed runs

### Requirement: The sweep block is declared by projects that sweep, and marked
The sweep block SHALL NOT be a requirable block. Sweeping is not universal, and
requiring the field would tax every project that never sweeps with a field it never
uses.

A project that declares no such field and is nevertheless given a sweep block SHALL
be refused with the declaration it is missing, rather than with the strict
schema's own message about extra inputs — which names the rule that was broken
instead of the fix.

The field SHALL carry the directive marker, and the framework SHALL verify this
rather than trust it, because omitting it fails silently: every run succeeds and
only the digests are wrong.

A project SHALL be able to extend the block with fields of its own, and the
framework SHALL read the block through the type the project declared rather than
through its own. The framework SHALL continue to read only the gate and the two
axis containers; a project's added fields are that project's to interpret.

Extension belongs here because the block is the one place a sweep is declared, and
a project's sweep-level concerns — where its sweeps go, what to call this one — are
declarations of the same kind. Validating the raw mapping against the framework's
own type instead would refuse those fields as extra inputs, which makes "the block
is the single sweep definition" true only of the framework's half of it. Reading
through the declared type keeps strictness intact: a misspelled key is still
refused, now against the schema that actually applies.

#### Scenario: Project extends the block
- **WHEN** a root declares a sweep field whose type adds fields to the framework's
- **THEN** those fields survive validation and the framework reads only its own

#### Scenario: Misspelled key in an extended block
- **WHEN** a block carries a key neither the framework nor the project declares
- **THEN** it is refused, because the project's type is strict too

#### Scenario: Project without the block
- **WHEN** a sweep block reaches a root that declares no sweep field
- **THEN** it is refused, naming the declaration to add

#### Scenario: Block declared but unmarked
- **WHEN** the sweep field is declared without the directive marker
- **THEN** it is refused, because the definition would enter the project's digests

#### Scenario: Project that never sweeps
- **WHEN** a project declares no sweep field and is given no sweep block
- **THEN** nothing is required of it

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

### Requirement: A prepared child is indistinguishable from a hand-run configuration
The sweep block SHALL be consumed by preparation and removed from each child's
configuration, so a child's digests are identical to those of the same
configuration invoked directly. Sweep membership SHALL be recorded in the child's
manifest — the sweep identity and the child's coordinate — never in its
configuration.

Otherwise every child's configuration identity would incorporate the whole sweep
definition, and a child could not be compared against a baseline produced by hand.

Stripping the block SHALL NOT be what carries this property. Because the block may
legitimately sit in a base configuration during an ordinary run, a hand-run
configuration carries one where a child does not, so the guarantee depends on the
block being excluded from every digest by its marker. Leaving that to hash include
sets would make it a convention that the first broad include set silently breaks.

#### Scenario: Child digest matches a direct invocation
- **WHEN** a child's configuration is also invoked directly with the same values
- **THEN** both produce the same configuration digest

#### Scenario: Membership recorded outside the configuration
- **WHEN** a child is prepared as part of a sweep
- **THEN** its manifest records the sweep identity and its coordinate, and its
  configuration carries no sweep block

### Requirement: Preparation materializes every child and runs nothing
Preparation SHALL expand the matrix, resolve every child, check the gate, then
write every child's run directory in the initialized state without performing
work. Preparation SHALL be idempotent: re-preparing SHALL leave an existing child
untouched rather than clearing it.

A producing command SHALL refuse an active sweep block, directing the caller to
preparation, so that one command has one target.

A sweep SHALL be extensible in place. Re-preparing a sweep whose definition has
grown SHALL add the children it gained and change nothing else — the same
relationship an augmenting command has to a run, where adding an evaluation extends
the run rather than forking it.

This requires the sweep's identity to come from its **directory** rather than its
definition. A definition-derived identity would make "the definition changed" and
"this is a different sweep" one statement, so adding one axis value would rename
the sweep and, under a child template naming it, relocate every child and orphan
whatever had already run — which is precisely the case re-preparation exists for.

Removing an axis value SHALL NOT delete anything. The child's index entry SHALL be
kept and marked as outside the current definition, because a completed child holds
results, and an index that stopped mentioning it would leave the directory on disk
and unreferenced — the silent omission the index exists to prevent. Restoring the
value SHALL restore the entry rather than prepare a second child.

#### Scenario: Prepared but not run
- **WHEN** a sweep is prepared
- **THEN** every child holds its composed configuration, resolved configuration and
  resolved hashes, and every child's state is initialized

#### Scenario: Re-preparing an existing sweep
- **WHEN** preparation runs again over a sweep whose children exist
- **THEN** existing children are left as they are, including completed ones

#### Scenario: Growing a sweep
- **WHEN** an axis gains a value and the sweep is prepared again
- **THEN** only the child that was gained is prepared, every existing child stays
  where it is, and the sweep keeps its identity

#### Scenario: Shrinking a sweep
- **WHEN** an axis loses a value
- **THEN** its child is retained in the index, marked outside the current
  definition, and its run directory is left untouched

#### Scenario: Restoring a removed value
- **WHEN** a removed axis value is added back
- **THEN** its existing child is adopted rather than a second one prepared

#### Scenario: Training command given a sweep
- **WHEN** a producing command is invoked with an active sweep block
- **THEN** it is refused, directing the caller to prepare the sweep first

### Requirement: Sweep state is derived from the children's manifests
A child's state SHALL be held solely in that child's own manifest, and the sweep's
state SHALL be the aggregate. Nothing but a child SHALL write a child's manifest,
so the two can never disagree.

The sweep's record SHALL hold two zones with different rules. The **index** —
children, coordinates, gate values, realized axis values, run directories — SHALL
hold entries that are immutable once written, and SHALL accumulate: preparing a
grown definition adds entries and rewrites none, the way a run's manifest
accumulates invocations. No child's state SHALL be stored there. The **progress**
zone SHALL be a cache: every value in it SHALL be derivable by rescanning the
children, and it SHALL carry the time it was last refreshed.

The two zones SHALL live in separate files, where a run's state and index
deliberately share one. A run's manifest keeps them together because one writer
owns both and splitting them would let them disagree; here the reverse holds. The
index is written by preparation and is permanent, the progress zone is written by
whatever refreshed last and is disposable, and the children own the truth that
neither of them holds. Putting a disposable cache inside a permanent record invites
the trust the cache must never be given.

The progress zone SHALL never be authoritative. It exists so a human can read a
sweep's state at a glance without invoking a tool, which is worth having; but a
child run by an external scheduler updates its own manifest and nothing else, so
the cache is stale exactly when it is most wanted. Recording the refresh time is
therefore not decoration — without it the file states a count as though it were
current. Any operation reporting sweep state SHALL refresh before reporting.

Execution SHALL be resumable with no driver-side state: a child recorded complete
SHALL be skipped, and a child in any resumable state SHALL be resumed. Stopping
execution at any point and resuming later SHALL lose no completed work and SHALL
repeat none. Deleting the progress zone SHALL NOT change what execution does.

#### Scenario: Interrupted sweep resumes
- **WHEN** execution is stopped partway and started again
- **THEN** completed children are skipped, the interrupted child resumes, and the
  remainder run

#### Scenario: Child interrupted mid-step
- **WHEN** a child is interrupted during a step whose policy is to continue
- **THEN** resuming that child preserves its prior output and its recorded progress

#### Scenario: Scheduler timeout
- **WHEN** a child is killed by a scheduler and left recorded as running
- **THEN** it is treated as resumable and picked up by the next execution pass

#### Scenario: Progress is readable without a tool
- **WHEN** a sweep has been executed in part
- **THEN** its manifest records each child's last-known state and the time that
  record was refreshed

#### Scenario: Cache is rebuilt, never trusted
- **WHEN** the progress zone is deleted or disagrees with the children
- **THEN** rescanning restores it, and no operation's behavior changed

#### Scenario: A pass that does not finish still leaves a current cache
- **WHEN** an execution pass is interrupted or a child raises
- **THEN** the cache is refreshed before the pass returns, so the file describes the
  sweep as it now is rather than as it was when the pass began

#### Scenario: A retired child is not executed
- **WHEN** a sweep with a retired child is executed
- **THEN** the retired child is neither run nor counted, and remains recorded

#### Scenario: Children run outside the driver
- **WHEN** children are run by an external scheduler that updates only their own
  manifests
- **THEN** the sweep's progress zone is stale until refreshed, and its recorded
  refresh time says so

### Requirement: Uniform child invocation
Every prepared child SHALL be executable by identifying its run directory and
requesting resume, regardless of whether it has ever started, across every
resumable state. `execute_sweep` SHALL invoke children through a project-supplied
runner callback, and any `child_argv` helper SHALL parameterize its flag spellings
(defaulting to conventional `--resolved` and `--resume`) rather than assuming
fixed project flags.

#### Scenario: Never-started child
- **WHEN** a child in the initialized state is invoked with resume
- **THEN** it runs from the beginning

#### Scenario: External scheduler runs children
- **WHEN** children are submitted independently by an external job scheduler
- **THEN** each records its own state and the sweep's aggregate state stays correct

#### Scenario: Custom project CLI flags
- **WHEN** a project spells its resume/replay flags differently from the default
  convention
- **THEN** its runner callback or parameterized `child_argv` invokes children
  using the project's own CLI grammar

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

### Requirement: The sweep directory
`honbu.sweeps` SHALL export an opt-in `SweepOutputBlock(OutputBlock)` preset (not
required by `validate_root_contract`); its `dir_template` SHALL be refused if it
references a swept axis path. `prepare_sweep` SHALL accept `sweep_target` (writing
`composed.yaml`, `resolved.yaml`, `index.json` under `config/`) or explicit
`sweep_dir` (writing `composed.yaml` and `index.json`). Reporting SHALL read from
the index and track deleted active children separately from retired ones.

#### Scenario: Opt-in SweepOutputBlock resolves like an OutputBlock
- **WHEN** a project declares a `SweepOutputBlock` (or subclass with `OutputLeaf`
  reporting leaves) and prepares a sweep with `sweep_target`
- **THEN** `sweep_outputs.dir` and its leaves anchor under `output_root`, and
  `config/composed.yaml`, `config/resolved.yaml`, and `config/index.json` are
  persisted

#### Scenario: Sweep output template referencing a swept axis is refused
- **WHEN** `sweep_outputs.dir_template` references a path varied by a sweep axis
- **THEN** preparation refuses before writing anything

#### Scenario: Explicit sweep_dir override
- **WHEN** a caller passes `sweep_dir` directly without a `SweepOutputBlock`
- **THEN** preparation writes `config/composed.yaml` and `config/index.json` into
  that directory

#### Scenario: Missing active child versus deleted retired child
- **WHEN** an active child's run directory is deleted
- **THEN** `status.missing` reports it as missing, whereas deleting an already
  retired child's directory is tracked separately (`status.retired_missing`) and
  does not mark active counts incomplete

#### Scenario: Reporting leaf disabled
- **WHEN** a project disables a reporting `OutputLeaf` (`enabled=false`) on its
  `SweepOutputBlock`
- **THEN** preparation and execution proceed normally and reporting skips that
  leaf

### Requirement: Sweep identity
A sweep SHALL carry two distinct values, and they SHALL NOT be collapsed into one.

The **identity** says which sweep this is. It SHALL come from the sweep's
directory, SHALL be assigned rather than authored, and SHALL be persisted so that
moving the directory does not rename the sweep. It SHALL NOT derive from the
definition, because then it could not survive the definition growing.

The **definition digest** says what the sweep currently describes — the base
configuration and the axes — computed under the same exclusions as any other
digest, so that generated identities and output locations do not enter it. Two
sweeps differing only in output location SHALL share one. It SHALL change when the
definition changes; that is its job.

Children SHALL carry the sweep identity as provenance, so results produced within
a sweep are attributable to it.

#### Scenario: Output location excluded
- **WHEN** two sweeps differ only in where they write
- **THEN** their definition digests are equal

#### Scenario: One definition in two directories
- **WHEN** one definition is prepared in two directories
- **THEN** they are two sweeps with one definition digest

#### Scenario: A sweep directory is moved
- **WHEN** a prepared sweep's directory is moved and prepared again
- **THEN** it keeps the identity it was given

#### Scenario: Axis change alters the digest
- **WHEN** an axis gains a value
- **THEN** the definition digest differs

### Requirement: Execution backends are adapters, not capabilities
Sequential local execution SHALL require no optional dependency. External job
submission and search-driven sweeping packages SHALL remain out of core
dependencies; prepared children SHALL expose uniform invocation arguments
(`child_argv`) and persist their own state and `best.metrics` in `manifest.json`
so external launchers can run them with no driver-side state.

#### Scenario: Local execution needs nothing extra
- **WHEN** a sweep is executed locally and sequentially
- **THEN** no optional dependency is required

#### Scenario: Child record preserves adapter seam
- **WHEN** a prepared child completes via local or external execution
- **THEN** its state and objective live in its own `manifest.json` (`best.metrics`),
  requiring no driver-side state or work-function return value

### Requirement: Parameterized objective for ranking
Ranking and comparison operations SHALL take an objective — a metric key and
direction — as a caller-supplied parameter and read metric values from each run's
recorded `best.metrics`, rather than requiring a framework results block.

#### Scenario: Rank by objective
- **WHEN** a set of completed runs is ranked with a caller-supplied metric key
  and direction
- **THEN** the values in each run's `best.metrics` determine the order

### Requirement: Project-rejected sweep combinations
When an expanded combination fails a project-level cross-field model validator
(`value_error`), `prepare_sweep` SHALL record it in `Preparation.skipped` and
`config/index.json["skipped"]`, emit a warning, and continue preparing valid
siblings (refusing if zero valid combinations remain). Field-level type, literal,
or constraint typos SHALL still be refused outright. Re-preparing after fixing
either the definition or validator SHALL leave existing children untouched.

#### Scenario: Cross-field validator rejection skipped
- **WHEN** an expanded combination fails a project `@model_validator`
- **THEN** it is recorded in `Preparation.skipped` and `index.json["skipped"]`
  with its reason while valid siblings are prepared

#### Scenario: Field-level axis value typo refused
- **WHEN** an axis supplies a mistyped scalar or invalid literal value
- **THEN** preparation refuses outright rather than silently skipping the typo

#### Scenario: Zero valid combinations refused
- **WHEN** every expanded combination is rejected by a cross-field validator
- **THEN** preparation refuses before writing an empty sweep

#### Scenario: Re-preparing after fixing a skipped entry
- **WHEN** the user fixes the offending axis or validator and re-runs
  `prepare_sweep` on the same sweep directory
- **THEN** existing children stay untouched, newly valid children are written as
  `initialized`, and `execute_sweep` runs only outstanding children

### Requirement: N-way run comparison
`compare_runs` SHALL check caller-declared gate hashes across a set of runs,
report N-way configuration differences (sharing `compare_configs`), and rank
comparable runs by a caller-supplied objective reading each run's `best.metrics`.
Incomplete runs or runs missing the objective metric SHALL be reported as unranked
with their state and reason rather than aborting the comparison.

#### Scenario: Not comparable
- **WHEN** two runs differ on a gate hash named by the caller
- **THEN** the engine reports them as not comparable, naming the mismatched gate

#### Scenario: Incomplete run in a compared set
- **WHEN** one run in a sweep or ad-hoc set failed or recorded no `best.metrics`
- **THEN** completed runs are still compared and ranked, and the incomplete run is
  listed as unranked with its state

#### Scenario: No configuration identity declared
- **WHEN** runs carry no configuration digest and no gates are requested
- **THEN** comparison reports configuration differences and ranks on the objective

### Requirement: Version-aware reconciliation
Compatibility and run comparison SHALL gate on per-hash recipe version and
`encoder_version`, never the framework version. On mismatch it SHALL reconcile
encoder bumps by re-hashing stored sources, config identity by diffing stored
resolved configurations, and key-compatible domain sources by comparing stored
source dicts minus `version`. Unreconcilable mismatches SHALL warn and proceed by
default (`on_unreconcilable="warn"`), and SHALL refuse when callers opt in to
strict gating (`on_unreconcilable="refuse"`).

#### Scenario: Minor bump stays comparable
- **WHEN** two runs were produced under framework versions that left every
  relevant hash recipe and encoder version unchanged
- **THEN** they compare with no version warning

#### Scenario: Encoder version bump reconciled from stored source
- **WHEN** two runs differ only in `encoder_version` and carry stored sources
- **THEN** re-hashing the stored sources under the current encoder reconciles them

#### Scenario: Default warn vs opt-in strict refusal
- **WHEN** gating identities have incompatible source shapes or missing sources
- **THEN** `on_unreconcilable="warn"` (default) warns and proceeds, while
  `on_unreconcilable="refuse"` raises a refusal naming the unreconcilable hash

### Requirement: Reusable run compatibility gating
`check_run_compatibility` SHALL verify caller-declared gate hashes across a set of
runs using the version-aware reconciliation model, returning a structured
compatibility report (and refusing under `on_unreconcilable="refuse"` or gate
mismatch when strict enforcement is requested). Projects SHALL own how compatible
runs are combined (such as ensembling, merging, or distillation).

#### Scenario: Strict compatibility gate for ensembling
- **WHEN** a project checks runs before ensembling with strict gating enabled
- **THEN** compatible runs pass and any gate or unreconcilable version mismatch is
  refused naming the offending hash and runs

#### Scenario: Advisory compatibility check
- **WHEN** a project checks runs with default warning behavior
- **THEN** mismatches and unreconcilable versions are reported in the structured
  result with warnings rather than raising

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

### Requirement: Forked sweep children keep their lineage
`prepare_sweep` SHALL accept an optional parent record and SHALL record it as
the `parent` of every child it newly writes, exactly as a single forked run
records its parent. `preview_sweep` SHALL accept the same argument and write
nothing.

#### Scenario: Sweep forked from a prior run
- **WHEN** a sweep is prepared with the parent record of a prior run
- **THEN** every newly written child's manifest names that parent run and
  artifact

### Requirement: Children have their own run identities
Each child of a preparation SHALL resolve under its own template context, so
per-invocation identities differ between children, and the index SHALL record an
existing child's identities as its manifest holds them.

#### Scenario: Distinct run identities
- **WHEN** a sweep of three children is prepared once
- **THEN** the three children's `run_id` values are distinct

#### Scenario: Existing child keeps its identity
- **WHEN** a prepared sweep grows and is prepared again
- **THEN** the index records each existing child's original identities

### Requirement: A sweep adopts only its own children
Planning SHALL refuse, before writing anything, a child target that already holds
a run which is not this sweep's child for that gate value.

An existing child's behavioral configuration SHALL also match the planned
configuration. Both preview and preparation SHALL check the configuration digest
selected by the caller or project. For commands without that digest, they SHALL
compare the full marker-aware behavioral projection.

#### Scenario: Reusing a gate value with changed behavior
- **WHEN** a sweep gated on epoch count is prepared again with a different learning
  rate that changes its behavioral configuration but leaves the child directory unchanged
- **THEN** preview and preparation refuse the conflict before writing any children

#### Scenario: Legacy child with unverified local weights
- **WHEN** a child predates the stored behavioral projection, has no configuration digest,
  and its saved configuration contains a file reference whose original bytes are unknown
- **THEN** reuse is refused because the original file identity cannot be established

#### Scenario: Foreign run at a child's target
- **WHEN** a child's target holds a run without this sweep's `config/sweep.json`
- **THEN** preview and preparation refuse naming the directory, and nothing is written
