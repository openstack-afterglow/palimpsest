"""Two-node k3s delivery comparison. `plan` is offline; `run OUT HOURS` needs an approved window.

Restart with the same OUT to resume; use a fresh OUT for a new campaign.
OUT/PAUSE or a PAUSE next to this script holds new builds and cases.
"""

import argparse
import base64
import binascii
import ipaddress
import json
import logging
import math
import os
import re
import runpy
import secrets
import threading
import time
import uuid
import zlib
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cond
import rounds
import small
from cold import BOOT, BUILD_FLAVOR, BUILD_GIB, STORE
from k3s_node_guest import ANSWER, ROLES
from small import EXP, ROOT, b4

METHODS = ("install", "golden", "layer")
ROUNDS, MAX_FAILURES, MAX_FAILED_ROUNDS = 10, 9, 3
CONSUMER_FLAVOR = "783c0eda-08f5-4233-8ddf-c142cfa0ff76"
VERSION = "v1.37.1+k3s1"
RELEASE = "https://github.com/k3s-io/k3s/releases/download/v1.37.1%2Bk3s1/"
BINARY_SHA = "92b94582eb7b34a8cf532e6006842b9ed215a6783cf56a3dd6271fd35243b2c0"
AIRGAP_SHA = "865b2a63ad7a63fc0db17b7fc2985bf4ae11d5ae93ca1472be6218d20aeb6b23"
CASE_S, BUILD_S, POLL_S = 2700, 3600, 3
GOLD_KEY, ART_KEY = "golden-upload", "prep"
TOKEN_PATH = "/run/k3s-delivery/token"
STAGES = ("server_ready", "agent_ready", "first_result")
STAGE = re.compile(r"K3SSTAGE ([0-9a-f]{32}) (server_ready|agent_ready|first_result) (\d+\.\d+)")
MARKER = re.compile(r"k3sd-[0-9a-f]{16}")
CHECKSUM = re.compile(r"[0-9a-f]{64}")


def schedule():
    return [
        {"round": r + 1, "method": METHODS[(r + i) % len(METHODS)]} for r in range(ROUNDS) for i in range(len(METHODS))
    ]


def key_for(spec):
    return f"r{spec['round']:02d}-{spec['method']}"


def quota(builder):
    if builder:
        return dict(
            instances=1, cores=8, ram=16384, volumes=3, gigabytes=BUILD_GIB + BOOT + STORE, snapshots=1, ports=1
        )
    return dict(instances=2, cores=4, ram=16384, volumes=4, gigabytes=2 * (BOOT + STORE), snapshots=0, ports=2)


def plan():
    consumer = quota(False)
    consumer["volumes"] += 2
    consumer["gigabytes"] += BOOT + 2 * STORE  # retained source and snapshot (Cinder counts snapshot GiB)
    consumer["snapshots"] = 1
    builder = quota(True)
    return {
        "version": VERSION,
        "cases": len(schedule()),
        "schedule": schedule(),
        "consumer_vms": 2 * len(schedule()),
        "builder_quota": builder,
        "consumer_quota_with_artifacts": consumer,
        "peak_quota": {k: max(builder[k], consumer[k]) for k in builder},
        "glance": {"private_images": 1, "gib": BOOT},
    }


def proofs(text):
    """Decode any intact one of the three guest copies."""
    for match in b4.SENTINEL.finditer(text):
        try:
            data = base64.b64decode(match[1], validate=True)
            decoder = zlib.decompressobj()
            raw = decoder.decompress(data, 65536)
            if not decoder.eof:
                continue
            row = json.loads(raw)
        except (binascii.Error, zlib.error, ValueError):
            continue
        if isinstance(row, dict):
            yield row


