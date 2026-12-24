"""Cloud-init guest for the two-node k3s comparison. Console records contain no raw command output."""

import base64
import hashlib
import json
import re
import subprocess
import sys
import time
import urllib.request
import zlib
from pathlib import Path

BIN = Path("/usr/local/bin/k3s")
IMAGES = Path("/var/lib/rancher/k3s/agent/images")
AIRGAP = "k3s-airgap-images-amd64.tar.zst"
BUSYBOX = "docker.io/rancher/mirrored-library-busybox:1.37.0"
# The same image under the name k3s's own volume helper uses. When that helper runs before the archive is imported, kubelet
# pulls the image and remembers it by this exact name; a pod that spells it differently is then refused for ever.
POD_IMAGE = "rancher/mirrored-library-busybox:1.37.0"
ROLES = ("server", "agent")
ANSWER = 338350  # sum of the squares of the integers 1 through 100


def cmd(*args, timeout=120, stdin=None):
    return subprocess.run(args, check=True, text=True, capture_output=True, input=stdin, timeout=timeout).stdout.strip()


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def fetch(url, dest, sha):
    with urllib.request.urlopen(url, timeout=60) as response, dest.open("wb") as out:
        while chunk := response.read(1 << 20):
            out.write(chunk)
    if digest(dest) != sha:
        raise RuntimeError("download digest mismatch")


def line(prefix, value):
    with open("/dev/console", "w") as console:
        print(prefix, value, file=console, flush=True)


def repeat(prefix, value, *, pause=1):
    for _ in range(3):
        line(prefix, value)
        if pause:
            time.sleep(pause)


def disk(vid, gib, fs=None):
    """Match only the Cinder serial and size; wait for udev to identify the filesystem."""
    for _ in range(90):
        try:
            cmd("udevadm", "settle", "--timeout=5", timeout=10)
        except subprocess.SubprocessError:
            pass
        devices = json.loads(cmd("lsblk", "-Jb", "-o", "NAME,TYPE,SIZE,SERIAL,MOUNTPOINTS,FSTYPE"))["blockdevices"]
        ids = {vid, vid[:20], vid.replace("-", ""), vid.replace("-", "")[:20]}
        hits = [d for d in devices if d["serial"] in ids]
        if hits:
            (row,) = hits
            children = row.get("children", [])
            if (
                row["type"] != "disk"
                or int(row["size"]) != gib * 2**30
                or any(any(d["mountpoints"] or []) for d in [row, *children])
            ):
                raise RuntimeError("unexpected device")
            if fs == "root":
                roots = [d for d in children if d["fstype"] == "ext4" and int(d["size"]) > 2 * 2**30]
                if len(roots) == 1:
                    return row, roots[0]
            elif fs is None or row["fstype"] == fs:
                return row
        time.sleep(2)
    raise TimeoutError("device or filesystem not identified")


def verify(root, cfg):
    if digest(root / "bin/k3s") != cfg["binary_sha"] or digest(root / "images" / AIRGAP) != cfg["airgap_sha"]:
        raise RuntimeError("payload digest mismatch")


