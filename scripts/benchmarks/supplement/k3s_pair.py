"""Reduced C3: two-node k3s readiness by delivery method (cloudinit | golden RBD image | RO layer store).

5 rounds x 3 methods (cyclic Latin order) x 2 nodes = 30 measured VMs, plus one builder. Each case:
request -> both nodes Ready -> cross-node HTTP via cluster DNS + PVC write/read + pods on both nodes.
Same k3s v1.37.1+k3s1 binary and restart policy in every method. No replay. On a problem: VMs deleted,
volumes/image/snapshot retained (owner policy 2026-12-18). Success: everything deleted with 404 checks.
"""

import base64
import json
import os
import re
import secrets
import sys
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from rbd_pair import BASE, NETWORK, PROJECT, TYPE, absence, ceph, health, until, wait_health  # noqa: E402

CPU = "20de6a71-1b81-4d7a-a36e-57f57bf218a7"
VERSION = "v1.37.1+k3s1"
REL = "https://github.com/k3s-io/k3s/releases/download/v1.37.1%2Bk3s1/"
K3S_SHA = "92b94582eb7b34a8cf532e6006842b9ed215a6783cf56a3dd6271fd35243b2c0"
AIRGAP_SHA = "865b2a63ad7a63fc0db17b7fc2985bf4ae11d5ae93ca1472be6218d20aeb6b23"
METHODS = ("cloudinit", "golden", "layer")
ROUNDS = 5
BOOT_GIB, STORE_GIB = 20, 12
GUEST = (HERE / "k3s_guest.py").read_text()
SENTINEL = re.compile(r"C3RESULT ([A-Za-z0-9+/=]+)")
AUTH_WARNINGS = ("AUTH_INSECURE_CLIENT_KEY_TYPE", "AUTH_INSECURE_KEYS_ALLOWED", "AUTH_INSECURE_KEYS_CREATABLE")


class Stop(Exception):
    pass


def schedule():
    return [{"round": r, "method": METHODS[(r + i) % 3]} for r in range(ROUNDS) for i in range(3)]


