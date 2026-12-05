## Why

Review of the sweep work (2026-12-04) found: every child of one preparation
resolved under one template context, so a per-invocation identity such as
`runtime.run_id = "{:coolname}"` was identical across children; re-preparation
recorded an existing child's identities from a fresh resolution instead of the
child's own; an existing run directory at a child's target was adopted as an
"existing child" whether or not it belonged to the sweep; the content-digest
cache could serve an old digest for a same-size, same-mtime rewrite; and a
`file://` reference was hashed verbatim instead of by content.

## What Changes

- Each child resolves under its own context (`child_context`: same clock, seed
  extended by the child index) — deterministic, so preview and preparation agree.
- An existing child's index identities are read from its manifest.
- Planning refuses (before any write) a target holding a run that is not this
  sweep's child (no `config/sweep.json`, another `sweep_id`, or another gate value).
- The digest cache key adds device, inode, and ctime; `file://` URIs are read as
  local files.

## Capabilities

### Modified Capabilities

- `sweeps-and-comparison`, `identity-and-hashing`.

## Impact

- `honbu.sweeps.prepare`, `honbu.core.hashes`.
