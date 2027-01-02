"""OpenStack and Ceph adapter. It deletes only resources that carry this run's marker."""

import json
import shlex
import subprocess
import threading
import time
import uuid

AUTH_TRIES, AUTH_WAIT_S = 10, 20
AUTH_TRANSIENT = ("timed out", "Could not find versioned identity", "Unable to establish")
BENIGN_WARNINGS = {"BLUESTORE_SLOW_OP_ALERT", "PG_NOT_DEEP_SCRUBBED"}
SCRUBBING = {"active+clean", "active+clean+scrubbing", "active+clean+scrubbing+deep"}  # routine, data is complete
SSH = ("ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes")


class Stop(Exception):
    """End the campaign: a bound was reached or an identity check failed."""


def ceph_argv(settings, args):
    """Command that runs one read-only Ceph query, quoted once more for every further SSH hop."""
    argv = [*settings.ceph_exec, *args]
    for hop in reversed(settings.ceph_hops):
        argv = [*SSH, hop, shlex.join(argv)]
    return argv


def _transient():
    import keystoneauth1.exceptions as ka
    import requests

    return (
        ka.connection.ConnectionError,
        ka.http.GatewayTimeout,
        ka.http.BadGateway,
        ka.http.ServiceUnavailable,
        requests.exceptions.ConnectionError,
    )


class WindowEnd(Stop):
    """Too little approved time is left for the next step."""


def until(observe, target, seconds=600, stopped=lambda: False):
    transient, end = _transient(), time.monotonic() + seconds
    while time.monotonic() < end:
        if stopped():
            raise Stop("interrupted")
        try:
            obj = observe()
        except transient:  # a brief API outage is re-observed, never treated as a state
            time.sleep(10)
            continue
        if obj.status.lower() == target:
            return obj
        if obj.status.lower() in ("error", "killed", "error_deleting"):
            raise RuntimeError(obj.status)
        time.sleep(2)
    raise TimeoutError(target)


def absence(get, identity):
    import openstack

    transient = _transient()
    for _ in range(120):
        try:
            get(identity)
        except openstack.exceptions.NotFoundException:
            return
        except transient:
            time.sleep(10)
            continue
        time.sleep(3)
    raise TimeoutError("absence not verified")