class Campaign:
    def __init__(self, out, end, marker=None):
        import openstack

        self.openstack, self.out, self.end = openstack, Path(out), end
        self.marker = marker or "c3-" + uuid.uuid4().hex[:12]
        self.local, self.lock = threading.local(), threading.Lock()
        self.image = self.store = self.snapshot = None
        self.gold = self.gold_snap = None

    @property
    def c(self):
        if not hasattr(self.local, "conn"):
            conn = self.openstack.connect(connect_retries=8, cloud="openstack", interface="public", verify=True, api_timeout=60,
                                          block_storage_api_version="3.1")
            conn.authorize()
            if conn.current_project_id != PROJECT:
                raise Stop("project mismatch")
            self.local.conn = conn
        return self.local.conn

    def rec(self, event, **fields):
        with self.lock, (self.out / "ledger.jsonl").open("a") as f:
            print(json.dumps({"event": event, "marker": self.marker, "time_ns": time.time_ns(), **fields}, sort_keys=True), file=f, flush=True)
            os.fsync(f.fileno())

    def limit(self, seconds):
        remaining = self.end - 1800 - time.time()
        if remaining <= 0:
            raise Stop("window exhausted")
        return min(seconds, remaining)

    def volume(self, name, size, image=None, snapshot=None):
        full = f"{self.marker}-{name}"
        extra = {"imageRef": image} if image else {"snapshot_id": snapshot} if snapshot else {}
        v = self.c.block_storage.create_volume(name=full, size=size, volume_type=TYPE, metadata={"palimpsest_proof": self.marker}, **extra)
        vid = str(uuid.UUID(v.id))
        self.rec("volume", name=name, id=vid, size=size, image=image, snapshot=snapshot)
        v = until(lambda: self.c.block_storage.get_volume(vid), "available", self.limit(900))
        if v.project_id != PROJECT or v.name != full or v.size != size:
            raise Stop("volume binding")
        return vid

    def server(self, key, cfg, volumes, builder=False):
        cfg = {**cfg, "nonce": uuid.uuid4().hex}
        files = [{"path": "/opt/c3-input.json", "content": json.dumps(cfg), "permissions": "0600"},
                 {"path": "/opt/c3-guest.py", "content": GUEST, "permissions": "0600"}]
        payload = {"write_files": files, "runcmd": [["python3", "/opt/c3-guest.py"]]}
        if builder:
            payload.update(package_update=True, packages=["squashfs-tools", "cloud-guest-utils"])
        mapping = [{"uuid": v, "source_type": "volume", "destination_type": "volume", "boot_index": 0 if i == 0 else -1,
                    "delete_on_termination": False} for i, v in enumerate(volumes)]
        # The cloud can be out of 8 vCPU/16 GiB capacity (2026-12-18: 3 compute hosts down,
        # placement returned no candidates). NoValidHost is a definitive scheduling refusal,
        # so the errored server is deleted (404 verified) and a new request waits for capacity.
        while True:
            s = self.c.compute.create_server(name=f"{self.marker}-{key}", networks=[{"uuid": NETWORK}], flavor_id=CPU,
                                             user_data=base64.b64encode(("#cloud-config\n" + json.dumps(payload)).encode()).decode(),
                                             block_device_mapping=mapping, metadata={"palimpsest_proof": self.marker})
            sid = str(uuid.UUID(s.id))
            self.rec("server", key=key, id=sid)
            try:
                s = until(lambda sid=sid: self.c.compute.get_server(sid), "active", self.limit(900))
                break
            except RuntimeError:
                fault = (self.c.compute.get_server(sid).fault or {}).get("message", "")
                if "No valid host" not in fault or self.end - time.time() < 4 * 3600:
                    raise
                self.delete_server(sid)
                self.rec("no_capacity", key=key, fault=fault[:200])
                time.sleep(300)
        if s.project_id != PROJECT or {x["id"] for x in s.attached_volumes} != set(volumes):
            raise Stop("guest binding")
        ip = next(a["addr"] for net in s.addresses.values() for a in net if a.get("OS-EXT-IPS:type") == "fixed")
        return sid, cfg["nonce"], ip, s.host_id

    def result(self, sid, nonce, seconds):
        deadline = time.monotonic() + self.limit(seconds)
        while time.monotonic() < deadline:
            m = SENTINEL.search(self.c.compute.get_server_console_output(sid, length=200)["output"])
            if m:
                row = json.loads(zlib.decompress(base64.b64decode(m[1], validate=True)))
                if row["nonce"] != nonce:
                    raise Stop("nonce mismatch")
                return row, time.monotonic()
            time.sleep(3)
        raise TimeoutError("no guest result")

    def delete_server(self, sid):
        self.c.compute.delete_server(sid, ignore_missing=False)
        absence(self.c.compute.get_server, sid)
        self.rec("delete-server", id=sid)

    def delete_volume(self, vid):
        until(lambda: self.c.block_storage.get_volume(vid), "available", 600)
        self.c.block_storage.delete_volume(vid, ignore_missing=False)
        absence(self.c.block_storage.get_volume, vid)
        self.rec("delete-volume", id=vid)

    # ---- preparation -----------------------------------------------------
    def prepare(self):
        t = time.monotonic()
        build = self.volume("build", 40, BASE)
        self.gold = self.volume("gold", BOOT_GIB, BASE)
        self.store = self.volume("store", STORE_GIB)
        sid, nonce, _, _ = self.server("builder", {"arm": "builder", "gold": self.gold, "gold_gib": BOOT_GIB, "store": self.store,
                                                   "k3s_url": REL + "k3s", "k3s_sha": K3S_SHA,
                                                   "airgap_url": REL + "k3s-airgap-images-amd64.tar.zst", "airgap_sha": AIRGAP_SHA},
                                       [build], builder=True)
        for _ in range(150):
            if "C3ATTACH " + nonce in self.c.compute.get_server_console_output(sid, length=100)["output"]:
                break
            time.sleep(5)
        else:
            raise Stop("builder did not request volumes")
        for vid in (self.gold, self.store):
            self.c.compute.create_volume_attachment(sid, vid)
        row, _ = self.result(sid, nonce, 3600)
        self.rec("builder", **row)
        if not row["ok"]:
            raise Stop("builder failed: " + row.get("detail", row["error"]))
        self.delete_server(sid)
        self.delete_volume(build)
        for vid in (self.gold, self.store):
            until(lambda vid=vid: self.c.block_storage.get_volume(vid), "available")
        self.c.block_storage.set_volume_readonly(self.store, True)
        snap = self.c.block_storage.create_snapshot(volume_id=self.store, name=f"{self.marker}-store-snap", metadata={"palimpsest_proof": self.marker})
        self.snapshot = str(uuid.UUID(snap.id))
        self.rec("snapshot", id=self.snapshot)
        until(lambda: self.c.block_storage.get_snapshot(self.snapshot), "available", 900)
        # Golden source: a Cinder snapshot of the baked volume, cloned per node (RBD COW in
        # the volumes pool). Glance upload_volume_to_image failed 4/4 on 2026-12-17/18 with
        # HTTP 502 (Glance uWSGI socket timeout under Ceph slow ops), so it is not used.
        snap = self.c.block_storage.create_snapshot(volume_id=self.gold, name=f"{self.marker}-gold-snap",
                                                    metadata={"palimpsest_proof": self.marker})
        self.gold_snap = str(uuid.UUID(snap.id))
        self.rec("snapshot", id=self.gold_snap, role="gold")
        until(lambda: self.c.block_storage.get_snapshot(self.gold_snap), "available", 900)
        until(lambda: self.c.block_storage.get_volume(self.gold), "available", 600)
        self.rec("prepared", seconds=time.monotonic() - t, blob=row["blob"], blob_bytes=row["blob_bytes"],
                 golden_source="cinder-snapshot")
        return row

    # ---- measured cases --------------------------------------------------
    def case(self, spec, build):
        method = spec["method"]
        key = f"r{spec['round']}-{method}"
        wait_health(extra_warnings=AUTH_WARNINGS)
        token = secrets.token_hex(24)
        base_cfg = {"method": method, "token": token, "k3s_url": REL + "k3s", "k3s_sha": K3S_SHA, "airgap_sha": AIRGAP_SHA,
                    "blob": build["blob"], "blob_bytes": build["blob_bytes"]}
        gold = method == "golden"
        begin = time.monotonic()
        self.rec("case_start", key=key, **spec)

        def node_volumes(role):
            vols = [self.volume(f"{key}-{role}-boot", BOOT_GIB, image=None if gold else BASE,
                                snapshot=self.gold_snap if gold else None)]
            if method == "layer":
                store = self.volume(f"{key}-{role}-store", STORE_GIB, snapshot=self.snapshot)
                self.c.block_storage.set_volume_readonly(store, True)
                vols.append(store)
            return vols

        with ThreadPoolExecutor(2) as pool:
            srv_vols, agt_vols = pool.map(node_volumes, ("server", "agent"))
        volumes_s = time.monotonic() - begin
        srv, srv_nonce, srv_ip, srv_host = self.server(f"{key}-server", {**base_cfg, "arm": "server", "store": srv_vols[-1]}, srv_vols)
        agt, agt_nonce, _, agt_host = self.server(f"{key}-agent", {**base_cfg, "arm": "agent", "store": agt_vols[-1], "server_ip": srv_ip}, agt_vols)
        if gold:
            for vid in (srv_vols[0], agt_vols[0]):
                parent = (ceph("rbd", "--id", "cinder", "info", "volumes/volume-" + vid, "--format", "json").get("parent") or {})
                if (parent.get("image"), parent.get("snapshot")) != ("volume-" + self.gold, "snapshot-" + self.gold_snap):
                    raise Stop("unproven RBD clone")
        row, seen = self.result(srv, srv_nonce, 1500)
        total = seen - begin
        agent_row, _ = self.result(agt, agt_nonce, 120)
        self.rec("case", key=key, **spec, total_s=total, volumes_s=volumes_s, hosts=[srv_host, agt_host], server=row, agent=agent_row)
        if not row["ok"] or not agent_row["ok"]:
            raise Stop(f"{key} failed: " + (row.get("detail") or agent_row.get("detail") or ""))
        self.rec("valid", key=key, total_s=total)
        for sid in (srv, agt):
            self.delete_server(sid)
        for vid in srv_vols + agt_vols:
            self.delete_volume(vid)

    def owned(self):
        mine = lambda m: (m or {}).get("palimpsest_proof") == self.marker  # noqa: E731
        return ([s.id for s in self.c.compute.servers(details=True) if s.project_id == PROJECT and mine(s.metadata)],
                [v.id for v in self.c.block_storage.volumes(details=True) if v.project_id == PROJECT and mine(v.metadata)],
                [s.id for s in self.c.block_storage.snapshots(details=True) if mine(s.metadata)])

    def finish(self, problem):
        servers, volumes, snapshots = self.owned()
        for sid in servers:
            self.delete_server(sid)
        if problem:
            self.rec("retained_after_failure", volumes=volumes, snapshots=snapshots, image=self.image)
            return
        for vid in volumes:
            if vid not in (self.store, self.gold):
                self.delete_volume(vid)
        for snap in snapshots:
            self.c.block_storage.delete_snapshot(snap, ignore_missing=False)
            absence(self.c.block_storage.get_snapshot, snap)
        for vid in (self.store, self.gold):
            if vid:
                self.delete_volume(vid)
        if self.image:
            self.c.image.delete_image(self.image, ignore_missing=False)
            absence(self.c.image.get_image, self.image)
        self.rec("clean")

    def run(self):
        problem = True
        try:
            build = self.prepare()
            for spec in schedule():
                if self.end - time.time() < 2400:
                    self.rec("window_end_before", **spec)
                    break
                self.case(spec, build)
            problem = False
        except Stop as error:
            problem = "window exhausted" not in str(error)
            self.rec("stopped", detail=str(error)[:400])
            if problem:
                raise
        finally:
            self.finish(problem)


