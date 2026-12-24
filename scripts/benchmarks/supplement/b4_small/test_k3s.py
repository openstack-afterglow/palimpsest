"""Offline coverage of the runner, guest contract and dependency-ordered cleanup."""

import ast
import base64
import json
import subprocess
import threading
import zlib
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import k3s
import k3s_node_guest as guest
import openstack
import pytest


class Clock:
    def __init__(self):
        self.t = 0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


def frame(row):
    return "B1RESULT " + base64.b64encode(zlib.compress(json.dumps(row).encode())).decode()


class FakeCloud:
    """Cinder ancestry and Nova attachments block out-of-order deletions."""

    def __init__(self, clock, failures=(), *, upload_failures=0):
        self.marker = "k3sd-" + "a" * 16
        self.clock, self.failures, self.upload_failures = clock, set(failures), upload_failures
        self.objects = {k: {} for k in ("server", "volume", "snapshot", "image")}
        self.uploads, self.launches, self.deleted = [], [], []
        self.tokens, self.payloads, self.read_only = {}, {}, set()
        self.gate = threading.Lock()
        self.interrupt = None
        self.bad_answer = None
        self.upload_interrupt = False
        self.stall_until = 0

    def ceph_state(self):
        return {"checks": ["SLOW_OPS"] if self.clock.now() < self.stall_until else [], "pgs": ["active+clean"]}

    def preflight(self, builder):
        assert not self.objects["server"]

    def add(self, kind, key, **row):
        name = f"{self.marker}-{key}"
        with self.gate:
            assert name not in self.objects[kind]
            self.objects[kind][name] = row
        return name

    def volume(self, key, size, image=None, snapshot=None):
        assert not snapshot or snapshot in self.objects["snapshot"]
        assert image is None or image == "base" or image in self.objects["image"]
        return self.add("volume", key, image=image, snapshot=snapshot, size=size)

    def readonly(self, store):
        assert store in self.objects["volume"]
        self.read_only.add(store)

    def ensure_snapshot(self, volume, seconds):
        assert not self.objects["server"]
        self.readonly(volume)
        return self.find("snapshot", "store-snap") or self.add("snapshot", "store-snap", parent=volume)

    def find(self, kind, key):
        return self.resources(kind, key).get(f"{self.marker}-{key}")

    def available(self, volume, seconds):
        assert volume in self.objects["volume"] and seconds > 0

    def start_upload(self, volume, key):
        self.uploads.append((key, self.clock.now()))
        return self.add("image", key, parent=volume, good=len(self.uploads) > self.upload_failures)

    def ready_image(self, image, volume, seconds):
        if self.upload_interrupt:
            self.upload_interrupt = False
            raise KeyboardInterrupt
        self.clock.sleep(7)
        assert self.objects["image"][image]["parent"] == volume
        if not self.objects["image"][image]["good"]:
            self.stall_until = self.clock.now() + 40
            raise RuntimeError("synthetic failed upload")

    def launch(self, key, data, volumes, seconds, *, builder=False):
        body = json.loads(base64.b64decode(data).decode().split("\n", 1)[1])
        files = {r["path"]: r["content"] for r in body["write_files"]}
        cfg = json.loads(files["/opt/b1-input.json"])
        secret = files.get(k3s.TOKEN_PATH)
        assert not secret or len(secret) == 64
        assert not secret or secret not in json.dumps(body["runcmd"])
        assert cfg["version"] == k3s.VERSION
        if cfg["method"] == "layer":
            assert volumes[1] == cfg["store"] and cfg["store"] in self.read_only
        assert all(v in self.objects["volume"] for v in volumes)
        if not builder:
            case = key.rsplit("-", 1)[0]
            self.tokens.setdefault(case, []).append(secret)
            self.payloads[key] = data
            if cfg["role"] == "agent":
                assert cfg["server_ip"] == "192.0.2.1"
                assert self.tokens[case][-2] == secret
        sid = self.add("server", key, cfg=cfg, token=secret, data=data, volumes=volumes.copy())
        self.launches.append(key)
        self.clock.sleep(2)
        if key == self.interrupt:
            raise KeyboardInterrupt  # create succeeds but the caller never gets the reply
        return sid, "host-hash-" + key[-6:], "192.0.2.1"

    def attach(self, server, volume):
        self.objects["server"][server]["volumes"].append(volume)

    def console(self, sid):
        node = self.objects["server"][sid]
        cfg = node["cfg"]
        proof = {k: cfg[k] for k in ("role", "nonce", "method", "version")}
        proof["ok"] = True
        if cfg["role"] == "builder":
            if len(node["volumes"]) == 1:
                return "B1ATTACH " + cfg["nonce"] + "\n"
            proof.update(blob_bytes=99, blob_sha="b" * 64)
        if cfg["method"] == "layer":
            proof["attached_ro"] = True
        lines = ["synthetic serial evidence"]
        if cfg["role"] == "server":
            proof.update(answer=k3s.ANSWER, dns_http=True, pvc=True, ready=list(k3s.ROLES), pods=list(k3s.ROLES))
            for phase in k3s.STAGES:
                lines.append(f"K3SSTAGE {cfg['nonce']} {phase} 1.234")
            if sid.removesuffix("-server").removeprefix(self.marker + "-") in self.failures:
                secret = node["token"]
                proof.update(ok=False, error=secret, phase="workload")
                lines += [secret, base64.b64encode(secret.encode()).decode(), node["data"]]
            if sid.removesuffix("-server").removeprefix(self.marker + "-") == self.bad_answer:
                proof["answer"] = 0
        return "\n".join([*lines, "B1RESULT c29tZV9ub25zZW5zZQ==", frame({**proof, "nonce": "wrong"}), frame(proof)])

    def resources(self, kind, prefix=""):
        return {n: n for n in self.objects[kind] if n.startswith(f"{self.marker}-{prefix}")}

    def remove(self, kind, ident):
        self.deleted.append((kind, ident))
        del self.objects[kind][ident]

    def delete_server(self, ident):
        self.remove("server", ident)

    def delete_volume(self, ident):
        assert all(ident not in node["volumes"] for node in self.objects["server"].values())
        assert all(row["parent"] != ident for kind in ("snapshot", "image") for row in self.objects[kind].values())
        self.remove("volume", ident)

    def delete_snapshot(self, ident):
        assert all(row["snapshot"] != ident for row in self.objects["volume"].values())
        self.remove("snapshot", ident)

    def delete_image(self, ident, key):
        assert ident == f"{self.marker}-{key}"
        assert all(row["image"] != ident for row in self.objects["volume"].values())
        self.remove("image", ident)


