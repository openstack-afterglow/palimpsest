"""One Hub-built VM and two plain VMs from the same base image/flavor/network/key; SSH into all, collect, delete.

Reuses scripts/e2e_hub_layer_vm.py (one-shot mutations, exact-ID cleanup). Only our own resources are touched.
"""
import base64
import json
import re
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(Path.home() / "code/palimpsest-worktrees/dev-e2e-script/scripts"))
import e2e_hub_layer_vm as e2e  # noqa: E402
import openstack  # noqa: E402

FLAVOR, NET = "d9d3f14e-323a-4415-a151-91c3e9d7bb3b", "Default"  # cpu.1c_2g
JUMP, SOURCE = "node50", "172.30.0.50/32"
TAG = "hvs-" + uuid.uuid4().hex[:8]
OUT = HERE / TAG
HOSTKEY = re.compile(r"-----BEGIN SSH HOST KEY KEYS-----\s*(.*?)-----END SSH HOST KEY KEYS-----", re.S)
APP = ("mkdir -p /opt/e2e; date > /opt/e2e/started; echo app-started; "
       "while :; do printf 'HTTP/1.0 200 OK\\r\\n\\r\\nlayer-app\\n' | nc -l -p 8080 >/dev/null; done")


def log(event, **f):
    line = json.dumps({"t": time.strftime("%T"), "event": event, **f}, ensure_ascii=False)
    with (OUT / "run.jsonl").open("a") as s:
        s.write(line + "\n")
    print(line, flush=True)


def patient(call, tries=8, pause=20):
    """Reads, authentication and idempotent deletes only: the public API times out now and then."""
    for n in range(tries):
        try:
            return call()
        except Exception as error:
            if n == tries - 1:
                raise
            log("retry", error=f"{type(error).__name__}: {error}"[:160])
            time.sleep(pause)


def connect():
    conn = openstack.connect(cloud="openstack", connect_retries=5, api_timeout=60)
    conn.authorize()
    return conn


def build_inputs(out, token, reference, gpu, _original=e2e.build_inputs):
    context, _ = _original(out, token, reference, False)
    return context, "\n".join([
        f"FROM {reference}", "COPY marker.txt /opt/e2e/marker.txt",
        "RUN printf '#!/bin/sh\\necho hello-from-layer\\n' > /usr/local/bin/layer-tool && chmod 755 /usr/local/bin/layer-tool",
        "ENTRYPOINT []", "CMD " + json.dumps(["/bin/sh", "-c", APP])]) + "\n"


class Client:
    """Pass-through Hub client that adds the SSH key, security group and a resident app with a probe."""

    def __init__(self, inner, extra):
        self.__dict__.update(inner=inner, extra=extra)

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def __setattr__(self, name, value):
        setattr(self.inner, name, value)

    def create_instance(self, spec):
        return self.inner.create_instance({**spec, **self.extra})


def ssh(address, known, command, stdin=None, timeout=900):
    return subprocess.run(
        ["ssh", "-i", str(OUT / "key"), "-oIdentitiesOnly=yes", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
         f"-oUserKnownHostsFile={known}", "-oConnectTimeout=15", f"-oProxyCommand=ssh -oBatchMode=yes -W %h:%p {JUMP}",
         f"ubuntu@{address}", command], input=stdin, capture_output=True, text=True, timeout=timeout)


def inspect(conn, label, server, made):
    ext = patient(lambda: next(n for n in conn.network.networks(is_router_external=True) if n.name == "private_provider"))
    port = patient(lambda: next(iter(conn.network.ports(device_id=server))))
    fip = conn.network.create_ip(floating_network_id=ext.id, port_id=port.id, description=TAG)
    made["fips"].append(fip.id)
    address, known = fip.floating_ip_address, OUT / f"known-{label}"
    limit = time.time() + 900
    while time.time() < limit:
        text = patient(lambda: conn.compute.get_server_console_output(server)["output"])
        block = HOSTKEY.search(text or "")
        if block:
            keys = re.findall(r"(?:ssh-ed25519|ecdsa-sha2-nistp256|ssh-rsa) [A-Za-z0-9+/=]+", block[1])
            known.write_text("".join(f"{address} {k}\n" for k in keys))
            break
        time.sleep(10)
    else:
        raise RuntimeError(f"{label}: no host key on console")
    while (p := ssh(address, known, "cloud-init status --wait >/dev/null; id; echo SHELL=$0; pwd; hostname", timeout=600)).returncode == 255:
        if time.time() > limit:
            raise RuntimeError(f"{label}: ssh failed: {p.stderr[-200:]}")
        time.sleep(10)
    log("ssh-login", label=label, output=p.stdout)
    motd = ssh(address, known, "cat /run/motd.dynamic 2>/dev/null | head -5; env | sort; ls -la ~")
    code = base64.b64encode((HERE / "collect.py").read_bytes()).decode()
    r = ssh(address, known, f"echo {code} | base64 -d > /tmp/c.py && sudo python3 /tmp/c.py", timeout=1500)
    if r.returncode:
        raise RuntimeError(f"{label}: collect failed: {r.stderr[-400:]}")
    view = {**json.loads(r.stdout), "login": p.stdout, "login_env": motd.stdout}
    (OUT / f"{label}.json").write_text(json.dumps(view))
    log("collected", label=label, files=len(view["files"]))