def console_evidence(text, secret, *payloads):
    # After restart the old secret is unavailable. Only fixed protocol fields survive.
    clean = []
    for line in text.splitlines():
        if "B1RESULT" in line:
            for row in proofs(line):
                safe = {
                    k: row[k]
                    for k in (
                        "role",
                        "method",
                        "ok",
                        "phase",
                        "error",
                        "answer",
                        "pvc",
                        "dns_http",
                        "ready",
                        "pods",
                        "version",
                        "attached_ro",
                        "blob_bytes",
                        "why",
                        "images",
                    )
                    if k in row
                }
                if secret is None:
                    safe = {
                        k: v
                        for k, v in safe.items()
                        if (
                            type(v) is bool
                            or (k == "role" and v in ("builder", *ROLES))
                            or (k == "method" and v in ("build", *METHODS))
                        )
                    }
                clean.append("B1RESULT " + json.dumps(safe, ensure_ascii=True, sort_keys=True))
        elif secret is not None or STAGE.fullmatch(line) or re.fullmatch(r"B1ATTACH [0-9a-f]{32}", line):
            clean.append(line)
    out = "\n".join(clean)
    for value in payloads:
        out = out.replace(value, "[redacted cloud-init data]")
    if secret:
        for value in (secret, base64.b64encode(secret.encode()).decode().rstrip("=")):
            out = re.sub(r"\s*".join(map(re.escape, value)), "[redacted]", out, flags=re.IGNORECASE)
        # Drop opaque chunks e.g. a wrapped or partial base64 cloud-init payload.
        out = re.sub(r"[A-Za-z0-9+/=]{64,}", "[redacted opaque data]", out)
    return out + "\n"


def read_ledger(path):
    if not path.exists():
        return []
    with path.open("rb+") as stream:
        rows = []
        while line := stream.readline():
            if not line.endswith(b"\n"):
                stream.truncate(stream.tell() - len(line))
                break
            rows.append(json.loads(line))
        return rows


def stop_reason(results):
    failures = Counter(r["round"] for r in results.values() if not r["ok"])
    streak = 0
    for r in range(1, ROUNDS + 1):
        if not all(key_for({"round": r, "method": method}) in results for method in METHODS):
            break
        # A round fails if any of its cases fails: it doesn't supply a complete paired block.
        streak = streak + 1 if failures[r] else 0
        if streak == MAX_FAILED_ROUNDS:
            return "3 consecutive failed rounds"
    if sum(failures.values()) >= MAX_FAILURES:
        return "9 failed cases"
    return None


