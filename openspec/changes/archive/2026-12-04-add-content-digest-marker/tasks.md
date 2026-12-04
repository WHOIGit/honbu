## 1. Marker

- [x] 1.1 Add `ContentDigestMarker` / `CONTENT_DIGEST`; export from `honbu.core` and `honbu`
- [x] 1.2 Substitute local-file values by content digest in `project_model` (containers included; cached)
- [x] 1.3 Verify: `pytest tests/test_core.py` (same bytes at two paths share a digest, changed bytes differ, relative paths, remote/missing verbatim, containers, configuration keeps the path)

## 2. Documentation

- [x] 2.1 `docs/reference/markers.md`, `docs/concepts/identity.md`, `docs/how-to/configure.md`, `docs/reference/glossary.md`
- [x] 2.2 Verify: `mkdocs build --strict`
