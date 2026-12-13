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

### Requirement: Read-only project profile discovery

The MCP server SHALL enumerate only the bound project's allowed profiles and describe their intended stage, checks, dependencies, limitations and observed cost. Observations SHALL identify the measurement source, conditions, sample count and range in seconds. Missing observations SHALL be reported as unknown.

#### Scenario: Project manifest and builtin fallback
- **WHEN** a project manifest is present
- **THEN** the catalog returns only its ordered allowlist, including any project override of a builtin
- **AND** an explicit empty allowlist returns no profiles

#### Scenario: No manifest or invalid policy
- **WHEN** no manifest is configured
- **THEN** discovery offers the builtin intermediate profile without a duration estimate
- **WHEN** the manifest is invalid or its version is unsupported, or a requested profile is not allowed
- **THEN** the tool returns an error without a fallback result

#### Scenario: Catalog-only server
- **WHEN** the model lists or inspects profiles on a catalog-only server
- **THEN** the server exposes only read-only profile discovery for its configured project, without running checks or opening a database

### Requirement: Execute an authorized profile against a bound Git input

The server SHALL execute a named working profile or the operator's mandatory pre-commit or CI profile through the native gate. The MCP caller SHALL NOT override the trusted repository, check configuration, required analyzers, revision range or scope of a protected run.

#### Scenario: Intermediate verification
- **WHEN** a caller requests a permitted intermediate profile on the working tree
- **THEN** the gate checks saved changes in the configured source scope and includes the selected new files

#### Scenario: Partially staged module and downgrade request
- **WHEN** a file differs in HEAD, the index and the working tree and a caller requests a lighter profile for staged input without explicit preview intent
- **THEN** the gate uses the complete index tree and the required pre-commit profile and reports the effective profile and revision

#### Scenario: CI revision and failed analyzer
- **WHEN** CI checks the job revision and an analyzer required by project policy fails
- **THEN** the process returns a blocking verdict, records the coverage gap and makes the outcome available through MCP and CI artifacts

#### Scenario: Missing or weakened policy
- **WHEN** the protected phase lacks a permitted binding or the caller supplies a scope override
- **THEN** execution fails closed and a working-tree policy file cannot relax the trusted binding

### Requirement: Observe and cancel a named verification

The MCP server SHALL bind the run ID, selected profile and Git input to a single invocation. It SHALL support progress notifications and status polling, and SHALL report the first confirmed blocker as soon as the responsible step identifies it. The final response SHALL report the gate verdict, measured duration, actual coverage, gaps and observed BSL LS cache provenance. A failed or cancelled worker SHALL NOT grant a passing verdict.

#### Scenario: Advisory staged or revision check
- **WHEN** the caller explicitly requests preview with an allowed intermediate or before-load profile
- **THEN** the selected profile runs on that exact input with a non-mandatory result
- **AND** pre-commit and CI still apply their required profile

#### Scenario: Early error and stale input
- **WHEN** an error is confirmed while a worker is still running
- **THEN** clients can observe its diagnostic before the terminal result
- **WHEN** the input changes after capture
- **THEN** the terminal verdict identifies the stale input with code 2

#### Scenario: Cancellation and retry
- **WHEN** a client cancels active work
- **THEN** the session acknowledges cancellation, safely drains the worker and reports code 2
- **AND** a new invocation receives an independent ID and records only its own observed coverage and cache outcome

### Requirement: Advisory saved BSL range checks

The execution-enabled MCP server SHALL accept a project-relative BSL file and inclusive one-based lines. It SHALL run builtin metadata checks on all intersecting methods and selected module-body lines using the saved module and the metadata they reference. It SHALL identify actual coverage, dynamic gaps and findings outside the requested lines. It SHALL NOT start an external analyzer or issue a mandatory pass.

#### Scenario: Check an edited method
- **WHEN** the requested range intersects a saved method with an invalid exported call elsewhere in that method
- **THEN** the response identifies the method, diagnostic rule and actual line, marking the location outside the range
- **AND** unaffected methods are excluded

#### Scenario: Unknown receiver or changed input
- **WHEN** a selected call has a dynamically resolved receiver
- **THEN** the response reports a coverage gap
- **WHEN** a module or lookup dependency changes during the check
- **THEN** the response cannot grant a pass for the changed input

#### Scenario: Operator-bound scope
- **WHEN** the requested file is outside the configured sources, the policy does not allow intermediate metadata checks or the selected context is unavailable
- **THEN** the range check fails closed
- **AND** a catalog-only server does not expose this operation

### Requirement: Verify statically bound query fields
The built-in metadata gate and saved-range check SHALL report a missing field at its BSL source line when
a query literal binds the field to a known physical table with a confirmed metadata descriptor.
The range response SHALL distinguish verified references from unresolved query scopes.

#### Scenario: Two joined physical tables
- **WHEN** an alias-qualified reference names a field absent from its bound table
- **THEN** the result contains an error for that alias and field even if another table has a field with the same name

#### Scenario: Unsupported query scope
- **WHEN** a selected literal uses a nested, virtual, temporary or dynamically assembled source
- **THEN** the range response reports incomplete query coverage and avoids speculative missing-field errors

### Requirement: Explain named profile plans
Named profile runs SHALL explain the selection, planned checks and their executors, coverage limitations
and an estimated duration from comparable completed local runs before checks execute.

#### Scenario: Mandatory policy overrides the request
- **WHEN** a staged mandatory run requests an intermediate profile
- **THEN** the plan identifies the required profile, policy phase and requested profile
- **AND** timing evidence from intermediate runs does not enter the estimate

#### Scenario: No comparable run
- **WHEN** there is no matching retained duration
- **THEN** the plan shows operator observations with their conditions or reports an unknown duration

### Requirement: Conditional profile timing
The plan SHALL separate local checks from mandatory CI revisions. It SHALL present conditional elapsed-time estimates before running the checks, without predicting a cache hit as a fact.

#### Scenario: Cold, warm and mixed observations
- **WHEN** successful comparable runs contain confirmed cache hits and misses
- **THEN** the plan reports separate medians, sample counts and observed ranges for all misses, all hits and mixed results
- **AND** a single observation or a pair is labelled as limited evidence

#### Scenario: No comparable evidence
- **WHEN** the retained records have another execution mode, policy or workload, incomplete coverage, an unverified cache state or an unsuccessful outcome
- **THEN** those records do not contribute to the estimates
- **AND** missing estimates remain unknown, without substituting an aggregate across conditions
