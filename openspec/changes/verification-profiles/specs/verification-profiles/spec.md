## ADDED Requirements

### Requirement: Shadow selection on staged changes
The pilot SHALL compare candidate profiles with a full control using the same staged tree and SHALL retain the existing mandatory pre-commit policy.

#### Scenario: Documentation only
- **WHEN** every changed entry is regular Markdown documentation in the agreed documentation folder outside configuration sources
- **THEN** the candidate can skip 1C execution and record which paths justified that decision

#### Scenario: Mixed or uncertain input
- **WHEN** the staged change includes configuration settings, unknown paths, or an executable change alongside documentation
- **THEN** documentation-only eligibility is rejected

#### Scenario: Managed form or client-server boundary
- **WHEN** a form, handler or remote call changes
- **THEN** the pilot requires relevant client execution and distinguishes untested behavior from a successful test

#### Scenario: Required analyzer rule
- **WHEN** a candidate omits a configured blocking rule such as bsla:MismatchedArgCount
- **THEN** shadow results cannot authorize a reduced mandatory gate without equivalent defect coverage or a new team policy

### Requirement: Evidence of actual checks
The summary SHALL report completed analyzer module counts, platform execution outcomes and explicit module-context coverage from the extCheck artifact.

#### Scenario: No matching tests
- **WHEN** no scenarios ran or no forms opened
- **THEN** the report shall not infer functional coverage from a requested executor or a successful compilation

#### Scenario: Report replay
- **WHEN** the report is rebuilt from the same step artifacts
- **THEN** it reproduces the execution evidence without running analyzers or the platform again