def plain(conn, label, made, key, sg, network):
    server = conn.compute.create_server(
        name=f"{TAG}-{label}", flavor_id=FLAVOR, networks=[{"uuid": network}], key_name=key, security_groups=[{"name": sg}],
        metadata={"palimpsest_proof": TAG},
        block_device_mapping=[{"uuid": e2e.DEFAULT_BASE, "source_type": "image", "destination_type": "volume",
                               "volume_size": 20, "boot_index": 0, "delete_on_termination": True}])
    made["servers"].append(server.id)
    limit = time.time() + 900
    while (s := patient(lambda: conn.compute.get_server(server.id))).status != "ACTIVE":
        if s.status == "ERROR" or time.time() > limit:
            raise RuntimeError(f"{label}: {s.status}")
        time.sleep(5)
    made["volumes"] += [v.id for v in s.attached_volumes]
    inspect(conn, label, server.id, made)


def hub(conn, made, key, sg):
    args = e2e.parse_args(["--out", str(OUT / "hub"), "--flavor", FLAVOR, "--boot-gib", "20", "--writable-gib", "8"])
    args.out.mkdir(mode=0o700)
    e2e.build_inputs = build_inputs
    e2e.workload_result = lambda row, token, gpu: {"passed": row.get("status") == "ready", "row_status": row.get("status"),
                                                   "error": row.get("error_code"), "result": row.get("result")}
    evidence = e2e.Evidence(args.out, name=f"{TAG}-hub", check="layer", base_image=args.base_image, flavor=FLAVOR, gpu_profile=None)
    evidence.summary["cleanup"] = {"state": "pending", "provider_absence_independently_verified": False}
    client = Client(patient(lambda: e2e.hub_client(args.hub, args.cloud)),
                    {"key_name": key, "security_group_ids": [sg], "readiness_argv": ["/bin/sh", "-c", "test -s /opt/e2e/started"]})
    made["hub"] = (client, evidence)
    e2e.smoke(client, args, evidence, uuid.uuid4().hex)
    made["volumes"].append(evidence.summary["boot_volume_id"])
    made["hub_server"] = evidence.summary["server_id"]
    log("hub-ready", boot_seconds=evidence.summary["boot_seconds"], server=made["hub_server"])
    inspect(conn, "hub", made["hub_server"], made)


def main():
    OUT.mkdir(mode=0o700)
    conn = patient(connect)
    made = {"servers": [], "volumes": [], "fips": []}
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", TAG, "-f", str(OUT / "key")], check=True)
    sg = None
    try:
        conn.compute.create_keypair(name=TAG, public_key=(OUT / "key.pub").read_text().strip())
        sg = conn.network.create_security_group(name=TAG, description="temporary structure comparison").id
        conn.network.create_security_group_rule(security_group_id=sg, direction="ingress", ethertype="IPv4", protocol="tcp",
                                                port_range_min=22, port_range_max=22, remote_ip_prefix=SOURCE)
        network = patient(lambda: next(n.id for n in conn.network.networks(name=NET)))
        with ThreadPoolExecutor(3) as pool:
            jobs = {"hub": pool.submit(hub, conn, made, TAG, sg)}
            for label in ("plain-a", "plain-b"):
                jobs[label] = pool.submit(plain, patient(connect), label, made, TAG, sg, network)
        for label, job in jobs.items():
            if job.exception():
                log("failed", label=label, error=f"{type(job.exception()).__name__}: {job.exception()}"[:400])
    finally:
        log("cleanup", **{k: v for k, v in made.items() if k != "hub"})
        steps = [lambda f=f: conn.network.delete_ip(f) for f in made["fips"]]
        steps += [lambda s=s: conn.compute.delete_server(s) for s in made["servers"]]
        if "hub" in made:
            steps.append(lambda: e2e.cleanup(*made["hub"], 900))
        for step in steps:
            try:
                patient(step, tries=4)
            except Exception as error:
                log("cleanup-failed", error=f"{type(error).__name__}: {error}"[:300])
        for _ in range(40):
            left = patient(lambda: [s.name for s in conn.compute.servers() if s.name.startswith(TAG)])
            if not left:
                break
            time.sleep(6)
        for step in (lambda: sg and conn.network.delete_security_group(sg), lambda: conn.compute.delete_keypair(TAG)):
            try:
                patient(step, tries=5)
            except Exception as error:
                log("cleanup-failed", error=f"{type(error).__name__}: {error}"[:300])
        time.sleep(10)
        log("left", servers=left,
            volumes=patient(lambda: [v.id for v in conn.block_storage.volumes() if v.id in made["volumes"]]),
            fips=patient(lambda: [f.id for f in conn.network.ips(description=TAG)]),
            sgs=patient(lambda: [g.id for g in conn.network.security_groups(name=TAG)]),
            keys=patient(lambda: [k.name for k in conn.compute.keypairs() if k.name == TAG]))


if __name__ == "__main__":
    main()