class Cloud(cond.Cloud):
    """Reuse the pinned Cinder/Glance/ownership helpers; select internal endpoints on this adapter."""

    @property
    def c(self):
        if not hasattr(self.local, "conn"):
            import openstack

            conn = openstack.connect(
                connect_retries=2,
                cloud="openstack",
                interface="internal",
                verify=True,
                api_timeout=45,
                block_storage_api_version="3.1",
            )
            conn.authorize()
            if conn.current_project_id != self.bench.PROJECT:
                raise b4.Stop("project mismatch")
            self.local.conn = conn
        return self.local.conn

    def preflight(self, builder):
        c = self.c
        project = c.current_project_id
        flavor = c.compute.get_flavor(BUILD_FLAVOR if builder else CONSUMER_FLAVOR)
        if (flavor.vcpus, flavor.ram) != ((8, 16384) if builder else (2, 8192)):
            raise b4.Stop("unexpected flavor")
        compute = c.compute.get_quota_set(project, usage=True)
        storage = c.block_storage.get_quota_set(project, usage=True)
        network = c.network.get_quota(project, details=True)
        for name, amount in quota(builder).items():
            if not amount:
                continue
            if name == "ports":
                port = network.ports
                limit, used = port["limit"], port["used"] + port["reserved"]
            else:
                limits = compute if name in ("instances", "cores", "ram") else storage
                limit, used = limits[name], limits.usage[name]
                used += (getattr(limits, "reserved", None) or {}).get(name, 0)
            if type(limit) is not int or type(used) is not int or (limit >= 0 and limit - used < amount):
                raise RuntimeError("quota unavailable")

    def launch(self, key, data, volumes, seconds, *, builder=False):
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
        c = self.c.compute
        name = f"{self.marker}-{key}"
        try:
            sid = c.create_server(
                name=name,
                networks=[{"uuid": self.bench.NETWORK}],
                flavor_id=BUILD_FLAVOR if builder else CONSUMER_FLAVOR,
                user_data=data,
                block_device_mapping=mapping,
                metadata={"palimpsest_proof": self.marker},
            ).id
        except Exception as error:
            # The request may have been accepted all the same. It is never sent twice: that could make two servers.
            if (getattr(error, "status_code", None) or 500) < 500:
                raise
            sid = self.accepted(key)
            if sid is None:
                raise
        sid = str(uuid.UUID(sid))
        s = self.bench.until(lambda: c.get_server(sid), "active", seconds)
        if (
            s.project_id != self.bench.PROJECT
            or s.name != name
            or s.metadata.get("palimpsest_proof") != self.marker
            or {x["id"] for x in s.attached_volumes} != set(volumes)
        ):
            raise b4.Stop("guest binding")
        ips = (
            ipaddress.ip_address(a["addr"])
            for values in s.addresses.values()
            for a in values
            if a.get("OS-EXT-IPS:type") == "fixed"
        )
        ip = next(ip for ip in ips if ip.version == 4)
        return sid, s.host_id, str(ip)

    def accepted(self, key, tries=6, pause=5):
        for _ in range(tries):
            time.sleep(pause)
            try:
                if sid := self.find("server", key):
                    return sid
            except Exception:  # noqa: S112 - the same outage; looked for again
                continue
        return None

    def fault(self, key):
        """Why Nova put a server into ERROR, without addresses or identifiers."""
        try:
            sid = self.find("server", key)
            message = ((self.c.compute.get_server(sid).fault or {}).get("message") or "") if sid else ""
        except Exception:
            return None
        return re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}|\d+\.\d+\.\d+\.\d+", "[id]", message)[:200] or None

    def console(self, sid):
        return self.c.compute.get_server_console_output(sid, length=1000)["output"]

    def resources(self, kind, prefix=""):
        name = f"{self.marker}-{prefix}"
        if kind == "image":
            return {
                r.name: r.id
                for r in self.c.image.images(visibility="private")
                if r.name.startswith(name) and r.owner == self.bench.PROJECT and r.visibility == "private"
            }
        proxy, method = {
            "server": (self.c.compute, "servers"),
            "volume": (self.c.block_storage, "volumes"),
            "snapshot": (self.c.block_storage, "snapshots"),
        }[kind]
        return {
            r.name: r.id
            for r in getattr(proxy, method)(details=True)
            if r.name.startswith(name)
            and (r.metadata or {}).get("palimpsest_proof") == self.marker
            and (kind == "snapshot" or r.project_id == self.bench.PROJECT)
        }

    def find(self, kind, key):
        return self.resources(kind, key).get(f"{self.marker}-{key}")

    def ready_image(self, image, source, seconds):
        img = self.bench.until(lambda: self.c.image.get_image(image), "active", seconds)
        if (img.owner, img.visibility, img.disk_format, img.size) != (
            self.bench.PROJECT,
            "private",
            "raw",
            BOOT * 2**30,
        ):
            raise RuntimeError("uploaded image not proven")
        self.available(source, min(seconds, 600))

    def available(self, volume, seconds):
        self.bench.until(lambda: self.c.block_storage.get_volume(volume), "available", seconds)

    def start_upload(self, volume, key):
        store = self.c.block_storage
        row = store.upload_volume_to_image(
            volume, f"{self.marker}-{key}", disk_format="raw", container_format="bare", visibility="private"
        )
        return str(uuid.UUID(row["image_id"]))

    def ensure_snapshot(self, source, seconds):
        existing = self.find("snapshot", "store-snap")
        if not existing:
            self.bench.until(lambda: self.c.block_storage.get_volume(source), "available", min(900, seconds))
            self.readonly(source)
            s = self.c.block_storage.create_snapshot(
                volume_id=source, name=f"{self.marker}-store-snap", metadata={"palimpsest_proof": self.marker}
            )
            existing = str(uuid.UUID(s.id))
        s = self.bench.until(lambda: self.c.block_storage.get_snapshot(existing), "available", seconds)
        if s.volume_id != source or s.size != STORE or s.name != f"{self.marker}-store-snap":
            raise b4.Stop("snapshot binding")
        return existing

    def ceph_state(self):
        status = self.bench.ceph("ceph", "--id", "cinder", "status", "-f", "json")
        return {
            "checks": list(status["health"]["checks"]),
            "pgs": [x["state_name"] for x in status["pgmap"]["pgs_by_state"]],
        }


