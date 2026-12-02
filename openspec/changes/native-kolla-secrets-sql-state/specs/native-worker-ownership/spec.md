## MODIFIED Requirements

### Requirement: API SQL authority is independent of local flocks
The Hub API SHALL serialize HTTPS build admission/claim against shared SQL authority. Exactly one build SHALL be active globally, with a unique lease token and a persisted fixed UTC deadline. Independent API-local flocks SHALL NOT replace SQL exclusion. Build workers SHALL receive only HTTPS authority and private local scratch, never SQL/CAS/Redis/Keystone credentials. The separate operator-native Hub lane SHALL also serialize authority in SQL, using a durable single owner per environment and retaining uncertainty rather than relying on an API-local or shared operator `flock`. This SHALL NOT grant native MariaDB authority to a build or preparation worker.

#### Scenario: Independent API claim during a live build
- **WHEN** independent API processes share SQL and coherent artifact storage while holding distinct local flocks
- **THEN** a live build's status/output are preserved and no second build is claimed
- **AND** expired claims are terminally interrupted, never renewed into recipe replay.

#### Scenario: Stale owner returns
- **WHEN** an attempt loses or expires its SQL lease
- **THEN** its late publication and shared-state cleanup are fenced from the current claim
- **AND** cancellation drains any already-started blocking effect before relinquishing its fence.

#### Scenario: Native environment spans replicas without a shared private tree
- **WHEN** API replicas across controllers have independent credential mounts and scratch, and share authoritative MariaDB
- **THEN** native create, retained resume and cleanup obey the same durable environment fence regardless of replica
- **AND** the worker keeps only its existing private preparation and execution material, without SQL credentials or a replacement private shared journal.
