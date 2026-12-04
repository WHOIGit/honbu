## 1. ToggleBlock and Toggle[...]

- [x] 1.1 Add `ToggleBlock` (wrap model validator discarding declared keys when
  `enabled` is false and refusing undeclared ones; `mode="wrap"` serializer dumping
  a disabled block as `{"enabled": False}` and delegating to `handler(self)` when
  enabled so `exclude`/`exclude_none` still apply; private record of discarded keys)
- [x] 1.2 Add `DisabledToggle` and the `Toggle[...]` annotation for discriminated
  variant unions, checking disabled inputs against the union of variant fields
- [x] 1.3 Export `ToggleBlock`, `DisabledToggle`, `Toggle` from `honbu.core` and
  `honbu`
- [x] 1.4 Verify: `pytest tests/test_core.py tests/test_markers.py` covering
  override toggling, typo refusal while disabled, variant unions,
  `model_dump(exclude=...)` on an enabled toggle, and the enabled-only
  required-field pattern

## 2. Digests and resolution

- [x] 2.1 Confirm `honbu.core.hashes` digests a disabled block as
  `{enabled: false}` (no change expected beyond the serializer)
- [x] 2.2 Collect discard warnings in `honbu.flow.resolve` into
  `Resolution.warnings`, one per block
- [x] 2.3 Confirm `resolved.yaml` holds `{enabled: false}` and `composed.yaml`
  holds the authored block
- [x] 2.4 Verify: `pytest tests/test_core.py tests/test_resolve.py tests/test_sweep.py`
  (digest equality lives with the toggle tests in `test_core.py`; there is no
  separate `test_hashes.py`)
  covering equal digests across disabled variants, the warning, artifact
  contents, and the gate refusing a sweep over a disabled block's field

## 3. Documentation

- [x] 3.1 Document `ToggleBlock` / `Toggle` in `docs/how-to/configure.md`, the
  digest rule in `docs/concepts/identity.md`, and the entry in
  `docs/reference/glossary.md` and `docs/reference/api.md`
- [x] 3.2 Verify: `mkdocs build --strict`
