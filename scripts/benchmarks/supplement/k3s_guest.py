"""Reduced C3 guest: k3s server/agent with identical runtime, differing only in how k3s arrives.

Arms: builder | server | agent. Methods: cloudinit (download binary, images pulled at runtime),
golden (binary + airgap images baked into the boot image), layer (read-only SquashFS store volume).
k3s always runs as a transient systemd unit with Restart=always/RestartSec=5 so restart policy is equal.
"""

import base64
import hashlib
import json
import os
import subprocess
import time
import traceback
import urllib.request
import zlib
from pathlib import Path

cfg = json.loads(Path("/opt/c3-input.json").read_text())
result = {"nonce": cfg["nonce"], "arm": cfg["arm"], "method": cfg.get("method")}
T0 = time.monotonic()
BIN = "/usr/local/bin/k3s"
IMAGES = Path("/var/lib/rancher/k3s/agent/images")
AIRGAP = "k3s-airgap-images-amd64.tar.zst"
KUBECTL = [BIN, "kubectl"]


def cmd(*args, timeout=600, env=None):
    return subprocess.check_output(args, text=True, timeout=timeout, stderr=subprocess.STDOUT, env=env).strip()


def stamp(name):
    result[name + "_s"] = round(time.monotonic() - T0, 3)


def digest(path):
    with Path(path).open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def fetch(url, dest, sha):
    with urllib.request.urlopen(url, timeout=600) as resp, open(dest, "wb") as out:
        while chunk := resp.read(1 << 20):
            out.write(chunk)
    if digest(dest) != sha:
        raise RuntimeError("download digest mismatch: " + Path(dest).name)


def disk(key, gib):
    vid = cfg[key]
    for _ in range(120):
        devices = json.loads(cmd("lsblk", "-Jb", "-o", "NAME,TYPE,SIZE,SERIAL,MOUNTPOINTS,FSTYPE"))["blockdevices"]
        hits = [d for d in devices if d["serial"] in (vid, vid[:20], vid.replace("-", "")[:20], vid.replace("-", ""))]
        if hits:
            (row,) = hits
            if row["type"] != "disk" or int(row["size"]) != gib * 2**30:
                raise RuntimeError("unexpected device " + key)
            return row
        time.sleep(2)
    raise TimeoutError("missing device: " + key)


def build():
    with open("/dev/console", "w") as console:
        print("C3ATTACH " + cfg["nonce"], file=console, flush=True)
    store, gold = disk("store", 12), disk("gold", cfg["gold_gib"])
    dev = "/dev/" + store["name"]
    if store.get("children") or store["fstype"] or cmd("wipefs", "-n", "--noheadings", dev):
        raise RuntimeError("expected a new blank store volume")
    (root,) = [d for d in gold["children"] if d["fstype"] == "ext4" and int(d["size"]) > 3 * 2**30]
    stage = Path("/opt/c3stage")
    (stage / "bin").mkdir(parents=True)
    (stage / "images").mkdir()
    fetch(cfg["k3s_url"], stage / "bin/k3s", cfg["k3s_sha"])
    fetch(cfg["airgap_url"], stage / "images" / AIRGAP, cfg["airgap_sha"])
    os.chmod(stage / "bin/k3s", 0o755)
    manifest = {str(f.relative_to(stage)): digest(f) for f in sorted(stage.rglob("*")) if f.is_file()}
    result["tree"] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    result["payload_bytes"] = sum((stage / f).stat().st_size for f in manifest)
    cmd("mkdir", "-p", "/mnt/gold", "/mnt/store", "/mnt/test")
    cmd("mount", "-t", "ext4", "/dev/" + root["name"], "/mnt/gold")
    if not Path("/mnt/gold/etc/os-release").is_file() or Path("/mnt/gold" + BIN).exists():
        raise RuntimeError("unexpected golden root")
    if os.statvfs("/mnt/gold").f_bavail * os.statvfs("/mnt/gold").f_frsize < result["payload_bytes"] + 512 * 2**20:
        part = str(int(root["name"].removeprefix(gold["name"]).lstrip("p")))
        cmd("umount", "/mnt/gold")
        cmd("growpart", "/dev/" + gold["name"], part)
        cmd("mount", "-t", "ext4", "/dev/" + root["name"], "/mnt/gold")
        cmd("resize2fs", "/dev/" + root["name"])
    cmd("install", "-m", "0755", str(stage / "bin/k3s"), "/mnt/gold" + BIN)
    cmd("install", "-d", "/mnt/gold" + str(IMAGES))
    cmd("install", "-m", "0644", str(stage / "images" / AIRGAP), "/mnt/gold" + str(IMAGES / AIRGAP))
    cmd("sync", "-f", "/mnt/gold" + BIN)
    if digest("/mnt/gold" + BIN) != cfg["k3s_sha"] or digest("/mnt/gold" + str(IMAGES / AIRGAP)) != cfg["airgap_sha"]:
        raise RuntimeError("golden copy mismatch")
    cmd("mkfs.ext4", "-q", dev)
    cmd("mount", "-o", "nosuid,nodev", dev, "/mnt/store")
    sq = Path("/mnt/store/k3s.sqsh")
    cmd("mksquashfs", str(stage), str(sq), "-comp", "zstd", "-Xcompression-level", "3", "-noappend", "-no-exports", "-no-progress",
        timeout=1200)
    cmd("sync", "-f", str(sq))
    result["blob"], result["blob_bytes"] = digest(sq), sq.stat().st_size
    cmd("mount", "-o", "ro,loop,nosuid,nodev", str(sq), "/mnt/test")
    if any(digest(Path("/mnt/test") / name) != value for name, value in manifest.items()):
        raise RuntimeError("layer copy mismatch")
    for path in ("/mnt/test", "/mnt/store", "/mnt/gold"):
        cmd("umount", path)


