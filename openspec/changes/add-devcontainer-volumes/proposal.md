## Why

M52-05 owns the selectable-volume obligation transferred out of M52-02. A baked workspace and the instance-private writable upper are not detachable storage. Developers need to opt into persistent data without granting a repository access to host paths, cloud credentials, or someone else's volume.

## What Changes

- Extend the closed managed `devcontainer.json` subset with named `type=volume` intents only. The launch caller explicitly binds every name to an existing owned ID or to a backend, name and size for Hub creation.
- Specify creation in launch, private list/show/delete, combined boot/data quota admission, Cinder single attachment, and Manila CephFS path-scoped access with one writer and multiple readers. Enforce `readonly` at the attachment boundary and a maximum of eight volumes per VM.
- Reattach sealed selections on manual stop/resume; propose disabling idle auto-shelve for volume-bound instances pending the M4-10 owner decision. Instance delete detaches and preserves even without guest cooperation. Destroy volumes only on separate authorized requests. Disclose **No backup** on CLI and dashboard.
- Preserve the exact private job/publication binding, non-root verified workspace, forwarding denial, and the managed runtime-unavailable gate.

## Capabilities

### New Capabilities

- `managed-devcontainer-volumes`: explicit selection, authorization, provisioning, mounting, lifecycle, and retention for managed development data volumes.

### Modified Capabilities

- `devcontainer-config`: extend the closed converter and managed launch contract from `add-devcontainer-json-support`. Land/archive that prerequisite before archiving this change; its current deny behavior remains until this extension is implemented and enabled.

## Impact

Future work affects private job profiles, Hub API/SQL/instance lifecycle, provider storage adapters, trusted guest bootstrap, SDK/CLI and dashboard. Deployed Afterglow dashboard changes need separate cross-repository authorization. This is design only under M52-05; no source, rollout, provider, credential, or VM action is authorized here.

Non-goals: choosing or implementing the owner SSH/console broker, any Hub volume backup or restore, host binds/sockets, automatic attachment, arbitrary mount options, post-launch hotplug, ordinary service/native lanes, volume capture, or live proof. While no qualified broker exists, managed launch remains `409 devcontainer_runtime_unavailable` before allocation and M52-05 attachment cannot be live-verified. GATE-05 and FINAL-03 remain open for their required evidence.
