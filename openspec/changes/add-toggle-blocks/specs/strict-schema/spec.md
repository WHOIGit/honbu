## ADDED Requirements

### Requirement: Toggle blocks
The framework SHALL provide `ToggleBlock`, a strict model base carrying
`enabled: bool = True` whose subclasses MAY change the default, and a `Toggle[...]`
annotation for a toggle whose enabled form is a discriminated union of
`ToggleBlock` variants.

A disabled toggle SHALL validate even when it carries values for its declared
fields — for a `Toggle[...]` union, the fields declared by any variant — and SHALL
discard those values. Keys declared by no variant SHALL still be refused, so a
misspelling is caught whether the block is on or off. Switching a block off SHALL
therefore be expressible as a single override on any enabled configuration.

A field required only when the block is enabled SHALL be expressible, and SHALL NOT
be required while the block is disabled.

Discarded keys SHALL be reported once per block as a resolution warning naming the
block's path and the keys ignored.

The validated form of a disabled toggle SHALL be `{enabled: false}` in the
resolved configuration, regardless of what was authored or which defaults the
block declares. The composed configuration SHALL keep what the author wrote.

#### Scenario: Switching an enabled block off by override
- **WHEN** an override sets `x.enabled=false` on a configuration whose `x` block
  carries other settings
- **THEN** validation succeeds and the resolved configuration holds
  `x: {enabled: false}`

#### Scenario: Typo in a disabled block
- **WHEN** a disabled toggle carries a key no variant declares
- **THEN** validation fails naming the key

#### Scenario: Variant union disabled
- **WHEN** a `Toggle[A | B]` value is disabled while carrying fields only variant
  `B` declares
- **THEN** it validates as disabled and those fields are discarded

#### Scenario: Required-when-enabled field
- **WHEN** a toggle declares a field required only when enabled and the block is
  disabled without it
- **THEN** validation succeeds; enabling it without the field fails

#### Scenario: Discarded settings are reported
- **WHEN** a disabled toggle discarded `patience` and `monitor`
- **THEN** resolution emits one warning naming the block path and both keys

#### Scenario: Composed keeps the authored block
- **WHEN** a disabled toggle with leftover settings is resolved and written
- **THEN** `composed.yaml` holds the authored settings and `resolved.yaml` holds
  `{enabled: false}`

#### Scenario: Enabled toggle preserves caller dump exclusions
- **WHEN** a caller dumps an enabled toggle with `model_dump(mode="json", exclude={"dropout"}, exclude_none=True)`
- **THEN** `dropout` and `None` fields are omitted as with any `StrictModel`
