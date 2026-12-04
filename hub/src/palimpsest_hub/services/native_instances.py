"""Caller authority, publication validation and result projection for native SQL execution."""

from __future__ import annotations

import copy
import hashlib
import json
import math

from fastapi import HTTPException
from palimpsest_local.cloud_env import CloudEnvError

from palimpsest_hub.auth import package_target_project_id
from palimpsest_hub.services import preflight


def _digest(value):
    return (
        "sha256:"
        + hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
    )


def _native_preflight_need(approval, request, *, resuming=False):
    boot_gib = approval.get("boot_gib")
    flavors = approval.get("flavors")
    flavor_id = flavors.get(request.get("phase")) if isinstance(flavors, dict) else None
    if type(boot_gib) is not int or boot_gib <= 0 or not isinstance(flavor_id, str) or not flavor_id:
        raise HTTPException(409, "Native operator grant lacks boot volume or flavor sizing")
    if resuming:
        # A memory-preserving resume uses allocations charged to this same
        # server. Do not require quota headroom for a second server or volume.
        return preflight.PreflightNeed(shared_files=True, instances=0, volumes=0)
    return preflight.PreflightNeed(
        shared_files=True,
        volume_gib=boot_gib,
        flavor_id=flavor_id,
        ports=1,
    )


def _scope(actor, conn, profile):
    project, user = package_target_project_id(actor), actor["user_id"]
    if (
        project != actor["project_id"]
        or project != profile["project_id"]
        or user != profile["user_id"]
        or getattr(conn, "_afterglow_project_id", None) != project
        or getattr(conn, "_afterglow_user_id", None) != user
        or getattr(conn, "_afterglow_token", None) != actor["token"]
    ):
        raise HTTPException(403, "Native execution requires the exact original caller profile identity")
    return project, user


def _approval_source(profile, approval, phase, manifest_digest=None):
    """The original approval selects either one image or its CPU-only project."""
    if "source_project_id" in approval:
        if (
            approval["source_project_id"] != profile["project_id"]
            or approval.get("project_id") != profile["project_id"]
            or "source_digest" not in approval
            or approval.get("source_digest") is not None
            or profile.get("manifest_digest") is not None
            or approval.get("limits", {}).get("gpu_servers") != 0
            or approval.get("flavors", {}).get("gpu") is not None
            or approval.get("max_gpu_seconds") != 0
            or phase != "cpu"
        ):
            raise CloudEnvError("native project-image approval requires the exact project and CPU-only policy")
    elif (
        not profile.get("manifest_digest")
        or approval.get("source_digest") != profile["manifest_digest"]
        or (manifest_digest is not None and manifest_digest != profile["manifest_digest"])
    ):
        raise CloudEnvError("native approval/profile binds another exact image manifest")


def _namespace_manager(profile, env, binding):
    from palimpsest_local.ceph_path_access import CephPathAccessManager

    configuration = {
        key: profile.get("ceph_" + key)
        for key in ("fs_name", "data_pool", "issuer_client", "conf_file", "keyring_file")
    }
    configuration["publication_root"] = profile["publication_root"]
    if not isinstance(binding, dict) or any(
        binding.get(key) != expected
        for key, expected in {
            "kind": "manila-namespace-v1",
            "share_id": profile["share_id"],
            "base_export": profile["export"],
            "fs_name": configuration["fs_name"],
            "data_pool": configuration["data_pool"],
        }.items()
    ):
        raise CloudEnvError("native namespace capability differs from the operator base binding; HOLD")
    return CephPathAccessManager(env, configuration, binding)


def _published_storage_admission(profile, approval, env, published):
    from palimpsest_hub.services.ceph_scoped_store import namespace_for, scope_for

    if approval.get("allow_path_scoped_ceph") is not True:
        raise CloudEnvError("published native images require explicit isolated storage approval")
    configuration = {key: profile.get("ceph_" + key) for key in ("fs_name", "data_pool")}
    binding = published.get("storage_binding")
    owner = {"project_id": published.get("project_id"), "user_id": published.get("created_by")}
    if not all(owner.values()):
        raise CloudEnvError("published native storage requires the authoritative image owner")
    scope = scope_for(owner, published.get("visibility"), profile["share_id"])
    namespace = namespace_for(profile["share_id"], scope)
    expected = {
        "kind": "manila-namespace-v1",
        "share_id": profile["share_id"],
        "base_export": profile["export"],
        "export": profile["export"].rstrip("/") + "/cas/" + scope,
        "root": "blobs/sha256",
        "scope_key": scope,
        "fs_name": configuration["fs_name"],
        "data_pool": configuration["data_pool"],
        "namespace": namespace,
    }
    if binding != expected:
        raise CloudEnvError("native published namespace differs from the exact operator base/owner binding")
    manager = _namespace_manager(profile, env, binding)
    manager.preflight()
    env._native_capability_manager = manager


def _verify_published_storage(store, profile, published):
    from palimpsest_hub.services.ceph_scoped_store import scoped_destination
    from palimpsest_hub.services.published_images import storage_destination

    destination, fresh_binding = storage_destination(store)
    scope = None
    try:
        destination.check_identity()
        expected = {
            "kind": "manila",
            "share_id": profile["share_id"],
            "export": profile["export"],
            "root": "blobs/sha256",
        }
        if fresh_binding != expected or str(destination.root) != profile["publication_root"]:
            raise CloudEnvError("published bytes differ from the freshly verified operator Manila base")
        scope = scoped_destination(
            (destination, fresh_binding),
            {"project_id": published["project_id"], "user_id": published["created_by"]},
            published["visibility"],
            fs_name=profile["ceph_fs_name"],
            data_pool=profile["ceph_data_pool"],
            create=False,
        )
        if scope.binding != published["storage_binding"]:
            raise CloudEnvError("published namespace differs from the fresh immutable store binding")
        scope.check_identity()
        for node in published["nodes"]:
            scope.check_payload_layout(node["digest"])
    finally:
        if scope is not None:
            scope.close()
        else:
            destination.close()


