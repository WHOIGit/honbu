## Why

Projects routinely declare blocks that can be switched off — early stopping, an
embedding adapter, a learning-rate scheduler, a sweep. Today there are two ways to
write one, and each breaks a different rule:

1. **A plain `enabled: bool` beside the block's other fields.** Toggling works from
   the command line, but the ignored settings still reach every digest: in
   `image-classifier-dojo`, `training.early_stopping` with `enabled: false` and
   `patience: 10` hashes differently from the same block with `patience: 20`, even
   though both train identically.
2. **A discriminated `Disabled | Enabled` union.** Digests stay clean, but
   `x.enabled=false` on an enabled configuration fails strict validation, because the
   disabled variant refuses the enabled variant's keys as extra inputs. The block can
   be off or on, but not *switched*.

Both downstream projects (`image-classifier-dojo`, `sati`) need blocks that toggle
from an override and stay digest-clean, so the rule belongs in Honbu once.

## What Changes

- **`honbu.core.ToggleBlock`** (also exported from `honbu`): a `StrictModel` base
  with `enabled: bool = True` (subclasses may change the default).
- **`honbu.core.Toggle[...]`**: an annotation for a toggle whose enabled form is a
  discriminated union of `ToggleBlock` variants (for example a scheduler with
  `cosine` and `step` variants).
- **Disabled means discarded.** A disabled toggle validates even when it carries
  values for its declared fields (including any variant's), discards them, and
  contributes exactly `{enabled: false}` to every digest and to `resolved.yaml`.
  `composed.yaml` keeps what the author wrote. Keys no variant declares are still
  refused, so typos are caught while disabled.
- **One warning** per disabled block that discarded keys, naming the block path and
  the keys.
- **Adoption is a digest change.** Converting an existing block to `ToggleBlock`
  changes digests of disabled configurations; adopters bump the affected
  `FieldHash` / `SourceHash` versions. Documented, not enforced.

## Capabilities

### New Capabilities

_None._

### Modified Capabilities

- `strict-schema`: toggle blocks join the strict model family.
- `identity-and-hashing`: a disabled toggle block's digest contribution is fixed.

## Impact

- New: `src/honbu/core/toggle.py` (or `core/model.py`), exports in
  `honbu.core.__init__` and `honbu.__init__`.
- `honbu.flow.resolve` collects toggle-discard warnings into
  `Resolution.warnings`.
- No change to existing digests until a project adopts the base.
