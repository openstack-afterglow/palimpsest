"""B1 paired Cinder CPU/CUDA proof. Dedicated project, fixed campaign, no replay."""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
import time
import uuid
import zlib
from datetime import datetime, timezone
from pathlib import Path

import openstack
from rbd_pair import BASE, NETWORK, PROJECT, TYPE, absence, ceph, health, until, wait_health

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "src"))
from palimpsest_local.benchmark_scenario_workloads import _python_argv  # noqa: E402

CPU = "20de6a71-1b81-4d7a-a36e-57f57bf218a7"
GPU = "74ce1cbf-68a2-539d-b323-9f9a3d6af59a"
CUDA_BASE = "30d2812f-834c-42da-8292-c04c183ee140"
CUDA_BOOT_GIB = 20
# The C8 grant in force when this comparison was prepared (UTC).
C8_RESERVED = (
    ("2026-12-17T11:00:00Z", "2026-12-17T21:00:00Z"),
    ("2026-12-17T22:30:00Z", "2026-12-18T09:00:00Z"),
)
END = 1797372000
CPU_RESUME_END = datetime.fromisoformat("2026-12-17T10:50:00+00:00").timestamp()
CPU_RESUME_MARKER = "bt-bbed8b5dfefe"
CPU_AUTH_WARNINGS = (
    "AUTH_INSECURE_CLIENT_KEY_TYPE",
    "AUTH_INSECURE_KEYS_ALLOWED",
    "AUTH_INSECURE_KEYS_CREATABLE",
)
GUEST = Path(__file__).with_name("torch_guest.py").read_bytes()


def cuda_window(start, end, now):
    def parse(value):
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()

    start, end = parse(start), parse(end)
    if not start <= now <= end - 10800:
        raise ValueError("CUDA comparison needs three hours remaining in an approved window")
    if any(start < parse(reserved_end) and parse(reserved_start) < end for reserved_start, reserved_end in C8_RESERVED):
        raise ValueError("CUDA comparison window overlaps the reserved C8 operations window")
    return end


def cuda_proof(proof):
    return (
        proof["cuda_available"]
        and proof["device_count"] == 1
        and proof["cuda_runtime"] == "12.6"
        and proof["compute_capability"] == [8, 6]
        and proof["cuda_allocated_bytes"] > 0
        and proof["synchronization_count"] == 11
        and re.search(r"\bRTX 3060(?: LHR)?$", proof["device_name"], re.IGNORECASE) is not None
    )


