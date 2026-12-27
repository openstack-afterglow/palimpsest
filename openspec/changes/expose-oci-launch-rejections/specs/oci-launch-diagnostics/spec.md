## ADDED Requirements

### Requirement: Retain only validated launch rejection evidence
The public OCI run command SHALL preserve the category, nested failure code, operation and resource stages, resource errno and I/O errno of a bound failed worker response. Absent facts SHALL remain unknown. The JSON error and private history SHALL exclude untrusted text and identify whether persistence was confirmed.

#### Scenario: Bound failed response
- **WHEN** a worker reports an allowed nested code for its category
- **THEN** human stderr, the opt-in JSON rejection and the private local history report that code without the worker's stderr or image path

#### Scenario: Worker did not report a code
- **WHEN** the worker exits nonzero, is signaled, exceeds its deadline, or exits successfully with empty stdout
- **THEN** the parent reports a distinct fixed outcome and bounded process status when known, not a fabricated nested code or an inferred OOM cause

#### Scenario: Rejected before materialization
- **WHEN** the resolved OCI request is denied during preparation
- **THEN** report a fixed host preparation category without inventing a runtime record or guest receipt

### Requirement: Inspect bounded owner-only history without mutation
The client SHALL expose at most 32 validated local rejection records newest first, independently of the optional host command journal. The history SHALL NOT confer cleanup or runtime authority.

#### Scenario: Read without existing history
- **WHEN** the owner invokes `oci rejections` before the first rejection
- **THEN** return an empty versioned array without creating any directory or journal

#### Scenario: Unsafe storage
- **WHEN** private storage cannot be verified or a write cannot be confirmed
- **THEN** preserve the CLI failure code and signal unavailable persistence rather than trusting or echoing the invalid state