class Campaign(rounds.Rounds):
    def __init__(self, cloud, out, *, end, marker, base_image, **timing):
        super().__init__(
            cloud,
            out / "ledger.jsonl",
            end=end,
            marker=marker,
            out=out,
            argv=[],
            build={},
            template_store=None,
            golden_image=None,
            base_image=base_image,
            guest=(ROOT / "k3s_node_guest.py").read_text(),
            **timing,
        )
        self.watch = cond.Watch(cloud.ceph_state, self.monotonic, self.sleep)

    def rows(self):
        return read_ledger(self.ledger_path)

    def admit(self, builder, limit):
        for attempt in range(1, rounds.ADMIT_TRIES + 1):
            try:
                self.remaining(limit, 180)
                return self.cloud.preflight(builder)
            except b4.Stop:
                raise
            except Exception as error:
                self.rec("admission_wait", builder=builder, attempt=attempt, error=type(error).__name__)
                if attempt == rounds.ADMIT_TRIES or limit - self.monotonic() <= rounds.ADMIT_WAIT_S:
                    raise TimeoutError("admission refused") from None
                self.sleep(rounds.ADMIT_WAIT_S)

    def remaining(self, limit, cap):
        left = limit - self.monotonic()
        if left <= 0:
            raise TimeoutError("phase deadline")
        return self.deadline(min(left, cap))

    def config(self, method, role, **extra):
        return dict(
            method=method,
            role=role,
            nonce=uuid.uuid4().hex,
            version=VERSION,
            release=RELEASE,
            binary_sha=BINARY_SHA,
            airgap_sha=AIRGAP_SHA,
            boot_gib=BOOT,
            store_gib=STORE,
            **extra,
        )

    def data(self, cfg, secret=None):
        body = json.loads(base64.b64decode(self.user_data(cfg)).decode().split("\n", 1)[1])
        body["runcmd"] = [["python3", "/opt/b1-guest.py", "/opt/b1-input.json"]]
        if secret:
            body["write_files"].append({"path": TOKEN_PATH, "permissions": "0600", "content": secret})
        else:
            body.update(package_update=True, packages=["squashfs-tools", "cloud-guest-utils"])
        return base64.b64encode(("#cloud-config\n" + json.dumps(body)).encode()).decode()

    def evidence(self, text, cfg):
        for row in proofs(text):
            if all(row.get(k) == cfg[k] for k in ("nonce", "role", "method")):
                if row.get("ok") is not True:
                    phase = row.get("phase")
                    allowed = (
                        *STAGES,
                        "starting",
                        "download",
                        "golden",
                        "layer",
                        "provide",
                        "start",
                        "images",
                        "workload",
                    )
                    raise GuestFailure(phase if phase in allowed else "unknown")
                return row
        return None

    def keep_console(self, name, sid, secret, payloads):
        artifact = self.out / (name + ".console.txt")
        if artifact.exists():
            return  # preserve the live capture on resumption
        try:
            text = console_evidence(self.cloud.console(sid), secret, *payloads)
            with artifact.open("x") as out:
                out.write(text)
                out.flush()
                os.fsync(out.fileno())
        except Exception as error:
            self.rec("console_unavailable", name=name, error=type(error).__name__)

    def delete(self, kind, name, ident):
        drop = getattr(self.cloud, f"delete_{kind}")
        for attempt in range(rounds.RELEASE_TRIES):
            try:
                if kind == "image":
                    drop(ident, name.removeprefix(self.marker + "-"))
                else:
                    drop(ident)
                return
            except b4.Stop:
                raise
            except Exception as error:
                if "NotFound" in type(error).__name__:
                    return
                if attempt + 1 == rounds.RELEASE_TRIES:
                    self.rec("cleanup_deferred", kind=kind, name=name, error=type(error).__name__)
                    raise CleanupPending from None
                self.sleep(rounds.RETRY_S)

    def sweep(self, prefix="", *, save=False, secret=None, payloads=(), keep=(), kinds=("server", "volume")):
        """Reconcile marked resources, including creates whose API reply was lost."""
        for kind in kinds:
            pending = False
            for name, ident in sorted(self.cloud.resources(kind, prefix).items()):
                if ident in keep:
                    continue
                if save and kind == "server":
                    self.keep_console(name, ident, secret, payloads)
                try:
                    self.delete(kind, name, ident)
                except CleanupPending:
                    pending = True
            if pending:
                raise CleanupPending  # don't delete a parent before its children are confirmed gone

    def builder(self, limit):
        self.admit(True, limit)
        boot = self.cloud.volume(ART_KEY + "-boot", BUILD_GIB, image=self.base_image)
        gold = self.cloud.volume(ART_KEY + "-gold", BOOT, image=self.base_image)
        store = self.cloud.volume(ART_KEY + "-store", STORE)
        cfg = self.config("build", "builder", gold=gold, store=store)
        sid, _, _ = self.cloud.launch(
            ART_KEY + "-builder", self.data(cfg), [boot], self.remaining(limit, 750), builder=True
        )
        attached = False
        while self.remaining(limit, BUILD_S):
            text = self.cloud.console(sid)
            row = self.evidence(text, cfg)
            if row:
                size, sha = row.get("blob_bytes"), row.get("blob_sha")
                if (
                    not attached
                    or type(size) is not int
                    or not 0 < size < STORE * 2**30
                    or not CHECKSUM.fullmatch(sha or "")
                ):
                    raise RuntimeError("builder proof mismatch")
                return dict(gold=gold, store=store, blob_bytes=size, blob_sha=sha)
            if not attached and "B1ATTACH " + cfg["nonce"] in text.splitlines():
                for target in (gold, store):
                    self.cloud.attach(sid, target)
                attached = True
            self.sleep(POLL_S)

    def upload_calm(self, source, history):
        started = {r["attempt"] for r in history if r["event"] == "upload_start"}
        failed = {r["attempt"] for r in history if r["event"] == "upload_failure"}
        for attempt in range(1, 4):
            key = f"{GOLD_KEY}-{attempt}"
            if attempt not in failed:
                if self.end - self.clock() < 1800 + cond.UPLOAD_LIMIT_S:
                    raise WindowEnd
                if attempt not in started:
                    self.cloud.available(source, self.deadline(600))
                    self.watch.first_clear = None
                    try:
                        self.watch.wait_clear(cond.CLEAR_S, self.deadline(7200))
                    except TimeoutError:
                        raise WindowEnd from None
                    if self.end - self.clock() < 1800 + cond.UPLOAD_LIMIT_S:
                        raise WindowEnd
                    self.rec("upload_start", attempt=attempt)
                begin = self.monotonic()
                try:
                    image = self.cloud.find("image", key)
                    if not image and attempt not in started:
                        image = self.cloud.start_upload(source, key)
                    if not image:
                        raise RuntimeError("upload not found after restart")
                    self.cloud.ready_image(image, source, self.deadline(cond.UPLOAD_LIMIT_S))
                except b4.Stop:
                    raise
                except Exception as error:
                    self.rec(
                        "upload_failure", attempt=attempt, seconds=self.monotonic() - begin, error=type(error).__name__
                    )
                else:
                    self.rec("upload_success", attempt=attempt, id=image, seconds=self.monotonic() - begin)
                    return image
            self.sweep(key, kinds=("image",))
        raise PreparationFailed("golden upload attempts exhausted")

    def prepare(self):
        history = self.rows()
        if any(r["event"] == "build_failure" for r in history):
            raise PreparationFailed("builder failed")
        built = next((r for r in history if r["event"] == "built"), None)
        begin = self.monotonic()
        if not built:
            self.sweep(ART_KEY + "-", save=True)
            self.rec("build_start")
            try:
                built = self.builder(begin + self.deadline(BUILD_S))
            except b4.Stop:
                raise
            except Exception as error:
                self.rec("build_failure", seconds=self.monotonic() - begin, error=type(error).__name__)
                self.sweep(ART_KEY + "-", save=True)
                raise PreparationFailed("builder failed") from None
            built["build_s"] = self.monotonic() - begin
            self.rec("built", **built)
        self.sweep(ART_KEY + "-", keep=(built["gold"], built["store"]))
        layer = next((r for r in history if r["event"] == "layer_ready"), None)
        if not layer:
            snap_begin = self.monotonic()
            layer = dict(
                snapshot=self.cloud.ensure_snapshot(built["store"], self.deadline(900)),
                snapshot_s=self.monotonic() - snap_begin,
            )
            self.rec("layer_ready", **layer)
        upload = next((r for r in history if r["event"] == "upload_success"), None)
        image = upload["id"] if upload else self.upload_calm(built["gold"], history)
        start = next(r for r in reversed(self.rows()) if r["event"] == "build_start")
        art = dict(
            image=image,
            snapshot=layer["snapshot"],
            store=built["store"],
            blob_sha=built["blob_sha"],
            blob_bytes=built["blob_bytes"],
        )
        self.rec(
            "prepared",
            **art,
            build_s=built["build_s"],
            snapshot_s=layer["snapshot_s"],
            prep_wall_s=(time.time_ns() - start["time_ns"]) / 1e9,
        )
        return art

    def volumes(self, key, method, role, art):
        boot = self.cloud.volume(
            f"{key}-{role}-boot", BOOT, image=art["image"] if method == "golden" else self.base_image
        )
        if method != "layer":
            return [boot]
        store = self.cloud.volume(f"{key}-{role}-store", STORE, snapshot=art["snapshot"])
        self.cloud.readonly(store)
        return [boot, store]

    def await_cluster(self, nodes, cfgs, phases, begin, limit):
        rows = {}
        while self.remaining(limit, CASE_S):
            for role in ROLES:
                if role in rows:
                    continue
                try:
                    text = self.cloud.console(nodes[role])
                except Exception:  # brief console observation failure, not a VM failure
                    continue
                if role == "server":
                    for match in STAGE.finditer(text):
                        if match[1] == cfgs[role]["nonce"] and phases[match[2] + "_s"] is None:
                            phases[match[2] + "_s"] = self.monotonic() - begin
                row = self.evidence(text, cfgs[role])
                if row:
                    rows[role] = row
            if set(rows) == set(ROLES):
                break
            self.sleep(POLL_S)
        s = rows["server"]
        if (
            s.get("ready") != list(ROLES)
            or s.get("pods") != list(ROLES)
            or s.get("dns_http") is not True
            or s.get("pvc") is not True
            or s.get("answer") != ANSWER
            or any(r.get("version") != VERSION for r in rows.values())
            or any(phases[phase + "_s"] is None for phase in STAGES)
        ):
            raise RuntimeError("cluster proof mismatch")
        out = dict(answer=ANSWER, dns_http=True, pvc=True, pods=list(ROLES), ready=list(ROLES))
        out["registry_pulls"] = s.get("registry_pulls")
        out["agent_images"] = {k: v for k, v in (rows["agent"].get("images") or {}).items() if k != "log"}
        if cfgs["server"]["method"] == "layer":
            if any(type(row.get("attached_ro")) is not bool for row in rows.values()):
                raise RuntimeError("missing read-only evidence")
            out["attached_ro"] = {r: rows[r]["attached_ro"] for r in ROLES}
        return out

    def case(self, spec, art):
        key, method = key_for(spec), spec["method"]
        begin = self.monotonic()
        limit = begin + self.deadline(CASE_S)
        phases = dict.fromkeys(["volume_s", "server_active_s", "agent_active_s", *(s + "_s" for s in STAGES)])
        hosts, samples, proof, failed, failure_phase = dict.fromkeys(ROLES), [], None, None, "admission"
        status = fault = None
        stop = threading.Event()
        watch = cond.Watch(self.watch.probe, self.monotonic, self.sleep)

        def observe():
            while True:
                at = self.monotonic() - begin
                samples.append({"at_s": at, "stalled": watch.look()})
                if stop.wait(cond.WATCH_S):
                    break

        secret, payloads = secrets.token_hex(32), []
        watcher = threading.Thread(target=observe, daemon=True)
        self.rec("case_start", id=key, **spec)
        watcher.start()
        try:
            self.admit(False, limit)
            failure_phase = "volume"
            with ThreadPoolExecutor(2) as pool:
                vols = dict(zip(ROLES, pool.map(lambda role: self.volumes(key, method, role, art), ROLES), strict=True))
            phases["volume_s"] = self.monotonic() - begin
            nodes, cfgs, ip = {}, {}, None
            for role in ROLES:
                failure_phase = role + "_active"
                extra = {"server_ip": ip} if role == "agent" else {}
                if method == "layer":
                    extra.update(store=vols[role][-1], blob_sha=art["blob_sha"], blob_bytes=art["blob_bytes"])
                cfgs[role] = self.config(method, role, **extra)
                payloads.append(self.data(cfgs[role], secret))
                nodes[role], hosts[role], ip = self.cloud.launch(
                    f"{key}-{role}", payloads[-1], vols[role], self.remaining(limit, 750)
                )
                phases[role + "_active_s"] = self.monotonic() - begin
            failure_phase = "workload"
            proof = self.await_cluster(nodes, cfgs, phases, begin, limit)
        except b4.Stop:
            raise
        except Exception as error:
            failed = type(error).__name__
            status = getattr(error, "status_code", None)
            if isinstance(error, GuestFailure):
                failure_phase = str(error)
            elif failure_phase.endswith("_active"):
                fault = self.cloud.fault(f"{key}-{failure_phase.removesuffix('_active')}")
        finally:
            total = self.monotonic() - begin
            stop.set()
            watcher.join(timeout=60)
        observed = [s for s in samples if s["at_s"] <= total]
        row = dict(
            id=key,
            **spec,
            ok=failed is None,
            error=failed,
            failure_phase=failure_phase if failed else None,
            http_status=status,
            server_fault=fault,
            hosts=hosts,
            **phases,
            total_s=total,
            ceph_samples=observed,
            stalled=any(s["stalled"] is True for s in observed),
            proof=proof,
        )
        self.rec("case_result", **row)
        self.sweep(key + "-", save=failed is not None, secret=secret, payloads=payloads)
        return row

    def reconcile_cases(self, history):
        results = {r["id"]: r for r in history if r["event"] == "case_result"}
        cleaned = {r["id"] for r in history if r["event"] == "case_cleaned"}
        for key in dict.fromkeys(r["id"] for r in history if r["event"] == "case_start"):
            if key in cleaned and key in results:
                continue
            if key not in results:
                self.rec("interrupted_case", id=key)
            self.sweep(key + "-", save=key not in results or not results[key]["ok"])
            if key in results:
                self.rec("case_cleaned", id=key)
        return results

    def finish(self, status, reason=None, *, resume=False):
        if not resume:
            self.rec("terminal", status=status, reason=reason)
        self.sweep(kinds=("server",), save=status != "complete")
        # Case children before the snapshot/image; template sources only after both are gone.
        self.sweep("r", kinds=("volume",))
        self.sweep(kinds=("snapshot", "image", "volume"))
        self.rec("finished", status=status, reason=reason)
        return status

    def run(self, paused):
        history = self.rows()
        terminal = next((r for r in history if r["event"] == "terminal"), None)
        if any(r["event"] == "finished" for r in history):
            return terminal["status"]
        results = self.reconcile_cases(history)
        if terminal:
            return self.finish(terminal["status"], terminal["reason"], resume=True)
        art = next((r for r in history if r["event"] == "prepared"), None)
        if not art:
            if paused():
                return "paused"
            if self.end - self.clock() < 1800 + BUILD_S:
                return "window_end"
            try:
                art = self.prepare()
            except PreparationFailed:
                return self.finish("preparation_failed")
            except WindowEnd:
                return "window_end"
        for spec in schedule():
            if reason := stop_reason(results):
                return self.finish("stopped", reason)
            key = key_for(spec)
            if key in results:
                continue
            if paused():
                return "paused"
            if self.end - self.clock() < 1800 + CASE_S:
                return "window_end"
            results[key] = self.case(spec, art)
            self.rec("case_cleaned", id=key)
        if reason := stop_reason(results):
            return self.finish("stopped", reason)
        return self.finish("complete")