class Cloud:
    def __init__(self, settings, marker):
        self.settings, self.marker, self.local = settings, marker, threading.local()
        self.stopping = False  # set once, also by a signal handler: nothing may be created any more

    @property
    def c(self):
        """One authenticated connection per thread. Authentication changes nothing, so timeouts are retried."""
        if not hasattr(self.local, "conn"):
            for n in range(AUTH_TRIES):
                try:
                    self.local.conn = self.connect()
                    break
                except Exception as error:
                    if n == AUTH_TRIES - 1 or not any(t in str(error) for t in AUTH_TRANSIENT):
                        raise
                    time.sleep(AUTH_WAIT_S)
        return self.local.conn

    def connect(self):
        import openstack

        conn = openstack.connect(
            cloud=self.settings.cloud,
            interface=self.settings.interface,
            verify=True,
            api_timeout=60,
            connect_retries=8,
            block_storage_api_version="3.1",
        )
        conn.authorize()
        if uuid.UUID(conn.current_project_id).hex != self.settings.project_id:
            raise Stop("project mismatch")
        return conn

    # Observation

    def ceph(self, *args):
        raw = subprocess.check_output(
            ceph_argv(self.settings, [args[0], "--id", self.settings.ceph_client, *args[1:], "--format", "json"]),
            timeout=45,
        )
        return json.loads(raw)

    def storage_state(self):
        status = self.ceph("ceph", "status")
        states = {x["state_name"]: x["count"] for x in status["pgmap"]["pgs_by_state"]}
        return {"checks": sorted(status["health"]["checks"]), "pgs": states}

    def health(self):
        status = self.ceph("ceph", "status")
        checks, osds = sorted(status["health"]["checks"]), status["osdmap"]
        states = status["pgmap"]["pgs_by_state"]
        if (
            status["health"]["status"] not in {"HEALTH_OK", "HEALTH_WARN"}
            or set(checks) - BENIGN_WARNINGS - set(self.settings.allowed_health_warnings)
            or not states
            or any(x["state_name"] not in SCRUBBING for x in states)
            or not 0 < osds["num_osds"] == osds["num_up_osds"] == osds["num_in_osds"]
        ):
            raise RuntimeError(f"Ceph health changed: {checks}; PG states {states}")
        return checks

    def wait_health(self, seconds=1800, interval=120):
        end = time.monotonic() + seconds
        while True:
            try:
                return self.health()
            except (RuntimeError, subprocess.SubprocessError):
                if time.monotonic() + interval > end:
                    raise
            for _ in range(interval):
                if self.stopping:
                    raise Stop("interrupted")
                time.sleep(1)

    def flavor(self, builder):
        return self.settings.builder_flavor_id if builder else self.settings.consumer_flavor_id

    def builder_size(self):
        """The builder every arm uses. A smaller one, chosen for lack of quota, must be visible in the ledger."""
        flavor = self.c.compute.get_flavor(self.flavor(True))
        return {"flavor": flavor.id, "vcpus": flavor.vcpus, "ram_mib": flavor.ram}

    def preflight(self, *, builders, consumers, volumes, gib, snapshots):
        """Refuse a step whose peak does not fit the project quota. `gib` includes snapshots, as Cinder counts them."""
        warnings = self.wait_health()
        flavors = [(self.c.compute.get_flavor(self.flavor(b)), n) for b, n in ((True, builders), (False, consumers))]
        project = self.c.current_project_id
        compute = self.c.compute.get_quota_set(project, usage=True)
        storage = self.c.block_storage.get_quota_set(project, usage=True)
        need = (
            (compute, "instances", builders + consumers),
            (compute, "cores", sum(f.vcpus * n for f, n in flavors)),
            (compute, "ram", sum(f.ram * n for f, n in flavors)),
            (storage, "volumes", volumes),
            (storage, "gigabytes", gib),
            (storage, "snapshots", snapshots),
        )
        for quota, name, amount in need:
            limit, used = quota[name], quota.usage.get(name)
            if type(limit) is not int or type(used) is not int or (limit >= 0 and limit - used < amount):
                raise Stop(f"quota not available: {name}")
        return {"ceph_warnings": warnings}

    def console(self, sid):
        return self.c.compute.get_server_console_output(sid, length=180)["output"]

    def parent(self, vid):
        """Image or snapshot that a volume was cloned from, as RBD reports it."""
        return self.ceph("rbd", "info", f"{self.settings.volume_pool}/volume-{vid}").get("parent")

    def allocated(self, vid):
        """Allocated bytes of the volume and its snapshots, without the parent it was cloned from."""
        rows = self.ceph("rbd", "du", f"{self.settings.volume_pool}/volume-{vid}")["images"]
        return sum(int(r["used_size"]) for r in rows)

    def settled(self, vid):
        until(lambda: self.c.block_storage.get_volume(vid), "available", 900, lambda: self.stopping)

    def _mine(self, row, key):
        name = f"{self.marker}-{key}"
        return (
            row.project_id == self.c.current_project_id
            and (row.metadata or {}).get("palimpsest_proof") == self.marker
            and (key is None or row.name == name or row.name.startswith(name + "-"))
        )

    def owned_servers(self, key=None):
        return [s.id for s in self.c.compute.servers(details=True) if self._mine(s, key)]

    def owned_volumes(self, key=None):
        return [v.id for v in self.c.block_storage.volumes(details=True) if self._mine(v, key)]

    def owned_snapshots(self):
        return [s.id for s in self.c.block_storage.snapshots(details=True) if self._mine(s, None)]

    def owned_images(self, key=None):
        project = self.c.current_project_id
        images = self.c.image.images(owner=project, visibility="private")
        return [i.id for i in images if i.owner == project and self._image_name(i.name or "", key)]

    def _image_name(self, name, key):
        return name == f"{self.marker}-{key}" if key else name.startswith(self.marker + "-")

    # Creation

    def _wait(self, observe, target, seconds):
        return until(observe, target, seconds, lambda: self.stopping)

    def volume(self, name, size, image=None, snapshot=None):
        full = f"{self.marker}-{name}"
        origin = {"imageRef": image} if image else {"snapshot_id": snapshot} if snapshot else {}
        obj = self.c.block_storage.create_volume(
            name=full,
            size=size,
            volume_type=self.settings.volume_type_id,
            metadata={"palimpsest_proof": self.marker},
            **origin,
        )
        vid = str(uuid.UUID(obj.id))
        v = self._wait(lambda: self.c.block_storage.get_volume(vid), "available", 900)
        if (v.project_id, v.name, v.size, v.volume_type) != (
            self.c.current_project_id,
            full,
            size,
            self.settings.volume_type_name,
        ) or v.attachments:
            raise Stop("volume binding")
        return vid

    def readonly(self, vid):
        self.c.block_storage.set_volume_readonly(vid, True)

    def snapshot(self, vid):
        name = f"{self.marker}-snap"
        snap = self.c.block_storage.create_snapshot(
            volume_id=vid, name=name, metadata={"palimpsest_proof": self.marker}
        )
        sid = str(uuid.UUID(snap.id))
        s = self._wait(lambda: self.c.block_storage.get_snapshot(sid), "available", 900)
        if s.volume_id != vid or s.name != name:
            raise Stop("snapshot binding")
        return sid

    def server(self, key, user_data, volumes, begin, *, builder=False):
        mapping = [
            {
                "uuid": vid,
                "source_type": "volume",
                "destination_type": "volume",
                "boot_index": 0 if i == 0 else -1,
                "delete_on_termination": False,
            }
            for i, vid in enumerate(volumes)
        ]
        s = self.c.compute.create_server(
            name=f"{self.marker}-{key}",
            networks=[{"uuid": self.settings.network_id}],
            flavor_id=self.flavor(builder),
            user_data=user_data,
            block_device_mapping=mapping,
            metadata={"palimpsest_proof": self.marker},
        )
        sid = str(uuid.UUID(s.id))
        s = self._wait(lambda: self.c.compute.get_server(sid), "active", 750)
        if s.project_id != self.c.current_project_id or {x["id"] for x in s.attached_volumes} != set(volumes):
            raise Stop("guest binding")
        return sid, s.host_id, time.monotonic() - begin

    def attach(self, server, volume):
        self.c.compute.create_volume_attachment(server, volume_id=volume)

    def upload(self, volume, key, rec, deadline):
        """Cinder to Glance, raw. One fresh retry is allowed after a broken stream; its time counts.

        The caller deletes the image of a failed attempt after its measurement.
        """
        store, image = self.c.block_storage, self.c.image
        for attempt in (1, 2):
            deadline(0)
            self.settled(volume)
            reply = store.upload_volume_to_image(
                volume, f"{self.marker}-{key}", disk_format="raw", container_format="bare", visibility="private"
            )
            iid = str(uuid.UUID(reply["image_id"]))
            try:
                img = self._wait(lambda iid=iid: image.get_image(iid), "active", deadline(5400))
                if (
                    img.owner != self.c.current_project_id
                    or img.disk_format != "raw"
                    or not (img.direct_url or "").startswith("rbd://")
                ):
                    raise RuntimeError("golden raw RBD not proven")
                self.settled(volume)
                return iid, attempt
            except Exception as error:
                rec("upload_failed", id=key, attempt=attempt, image=iid, error=f"{type(error).__name__}: {error}"[:300])
                if isinstance(error, Stop):
                    raise
        raise RuntimeError("golden upload failed twice")

    # Deletion

    def delete_server(self, sid):
        if not self._mine(self.c.compute.get_server(sid), None):
            raise Stop("server ownership")
        self.c.compute.delete_server(sid, ignore_missing=False)
        absence(self.c.compute.get_server, sid)

    def delete_volume(self, vid):
        v = until(lambda: self.c.block_storage.get_volume(vid), "available", 600)
        if not self._mine(v, None) or v.attachments:
            raise Stop("volume ownership")
        self.c.block_storage.delete_volume(vid, ignore_missing=False)
        absence(self.c.block_storage.get_volume, vid)

    def delete_snapshot(self, sid):
        if not self._mine(self.c.block_storage.get_snapshot(sid), None):
            raise Stop("snapshot ownership")
        self.c.block_storage.delete_snapshot(sid, ignore_missing=False)
        absence(self.c.block_storage.get_snapshot, sid)

    def delete_image(self, iid, key):
        img = self.c.image.get_image(iid)
        if (img.owner, img.name, img.visibility) != (self.c.current_project_id, f"{self.marker}-{key}", "private"):
            raise Stop("image ownership")
        self.c.image.delete_image(iid, ignore_missing=False)
        absence(self.c.image.get_image, iid)
