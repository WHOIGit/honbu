## Decisions

- **A marker, not a hash form.** `config_hash` stays a `FieldHash` (comparison
  diffs resolved trees by its include set); only the field is annotated.
- **Substitute in `project_model`.** Every declarative digest source flows
  through it after marker exclusions, so one substitution covers `FieldHash`
  and project-built sources alike.
- **Local files only.** A schemed URI is not read (it may be remote and the
  pure phase must not fetch); a missing file hashes its reference verbatim so
  an unfilled or not-yet-produced reference still resolves.
- **Cache by `(path, size, mtime_ns)`.** A sweep resolves the same checkpoint
  for every child; the file is read once per version.