class GuestFailure(Exception):
    pass


class PreparationFailed(Exception):
    pass


class CleanupPending(Exception):
    pass


class WindowEnd(Exception):
    pass


def run(out, hours):
    if out.is_relative_to(EXP.resolve()):
        raise ValueError("output must be outside the supplement checkout")
    now = time.time()
    end = now + hours * 3600
    runpy.run_path(str(EXP / "b4-20261221b/run.py"), run_name="b4run")["c8_approval_overlap"](now, end)
    os.umask(0o077)
    # SDK HTTP debug logging can reveal request bodies, including cloud-init data.
    logging.disable(logging.CRITICAL)
    fd = small.lock()
    try:
        out.mkdir(mode=0o700, exist_ok=True)
        if out.stat().st_uid != os.getuid() or out.stat().st_mode & 0o077:
            raise ValueError("output must be an owner-only directory")
        ledger = out / "ledger.jsonl"
        if ledger.is_symlink():
            raise ValueError("unsafe ledger")
        rows = read_ledger(ledger)
        begin = rows[0] if rows else {}
        marker = begin.get("marker", "k3sd-" + uuid.uuid4().hex[:16])
        if rows and (
            begin["event"] != "begin"
            or not MARKER.fullmatch(marker)
            or begin["plan"] != plan()
            or any(row["marker"] != marker for row in rows)
        ):
            raise ValueError("incompatible ledger")
        cloud = Cloud(marker)
        campaign = Campaign(cloud, out, end=end, marker=marker, base_image=cloud.bench.BASE)
        if not rows:
            campaign.rec("begin", plan=plan())
        try:
            status = campaign.run(lambda: (out / "PAUSE").exists() or (ROOT / "PAUSE").exists())
        except KeyboardInterrupt:
            campaign.rec("run_exit", status="interrupted")
            return 130
        except Exception as error:
            campaign.rec("run_exit", status="needs_attention", error=type(error).__name__)
            raise
        campaign.rec("run_exit", status=status)
        print(status)
        return int(status in ("preparation_failed", "stopped"))
    finally:
        os.close(fd)


def main(argv=None):
    cli = argparse.ArgumentParser(description=__doc__)
    commands = cli.add_subparsers(dest="mode", required=True)
    commands.add_parser("plan")
    live = commands.add_parser("run")
    live.add_argument("out", type=Path)
    live.add_argument("hours", type=float)
    args = cli.parse_args(argv)
    if args.mode == "plan":
        print(json.dumps(plan(), indent=2))
        return 0
    if not math.isfinite(args.hours) or args.hours <= 0:
        cli.error("hours must be finite and positive")
    try:
        return run(args.out.resolve(), args.hours)
    except Exception as error:
        # An HTTP failure may include the launch request body. Never print it.
        cli.exit(1, f"k3s run needs attention: {type(error).__name__}; check the ledger\n")


if __name__ == "__main__":
    raise SystemExit(main())