def build(cfg, result, stage):
    stage("download")
    payload = Path("/opt/k3s-stage")
    (payload / "bin").mkdir(parents=True)
    (payload / "images").mkdir()
    fetch(cfg["release"] + "k3s", payload / "bin/k3s", cfg["binary_sha"])
    fetch(cfg["release"] + AIRGAP, payload / "images" / AIRGAP, cfg["airgap_sha"])
    (payload / "bin/k3s").chmod(0o755)
    stage("golden")
    gold, root = disk(cfg["gold"], cfg["boot_gib"], "root")
    dev, part = "/dev/" + gold["name"], "/dev/" + root["name"]
    if int(root["size"]) < (cfg["boot_gib"] - 1) * 2**30:
        cmd("growpart", dev, str(int(root["name"].removeprefix(gold["name"]).lstrip("p"))))
        cmd("udevadm", "settle", "--timeout=30")
    gold_root = Path("/mnt/k3s-golden")
    gold_root.mkdir()
    cmd("mount", "-t", "ext4", part, gold_root)
    try:
        if not (gold_root / "etc/os-release").is_file() or (gold_root / BIN.relative_to("/")).exists():
            raise RuntimeError("unexpected golden root")
        cmd("resize2fs", part)
        local_bin, local_images = gold_root / BIN.relative_to("/"), gold_root / IMAGES.relative_to("/")
        cmd("install", "-D", "-m", "0755", payload / "bin/k3s", local_bin)
        cmd("install", "-D", "-m", "0644", payload / "images" / AIRGAP, local_images / AIRGAP)
        check_golden(cfg, local_bin, local_images)
        cmd("sync", "-f", gold_root)
    finally:
        cmd("umount", gold_root)
    stage("layer")
    row = disk(cfg["store"], cfg["store_gib"])
    dev = "/dev/" + row["name"]
    if row.get("children") or row["fstype"] or cmd("wipefs", "-n", "--noheadings", dev):
        raise RuntimeError("expected a blank layer volume")
    cmd("mkfs.ext4", "-q", dev)
    store, layer = Path("/mnt/k3s-store"), Path("/mnt/k3s-layer")
    store.mkdir()
    layer.mkdir()
    cmd("mount", "-o", "nosuid,nodev", dev, store)
    blob = store / "k3s.sqsh"
    try:
        cmd("mksquashfs", payload, blob, "-comp", "zstd", "-noappend", "-no-exports", "-no-progress", timeout=1200)
        cmd("sync", "-f", blob)
        cmd("mount", "-t", "squashfs", "-o", "loop,ro,nodev,nosuid", blob, layer)
        try:
            verify(layer, cfg)
        finally:
            cmd("umount", layer)
        result.update(blob_sha=digest(blob), blob_bytes=blob.stat().st_size)
    finally:
        cmd("umount", store)


def check_golden(cfg, binary, images):
    if digest(binary) != cfg["binary_sha"] or digest(images / AIRGAP) != cfg["airgap_sha"]:
        raise RuntimeError("golden digest mismatch")


def provide(cfg, result):
    if cfg["method"] == "install":
        fetch(cfg["release"] + "k3s", BIN, cfg["binary_sha"])
        BIN.chmod(0o755)
    elif cfg["method"] == "golden":
        check_golden(cfg, BIN, IMAGES)
    elif cfg["method"] == "layer":
        dev = "/dev/" + disk(cfg["store"], cfg["store_gib"], "ext4")["name"]
        result["attached_ro"] = cmd("blockdev", "--getro", dev) == "1"
        if not result["attached_ro"]:
            cmd("blockdev", "--setro", dev)
        if cmd("blockdev", "--getro", dev) != "1":
            raise RuntimeError("layer device is writable")
        store, layer = Path("/mnt/k3s-store"), Path("/opt/k3s-layer")
        store.mkdir()
        layer.mkdir()
        cmd("mount", "-t", "ext4", "-o", "ro,noload,nodev,nosuid", dev, store)
        blob = store / "k3s.sqsh"
        if blob.stat().st_size != cfg["blob_bytes"] or digest(blob) != cfg["blob_sha"]:
            raise RuntimeError("layer digest mismatch")
        cmd("mount", "-t", "squashfs", "-o", "loop,ro,nodev,nosuid", blob, layer)
        BIN.symlink_to(layer / "bin/k3s")
        IMAGES.mkdir(parents=True, exist_ok=True)
        (IMAGES / AIRGAP).symlink_to(layer / "images" / AIRGAP)
    else:
        raise ValueError("unknown delivery method")
    if cmd(BIN, "--version").split()[2] != cfg["version"]:
        raise RuntimeError("wrong release")


