# How to read a launch rejection

For a public OCI `run`, **save stderr and the exit status of that invocation**. For a harness, use
`palimpsest run --json-errors ...`: on a classified preparation rejection it exits 1 and the final
stderr line is one JSON object, not guest output. Earlier host warnings are not part of that object.
Success/foreground workload output, argparse usage errors, cloud-image errors, backend-specific VM
failures and later lifecycle errors have their existing contracts. Do not infer a rejection from exit 1 alone.

Example (illustrative, **not** a C6 observation):

```json
{"version":1,"recorded":true,"rejection":{"code":"oci-worker-signal","error_category":"signal","failure_code":null,"operation_stage":null,"failure_stage":null,"failure_errno":null,"io_errno":null,"returncode":-9}}
```

1. Group by `rejection.code`. It is the validated nested `failure_code` if known, otherwise a fixed
   parent code (`oci-worker-<category>`, `oci-image-receipt`, or a `pre-worker-*` code). A null
   `failure_code` is **not** a guess at a finer cause. `error_category` distinguishes the broader
   report. `operation_stage` is the observed worker operation; `failure_stage` and `failure_errno`
   are optional **resource** details. `io_errno` is separate and requires an approved I/O code.
2. `oci-worker-exit` means a nonzero process exit; `oci-worker-signal` means termination by signal
   (`returncode` is its negative number). **SIGKILL does not establish OOM.** `oci-worker-timeout`
   is the parent's deadline: any return code then describes the observed exit, possibly from cleanup.
   `oci-worker-empty-response` is EOF with exit 0; invalid, oversized, or misbound replies are not
   evidence of any worker-reported code. Unknown process status is `null`, never a made-up exit code.
   `pre-worker-request`, `pre-worker-source`, `pre-worker-host` and `pre-worker-image` locate host
   rejection boundaries, not a failing worker. Typed preflight and registry failures may be more specific.
   For `pre-worker-request` only, human stderr also prints the local message first (for example a bad
   option), because it is raised by local checks before any worker or registry reply. JSON output and
   the history never contain a message.
3. Read the latest 32 **recorded** rejections, newest first, under the same local UID and state root:

   ```sh
   palimpsest oci rejections
   palimpsest oci rejections | jq '.rejections | group_by(.code) | map({code: .[0].code, count: length})'
   ```

   Success prints `{"version":1,"rejections":[...]}` to stdout. Reading does not create state or
   open a host journal. The writer atomically replaces `diagnostics/oci-launch-rejections-v1.json`
   under the resolved state home (0700 directory, 0600 file). It does not initialize a run, use a
   network endpoint or store names, paths, exception text, stdout or stderr. `recorded:false` means
   persistence was not confirmed (e.g. contention, unsafe state or disk error); use that invocation's
   stderr. Missing history reads as an empty list, unsafe/corrupt history fails closed. This is not
   an all-time counter: identical rows may belong to different attempts. Associate images with their
   own command output, **not** a shared history position, and never use history for cleanup authority.

## Failure hops (source locations in this change)

Python filenames below are under `src/palimpsest_local/`. `launch_rejected` is the campaign outcome,
not a state transition the materializer writes. This trace is for public native KVM OCI-root preparation.

| Hop | What survives / what does not |
|---|---|
| `cli.py:4465–4538`, `run_source.py:903–1027`, `oci_run_request.py:233–308` | Resolve local/retained/external source and construct typed OCI request. Known OCI preparation phases attach host codes. Usage and ambiguous non-OCI input are not classified by guessing from text. |
| `runtime_dispatch.py:768–791`, `oci_run_adapter.py:95–115`, `oci_run_request.py:335–353` | Capability admission, host/toolchain checks and snapshot/bootability precede layer conversion. A known phase rejection carries a bounded diagnostic, not child stderr. |
| `oci_materializer_worker.py:58–100,279–355,358–406` | Mark observed operation, classify exception, walk bounded cause/context for an allowed nested code/errno. Only nonce/request digest, status, category and allowed facts cross stdout. Bad request exits 2, write failure 3. No exception message crosses. |
| `oci_worker_protocol.py:149–168,413–465,489ff`, `oci_materializer.py:79–138,175–177,689–723` | Strict bounded decoding, category-specific code and errno validation, nonce/digest binding before use. Before this change the typed exception already held the fields, but its non-resource string only said the worker failed inside its boundary. Now its `diagnostic` and string carry the fields. |
| `oci_materializer.py:454–525,528–578,671–692,742–793` | Child stderr goes to `DEVNULL`; parent owns timeout/termination. Previously nonzero exit and empty output collapsed to protocol. Now signal, exit, empty response and timeout are distinct; invalid wire data stays protocol. A live descendant still triggers group cleanup; unconfirmed cleanup may supersede the initial failure. Custody rules are unchanged. |
| `oci_materializer.py:796–853`, `oci_run_adapter.py:114–145`, `state.py:1601`, `oci_root_runtime.py:1585–1608,1693–1707`, `oci_lifecycle_transport.py:67,230` | Materialization **precedes** run reservation. No failed-run ledger, lease or lifecycle receipt exists for this attempt. The later `oci_root_launch_failure` is post-READY, not this worker. No migration or synthetic failed runtime. |
| `oci_run_adapter.py:164–201`, `oci_monitor_ipc.py:417,543,1047`, `oci_monitor_coordinator.py:116–151,241–274` | Monitor-private owner journal and coordinator come after domain definition. They never see a pre-reservation failure. Existing coordinator stage/category and owner-state contracts unchanged. |
| `cli.py:4856–4890`, `host_journal.py:235–266`, `oci_rejection.py:43–186`, `cli.py:3364–3371` | Optional host journal finishes the command with coarse `error`, not a nested reason. CLI independently records bounded diagnostic; human stderr gets named fields, JSON stderr also confirms persistence. Read-only command returns validated recent rows. |
| `hub_image_builder.py:1040–1150,1182–1186` | Separate builder path already selected fixed codes from exception chains for private stderr. Now also emits the same `worker` record without changing existing summary keys or Hub API/DB. |
| `guest/stage1/init.c:264–272,659–665,688–703,2338–2343,6300–6337` | **No guest is booted and stage-1 prints nothing for these rejections.** If boot did occur, stage-1 already emits fixed fail-closed bootstrap/filesystem/assembly/root-transition/pre-mount markers. Workload launch failure uses `palimpsest guest stage1: workload launch rejected; stage=<u32>; errno=<u32>; started and terminal disabled; waiting fail-closed`; cleanup and lifecycle have separate prefixes. Console delivery is best effort, not an authenticated host materializer report. No guest/ELF change. |
