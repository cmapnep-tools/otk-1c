## ADDED Requirements

### Requirement: Critical diagnostics in changed modules
The gate SHALL block a changed module containing a selected critical diagnostic and preserve its origin in replayed reports.

#### Scenario: Existing and duplicate
- **WHEN** a selected finding remains and a second identical occurrence appears
- **THEN** the report identifies one existing and one new occurrence and blocks the change

#### Scenario: Default or repaired
- **WHEN** the selected list is empty, or the selected finding was repaired
- **THEN** the ordinary differential policy applies

#### Scenario: Required analyzer fails
- **WHEN** a changed module lacks successful evidence for a selected analyzer rule
- **THEN** the gate and the replayed report return an infrastructure failure