def runner(tmp_path, cloud):
    clock = cloud.clock
    return k3s.Campaign(
        cloud,
        tmp_path,
        end=clock.now() + 1e6,
        marker=cloud.marker,
        base_image="base",
        clock=clock.now,
        monotonic=clock.now,
        sleep=clock.sleep,
    )


def rows(run, event):
    return [r for r in run.rows() if r["event"] == event]


def test_rotation_plan_and_old_pins(monkeypatch, capsys):
    monkeypatch.setattr(k3s, "Cloud", lambda *a: pytest.fail("network adapter used in plan"))
    monkeypatch.setattr(k3s.small, "lock", lambda: pytest.fail("lock used in plan"))
    assert k3s.main(["plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["cases"] == 30 and plan["consumer_vms"] == 60
    assert plan["peak_quota"] == dict(instances=2, cores=8, ram=16384, volumes=6, gigabytes=108, snapshots=1, ports=2)
    for r in range(10):
        m = k3s.METHODS
        assert plan["schedule"][r * 3 : (r + 1) * 3] == [{"round": r + 1, "method": a} for a in m[r % 3 :] + m[: r % 3]]
    old = ast.parse((Path(k3s.__file__).parent.parent / "k3s_pair.py").read_text())
    pins = {
        node.targets[0].id: ast.literal_eval(node.value)
        for node in old.body
        if isinstance(node, ast.Assign)
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id in ("VERSION", "K3S_SHA", "AIRGAP_SHA")
    }
    assert pins == dict(VERSION=k3s.VERSION, K3S_SHA=k3s.BINARY_SHA, AIRGAP_SHA=k3s.AIRGAP_SHA)


def test_failure_continues_records_phases_and_leaks_no_token(tmp_path):
    cloud = FakeCloud(Clock(), ["r01-install", "r04-golden"])
    run = runner(tmp_path, cloud)
    assert run.run(lambda: False) == "complete"
    results = rows(run, "case_result")
    assert [r["id"] for r in results] == [k3s.key_for(s) for s in k3s.schedule()]
    assert [r["id"] for r in results if not r["ok"]] == ["r01-install", "r04-golden"]
    assert results[1]["proof"]["answer"] == k3s.ANSWER
    for key in ("volume_s", "server_active_s", "agent_active_s", "server_ready_s", "agent_ready_s", "first_result_s"):
        assert 0 <= results[1][key] <= results[1]["total_s"]
    assert all(results[1]["hosts"].values()) and results[1]["ceph_samples"]
    assert len(list(tmp_path.glob("*.console.txt"))) == 4
    assert "synthetic serial evidence" in (tmp_path / f"{cloud.marker}-r01-install-server.console.txt").read_text()
    assert len({v[0] for v in cloud.tokens.values()}) == 30
    for path in tmp_path.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            for tokens in cloud.tokens.values():
                assert tokens[0].encode() not in raw and base64.b64encode(tokens[0].encode()) not in raw
            assert all(value.encode() not in raw for value in cloud.payloads.values())
    assert not any(cloud.objects.values())


@pytest.mark.parametrize(
    ("failed_rounds", "fail_methods", "cases", "reason"),
    [
        ({1, 2, 3}, {"install"}, 9, "3 consecutive failed rounds"),
        ({1, 2, 4}, set(k3s.METHODS), 12, "9 failed cases"),
    ],
)
def test_stop_bounds(tmp_path, failed_rounds, fail_methods, cases, reason):
    failures = [k3s.key_for(s) for s in k3s.schedule() if s["round"] in failed_rounds and s["method"] in fail_methods]
    cloud = FakeCloud(Clock(), failures)
    run = runner(tmp_path, cloud)
    if reason == "9 failed cases":
        assert run.run(lambda: len(rows(run, "case_result")) == 10) == "paused"
        run = runner(tmp_path, cloud)
    assert run.run(lambda: False) == "stopped"
    assert len(rows(run, "case_result")) == cases
    assert rows(run, "finished")[0]["reason"] == reason
    assert not any(cloud.objects.values())


def test_pause_and_resume_without_repeating_result_or_build(tmp_path):
    cloud = FakeCloud(Clock())
    run = runner(tmp_path, cloud)
    assert run.run(lambda: True) == "paused" and not cloud.launches
    assert run.run(lambda: len(rows(run, "case_result")) == 7) == "paused"
    first = list(cloud.launches)
    with run.ledger_path.open("ab") as stream:
        stream.write(b'{"event": "torn')
    run = runner(tmp_path, cloud)
    assert run.run(lambda: False) == "complete"
    assert Counter(cloud.launches) == dict.fromkeys(cloud.launches, 1)
    assert cloud.launches[: len(first)] == first
    assert len(rows(run, "prepared")) == 1 and len(rows(run, "case_result")) == 30
    assert run.run(lambda: False) == "complete"
    assert len(cloud.launches) == 61 and not any(cloud.objects.values())


def test_reconcile_interrupted_create_and_restart_unfinished_case(tmp_path):
    cloud = FakeCloud(Clock())
    cloud.interrupt = "r01-golden-agent"
    run = runner(tmp_path, cloud)
    with pytest.raises(KeyboardInterrupt):
        run.run(lambda: False)
    assert len(rows(run, "case_result")) == 1
    cloud.interrupt = None
    assert runner(tmp_path, cloud).run(lambda: False) == "complete"
    assert len(rows(run, "interrupted_case")) == 1
    assert cloud.launches.count("r01-install-server") == 1
    assert cloud.launches.count("r01-golden-server") == 2
    old, _, new, _ = cloud.tokens["r01-golden"]
    assert old != new
    assert all(old not in path.read_text() for path in tmp_path.iterdir())
    assert not any(cloud.objects.values())


@pytest.mark.parametrize("failures", [2, 3])
def test_golden_upload_waits_again_after_failure_and_is_bounded(tmp_path, failures):
    cloud = FakeCloud(Clock(), upload_failures=failures)
    cloud.stall_until = 100
    run = runner(tmp_path, cloud)
    assert run.run(lambda: False) == ("complete" if failures == 2 else "preparation_failed")
    assert len(cloud.uploads) == 3 and len(rows(run, "upload_failure")) == failures
    assert cloud.uploads[0][1] >= 160
    assert all(t - prev >= 107 for (_, prev), (_, t) in zip(cloud.uploads, cloud.uploads[1:], strict=False))
    assert not any(cloud.objects.values())


def test_upload_resume_uses_already_submitted_attempt(tmp_path):
    cloud = FakeCloud(Clock())
    cloud.upload_interrupt = True
    run = runner(tmp_path, cloud)
    with pytest.raises(KeyboardInterrupt):
        run.run(lambda: False)
    assert runner(tmp_path, cloud).run(lambda: False) == "complete"
    assert len(cloud.uploads) == 1 and cloud.launches.count("prep-builder") == 1
    assert not any(cloud.objects.values())


def test_ready_alone_or_wrong_answer_is_not_a_pass(tmp_path):
    cloud = FakeCloud(Clock())
    cloud.bad_answer = "r01-install"
    run = runner(tmp_path, cloud)
    assert run.run(lambda: False) == "complete"
    first = rows(run, "case_result")[0]
    assert not first["ok"] and first["server_ready_s"] is not None and first["agent_ready_s"] is not None
    assert first["proof"] is None


def test_internal_endpoint_and_guest_token_file_argv(monkeypatch):
    conn = SimpleNamespace(authorize=lambda: None, current_project_id="project")
    seen = []
    monkeypatch.setattr(openstack, "connect", lambda **kw: seen.append(kw) or conn)
    cloud = object.__new__(k3s.Cloud)
    cloud.bench, cloud.local = SimpleNamespace(PROJECT="project"), threading.local()
    assert cloud.c is cloud.c is conn
    assert seen[0]["interface"] == "internal" and len(seen) == 1
    argv = []
    monkeypatch.setattr(guest, "cmd", lambda *args: argv.append(args) or "")
    dummy = object()
    guest.start({"role": "agent", "server_ip": "192.0.2.1", "token": dummy})
    assert "--token-file" in argv[-1] and k3s.TOKEN_PATH in argv[-1] and "--token" not in argv[-1]
    assert all(dummy not in a for a in argv)
    web, service, pvc, client = guest.workload_objects("install")["items"]
    assert web["metadata"]["labels"] == service["spec"]["selector"]
    assert client["spec"]["nodeSelector"] != web["spec"]["nodeSelector"]
    assert client["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"] == pvc["metadata"]["name"]
    assert "fixture.default.svc.cluster.local" in client["spec"]["containers"][0]["command"][-1]


def test_resume_after_committed_failure_but_before_cleanup(tmp_path, monkeypatch):
    cloud = FakeCloud(Clock(), ["r01-install"])
    run = runner(tmp_path, cloud)
    sweep = run.sweep

    def interrupt(prefix="", **kwargs):
        if prefix == "r01-install-":
            raise KeyboardInterrupt
        return sweep(prefix, **kwargs)

    monkeypatch.setattr(run, "sweep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        run.run(lambda: False)
    assert len(rows(run, "case_result")) == 1 and cloud.objects["server"]
    assert runner(tmp_path, cloud).run(lambda: False) == "complete"
    assert cloud.launches.count("r01-install-server") == 1
    assert len(rows(run, "case_result")) == 30 and not any(cloud.objects.values())
    assert len(list(tmp_path.glob("*.console.txt"))) == 2
    assert all(cloud.tokens["r01-install"][0] not in path.read_text() for path in tmp_path.iterdir())


def test_sdk_upload_and_quota_dispatch(monkeypatch):
    seen = []
    iid = "11111111-1111-4111-8111-111111111111"

    def upload(volume, name, **args):
        seen.append((volume, name, args))
        return {"image_id": iid}

    class Quota(dict):
        usage = dict(instances=0, cores=0, ram=0, volumes=0, gigabytes=0, snapshots=0)
        reserved = dict.fromkeys(usage, 0)

    limits = Quota(instances=2, cores=8, ram=16384, volumes=4, gigabytes=72, snapshots=1)
    compute = SimpleNamespace(
        get_quota_set=lambda *_a, **_kw: limits,
        get_flavor=lambda f: (
            SimpleNamespace(vcpus=2, ram=8192) if f == k3s.CONSUMER_FLAVOR else SimpleNamespace(vcpus=8, ram=16384)
        ),
    )
    storage = SimpleNamespace(
        get_quota_set=lambda *_a, **_kw: limits,
        upload_volume_to_image=upload,
        get_volume=lambda _: SimpleNamespace(status="available"),
    )
    network = SimpleNamespace(
        get_quota=lambda *_a, **_kw: SimpleNamespace(ports={"limit": 2, "used": 0, "reserved": 0})
    )
    image = SimpleNamespace(
        get_image=lambda _: SimpleNamespace(
            status="active", owner="project", visibility="private", disk_format="raw", size=k3s.BOOT * 2**30
        )
    )
    conn = SimpleNamespace(
        current_project_id="project", compute=compute, block_storage=storage, network=network, image=image
    )

    def until(read, state, seconds):
        assert seconds > 0
        obj = read()
        assert obj.status == state
        return obj

    cloud = object.__new__(k3s.Cloud)
    cloud.marker = "test-marker"
    cloud.local = SimpleNamespace(conn=conn)
    cloud.bench = SimpleNamespace(PROJECT="project", until=until)
    cloud.preflight(True)
    cloud.preflight(False)
    monkeypatch.setitem(limits, "cores", 3)
    with pytest.raises(RuntimeError, match="quota unavailable"):
        cloud.preflight(False)
    cloud.available("source", 120)
    assert cloud.start_upload("source", "golden-upload-1") == iid
    cloud.ready_image(iid, "source", 120)
    assert seen == [
        (
            "source",
            "test-marker-golden-upload-1",
            {"disk_format": "raw", "container_format": "bare", "visibility": "private"},
        )
    ]


@pytest.mark.parametrize("last,passed", [(100, True), (101, False)])
def test_guest_client_checks_pvc_and_known_answer(tmp_path, last, passed):
    client = guest.workload_objects("golden")["items"][-1]
    container = client["spec"]["containers"][0]
    assert container["imagePullPolicy"] == "Never"
    shell, flags, script = container["command"]
    data = tmp_path / "data"
    data.mkdir()
    script = script.replace("/tmp/numbers", f"{tmp_path}/numbers").replace("/data/numbers", f"{data}/numbers")
    # Stub the HTTP transport and sync only; run the write/read/compute steps with the real shell.
    fixture = " ".join(map(str, [*range(1, 100), last]))
    stubs = f"""wget() {{ test "$6" = http://fixture.default.svc.cluster.local:8080/numbers || exit 9;
        printf '%s\\n' {fixture} > "$5"; }}
    sync() {{ test "$#" -eq 0 || echo "sync: ignoring all arguments"; }}
    """
    # kubectl logs returns stdout and stderr together: a warning there makes a right answer look wrong.
    run = subprocess.run(
        [shell, flags, stubs + script],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=10,
        check=False,
    )
    assert (run.returncode == 0) == passed
    assert (data / "numbers").is_file()
    assert run.stdout.strip() == (f"dns-http=ok pvc=ok answer={guest.ANSWER}" if passed else "")


def test_guest_asks_the_api_again_after_a_transient_failure_but_not_for_ever(monkeypatch):
    import subprocess

    now, calls = [0.0], []
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))

    def flaky(*args, stdin=None):
        calls.append(args)
        if len(calls) < 3:
            raise subprocess.TimeoutExpired("k3s", 15)
        return "answer"

    monkeypatch.setattr(guest, "kubectl", flaky)
    assert guest.steady(100, "get", "pod") == "answer" and len(calls) == 3

    def dead(*args, stdin=None):
        raise subprocess.CalledProcessError(1, "k3s")

    monkeypatch.setattr(guest, "kubectl", dead)
    with pytest.raises(subprocess.CalledProcessError):
        guest.steady(now[0] + 10, "get", "pod")
    assert now[0] < 60


def test_diagnosis_names_the_reason_a_pod_waits_and_no_opaque_text(monkeypatch):
    secret = "K10" + "a" * 60
    pods = {
        "items": [
            {
                "metadata": {"name": "compute"},
                "spec": {"nodeName": "delivery-agent"},
                "status": {
                    "phase": "Pending",
                    "conditions": [{"status": "False", "reason": "ContainersNotReady"}],
                    "containerStatuses": [{"restartCount": 0, "state": {"waiting": {"reason": "ErrImageNeverPull"}}}],
                },
            }
        ]
    }
    events = {
        "items": [
            {
                "type": "Warning",
                "reason": "Failed",
                "message": "token " + secret,
                "involvedObject": {"kind": "Pod", "name": "compute"},
            },
            {"type": "Normal"},
        ]
    }
    answers = {"pods": pods, "events": events, "pvc": {"status": {"phase": "Pending"}}}
    monkeypatch.setattr(guest, "kubectl", lambda verb, kind, *rest: json.dumps(answers[kind]))
    out = guest.diagnose()
    assert out["compute"] == ["Pending", "delivery-agent", "ContainersNotReady", "ErrImageNeverPull::restarts=0"]
    assert out["pvc"] == "Pending" and secret not in json.dumps(out)


def test_agent_tells_a_stored_image_from_one_kubelet_can_use(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(guest.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(guest.time, "sleep", lambda s: now.__setitem__(0, now[0] + s))
    usable = [False]

    def cmd(*args, **_):
        if args[0] == "journalctl":
            return "Importing images from /x\nImported 8 images from /x in 9s\nother"
        if "crictl" in args and not usable[0]:
            raise subprocess.CalledProcessError(1, "crictl")
        return guest.BUSYBOX

    monkeypatch.setattr(guest, "cmd", cmd)
    result = {}
    with pytest.raises(RuntimeError, match="not imported"):
        guest.wait_images(result)
    images = result["images"]
    assert images["stored"] is not None and images["finished"] is not None and images["usable"] is None
    assert images["containerd"] == ["log unavailable"] and "other" not in images["log"]
    usable[0] = True
    guest.wait_images(result)
    assert result["images"]["usable"] is not None and "containerd" not in result["images"]


def test_service_retries_do_not_pollute_the_answer():
    script = guest.workload_objects("layer")["items"][-1]["spec"]["containers"][0]["command"][2]
    assert "/numbers 2>/dev/null; then" in script


@pytest.mark.parametrize("status,found,creates", [(500, True, 1), (500, False, 1), (403, True, 1)])
def test_a_failed_create_is_looked_up_and_never_sent_twice(monkeypatch, status, found, creates):
    sent, looked = [], []

    class Refused(Exception):
        status_code = status

    def create_server(**kwargs):
        sent.append(kwargs["name"])
        raise Refused

    sid = "00000000-0000-4000-8000-000000000001"
    server = SimpleNamespace(
        project_id="project",
        name="m-r01-layer-server",
        metadata={"palimpsest_proof": "m"},
        attached_volumes=[{"id": "v"}],
        addresses={"net": [{"addr": "192.0.2.1", "OS-EXT-IPS:type": "fixed"}]},
        host_id="host",
    )
    cloud = object.__new__(k3s.Cloud)
    cloud.marker = "m"
    compute = SimpleNamespace(create_server=create_server, get_server=lambda _: server)
    cloud.local = SimpleNamespace(conn=SimpleNamespace(compute=compute))
    cloud.bench = SimpleNamespace(PROJECT="project", NETWORK="net", until=lambda read, state, seconds: read())
    monkeypatch.setattr(k3s.time, "sleep", lambda _: None)
    monkeypatch.setattr(cloud, "find", lambda kind, key: looked.append(key) or (sid if found else None), raising=False)
    if status == 500 and found:
        assert cloud.launch("r01-layer-server", "data", ["v"], 60) == (sid, "host", "192.0.2.1")
    else:
        with pytest.raises(Refused):
            cloud.launch("r01-layer-server", "data", ["v"], 60)
    assert len(sent) == creates and bool(looked) == (status == 500)


def test_registry_pulls_come_from_kubelet_events_and_pods_use_the_helper_image_name(monkeypatch):
    events = {
        "items": [
            {"message": 'Successfully pulled image "rancher/x:1" in 2s (2s including waiting)'},
            {"message": 'Container image "rancher/y:1" already present on machine'},
            {"message": None},
        ]
    }
    monkeypatch.setattr(guest, "kubectl", lambda *args: json.dumps(events))
    assert guest.registry_pulls() == ["rancher/x:1"]
    pods = [o for o in guest.workload_objects("golden")["items"] if o["kind"] == "Pod"]
    assert {p["spec"]["containers"][0]["image"] for p in pods} == {"rancher/mirrored-library-busybox:1.37.0"}
