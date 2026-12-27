## Why

A public OCI launch can fail before there is any run to inspect. The validated nested materializer code disappears from user-visible evidence. A generic category cannot identify the rejection.

## What Changes

Add an owner-local, bounded diagnostic record for OCI preparation rejections. Present the same validated facts in human and JSON CLI errors, recent history, and private Hub builder stderr. Distinguish worker process outcomes from malformed responses without changing acceptance rules.

## Capabilities

### New Capabilities
- `oci-launch-diagnostics`: bounded public run rejection evidence and read-only inspection.

## Impact

Client only. No new endpoint, run reservation, lifecycle/coordinator protocol, guest image, worker wire version, Hub schema or cleanup authority. See [the operator contract](../../../docs/oci-launch-rejections.md).