def _result_projection(result):
    """Never expose the private plan, manifest, enrollment or arbitrary result keys."""
    if not isinstance(result, dict):
        return {}
    fields = {
        "root": ("pid1", "filesystem", "device", "inode", "mount_id", "proc1_same_root", "proc1_device", "proc1_inode"),
        "checks": ("carrier_inventory", "instance_metadata", "plan_policy", "upper_private", "provider_readonly_errno"),
        "command": ("exit_code", "uid", "gid", "runtime_user", "cmd_present"),
        "gpu": ("enabled", "driver_version", "kernel_release", "uuid", "smi_uuid", "expected_pci_alias"),
    }
    safe = {
        section: {
            key: result[section][key]
            for key in keys
            if key in result.get(section, {})
            and type(result[section][key]) in (str, int, float, bool, type(None))
            and (not isinstance(result[section][key], float) or math.isfinite(result[section][key]))
            and (not isinstance(result[section][key], str) or len(result[section][key].encode()) <= 256)
        }
        for section, keys in fields.items()
        if isinstance(result.get(section), dict)
    }
    checks = result.get("checks")
    if isinstance(checks, dict) and isinstance(checks.get("layers"), list):
        safe.setdefault("checks", {})["layers"] = [
            {"sha256": item["sha256"], "size": item["size"]}
            for item in checks["layers"][:128]
            if isinstance(item, dict)
            and isinstance(item.get("sha256"), str)
            and len(item["sha256"]) == 64
            and all(char in "0123456789abcdef" for char in item["sha256"])
            and type(item.get("size")) is int
        ]
    gpu = result.get("gpu")
    computation = gpu.get("computation") if isinstance(gpu, dict) else None
    if isinstance(computation, dict):
        selected = {
            key: computation[key]
            for key in ("success", "device_index", "device_uuid", "runtime_version", "checksum", "cublas_checksum")
            if (
                type(computation.get(key)) in (bool, int, float)
                and (not isinstance(computation[key], float) or math.isfinite(computation[key]))
            )
            or (key == "device_uuid" and isinstance(computation.get(key), str) and len(computation[key]) <= 128)
        }
        for key in ("results", "cublas_results"):
            value = computation.get(key)
            if (
                isinstance(value, list)
                and len(value) <= 32
                and all(
                    type(item) in (int, float) and (not isinstance(item, float) or math.isfinite(item))
                    for item in value
                )
            ):
                selected[key] = value
        safe.setdefault("gpu", {})["computation"] = selected
    return safe


class _NativeNamespace:
    """Only native namespace capabilities may be issued or revoked by the Hub."""

    def grant(self, role, level):
        if self._native_capability_manager is None or level != "ro":
            raise CloudEnvError("server native storage requires the selected namespace read-only issuer")
        return self._native_capability_manager.issue(role)

    def _revoke(self, role):
        record = self.resource("access_rules", role)
        if record is None:
            return
        if record.get("provider") != "ceph-namespace-v1":
            raise CloudEnvError("native SQL does not permit unscoped Ceph consumer cleanup")
        manager = _namespace_manager(self.profile, self, record.get("binding"))
        return manager.revoke(role)

    def native_ceph_access(self, run):
        if self._native_capability_manager is None:
            raise CloudEnvError("native selected namespace issuer is unavailable")
        access = self._native_capability_manager.access(run["run_id"])
        return {
            "export": access["export"],
            "name": access["access_to"],
            "secret": access["access_key"],
            "fs_name": access["fs_name"],
        }

    def native_ceph_absent(self, record):
        manager = _namespace_manager(self.profile, self, record.get("binding"))
        manager.check_absent(record)

    def native_authorize_image(self):
        if not callable(self._native_authorize):
            raise CloudEnvError("native published image requires fresh server Hub authorization")
        self._native_authorize()


def _select_published(env, profile, approval, published):
    _published_storage_admission(profile, approval, env, published)
    env._native_approval_digest = _digest(approval)
    env._hub_published_image = {
        "project_id": profile["project_id"],
        "image_id": published["id"],
        "manifest_digest": published["manifest_digest"],
        "storage_binding": copy.deepcopy(published["storage_binding"]),
    }


async def _admit_launch(session, store, actor, published, request, *, action, instance_id, prepared):
    from palimpsest_hub.services.base_migrations import admit_launch
    from palimpsest_hub.services.layer_compositions import admit_launch as admit_composition

    decision = await admit_launch(
        session, store, actor, published, request, action=action, instance_id=instance_id, prepared=prepared[0]
    )
    summary = published.get("migration")
    if (decision is None and summary is not None) or (
        decision is not None and (summary is None or summary["verdict"] != decision.effective_risk)
    ):
        raise HTTPException(409, "Native migration report binding changed; HOLD")
    if request.get("restart_policy") == "unless-stopped":
        raise HTTPException(409, "Native execution does not support automatic workload restart")
    await admit_composition(
        session, store, actor, published, request, action=action, instance_id=instance_id, prepared=prepared[1]
    )
    return decision