def provide():
    method = cfg["method"]
    if method == "cloudinit":
        fetch(cfg["k3s_url"], BIN, cfg["k3s_sha"])
        os.chmod(BIN, 0o755)
    elif method == "golden":
        if digest(BIN) != cfg["k3s_sha"] or digest(IMAGES / AIRGAP) != cfg["airgap_sha"]:
            raise RuntimeError("golden payload mismatch")
    elif method == "layer":
        store = disk("store", 12)
        dev = "/dev/" + store["name"]
        result["device_ro"] = cmd("blockdev", "--getro", dev)
        cmd("mkdir", "-p", "/mnt/store", "/opt/c3layer")
        cmd("mount", "-t", "ext4", "-o", "ro,noload,nodev,nosuid", dev, "/mnt/store")
        sq = Path("/mnt/store/k3s.sqsh")
        if sq.stat().st_size != cfg["blob_bytes"] or digest(sq) != cfg["blob"]:
            raise RuntimeError("layer digest mismatch")
        cmd("mount", "-t", "squashfs", "-o", "loop,ro,nodev", str(sq), "/opt/c3layer")
        os.symlink("/opt/c3layer/bin/k3s", BIN)
        IMAGES.mkdir(parents=True, exist_ok=True)
        os.symlink("/opt/c3layer/images/" + AIRGAP, IMAGES / AIRGAP)
    else:
        raise ValueError(method)
    stamp("provided")


def start(role_args):
    # The DMS Lab base image adds `from <node IP> lookup pbr-ens3` (pri 30000), so the
    # node's replies to pods leave via ens3 instead of cni0/flannel.1: pods could not
    # reach the API server (observed and fixed live 2026-12-18). Same for every arm.
    rules = cmd("ip", "rule", "show", timeout=30)
    for priority, cidr in ((50, "10.42.0.0/16"), (51, "10.43.0.0/16")):
        if f"to {cidr} lookup main" not in rules:
            cmd("ip", "rule", "add", "to", cidr, "lookup", "main", "priority", str(priority), timeout=30)
    result["cluster_cidr_rules"] = True
    cmd("systemd-run", "--unit=k3s", "--property=Restart=always", "--property=RestartSec=5",
        "--property=KillMode=process", "--property=Delegate=yes", "--property=LimitNOFILE=1048576", BIN, *role_args)


def kubectl(*args, timeout=120):
    return cmd(*KUBECTL, *args, timeout=timeout)


PROBE = """
apiVersion: apps/v1
kind: Deployment
metadata: {name: probe}
spec:
  replicas: 2
  selector: {matchLabels: {app: probe}}
  template:
    metadata: {labels: {app: probe}}
    spec:
      affinity:
        podAntiAffinity:
          requiredDuringSchedulingIgnoredDuringExecution:
          - labelSelector: {matchLabels: {app: probe}}
            topologyKey: kubernetes.io/hostname
      containers:
      - name: web
        image: docker.io/rancher/mirrored-library-busybox:1.37.0
        command: ["/bin/sh", "-c", "mkdir -p /w && echo c3-$(hostname) > /w/index.html && exec httpd -f -p 8080 -h /w"]
        ports: [{containerPort: 8080}]
---
apiVersion: v1
kind: Service
metadata: {name: probe}
spec: {selector: {app: probe}, ports: [{port: 8080, targetPort: 8080}]}
---
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: probe}
spec: {accessModes: [ReadWriteOnce], storageClassName: local-path, resources: {requests: {storage: 64Mi}}}
---
apiVersion: v1
kind: Pod
metadata: {name: client}
spec:
  restartPolicy: Never
  volumes: [{name: data, persistentVolumeClaim: {claimName: probe}}]
  containers:
  - name: c
    image: docker.io/rancher/mirrored-library-busybox:1.37.0
    volumeMounts: [{name: data, mountPath: /data}]
    command: ["/bin/sh", "-c", "for i in $(seq 1 120); do a=$(wget -qO- -T 3 http://probe.default.svc.cluster.local:8080/ 2>/dev/null) && break; sleep 2; done; seen=''; for i in $(seq 1 60); do seen=\\"$seen $(wget -qO- -T 3 http://probe.default.svc.cluster.local:8080/)\\"; done; echo pvc-ok > /data/x && cat /data/x && echo SEEN $seen"]
"""