def start(cfg):
    # Same base-image policy-routing fix as C3: pods/services must route via flannel, not the uplink.
    rules = cmd("ip", "rule", "show")
    for priority, subnet in ((50, 42), (51, 43)):
        cidr = f"10.{subnet}.0.0/16"  # built-in k3s pod/service ranges, not tenant addresses
        if f"to {cidr} lookup main" not in rules:
            cmd("ip", "rule", "add", "to", cidr, "lookup", "main", "priority", str(priority))
    role = cfg["role"]
    args = (
        ["--disable", "traefik", "--disable", "metrics-server"]
        if role == "server"
        else ["--server", f"https://{cfg['server_ip']}:6443"]
    )
    # Secret file is root-only on tmpfs; the process and systemd journal see only its path.
    token_file = "/run/k3s-delivery/token"
    cmd(
        "systemd-run",
        "--unit=k3s",
        "--property=Restart=always",
        "--property=RestartSec=5",
        "--property=KillMode=process",
        "--property=Delegate=yes",
        "--property=LimitNOFILE=1048576",
        "--property=StandardOutput=journal",
        "--property=StandardError=journal",
        BIN,
        role,
        "--token-file",
        token_file,
        "--node-name",
        "delivery-" + role,
        *args,
    )


def import_log():
    """What k3s said about importing the image archive; those lines name files and images, never the token."""
    try:
        text = cmd("journalctl", "-u", "k3s", "-o", "cat", "--no-pager")
    except subprocess.SubprocessError:
        return ["journal unavailable"]
    lines = [line for line in text.splitlines() if re.search(r"[Ii]mport(ing|ed)? |image event|image import", line)]
    return [re.sub(r"[^ -~]|[A-Za-z0-9+/=]{40,}", "", line)[:240] for line in lines[-6:]]


def containerd_log():
    """What containerd said about the workload image; image names and errors only."""
    path = Path("/var/lib/rancher/k3s/agent/containerd/containerd.log")
    try:
        lines = [line for line in path.read_text(errors="replace").splitlines() if "busybox" in line]
    except OSError:
        return ["log unavailable"]
    return [re.sub(r"[^ -~]|[A-Za-z0-9+/=]{40,}", "", line)[:260] for line in lines[-6:]]


def wait_images(result, seconds=300):
    """k3s can report a node Ready before its image archive is imported, and does not retry a failed import.

    `stored`: containerd has the image; `usable`: the CRI, which kubelet asks, has it too; `finished`: k3s ended the import.
    """
    begin, seen = time.monotonic(), dict.fromkeys(("stored", "usable", "finished"))
    checks = {
        "stored": lambda: BUSYBOX in cmd(BIN, "ctr", "-n", "k8s.io", "images", "ls", "-q").splitlines(),
        "usable": lambda: bool(cmd(BIN, "crictl", "inspecti", "-q", BUSYBOX)),
        "finished": lambda: any(re.search(r"Imported \d+ images from", line) for line in import_log()),
    }
    while None in seen.values() and time.monotonic() - begin < seconds:
        for name, check in checks.items():
            try:
                if seen[name] is None and check():
                    seen[name] = round(time.monotonic() - begin, 1)
            except subprocess.SubprocessError:
                pass  # containerd is not up yet, or the CRI does not have the image
        time.sleep(2)
    result["images"] = {**seen, "log": import_log()}
    if None in seen.values():
        result["images"]["containerd"] = containerd_log()
        raise RuntimeError("image archive was not imported")


def kubectl(*args, stdin=None):
    return cmd(BIN, "kubectl", "--request-timeout=8s", *args, timeout=15, stdin=stdin)


