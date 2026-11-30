## Why
Repeated gates re-read the complete extracted source before loading a valid index. Automation also needs a durable decision for partial coverage.

## What Changes
Use a Git-backed reader for immutable ordinary files. Build the metadata cache from the source subtree identity, format, operating-system path semantics and index version. Keep the existing directory and special-tree paths. Materialize for directory consumers and record the time inside static. Persist strict CI policy in the plan so gate and report agree.

## Impact
New opt-in CLI flag, additive plan and internal timing fields. A separate cache namespace allows coexistence with 1.x. No persistent extracted tree. Beta adoption is explicit.
