## ADDED Requirements

### Requirement: Forked sweep children keep their lineage
`prepare_sweep` SHALL accept an optional parent record and SHALL record it as
the `parent` of every child it newly writes, exactly as a single forked run
records its parent. `preview_sweep` SHALL accept the same argument and write
nothing.

#### Scenario: Sweep forked from a prior run
- **WHEN** a sweep is prepared with the parent record of a prior run
- **THEN** every newly written child's manifest names that parent run and
  artifact
