## Context

Hashes are computed from the *validated* model (`model_dump(mode="json",
exclude_none=True)` in `honbu.core.hashes`), then pruned by type markers. Markers are
static per field, so "exclude this field only while the block is off" cannot be a
marker. It can be a validation rule: if validation reduces a disabled block to
`{enabled: false}`, nothing else can reach a digest.

## Goals / Non-Goals

**Goals**
- `block.enabled=false` works as an override on any enabled configuration.
- Every disabled form of a block has one digest contribution, `{enabled: false}`.
- Strictness survives: undeclared keys are refused even while disabled.

**Non-Goals**
- Conditional markers or digest-time exclusion rules.
- Changing any existing project's digests; adoption is opt-in.
- Converting `SweepBlock` (see `add-sweep-execution-controls`: the sweep block is
  directive and keeps its axes while disabled, so it mirrors the semantics
  without inheriting the discard).

## Decisions

### 1. Two declaration forms
- **Single shape:** subclass `ToggleBlock`.

  ```python
  class EarlyStopping(ToggleBlock):
      enabled: bool = False
      monitor: str | None = None
      patience: int = 10
  ```
- **Variants:** `Toggle[A | B]`, where `A` and `B` are `ToggleBlock` subclasses with
  a shared discriminator field (e.g. `type: Literal["cosine"]`).

  ```python
  scheduler: Toggle[CosineScheduler | StepScheduler] = Field(default_factory=DisabledToggle)
  ```

  `Toggle[...]` expands to an `Annotated` union with a wrap validator: when the
  input says `enabled: false`, the keys are checked against the union of every
  variant's declared fields and the value validates as `DisabledToggle` (a
  `ToggleBlock` with no other fields); otherwise the discriminated union validates
  normally.

### 2. Discard in a wrap validator, dump through a wrap serializer
`ToggleBlock` runs a `mode="wrap"` model validator (so it can record discards on the
validated instance): when `enabled` is false, it checks
remaining keys against declared fields (refusing undeclared ones), records the
discarded key names in a private attribute, and validates the rest as defaults. A
`@model_serializer(mode="wrap")` dumps a disabled block as `{"enabled": False}` only,
so default values never enter digests or `resolved.yaml` either — two disabled blocks
are equal regardless of defaults, too — and delegates to `handler(self)` when enabled,
so Pydantic `model_dump(..., exclude=..., exclude_none=...)` options (such as
excluding training-only fields like `dropout` from a model hash) remain intact.

### 3. Warnings surface through resolution
`resolve` walks the validated root for disabled toggles with recorded discards and
appends one warning per block: `"<path> is disabled; ignored: patience, monitor"`.
Validation itself stays side-effect free.

### 4. Required fields
A field without a default on a `ToggleBlock` is required only when enabled. The
before-validator fills nothing; the serializer and the disabled path never read it.
Implementation: declare such fields `X | None = None` and enforce presence in a
`mode="after"` validator that runs only when enabled. Documented as the pattern.

### 5. Sweeps over a field inside a disabled toggle
An axis assigning a path inside a disabled block produces children whose validated
configurations are equal. The existing gate check ("distinguishes every pair")
refuses the sweep, naming the axis — no new check needed. Spec'd as a scenario.

## Risks / Trade-offs

- [Adoption changes digests] → documented; projects bump `FieldHash` versions.
- [Author confusion when settings are silently dropped] → the resolution warning.
