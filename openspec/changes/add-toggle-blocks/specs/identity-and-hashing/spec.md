## ADDED Requirements

### Requirement: A disabled toggle has one digest contribution
Every disabled form of a toggle block SHALL contribute exactly `{enabled: false}`
to every digest that includes it, whatever settings were authored inside it and
whatever defaults its type declares. Two configurations differing only inside a
disabled toggle SHALL therefore have equal digests.

This SHALL follow from validation rather than from a digest-time rule: digests are
computed from the validated model, and the validated form of a disabled toggle
holds nothing else. Markers remain static per field.

Adopting a toggle block for an existing field changes the digests of
configurations where it is disabled. The framework SHALL NOT bump versions on a
project's behalf; adopting projects SHALL version the affected hash declarations.

A sweep axis assigning a path inside a disabled toggle produces children with equal
validated configurations; the existing gate check SHALL refuse it as a gate that
does not distinguish, naming the axis, rather than preparing duplicate children.

#### Scenario: Leftover settings do not reach the digest
- **WHEN** two configurations differ only in `patience` inside a disabled
  `early_stopping` toggle
- **THEN** their behavioral digests are equal

#### Scenario: Enabled settings do reach the digest
- **WHEN** two configurations differ only in `patience` inside an enabled toggle
- **THEN** their behavioral digests differ

#### Scenario: Sweeping inside a disabled toggle
- **WHEN** a sweep axis varies a path inside a toggle that is disabled in the base
- **THEN** preparation refuses because the gate does not distinguish the children