# ---- scheduled entry point -------------------------------------------------
ROOT = Path(os.environ.get("PALIMPSEST_C3_ROOT", Path.home() / ".local/share/palimpsest-proofs/supplement-20261215/k3s-20261219"))
LOCK = Path("/private/tmp/palimpsest-cohort-0343-window.lock")
# Owner decision 2026-12-18 ~01:20 KST: low-disk-load runs may overlap C8; finish before the 21:00Z controller apt band.
START, END = os.environ.get("PALIMPSEST_C3_WINDOW", "2026-12-17T16:00:00Z,2026-12-17T21:00:00Z").split(",")
MIN_REMAINING_S = 3 * 3600
PIN_FILES = ("k3s_pair.py", "k3s_guest.py", "rbd_pair.py")


def epoch(text):
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()


def _digest(path):
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _save(status, **fields):
    tmp = ROOT / "state.pending"
    with tmp.open("x") as stream:
        json.dump({"status": status, "observed": datetime.now(UTC).isoformat(), "window": [START, END], **fields}, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(ROOT / "state.json")


def main(argv):
    import subprocess

    os.umask(0o077)
    os.environ.setdefault("OS_CLIENT_CONFIG_FILE", str(Path.home() / "code/palimpsest/clouds.yaml"))
    pins = {name: _digest(HERE / name) for name in PIN_FILES}
    if argv == ["--write-pins"]:
        with (ROOT / "pins.json").open("x") as stream:
            json.dump(pins, stream, indent=2)
        return 0
    if argv == ["--verify-inputs"]:
        if pins != json.loads((ROOT / "pins.json").read_text()):
            raise SystemExit("pinned input changed")
        print("inputs verified; no provider calls")
        return 0
    if argv:
        raise SystemExit("unexpected argument")
    if time.time() < epoch(START):
        print("Early invocation; no claim, lock or provider operations", flush=True)
        return 0
    try:
        with (ROOT / "claim.json").open("x") as claim:
            json.dump({"claimed_unix": time.time(), "pid": os.getpid()}, claim)
    except FileExistsError:
        print("Prior attempt retained; no replay", flush=True)
        return 0
    latest = epoch(END) - MIN_REMAINING_S
    try:
        if pins != json.loads((ROOT / "pins.json").read_text()):
            raise Stop("pinned input changed; no automatic launch")
        fd = None  # no cohort lock: this window ends before the next serialized (CUDA) campaign
        try:
            while True:
                try:
                    warnings = health(extra_warnings=AUTH_WARNINGS)
                    break
                except (RuntimeError, subprocess.SubprocessError) as error:
                    print(f"Ceph admission refused: {error}"[:300], flush=True)
                    if time.time() + 120 > latest:
                        raise
                    time.sleep(120)
            out = ROOT / "campaign"
            out.mkdir(mode=0o700)
            campaign = Campaign(out, epoch(END))
            _save("running", marker=campaign.marker, warnings=warnings)
            campaign.run()
            _save("complete", marker=campaign.marker)
            return 0
        finally:
            if fd is not None:
                os.close(fd)
    except (Stop, RuntimeError, TimeoutError, OSError, ValueError) as error:
        _save("held_or_unverified", detail=f"{type(error).__name__}: {error}"[:400])
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
