## ADDED Requirements

### Requirement: Immutable revision input
The gate SHALL index ordinary Git blobs by source tree identity, retain filesystem semantics for unsupported entries, and materialize sources only for consumers requiring a directory.

#### Scenario: Repeated snapshot
- **WHEN** a second gate reads an identical source tree
- **THEN** it reuses the metadata index across commit identities.

### Requirement: Strict CI
The strict gate SHALL return a nonzero exit status for remaining coverage gaps.

#### Scenario: Partial coverage
- **WHEN** an otherwise successful strict gate reports uncovered work
- **THEN** its JSON and process exit code indicate incomplete coverage.

### Requirement: Verified inputs and per-module analyzer evidence

The gate SHALL retain canonical base and head objects throughout execution, independently of history retention, and bind an external parent configuration to the bytes consumed by every step.

#### Scenario: External configuration changes during the gate

- **WHEN** the configured parent differs from the captured input before the verdict
- **THEN** the gate reports incomplete verification and exits with code 2

#### Scenario: Required BSL LS omits a changed module

- **WHEN** the analyzer succeeds without a unique file record for a required module
- **THEN** the report identifies that module as unchecked and a clean strict gate cannot return success

### Requirement: Local reuse of verified BSL LS results

A gate SHALL reuse only complete per-module BSL LS evidence for equivalent inputs from a trusted local cache.

#### Scenario: Two gates request the same result

- **WHEN** a working-tree check and a staged check use the same verified inputs and toolchain
- **THEN** a consumer may reuse complete analyzer evidence and SHALL compute its own policy and final verdict

#### Scenario: Invalid or expired evidence

- **WHEN** the cache entry is damaged, stale or missing, or mandatory rule coverage was incomplete
- **THEN** the gate executes the analyzer and SHALL apply its ordinary failure policy

#### Scenario: Cleanup during a check

- **WHEN** cleanup evicts a cached result during a concurrent gate
- **THEN** active consumers retain the evidence already read and incomplete writes remain invisible
