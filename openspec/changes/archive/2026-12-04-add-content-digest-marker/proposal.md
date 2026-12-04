## Why

A field that references model weights by path (`backbone.weights.uri`) enters
every digest as a path string. The same checkpoint copied to another machine,
another checkout, or a relocated run directory then gets a different
`config_hash` / `config_id`, and a sweep axis that only moves a file between
paths produces "distinct" children that train identically. SATI hashes local
checkpoint bytes for this reason, and its review of the shared sweep contract
(`sati/REPORTS/honbu-sweep-readiness.md`, 2026-12-04) asks that path-only
checkpoint changes be invisible to the gate. The rule is generic, so it belongs
in Honbu as a marker.

## What Changes

- **`CONTENT_DIGEST`** (`honbu.core.ContentDigestMarker`, exported from `honbu`):
  a field marker. In every digest source built by `project_model` (so every
  `FieldHash` and project builders using it), a marked value naming an existing
  local file — absolute, or relative to the working directory — is replaced by
  the file's `sha256:` digest. Remote URIs (`scheme://…`), names, and missing
  files hash verbatim. Containers are traversed. The configuration and
  `resolved.yaml` keep the path. Digests are cached per file version.

## Capabilities

### Modified Capabilities

- `identity-and-hashing`: content-digest file references.

## Impact

- `honbu.core.markers`, `honbu.core.hashes`, exports, docs. No existing digest
  changes until a project marks a field.