def workload_objects(method):
    def pod(name, role, script, **settings):
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "labels": {"app": name}},
            "spec": {
                "nodeSelector": {"kubernetes.io/hostname": "delivery-" + role},
                "restartPolicy": "Never",
                "containers": [
                    {
                        "name": name,
                        "image": POD_IMAGE,
                        "imagePullPolicy": "IfNotPresent" if method == "install" else "Never",
                        "command": ["/bin/sh", "-ec", script],
                        **settings,
                    }
                ],
            },
        }

    web = pod(
        "fixture",
        "server",
        "mkdir /www; seq 1 100 > /www/numbers; exec httpd -f -p 8080 -h /www",
        readinessProbe={"httpGet": {"path": "/numbers", "port": 8080}},
    )
    service = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {"name": "fixture"},
        "spec": {"selector": {"app": "fixture"}, "ports": [{"port": 8080}]},
    }
    pvc = {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": {"name": "scratch"},
        "spec": {
            "accessModes": ["ReadWriteOnce"],
            "storageClassName": "local-path",
            "resources": {"requests": {"storage": "64Mi"}},
        },
    }
    script = """
    downloaded=no
    for i in $(seq 1 120); do
        if wget -q -T 3 -O /tmp/numbers http://fixture.default.svc.cluster.local:8080/numbers 2>/dev/null; then
            downloaded=yes
            break
        fi
        sleep 2
    done
    test "$downloaded" = yes
    test "$(wc -l < /tmp/numbers)" -eq 100
    cp /tmp/numbers /data/numbers
    sync
    cmp /tmp/numbers /data/numbers
    answer=$(awk '{s+=$1*$1} END {print s}' /data/numbers)
    test "$answer" = 338350
    printf 'dns-http=ok pvc=ok answer=%s\\n' "$answer"
    """
    client = pod("compute", "agent", script, volumeMounts=[{"name": "data", "mountPath": "/data"}])
    client["spec"]["volumes"] = [{"name": "data", "persistentVolumeClaim": {"claimName": "scratch"}}]
    return {"apiVersion": "v1", "kind": "List", "items": [web, service, pvc, client]}


def steady(end, *args, stdin=None):
    """One slow or refused API answer is not an outcome of the delivery method: ask again until the deadline."""
    while True:
        try:
            return kubectl(*args, stdin=stdin)
        except subprocess.SubprocessError:
            if time.monotonic() >= end:
                raise
            time.sleep(2)


def item(end, kind, name):
    return json.loads(steady(end, "get", kind, name, "-o", "json"))


def registry_pulls():
    """Images kubelet fetched from a registry on either node, by its own events."""
    events = json.loads(kubectl("get", "events", "-A", "-o", "json"))["items"]
    found = [re.match(r'Successfully pulled image "([^"]{1,120})"', e.get("message") or "") for e in events]
    return sorted(m[1] for m in found if m)


def diagnose():
    """Pod phases, waiting reasons and warning reasons of every namespace: names Kubernetes defines, never log text."""
    out = {}
    try:
        for pod in json.loads(kubectl("get", "pods", "-A", "-o", "json"))["items"]:
            state = pod["status"]
            why = [c.get("reason") for c in state.get("conditions", []) if c["status"] != "True" and c.get("reason")]
            for c in state.get("containerStatuses", []) + state.get("initContainerStatuses", []):
                for kind in ("waiting", "terminated"):
                    detail = c.get("state", {}).get(kind)
                    if detail:
                        why.append(f"{detail.get('reason')}:{detail.get('exitCode', '')}:restarts={c['restartCount']}")
            out[pod["metadata"]["name"][:40]] = [state["phase"], pod["spec"].get("nodeName"), *why][:7]
        events = json.loads(kubectl("get", "events", "-A", "-o", "json"))["items"]
        warned = {}
        for e in events:
            if e.get("type") == "Warning":
                key = f"{e['involvedObject']['kind']}/{e['involvedObject'].get('name', '')[:32]}:{e.get('reason')}"
                warned[key] = [
                    e.get("count") or 1,
                    re.sub(r"[^ -~]|[A-Za-z0-9+/=]{40,}", "", e.get("message", ""))[:160],
                ]
        out["warnings"] = dict(list(warned.items())[-10:])
        claim = json.loads(kubectl("get", "pvc", "scratch", "-o", "json"))
        out["pvc"] = claim["status"].get("phase")
    except Exception as error:
        out["diagnose_error"] = type(error).__name__
    return out