def xml_mode(server, store):
    sid = str(uuid.UUID(server))
    vid = str(uuid.UUID(store))
    ssh = ["ssh", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oConnectTimeout=7", "wireguard-dmslab"]
    query = f'sudo -n bash -c "source /etc/kolla/admin-openrc.sh && /etc/kolla/.venv/bin/openstack server show {sid} -f value -c OS-EXT-SRV-ATTR:host"'
    host = subprocess.check_output([*ssh, query], text=True, timeout=25, stderr=subprocess.DEVNULL).strip()
    if not re.fullmatch(r"dms-compute[0-9]+", host):
        raise ValueError("compute mapping unavailable")
    # Only a boolean status leaves the compute node. Never persist XML.
    import shlex

    extract = f"""import sys,xml.etree.ElementTree as et
root=et.parse(sys.stdin)
if root.findtext('uuid')!='{sid}':raise ValueError()
disk,=[d for d in root.findall('./devices/disk') if d.findtext('serial')=='{vid}' or d.find('source') is not None and d.find('source').get('name')=='volumes/volume-{vid}']
print('readonly' if disk.find('readonly') is not None else 'no-readonly-element')"""
    command = f"sudo -n docker exec nova_libvirt virsh dumpxml {sid} | python3 -c " + shlex.quote(extract)
    return subprocess.check_output(
        [*ssh, "ssh -oBatchMode=yes -oStrictHostKeyChecking=yes " + host + " " + shlex.quote(command)],
        text=True,
        timeout=30,
        stderr=subprocess.DEVNULL,
    ).strip()


class Trial:
    def __init__(self, out, gpu, marker=None, *, cpu_window=False, end=None):
        self.out = out
        self.gpu = gpu
        self.base = CUDA_BASE if gpu else BASE
        self.label = "torch-cuda" if gpu else "torch-cpu"
        self.marker = marker or "bt-" + uuid.uuid4().hex[:12]
        self.end = end if end is not None else (CPU_RESUME_END if cpu_window else END)
        self.boot_gib = CUDA_BOOT_GIB if gpu else 40
        # Owner-approved exception for the three AUTH_INSECURE checks: CPU window (2026-12-17) and CUDA run-window (2026-12-18).
        self.auth_warnings = CPU_AUTH_WARNINGS if cpu_window or gpu else ()
        self.vols = {}
        self.server = None
        self.image = None
        self.pending = None
        self.c = openstack.connect(connect_retries=8, 
            cloud="openstack", interface="public", verify=True, api_timeout=60, block_storage_api_version="3.1"
        )
        self.c.authorize()
        if self.c.current_project_id != PROJECT:
            raise ValueError("project mismatch")
        checks = health(extra_warnings=self.auth_warnings)
        if marker is None:
            self.record(
                "begin",
                scenario=self.label,
                guest=hashlib.sha256(GUEST).hexdigest(),
                health=checks,
                cutoff=self.end,
                boot_gib=self.boot_gib,
                warning_exception=self.auth_warnings,
            )

    def record(self, event, **kw):
        with (self.out / "ledger.jsonl").open("a") as f:
            print(json.dumps(dict(event=event, marker=self.marker, time_ns=time.time_ns(), **kw)), file=f, flush=True)
            os.fsync(f.fileno())
        print(self.label, event, flush=True)

    def intent(self, op, **kw):
        if self.pending:
            raise RuntimeError("uncertain " + self.pending)
        if not op.startswith("delete") and time.time() > self.end - 2700:
            raise RuntimeError("maintenance cutoff")
        self.record("intent", op=op, **kw)
        self.pending = op

    def ack(self, **kw):
        self.record(self.pending, **kw)
        self.pending = None

    def measure_limit(self, seconds):
        remaining = self.end - 1800 - time.time()
        if remaining <= 0:
            raise TimeoutError("measurement deadline; begin cleanup")
        return min(seconds, remaining)

    def volume(self, key, size, image=None):
        name = self.marker + "-" + key
        self.intent("volume", name=name, size=size, image=image)
        obj = self.c.block_storage.create_volume(
            name=name,
            size=size,
            volume_type=TYPE,
            metadata={"palimpsest_proof": self.marker},
            **({"imageRef": image} if image else {}),
        )
        vid = str(uuid.UUID(obj.id))
        self.vols[key] = vid
        self.ack(id=vid, key=key)
        v = until(lambda: self.c.block_storage.get_volume(vid), "available", self.measure_limit(900))
        if v.project_id != PROJECT or v.name != name or v.attachments or v.size != size or v.volume_type != "ceph_hdd":
            raise RuntimeError("volume binding")
        if image:
            info = ceph("rbd", "--id", "cinder", "info", "volumes/volume-" + vid, "--format", "json")
            parent = info.get("parent") or {}
            self.record("clone", key=key, parent=parent)
            if parent.get("pool") != "images" or parent.get("image") != image or not parent.get("snapshot"):
                raise RuntimeError("unproven RBD clone")
        return vid

    def launch(self, key, cfg):
        arm = cfg["arm"]
        cfg["nonce"] = uuid.uuid4().hex
        flavor = GPU if self.gpu and arm != "builder" else CPU
        files = [
            dict(path="/opt/b1-input.json", content=json.dumps(cfg), permissions="0600"),
            dict(path="/opt/b1-guest.py", content=GUEST.decode(), permissions="0600"),
        ]
        payload = {"write_files": files, "runcmd": [["python3", "/opt/b1-guest.py"]]}
        if arm == "builder":
            payload.update(package_update=True, packages=["python3-venv", "squashfs-tools", "cloud-guest-utils"])
        ud = base64.b64encode(("#cloud-config\n" + json.dumps(payload)).encode()).decode()
        mapping = [
            dict(
                uuid=self.vols[key],
                source_type="volume",
                destination_type="volume",
                boot_index=0,
                delete_on_termination=False,
            )
        ]
        if arm == "layer":
            mapping.append(
                dict(
                    uuid=self.vols["store"],
                    source_type="volume",
                    destination_type="volume",
                    boot_index=-1,
                    delete_on_termination=False,
                )
            )
        self.intent("server", key=key, arm=arm, flavor=flavor)
        begin = time.monotonic()
        request = time.time_ns()
        server = self.c.compute.create_server(
            name=self.marker + "-" + key,
            networks=[{"uuid": NETWORK}],
            flavor_id=flavor,
            user_data=ud,
            block_device_mapping=mapping,
            metadata={"palimpsest_proof": self.marker},
        )
        sid = str(uuid.UUID(server.id))
        self.server = (sid, key)
        self.ack(id=sid, key=key)
        s = until(lambda: self.c.compute.get_server(sid), "active", self.measure_limit(750))
        if (
            s.project_id != PROJECT
            or s.metadata.get("palimpsest_proof") != self.marker
            or {x["id"] for x in s.attached_volumes} != {x["uuid"] for x in mapping}
        ):
            raise RuntimeError("guest binding")
        active = time.monotonic() - begin
        self.record("active", key=key, host=s.host_id, seconds=active, flavor=s.flavor.get("original_name"))
        if arm == "builder":
            # Nova ACTIVE precedes Linux root selection. Do not expose a
            # duplicate root UUID until the builder itself requests hotplug.
            for _ in range(150):
                text = self.c.compute.get_server_console_output(sid, length=100)["output"]
                if "B1ATTACH " + cfg["nonce"] in text:
                    break
                time.sleep(5)
            else:
                raise TimeoutError("builder did not request volumes")
            for role in ("gold", "store"):
                self.intent("attach", role=role)
                self.c.compute.create_volume_attachment(sid, self.vols[role])
                self.ack(role=role)
        deadline = time.time() + self.measure_limit(3600 if arm == "builder" else 1000)
        while time.time() < deadline:
            text = self.c.compute.get_server_console_output(sid, length=180)["output"]
            seen = time.monotonic()
            m = re.search(r"B1RESULT ([A-Za-z0-9+/=]+)", text)
            if m:
                row = json.loads(zlib.decompress(base64.b64decode(m[1], validate=True)))
                if row["nonce"] != cfg["nonce"] or row["arm"] != arm:
                    raise RuntimeError("nonce mismatch")
                row.update(request_ns=request, observed_s=seen - begin, active_s=active, host=s.host_id, key=key)
                self.record("guest", **row)
                if not row["ok"]:
                    raise RuntimeError("guest failed: " + row["error"])
                return row
            time.sleep(3)
        raise TimeoutError("no completed guest proof")

    def release(self):
        sid, key = self.server
        s = self.c.compute.get_server(sid)
        if (
            s.project_id != PROJECT
            or s.name != self.marker + "-" + key
            or s.metadata.get("palimpsest_proof") != self.marker
        ):
            raise RuntimeError("server ownership")
        if {x["id"] for x in s.attached_volumes} - set(self.vols.values()):
            raise RuntimeError("foreign attachment")
        self.intent("delete-server", id=sid)
        self.c.compute.delete_server(sid, ignore_missing=False)
        absence(self.c.compute.get_server, sid)
        self.ack(id=sid)
        self.server = None

    def remove(self, key):
        vid = self.vols[key]
        v = until(lambda: self.c.block_storage.get_volume(vid), "available", 600)
        if (
            v.project_id != PROJECT
            or v.name != self.marker + "-" + key
            or v.attachments
            or v.metadata.get("palimpsest_proof") != self.marker
        ):
            raise RuntimeError("volume ownership")
        self.intent("delete-volume", id=vid)
        self.c.block_storage.delete_volume(vid, ignore_missing=False)
        absence(self.c.block_storage.get_volume, vid)
        self.ack(id=vid)
        del self.vols[key]

    def retain_after_failure(self, error):
        """Owner policy (2026-12-18): on failure delete only this campaign's VMs; keep volumes and image for troubleshooting."""
        deleted = []
        for s in self.c.compute.servers(details=True):
            if s.project_id == PROJECT and (s.metadata or {}).get("palimpsest_proof") == self.marker and s.name.startswith(self.marker):
                self.c.compute.delete_server(s.id, ignore_missing=True)
                absence(self.c.compute.get_server, s.id)
                deleted.append(s.id)
        self.server = None
        self.record(
            "retained_after_failure",
            error=f"{type(error).__name__}: {error}"[:400],
            pending=self.pending,
            deleted_servers=deleted,
            volumes=dict(self.vols),
            image=self.image,
        )

    def finish(self):
        if self.pending:
            raise RuntimeError("inspect uncertain action: " + self.pending)
        if self.server:
            self.release()
        for key in list(self.vols):
            self.remove(key)
        if self.image:
            i = self.c.image.get_image(self.image)
            if i.owner != PROJECT or i.name != self.marker + "-gold" or i.visibility != "private":
                raise RuntimeError("image ownership")
            self.intent("delete-image", id=i.id)
            self.c.image.delete_image(i.id, ignore_missing=False)
            absence(self.c.image.get_image, i.id)
            self.ack(id=i.id)
        self.record("clean")

    def execute(self):
        t = time.monotonic()
        self.volume("build", 40, BASE)
        gold = self.volume("gold", self.boot_gib, self.base)
        store = self.volume("store", 12)
        ver, sha = (
            ("cu126", "ce6e6a1f4803ad62d1fe51cec3fe5ca14bcd8bc7cace7b09d5590f8147fa16ad")
            if self.gpu
            else ("cpu", "cb9a8ba8137ab24e36bf1742cb79a1294bd374db570f09fc15a5e1318160db4e")
        )
        wheel = f"https://download-r2.pytorch.org/whl/{ver}/torch-2.8.0%2B{ver}-cp312-cp312-manylinux_2_28_x86_64.whl#sha256={sha}"
        build = self.launch("build", dict(arm="builder", gold=gold, gold_gib=self.boot_gib, store=store, wheel=wheel))
        self.release()
        self.remove("build")
        for vid in (store, gold):
            until(lambda vid=vid: self.c.block_storage.get_volume(vid), "available")
        self.intent("store-ro")
        self.c.block_storage.set_volume_readonly(store, True)
        self.ack()
        if str(self.c.block_storage.get_volume(store).metadata.get("readonly")).lower() != "true":
            raise RuntimeError("store not marked readonly")
        self.intent("upload", volume=gold)
        resp = self.c.block_storage.upload_volume_to_image(
            gold, self.marker + "-gold", disk_format="raw", container_format="bare", visibility="private"
        )
        self.image = str(uuid.UUID(resp["image_id"]))
        self.ack(id=self.image)
        self.consume(build, time.monotonic() - t)

    def consume(self, build, prep_elapsed):
        store = self.vols["store"]
        ver = "cu126" if self.gpu else "cpu"
        started = time.monotonic()
        try:
            img = until(lambda: self.c.image.get_image(self.image), "active", self.measure_limit(5400))
        except openstack.exceptions.NotFoundException:
            # Cinder deletes the image when its upload stream fails (Glance 502, 2026-12-17/18).
            # A 404 is definitive, so exactly one fresh upload cannot duplicate anything.
            self.record("upload_failed", id=self.image)
            self.image = None
            gold = self.vols["gold"]
            until(lambda: self.c.block_storage.get_volume(gold), "available", self.measure_limit(900))
            self.intent("upload", volume=gold, attempt=1)
            resp = self.c.block_storage.upload_volume_to_image(
                gold, self.marker + "-gold", disk_format="raw", container_format="bare", visibility="private"
            )
            self.image = str(uuid.UUID(resp["image_id"]))
            self.ack(id=self.image)
            img = until(lambda: self.c.image.get_image(self.image), "active", self.measure_limit(5400))
        until(lambda: self.c.block_storage.get_volume(self.vols["gold"]), "available", self.measure_limit(240))
        if (
            img.owner != PROJECT
            or img.visibility != "private"
            or img.disk_format != "raw"
            or not (img.direct_url or "").startswith("rbd://")
        ):
            raise RuntimeError("golden raw RBD not proven")
        if prep_elapsed is None:
            self.record("prepared", preparation_not_remeasured=True, bytes=img.size)
        else:
            self.record("prepared", seconds=prep_elapsed + time.monotonic() - started, bytes=img.size)
        argv = _python_argv(self.label, dict(timeout_seconds=300, matrix_size=1024, iterations=10))
        for rep in range(5):
            for arm in ("golden", "layer")[:: 1 if rep % 2 == 0 else -1]:
                if time.time() > self.end - 2700:
                    raise RuntimeError("maintenance cutoff")
                key = f"{arm}-{rep}"
                self.record("start", key=key, health=wait_health(extra_warnings=self.auth_warnings))
                begin = time.monotonic()
                self.volume(key, self.boot_gib, self.image if arm == "golden" else self.base)
                row = self.launch(
                    key, dict(arm=arm, argv=argv, store=store, blob=build["blob"], blob_bytes=build["blob_bytes"])
                )
                duration = time.monotonic() - begin
                proof = row["proof"]
                device = "cuda:0" if self.gpu else "cpu"
                if not (
                    proof["success"]
                    and proof["framework_version"] == "2.8.0+" + ver
                    and proof["tensor_device"] == device
                    and proof["iterations"] == 10
                    and proof["checked_elements"] == 1024**2
                    and proof["checksum"] == 2 * 1024**3
                    and proof["max_abs_error"] == 0
                ):
                    raise RuntimeError("workload mismatch")
                if self.gpu and not cuda_proof(proof):
                    raise RuntimeError("GPU mismatch")
                self.record("valid", key=key, total_s=duration)
                if arm == "layer":
                    try:
                        mode = xml_mode(self.server[0], store)
                    except (subprocess.SubprocessError, ValueError) as e:
                        mode = "unknown:" + type(e).__name__
                    self.record("xml", key=key, mode=mode)
                self.release()
                self.remove(key)
                until(lambda: self.c.block_storage.get_volume(store), "available")


def resume(out, gpu, *, cpu_window=False):
    rows = [json.loads(line) for line in (out / "ledger.jsonl").read_text().splitlines()]
    first = rows[0]
    marker = first["marker"]
    if cpu_window and (gpu or marker != CPU_RESUME_MARKER):
        raise ValueError("CPU window is bound to the original CPU campaign")
    if (
        not re.fullmatch(r"bt-[a-f0-9]{12}", marker)
        or first["scenario"] != ("torch-cuda" if gpu else "torch-cpu")
        or first["guest"] != hashlib.sha256(GUEST).hexdigest()
        or any(row["marker"] != marker for row in rows)
        or rows[-1]["event"] != "upload"
        or any(row["event"] in {"prepared", "resume", "start", "valid"} for row in rows)
    ):
        raise ValueError("not a resumable pre-consumption upload")
    (build,) = [row for row in rows if row["event"] == "guest" and row["arm"] == "builder" and row["ok"]]
    (builder,) = [row["id"] for row in rows if row["event"] == "server"]
    if not any(row["event"] == "delete-server" and row["id"] == builder for row in rows):
        raise ValueError("builder cleanup missing")
    trial = Trial(out, gpu, marker, cpu_window=cpu_window)
    trial.image = str(uuid.UUID(rows[-1]["id"]))
    for key in ("gold", "store"):
        (row,) = [row for row in rows if row["event"] == "volume" and row["key"] == key]
        vid = str(uuid.UUID(row["id"]))
        v = trial.c.block_storage.get_volume(vid)
        if (
            v.project_id != PROJECT
            or (v.metadata or {}).get("palimpsest_proof") != marker
            or v.name != marker + "-" + key
            or v.attachments
        ):
            raise ValueError("resume volume ownership")
        trial.vols[key] = vid
    store = trial.c.block_storage.get_volume(trial.vols["store"])
    image = trial.c.image.get_image(trial.image)
    if (
        image.status != "active"
        or store.status != "available"
        or trial.c.block_storage.get_volume(trial.vols["gold"]).status != "available"
        or str(store.metadata.get("readonly")).lower() != "true"
        or image.owner != PROJECT
        or image.name != marker + "-gold"
        or image.visibility != "private"
    ):
        raise ValueError("resume artifact eligibility")
    trial.record("resume", image_status=image.status, cutoff=trial.end, warning_exception=trial.auth_warnings)
    try:
        trial.consume(build, None)
    finally:
        trial.finish()


if __name__ == "__main__":
    os.umask(0o077)
    out = Path(sys.argv[1])
    if len(sys.argv) == 4 and sys.argv[3] in ("resume", "resume-cpu-quiet"):
        scoped = sys.argv[3] == "resume-cpu-quiet"
        end = CPU_RESUME_END if scoped else END
        if sys.argv[2] != "cpu" or time.time() > end - 5400:
            raise SystemExit("outside admission")
        resume(out, sys.argv[2] == "cuda", cpu_window=scoped)
        raise SystemExit(0)
    if sys.argv[2:] == ["cpu"] and time.time() <= END - 5400:
        gpu, end = False, END
    elif len(sys.argv) == 6 and sys.argv[2:4] == ["cuda", "run-window"]:
        try:
            end = cuda_window(sys.argv[4], sys.argv[5], time.time())
        except ValueError as error:
            raise SystemExit(str(error)) from None
        gpu = True
    else:
        raise SystemExit("outside admission; CUDA requires run-window START_UTC END_UTC")
    out.mkdir(mode=0o700, exist_ok=False)
    trial = Trial(out, gpu, end=end)
    try:
        trial.execute()
    except BaseException as error:
        trial.retain_after_failure(error)
        raise
    trial.finish()
