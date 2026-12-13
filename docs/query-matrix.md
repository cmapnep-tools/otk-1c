# Reviewed query matrix

Protocol 3 binds a group of complete platform query packets to a BSL method. Use it for projects
that can review a finite set of variants. Protocols 1 and 2 keep their existing behaviour.

Put one resolver in the trusted project policy. Keep both the policy and the reviewed inventory
outside an untrusted checkout. The digest is SHA-256 of the compressed file, computed on approval.

~~~toml
[[queries.resolvers]]
name = "example"
protocol = 3
matrix = "/opt/project-policy/queries.json.gz"
inventorySha256 = "<64 hex digits>"
~~~

The file is gzip-compressed UTF-8 JSON, up to 64 MiB compressed and uncompressed.
The top-level keys are `version` (3) and `groups` (nonempty list). Each group contains

* module and method, the relative path and unique name of the builder
* guards, a list of objects with path, digest and, for BSL, method. Include the builder,
  all helpers and selectors that affect packet construction, and metadata used to enumerate cases
* cases, each with a unique name, complete text and a nonempty list of origins.
  Each origin is query_cases.digest of the incomplete fragment text returned by the collector.
  Repeated equal fragments in one method are ambiguous and cannot be approved in this version.

Use query_matrix.method_key(bsl.parse(text), method) for method guards. Normalize source as
UTF-8 without BOM and LF. For XML use query_cases.digest on that normalized text. Generate
the file from a reviewed set of cases, then pin its checksum. Never regenerate a policy digest
from the branch being tested. Keep a separate review record of why the cases cover every
combination and why the listed dependencies are sufficient. The resolver does not infer a
call graph or prove the completeness of a review.

The method key includes compilation conditions, directives, control flow, tokens, dates and
decoded strings. A comment or indentation outside a string does not affect it. All executable
changes within a watched method conservatively require review, as do XML changes. An unrelated
method can move or change freely. Query IDs and source lines are looked up in each new plan.
They are used to locate diagnostics and match results of that run only.

Every group is guarded even on a dependency-only diff. An unchanged group with no selected
builder is skipped. A selected group requires an exact set of unique fragments. A stale guard,
missing method, invalid inventory or ambiguous binding produces a matrix gap in notChecked.
Other valid groups can still run. Unknown incomplete queries stay incomplete. Use strict CI
to reject missing coverage. A packet is counted only with its own matching platform result.
A matrix stores text, never a successful verdict.

To update a group, inspect the changed dependency and its callers, enumerate new branches,
update packets and origin links, and rerun positive and negative platform controls.
Check unchanged groups against the previous inventory before signing off the new checksum.
