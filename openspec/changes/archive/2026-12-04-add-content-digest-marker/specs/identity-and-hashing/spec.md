## ADDED Requirements

### Requirement: File references can hash by content
The framework SHALL provide a `CONTENT_DIGEST` field marker. In every digest
source built from a configuration, a marked value naming an existing local file
SHALL be replaced by the SHA-256 digest of the file's bytes; a remote URI, a
name, or a reference to a missing file SHALL be hashed verbatim. The
configuration and its persisted forms SHALL keep the authored path.

#### Scenario: Same file at two locations
- **WHEN** two configurations differ only in a marked field naming two local
  files with identical bytes
- **THEN** their digests are equal

#### Scenario: Different file at one location
- **WHEN** the file a marked field names changes content
- **THEN** the digest changes

#### Scenario: Remote reference
- **WHEN** a marked field holds `hf://org/model`
- **THEN** the digest source carries that string verbatim
