## Why

A project that forks a sweep from a prior run (`dojo train --fork-from <run>
sweep...`) wires the parent's weights into every child, but `prepare_sweep`
writes each child through `initialize_run` without the parent record, so the
children lose the `manifest.parent` lineage a single forked run carries. Found
in SATI's review of dojo's sweep dispatch
(`sati/REPORTS/honbu-sweep-readiness.md`, 2026-12-04).

## What Changes

- `prepare_sweep(..., parent=...)` records the given parent record (a
  `parent_record(...)` mapping) as every newly written child's
  `manifest.parent`. `preview_sweep` accepts and ignores it (same inputs).

## Capabilities

### Modified Capabilities

- `sweeps-and-comparison`: forked sweeps keep per-child lineage.

## Impact

- `honbu.sweeps.prepare`. Backward compatible (defaults to no parent).