def workload(result, stage, method):
    end, seen = time.monotonic() + 1500, set()
    while time.monotonic() < end:
        try:
            nodes = json.loads(kubectl("get", "nodes", "-o", "json"))["items"]
        except subprocess.SubprocessError:
            time.sleep(2)
            continue
        ready = {
            node["metadata"]["name"]
            for node in nodes
            if any(c["type"] == "Ready" and c["status"] == "True" for c in node["status"]["conditions"])
        }
        for role in ROLES:
            if role not in seen and "delivery-" + role in ready:
                seen.add(role)
                stage(role + "_ready")
        if ready == {"delivery-server", "delivery-agent"} and len(nodes) == 2:
            break
        time.sleep(2)
    else:
        raise TimeoutError("two Ready nodes not observed")
    stage("workload")
    steady(end, "apply", "-f", "-", stdin=json.dumps(workload_objects(method)))
    while time.monotonic() < end:
        client = item(end, "pod", "compute")
        phase = client["status"]["phase"]
        if phase == "Failed":
            raise RuntimeError("computation failed")
        if phase == "Succeeded":
            break
        time.sleep(2)
    else:
        raise TimeoutError("computation did not finish")
    if steady(end, "logs", "compute") != f"dns-http=ok pvc=ok answer={ANSWER}":
        raise RuntimeError("wrong computation or I/O")
    stage("first_result")
    web = item(end, "pod", "fixture")
    pvc = item(end, "pvc", "scratch")
    if (
        web["spec"]["nodeName"] != "delivery-server"
        or client["spec"]["nodeName"] != "delivery-agent"
        or not any(c["type"] == "Ready" and c["status"] == "True" for c in web["status"]["conditions"])
        or pvc["status"]["phase"] != "Bound"
    ):
        raise RuntimeError("placement, readiness or PVC mismatch")
    result.update(answer=ANSWER, dns_http=True, pvc=True, pods=["server", "agent"], ready=list(ROLES))
    try:
        result["registry_pulls"] = registry_pulls()
    except (subprocess.SubprocessError, ValueError):
        result["registry_pulls"] = None  # Not observed; the case is not judged by it.


def main(config):
    cfg = json.loads(Path(config).read_text())
    Path(config).unlink()
    result = {k: cfg[k] for k in ("nonce", "role", "method")}
    phase = "starting"
    begin = time.monotonic()

    def stage(name):
        nonlocal phase
        phase = name
        if name in ("server_ready", "agent_ready", "first_result"):
            repeat("K3SSTAGE", f"{cfg['nonce']} {name} {time.monotonic() - begin:.3f}")

    try:
        if cfg["role"] == "builder":
            repeat("B1ATTACH", cfg["nonce"])
            build(cfg, result, stage)
        else:
            stage("provide")
            provide(cfg, result)
            stage("start")
            start(cfg)
            result["version"] = cfg["version"]
            if cfg["role"] == "server":
                workload(result, stage, cfg["method"])
            elif cfg["method"] != "install":
                stage("images")
                wait_images(result)
        result["ok"] = True
    except Exception as error:
        # Do not forward tracebacks, subprocess argv, stdout/stderr, or Kubernetes logs.
        result.update(ok=False, error=type(error).__name__, phase=phase)
        if cfg["role"] == "server" and phase in ("workload", "first_result"):
            result["why"] = diagnose()
            result["images"] = {"log": import_log()}
    repeat("B1RESULT", base64.b64encode(zlib.compress(json.dumps(result).encode())).decode())


if __name__ == "__main__":
    main(*sys.argv[1:])
