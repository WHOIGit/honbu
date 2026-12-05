## ADDED Requirements

### Requirement: Content digests track file versions
A content-digest reference SHALL be re-read whenever the file's content may have
changed (including a rewrite preserving size and modification time), and a
`file://` URI SHALL be digested as the local file it names.

#### Scenario: Rewrite preserving size and mtime
- **WHEN** a referenced file is rewritten with different bytes of the same length
  and its modification time restored
- **THEN** the digest reflects the new bytes

#### Scenario: File URI
- **WHEN** a marked field holds `file:///path/w.ckpt` for an existing file
- **THEN** its digest equals that of the plain path