def server():
    provide()
    start(["server", "--token", cfg["token"], "--node-name", "c3-server", "--write-kubeconfig-mode", "600",
           "--disable", "traefik", "--disable", "metrics-server"])
    stamp("started")
    deadline = time.monotonic() + 1200
    while time.monotonic() < deadline:
        try:
            nodes = json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
            ready = [n for n in nodes if any(c["type"] == "Ready" and c["status"] == "True" for c in n["status"]["conditions"])]
            if len(ready) == 2:
                break
        except subprocess.SubprocessError:
            pass
        time.sleep(2)
    else:
        raise TimeoutError("two Ready nodes not observed")
    stamp("nodes_ready")
    Path("/opt/c3-probe.yaml").write_text(PROBE)
    kubectl("apply", "-f", "/opt/c3-probe.yaml")
    kubectl("rollout", "status", "deployment/probe", "--timeout=600s", timeout=660)
    stamp("deployment_ready")
    while time.monotonic() < deadline:
        phase = kubectl("get", "pod", "client", "-o", "jsonpath={.status.phase}")
        if phase in ("Succeeded", "Failed"):
            break
        time.sleep(2)
    log = kubectl("logs", "client")
    hosts = {w for w in log.split() if w.startswith("c3-probe-")}
    result.update(client_phase=phase, distinct_backends=len(hosts), pvc="pvc-ok" in log)
    if phase != "Succeeded" or "pvc-ok" not in log or len(hosts) != 2:
        raise RuntimeError(f"workload probe failed: phase={phase} backends={len(hosts)}")
    placement = json.loads(kubectl("get", "pods", "-l", "app=probe", "-o", "json"))["items"]
    result["probe_nodes"] = sorted(p["spec"]["nodeName"] for p in placement)
    if result["probe_nodes"] != ["c3-agent", "c3-server"]:
        raise RuntimeError("probe pods not spread across both nodes")
    stamp("workload_ready")
    result["k3s_version"] = cmd(BIN, "--version").splitlines()[0]
    result["restart_policy"] = cmd("systemctl", "show", "k3s", "-p", "Restart", "--value")


def agent():
    provide()
    start(["agent", "--server", f"https://{cfg['server_ip']}:6443", "--token", cfg["token"], "--node-name", "c3-agent"])
    stamp("started")


try:
    {"builder": build, "server": server, "agent": agent}[cfg["arm"]]()
    result["ok"] = True
except Exception as error:  # noqa: BLE001 - every failure is reported through the console
    result.update(ok=False, error=type(error).__name__, location=traceback.extract_tb(error.__traceback__)[-1].lineno,
                  detail=(error.output[-400:] if isinstance(error, subprocess.CalledProcessError) and error.output else str(error)[:400]))
    if cfg["arm"] == "server" and Path(BIN).exists():
        # The VM is deleted after a failure (volumes are kept), so capture cluster state now.
        diag = {}
        for label, args in (("pods", ("get", "pods", "-A", "-o", "wide")), ("pvc", ("get", "pvc", "-A")),
                            ("events", ("get", "events", "-A", "--sort-by=.lastTimestamp")),
                            ("client", ("describe", "pod", "client")),
                            ("provisioner", ("logs", "-n", "kube-system", "-l", "app=local-path-provisioner", "--tail=20"))):
            try:
                diag[label] = kubectl(*args, timeout=60)[-1500:]
            except (subprocess.SubprocessError, OSError) as diag_error:
                diag[label] = "unavailable: " + type(diag_error).__name__
        result["diag"] = diag
result["boot"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
with open("/dev/console", "w") as console:
    print("C3RESULT " + base64.b64encode(zlib.compress(json.dumps(result).encode())).decode(), file=console, flush=True)
