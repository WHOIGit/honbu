## ADDED Requirements

### Requirement: Children have their own run identities
Each child of a preparation SHALL resolve under its own template context, so
per-invocation identities differ between children, and the index SHALL record an
existing child's identities as its manifest holds them.

#### Scenario: Distinct run identities
- **WHEN** a sweep of three children is prepared once
- **THEN** the three children's `run_id` values are distinct

#### Scenario: Existing child keeps its identity
- **WHEN** a prepared sweep grows and is prepared again
- **THEN** the index records each existing child's original identities

### Requirement: A sweep adopts only its own children
Planning SHALL refuse, before writing anything, a child target that already holds
a run which is not this sweep's child for that gate value.

#### Scenario: Foreign run at a child's target
- **WHEN** a child's target holds a run without this sweep's `config/sweep.json`
- **THEN** preview and preparation refuse naming the directory, and nothing is written
