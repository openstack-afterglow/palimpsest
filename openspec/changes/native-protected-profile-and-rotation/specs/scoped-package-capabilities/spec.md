## ADDED Requirements

### Requirement: Exact native profile identity in a protected project
Hub SHALL admit native lifecycle requests from a protected project only for the exact `(project, user)` of the SQL environment binding of an enabled, manifest-bound native profile. Validation SHALL drop only the protected-project predicate and SHALL still execute every other owner check, including protected user and reader identity refusal, enabled user/project/domain, system administrative principal and `service` role vetoes, human authentication methods without delegation or system/domain scope, and a fresh effective project role. The native principal SHALL receive only the actions its current roles allow intersected with the native route set: `packages:write` for native create and resume, plus the existing launch-gate read actions a migration- or composition-backed manifest requires; `packages:inventory` for native list and get; and `packages:manage` or `packages:manage_own` for native delete. Every native re-check site, including background effect authorization, preflight, migration and composition gates and image resolution, SHALL use the native principal; ordinary package, publication, key, image and instance routes and services SHALL keep refusing protected projects. SQL SHALL refuse project-image (`source_project_id`) grants whenever the binding has a manifest digest.

#### Scenario: Activated profile identity runs native work
- **WHEN** the exact binding user presents an original human token scoped to the protected project with a role that allows write
- **THEN** native create, resume, list, get and delete are admitted with fresh authority, background effect re-checks are admitted, and provider calls use that original token

#### Scenario: Migration-backed manifest without gate reads
- **WHEN** the bound manifest is migration- or composition-backed and the caller's roles lack the corresponding read actions
- **THEN** native create and resume are refused before any effect

#### Scenario: Same token on other routes
- **WHEN** that token requests image, publication, package key or ordinary instance routes
- **THEN** each request is refused with the existing protected-project error

#### Scenario: Profile user is itself protected
- **WHEN** the binding user is listed in the protected user IDs
- **THEN** native routes are refused even though the project exemption applies

#### Scenario: Unbound protected profile
- **WHEN** a protected-project profile has no bound manifest digest
- **THEN** native create and resume are refused

#### Scenario: Other identities in the protected project
- **WHEN** a different user, a reader-only role, a delegated or service credential, a system or domain scoped token, or a user without a current project role uses the protected project
- **THEN** native routes are refused and no native state changes

#### Scenario: Project-image grant for a manifest-bound profile
- **WHEN** an operator registers or selects a `source_project_id` grant while the binding has a manifest digest
- **THEN** the grant is refused and no usage or selection changes
