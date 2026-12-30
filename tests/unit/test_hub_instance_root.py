"""Offline checks of the Hub oci-root carrier's PID 1: validators, the Hub client against a local
HTTP server, and the boot sequence with injected syscalls. Nothing here mounts, boots or switches a
root; kernel behaviour stays unproven.
"""

import base64
import errno
import hashlib
import http.client
import http.server
import json
import os
import shutil
import stat
import struct
import subprocess
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from palimpsest_local import hub_instance_root as init
from palimpsest_local import nova_ceph_boot as precedent

INSTANCE = "12345678-1234-4234-8234-123456789abc"
CAPABILITY = "bootstrap-capability-" + "x" * 24
NOW = 1_900_000_000
LAYER_A = b"hsqs" + b"A" * 5000
LAYER_B = b"hsqs" + b"B" * 300


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def spec(**changes):
    return {
        "instance_id": INSTANCE,
        "origin": "https://hub.example.test",
        "capability": CAPABILITY,
        "expires_at": NOW + 3600,
        "layers": [
            {"digest": digest(LAYER_A), "size_bytes": len(LAYER_A)},
            {"digest": digest(LAYER_B), "size_bytes": len(LAYER_B)},
        ],
        "mode": "oci-chroot",
        "runtime_mode": "oci-root",
        "runtime": {"entrypoint": ["/app"], "cmd": [], "env": ["A=b"], "working_dir": "/srv", "user": "1000"},
        "writable_bytes": 1024**3,
        "command": ["/app", "serve"],
        "readiness_argv": ["/app", "ready"],
        "ca_certificates": [],
        "name": "web-1",
        **changes,
    }


def document(**changes):
    return {
        "schema": init.BOOTSTRAP_SCHEMA,
        "contract": init.CARRIER_CONTRACT,
        "reserved_root": "/.palimpsest",
        "spec": spec(),
        **changes,
    }


def code(call, *args, **kwargs):
    with pytest.raises(precedent.BootError) as error:
        call(*args, **kwargs)
    return error.value.code


def public_key(kind="ssh-ed25519", payload=b"k" * 32):
    blob = len(kind).to_bytes(4, "big") + kind.encode() + len(payload).to_bytes(4, "big") + payload
    return kind + " " + base64.b64encode(blob).decode()


# --- contract -------------------------------------------------------------------------------------


def test_bootstrap_document_is_accepted_and_retained_copy_drops_the_capability():
    accepted = init.validate_bootstrap(document(), now=NOW)
    assert accepted["instance_id"] == INSTANCE
    restart = {"policy": "unless-stopped", "capability": "restart-capability-" + "y" * 24}
    with_restart = init.validate_bootstrap(document(spec=spec(restart=restart)), now=NOW)
    retained = init.retained_spec(with_restart)
    assert "capability" not in retained and "expires_at" not in retained and retained["restart"] == restart
    assert init.validate_spec(retained, retained=True) == retained
    assert CAPABILITY not in json.dumps(retained)


@pytest.mark.parametrize("number", [1, 2, 3, 28, 64])
def test_declared_stop_signal_is_accepted_and_retained_on_reboot(number):
    accepted = init.validate_bootstrap(document(spec=spec(stop_signal=number)), now=NOW)
    retained = init.retained_spec(accepted)
    assert retained["stop_signal"] == number and "capability" not in retained
    assert init.validate_spec(retained, retained=True) == retained


@pytest.mark.parametrize("invalid", [True, None, 0, 65, "2", 2.0])
def test_invalid_stop_signal_is_rejected_in_metadata_and_retained_state(invalid):
    configured = spec(stop_signal=invalid)
    assert code(init.validate_bootstrap, document(spec=configured), now=NOW) == "spec_stop_signal"
    del configured["capability"], configured["expires_at"]
    assert code(init.validate_spec, configured, retained=True) == "spec_stop_signal"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda d: d.update(schema="palimpsest.instance.oci-root.bootstrap.v2"), "bootstrap_contract"),
        (lambda d: d.update(contract="other"), "bootstrap_contract"),
        (lambda d: d.update(reserved_root="/opt"), "bootstrap_reserved_root"),
        (lambda d: d.update(extra=1), "bootstrap_fields"),
        (lambda d: d["spec"].update(expires_at=NOW), "bootstrap_expired"),
        (lambda d: d["spec"].update(gpu={"device_count": 1}), "spec_fields"),
        (lambda d: d["spec"].update(cluster={"role": "server"}), "spec_fields"),
        (lambda d: d["spec"].update(session_report={"capability": "x"}), "spec_fields"),
        (lambda d: d["spec"].pop("readiness_argv"), "spec_fields"),
        (lambda d: d["spec"].update(mode="application"), "spec_mode"),
        (lambda d: d["spec"].update(runtime_mode="oci-chroot"), "spec_mode"),
        (lambda d: d["spec"].update(instance_id=INSTANCE.upper()), "instance_uuid"),
        (lambda d: d["spec"].update(origin="http://hub.example.test"), "origin"),
        (lambda d: d["spec"].update(origin="https://user@hub.example.test"), "origin"),
        (lambda d: d["spec"].update(origin="https://hub.example.test/v1"), "origin"),
        (lambda d: d["spec"].update(origin="https://hub.example.test/"), "origin"),
        (lambda d: d["spec"].update(capability="short"), "spec_capability"),
        (lambda d: d["spec"].update(capability="a b" * 20), "spec_capability"),
        (lambda d: d["spec"].update(layers=[]), "layers"),
        (lambda d: d["spec"]["layers"][0].update(digest="sha256:XYZ"), "digest"),
        (lambda d: d["spec"]["layers"][0].update(size_bytes=0), "layer_size"),
        (lambda d: d["spec"]["layers"][0].update(path="/etc"), "layer_fields"),
        (lambda d: d["spec"].update(writable_bytes=1), "invalid_writable_capacity"),
        (lambda d: d["spec"].update(writable_bytes=1.5 * 1024**3), "invalid_writable_capacity"),
        (lambda d: d["spec"].update(command=[]), "spec_command"),
        (lambda d: d["spec"].update(command=[""]), "spec_command"),
        (lambda d: d["spec"].update(command=["a\x00b"]), "spec_command"),
        (lambda d: d["spec"].update(readiness_argv="/bin/true"), "spec_readiness"),
        (lambda d: d["spec"]["runtime"].update(env=["no-equals"]), "runtime_env"),
        (lambda d: d["spec"]["runtime"].pop("user"), "runtime_fields"),
        (lambda d: d["spec"].update(ca_certificates=["not a certificate"]), "ca_certificates"),
        (lambda d: d["spec"].update(restart={"policy": "always", "capability": "z" * 40}), "spec_restart"),
        (lambda d: d["spec"].update(name="bad name"), "spec_name"),
    ],
)
def test_bootstrap_document_is_refused_rather_than_partly_used(change, expected):
    changed = deepcopy(document())
    change(changed)
    assert code(init.validate_bootstrap, changed, now=NOW) == expected


def test_only_bare_public_keys_of_known_types_become_authorized_keys():
    key = public_key()
    assert init.authorized_keys(None) == []
    assert init.authorized_keys({"laptop": key + " me@laptop\n", "again": key}) == [key]
    for bad in (
        'command="/bin/sh" ' + key,
        "ssh-dss " + key.split()[1],
        "ssh-rsa " + key.split()[1],  # declared type differs from the type inside the blob
        "ssh-ed25519 not-base64!",
        key + "\nssh-ed25519 " + key.split()[1],
        "ssh-ed25519",
        5,
    ):
        assert code(init.authorized_keys, {"k": bad}) == "ssh_public_key"
    assert code(init.authorized_keys, [key]) == "ssh_public_keys"
    assert code(init.authorized_keys, {str(i): key for i in range(17)}) == "ssh_public_keys"


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="needs OpenSSH ssh-keygen for the comparison")
def test_fingerprint_equals_the_one_openssh_prints(tmp_path):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(tmp_path / "key")], check=True, timeout=30)
    line = init.authorized_keys({"k": (tmp_path / "key.pub").read_text()})[0]
    shown = subprocess.run(
        ["ssh-keygen", "-l", "-E", "sha256", "-f", str(tmp_path / "key.pub")],
        check=True,
        capture_output=True,
        text=True,
        timeout=30,
    ).stdout.split()[1]
    assert init.key_fingerprint(line) == shown


def metadata(meta=None, user_data=None):
    meta = {
        "uuid": "99999999-9999-4999-8999-999999999999",
        "hostname": "Web-1.novalocal",
        "meta": {"palimpsest_instance_id": INSTANCE},
        "public_keys": {"laptop": public_key()},
        **(meta or {}),
    }

    def fetch(path, maximum=65536):
        if path.endswith("user_data"):
            return json.dumps(user_data if user_data is not None else document()).encode()
        assert path == "/openstack/latest/meta_data.json"
        return json.dumps(meta).encode()

    return fetch


def test_metadata_binds_the_user_data_to_the_hubs_instance_marker():
    observed = init.read_metadata(metadata(), now=NOW)
    assert observed["spec"]["instance_id"] == INSTANCE and observed["hostname"] == "web-1"
    assert observed["authorized_keys"] == [public_key()]
    assert init.read_metadata(metadata({"hostname": "bad_host!"}), now=NOW)["hostname"] == "palimpsest-12345678"
    assert init.read_metadata(metadata({"public_keys": None}), now=NOW)["authorized_keys"] == []
    other = {"meta": {"palimpsest_instance_id": "12345678-1234-4234-8234-123456789abd"}}
    assert code(init.read_metadata, metadata(other), now=NOW) == "metadata_identity"
    assert code(init.read_metadata, metadata({"meta": {}}), now=NOW) == "metadata_identity"
    cloud_config = init.read_metadata
    assert code(cloud_config, lambda path, maximum=0: b"#cloud-config\n{}", now=NOW) == "json_invalid"


# --- Hub client -----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_thread_left():
    """Other tests of the same process refuse to spawn while a second thread runs."""
    before = set(threading.enumerate())
    yield
    for thread in set(threading.enumerate()) - before:
        thread.join(10)
        assert not thread.is_alive(), thread.name


@pytest.fixture
def hub():
    """A local HTTP stand-in for the three instance-bootstrap guest routes."""
    state = SimpleNamespace(
        layers={digest(LAYER_A): LAYER_A, digest(LAYER_B): LAYER_B}, puts=[], status=204, get_status=None, truncate=None
    )

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            prefix = f"/v1/instance-bootstrap/{INSTANCE}/layers/"
            body = state.layers.get(self.path.removeprefix(prefix))
            if self.headers["Authorization"] != "Bearer " + CAPABILITY or body is None or state.get_status:
                self.send_response(state.get_status or 404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[: state.truncate])

        def do_PUT(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state.puts.append((self.path, self.headers["Authorization"], body))
            status = state.status.pop(0) if isinstance(state.status, list) else state.status
            self.send_response(status)
            self.end_headers()

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.connect = lambda timeout: http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)
    yield state
    server.shutdown()
    server.server_close()


def client(hub, clock=None, **changes):
    clock = clock or SimpleNamespace(time=lambda: NOW, sleep=lambda seconds: None)
    return init.HubClient(spec(**changes), connect=hub.connect, clock=clock)


def test_layer_download_keeps_only_bytes_with_the_bound_size_and_digest(hub, tmp_path):
    layer = spec()["layers"][0]
    target = tmp_path / "0.squashfs"
    client(hub).download(layer, str(target), NOW + 60)
    assert target.read_bytes() == LAYER_A and stat.S_IMODE(target.stat().st_mode) == 0o600
    with pytest.raises(FileExistsError):
        client(hub).download(layer, str(target), NOW + 60)  # Never overwrite a retained layer.
    assert target.read_bytes() == LAYER_A
    cases = {
        "other bytes of the same length": (b"X" * len(LAYER_A), "layer_digest_mismatch"),
        "longer": (LAYER_A + b"!", "layer_download_failed"),
        "shorter": (LAYER_A[:-1], "layer_download_failed"),
    }
    for name, (served, expected) in cases.items():
        hub.layers[layer["digest"]] = served
        partial = tmp_path / (name + ".squashfs")
        assert code(client(hub).download, layer, str(partial), NOW + 60) == expected, name
        assert not partial.exists(), name
    hub.layers[layer["digest"]] = LAYER_A
    late = tmp_path / "late.squashfs"
    assert code(client(hub).download, layer, str(late), NOW) == "layer_download_failed"
    assert code(client(hub, capability="w" * 40).download, layer, str(late), NOW + 60) == "layer_download_failed"
    assert not late.exists()


def test_result_report_matches_the_runner_body_and_retries_the_identical_bytes(hub, tmp_path, monkeypatch):
    monkeypatch.setattr(precedent, "read_regular", lambda path, private=False, maximum=0: open(path, "rb").read())
    hub.status = [500, 204]
    noisy = "out " + CAPABILITY + " end"
    # Ready is never sent without a durable record of it.
    assert code(client(hub).report, "ready") == "result_state_unavailable" and hub.puts == []
    first = client(hub)
    first.ledger = init.ResultLedger(str(tmp_path / "result.json"))
    assert first.report("ready", exit_code=0, stdout=noisy, stderr="") is True
    assert first.ledger.load()["state"] == "acknowledged"
    assert [path for path, _, _ in hub.puts] == [f"/v1/instance-bootstrap/{INSTANCE}/result"] * 2
    assert hub.puts[0] == hub.puts[1] and hub.puts[0][1] == "Bearer " + CAPABILITY
    assert json.loads(hub.puts[0][2]) == {
        "instance_id": INSTANCE,
        "status": "ready",
        "exit_code": 0,
        "stdout": "out [redacted bootstrap capability] end",
        "stderr": "",
        "error_code": None,
    }
    hub.puts.clear()
    hub.status = 409
    assert client(hub).report("error", "command_failed", exit_code=3) is False and len(hub.puts) == 3
    # Control characters expand sixfold in JSON; the body still fits the Hub's 70000-byte bound.
    body = client(hub).result_body("error", "command_failed", 1, "\x01" * 8192, "\x02" * 8192)
    assert len(body) <= 70000 and json.loads(body)["error_code"] == "command_failed"


def test_sealing_sending_and_settling_are_separate_so_that_sending_can_run_outside_pid_1(hub, tmp_path, monkeypatch):
    """Review N5: the supervisor seals in its loop, sends in a child and settles in its loop."""
    monkeypatch.setattr(precedent, "read_regular", lambda path, private=False, maximum=0: open(path, "rb").read())
    path = tmp_path / "result.json"
    value = client(hub)
    value.ledger = init.ResultLedger(str(path))
    assert value.pending() is None
    body = value.seal("ready", stdout="listening")
    assert value.reported and hub.puts == []  # Durable and decided, and nothing was sent yet.
    assert value.pending() == body and json.loads(path.read_text())["state"] == "pending"
    recorded = path.read_bytes()
    hub.status = [500, 204]
    assert value.send(body) == init.UNANSWERED and value.send(body) == init.ACKNOWLEDGED  # One request each.
    assert [item[2] for item in hub.puts] == [body, body]
    assert path.read_bytes() == recorded  # Sending never touches the state partition.
    value.settle()
    assert json.loads(path.read_text())["state"] == "acknowledged" and value.pending() is None
    assert code(value.seal, "ready", stdout="something else") == "result_already_decided"


def test_sending_tells_a_refusal_from_no_answer(hub):
    """Review N6: only a refusal after the expiry means the Hub never had the result."""
    value = client(hub)
    for status, expected in (
        (204, init.ACKNOWLEDGED),
        (404, init.REFUSED),
        (409, init.REFUSED),
        (422, init.REFUSED),
        (408, init.UNANSWERED),
        (429, init.UNANSWERED),
        (500, init.UNANSWERED),
        (503, init.UNANSWERED),
    ):
        hub.status = status
        assert value.send(b"{}") == expected, status

    def unreachable(timeout):
        raise ConnectionRefusedError

    assert init.HubClient(spec(), connect=unreachable).send(b"{}") == init.UNANSWERED
    # Several attempts report the last answer and stop at the first acknowledgement.
    hub.puts.clear()
    hub.status = [404, 503, 204, 404]
    assert value.send(b"{}", attempts=2) == init.UNANSWERED and value.send(b"{}", attempts=2) == init.ACKNOWLEDGED
    assert len(hub.puts) == 3


def test_restart_status_uses_its_own_capability_and_never_raises(hub):
    restart = {"policy": "unless-stopped", "capability": "restart-capability-" + "y" * 24}
    client(hub, restart=restart).report_restart(2, -9, "backoff")
    path, authorization, body = hub.puts[0]
    assert path.endswith("/restart-status") and authorization == "Bearer " + restart["capability"]
    assert json.loads(body) == {"instance_id": INSTANCE, "restarts": 2, "last_exit_code": -9, "state": "backoff"}
    client(hub).report_restart(1, 1, "running")
    assert len(hub.puts) == 1  # No restart capability, no call.

    def refused(timeout):
        raise ConnectionRefusedError

    init.HubClient(spec(restart=restart), connect=refused).report_restart(1, 1, "backoff")


def test_hub_name_is_resolved_once_and_tls_still_verifies_that_name():
    seen = []

    def resolver(host, port, type=0):
        seen.append((host, port))
        return [(2, 1, 6, "", ("192.0.2.10", port)), (2, 1, 6, "", ("192.0.2.10", port))]

    assert init.resolve_origin("hub.example.test", 443, resolver) == [(2, ("192.0.2.10", 443))]

    def unresolved(host, port, type=0):
        raise OSError("no resolver in this image")

    assert code(init.resolve_origin, "hub.example.test", 443, unresolved) == "origin_unresolved"
    context = SimpleNamespace(wrapped=None)
    context.wrap_socket = lambda raw, server_hostname: setattr(context, "wrapped", server_hostname) or raw
    listener = __import__("socket").create_server(("127.0.0.1", 0))
    try:
        connection = init.PinnedHTTPSConnection.__new__(init.PinnedHTTPSConnection)
        http.client.HTTPConnection.__init__(connection, "hub.example.test", 443, timeout=2)
        connection.pinned_addresses = [(2, ("127.0.0.1", 1)), (2, listener.getsockname())]
        connection.pinned_context = context
        connection.connect()
        assert context.wrapped == "hub.example.test"
        connection.close()
    finally:
        listener.close()


# --- the Hub's name and its layers when the network is not there yet (review R2) ------------------


def dns_server(records):
    """A UDP name server on a local port: `records[name]` is a list of IPv4 addresses, or a callable."""
    import socket
    import struct

    channel = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    channel.bind(("127.0.0.1", 0))
    channel.settimeout(0.1)
    asked = []

    def serve():
        while True:
            try:
                query, sender = channel.recvfrom(4096)
            except TimeoutError:
                continue  # Closing the socket does not wake a blocked recvfrom on Linux.
            except OSError:
                return
            labels, offset = [], 12
            while query[offset]:
                labels.append(query[offset + 1 : offset + 1 + query[offset]].decode())
                offset += 1 + query[offset]
            name, kind = ".".join(labels), struct.unpack(">H", query[offset + 1 : offset + 3])[0]
            asked.append((name, kind))
            found = records.get(name, [])
            found = found() if callable(found) else found
            if found is None:
                continue  # No reply at all.
            answers = b"".join(
                b"\xc0\x0c" + struct.pack(">HHIH", 1, 1, 60, 4) + socket.inet_aton(address) for address in found
            )
            if kind != 1:
                answers, found = b"", []
            flags = 0x8180 if found or kind != 1 else 0x8183
            reply = query[:2] + struct.pack(">HHHHH", flags, 1, len(found), 0, 0) + query[12 : offset + 5] + answers
            channel.sendto(reply, sender)

    threading.Thread(target=serve, daemon=True).start()
    return channel, asked


def test_the_stub_resolver_asks_the_dhcp_name_servers_and_nothing_of_the_image(monkeypatch):
    assert init.name_servers(
        b"# dhcp\nnameserver 192.0.2.53\nnameserver not-an-address\nsearch x\nnameserver ::1\n"
    ) == [
        "192.0.2.53",
        "::1",
    ]
    channel, asked = dns_server({"hub.example.test": ["192.0.2.10", "192.0.2.11"], "silent.example.test": None})
    monkeypatch.setattr(init, "DNS_PORT", channel.getsockname()[1])
    try:
        found = init.dns_lookup("hub.example.test", 8443, ["127.0.0.1"], timeout=1)
        assert found == [(2, ("192.0.2.10", 8443)), (2, ("192.0.2.11", 8443))]
        assert asked == [("hub.example.test", 1), ("hub.example.test", 28)]
        # An address needs no name server; a name without a server, an answer or an address is an OSError.
        assert init.dns_lookup("192.0.2.7", 443, []) == [(2, ("192.0.2.7", 443))]
        for host, servers in (
            ("hub.example.test", []),
            ("nohub.example.test", ["127.0.0.1"]),
            ("silent.example.test", ["127.0.0.1"]),
            ("bad..name", ["127.0.0.1"]),
        ):
            with pytest.raises(OSError):
                init.dns_lookup(host, 443, servers, timeout=0.2)
    finally:
        channel.close()
    # Replies that are not ours, or cut short, yield nothing instead of an exception.
    ident, name = b"\x12\x34", b"\x03hub\x00"
    assert not init.dns_answers(b"", ident, name, 1, 4) and not init.dns_answers(
        ident + b"\x81\x80" + b"\x00" * 8, ident, name, 1, 4
    )
    assert not init.dns_answers(b"\x00\x00\x81\x80\x00\x01\x00\x01" + b"\x00" * 4, ident, name, 1, 4)
    assert not init.dns_answers(ident + b"\x81\x80\x00\x00\x00\x05\x00\x00\x00\x00\x03abc", ident, name, 1, 4)


def test_a_client_is_created_without_the_name_and_looks_it_up_when_it_connects(monkeypatch):
    """Review R2: one failed lookup in the constructor used to hold a healthy instance on reboot."""
    monkeypatch.setattr(init, "tls_context", lambda bound: "context")
    failures = [1, 1]

    def resolver(host, port, type=0):
        if failures:
            failures.pop()
            raise OSError("temporary failure in name resolution")
        return [(2, 1, 6, "", ("192.0.2.10", port))]

    value = init.HubClient(spec(), resolver=resolver)  # Used to raise origin_unresolved here.
    assert value.addresses is None
    assert code(value.resolve) == "origin_unresolved" and code(value.resolve) == "origin_unresolved"
    value.resolve()
    assert value.addresses == [(2, ("192.0.2.10", 443))]
    value.resolve()  # Resolved once.
    # Never resolved in the initramfs: the connection asks the DHCP name servers itself.
    channel, asked = dns_server({"hub.example.test": ["192.0.2.20"]})
    monkeypatch.setattr(init, "DNS_PORT", channel.getsockname()[1])
    try:
        late = init.HubClient(spec(), resolver=resolver)
        with pytest.raises(OSError):
            late.connect(1)  # No name server known: an OSError, which every caller counts as no answer.
        assert late.send(b"{}") == init.UNANSWERED
        late.report_restart(1, 1, "backoff")
        late.nameservers = ["127.0.0.1"]
        connection = late.connect(1)
        assert connection.pinned_addresses == [(2, ("192.0.2.20", 443))] and connection.host == "hub.example.test"
        assert late.addresses == connection.pinned_addresses and len(asked) == 2
        late.connect(1)
        assert len(asked) == 2
    finally:
        channel.close()


def test_a_first_boot_retries_the_hubs_name_until_the_bootstrap_expires(runtime, monkeypatch):
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    runtime.resolv = b"nameserver 192.0.2.53\n"
    runtime.client_factory = Hub
    Hub.unresolved = 5
    runtime.clock = clock = Ticking()
    runtime.state()
    runtime.identify()
    assert clock.sleeps == [1.0, 2.0, 4.0, 8.0, 15.0] and Hub.unresolved == 0
    assert runtime.client.nameservers == ["192.0.2.53"]
    assert [fields for event, fields in lines if event == "retry"][0] == {
        "stage": "origin",
        "attempt": 1,
        "code": "origin_unresolved",
    }
    # Never resolving ends at the expiry (NOW + 3600), not before and not never.
    Hub.unresolved = 10**6
    runtime.clock = clock = Ticking()
    assert code(runtime.identify) == "origin_unresolved"
    assert 3600 - init.RETRY_CAP <= clock.now - NOW <= 3600
    Hub.unresolved = 0


def test_a_reboot_whose_name_service_fails_once_starts_the_workload_and_resolves_later(assembled, monkeypatch):
    """Review R2: acknowledged, pending and undecided instances all serve; none is held for a lookup."""
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    deferred = ("origin", {"resolved": 0, "deferred": 1})
    # Undecided first result: the supervisor reports it; nothing is sent from the boot sequence.
    Hub.unresolved = 1
    undecided = assembled.again()
    undecided.state()
    undecided.identify()
    assert undecided.result_settled is False and undecided.undelivered is False
    assert undecided.client.spec["capability"] == CAPABILITY and Hub.sent == [] and lines.count(deferred) == 1
    # Pending ready result: no replay now, the supervisor replays while the workload runs.
    Hub.answers = [False]
    assembled.client.report("ready", stdout="up")
    Hub.unresolved = 1
    pending = assembled.again()
    pending.state()
    pending.identify()
    assert pending.result_settled is True and pending.undelivered is True and len(Hub.sent) == 1
    assert pending.client.ledger is pending.ledger and lines.count(deferred) == 2
    pending.compose(pending.layers())
    # A pending error result: the replay is skipped, and the boot is held as before.
    assembled.client.ledger.acknowledge()
    settled = ledger(assembled)
    (assembled.reserved / "state/result.json").write_text(
        json.dumps({**settled, "state": "pending", "status": "error", "body": json.dumps({"status": "error"})})
    )
    Hub.unresolved = 1
    failed = assembled.again()
    failed.state()
    assert code(failed.identify) == "first_boot_failed" and len(Hub.sent) == 1


def test_a_reboot_of_an_acknowledged_instance_keeps_its_restart_reports_for_later_when_the_name_fails(
    runtime, monkeypatch
):
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    restart = {"policy": "unless-stopped", "capability": "restart-capability-" + "y" * 24}
    runtime.fetch = metadata(user_data=document(spec=spec(restart=restart)))
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.compose(runtime.layers())
    runtime.retain()
    settle(runtime)
    Hub.unresolved = 3
    again = init.Runtime(syscalls=runtime.kernel, run=runtime.kernel.run, fetch=metadata(), client=Hub)
    again.resolv = b"nameserver 192.0.2.53\n"
    again.state()
    again.identify()  # One lookup, no waiting, no failure.
    assert Hub.unresolved == 2 and again.result_settled is True and again.undelivered is False
    assert again.client.spec["restart"] == restart and again.client.ledger is None
    assert again.client.nameservers == ["192.0.2.53"]
    assert ("origin", {"resolved": 0, "deferred": 1}) in lines
    Hub.unresolved = 0


def test_a_layer_download_tells_a_hub_that_is_not_there_from_bytes_that_are_wrong(hub, tmp_path):
    layer = spec()["layers"][0]
    target = tmp_path / "0.squashfs"

    def refused(timeout):
        raise ConnectionRefusedError

    value = init.HubClient(spec(), connect=refused, clock=SimpleNamespace(time=lambda: NOW))
    assert code(value.download, layer, str(target), NOW + 60) == "layer_download_unavailable"
    assert not target.exists()
    hub.get_status = 503
    assert code(client(hub).download, layer, str(target), NOW + 60) == "layer_download_unavailable"
    hub.get_status = 403
    assert code(client(hub).download, layer, str(target), NOW + 60) == "layer_download_failed"
    hub.get_status = None
    hub.truncate = 5  # The connection ends before the declared length arrived.
    assert code(client(hub).download, layer, str(target), NOW + 60) == "layer_download_unavailable"
    hub.truncate = None
    hub.layers[layer["digest"]] = b"X" * len(LAYER_A)
    assert code(client(hub).download, layer, str(target), NOW + 60) == "layer_digest_mismatch"
    assert not target.exists()


def test_a_first_boot_retries_a_layer_only_while_the_hub_is_unavailable_and_only_until_the_expiry(runtime):
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.patience = runtime.spec["expires_at"]
    download = runtime.client.download
    failures = ["layer_download_unavailable"] * 4
    attempts = []

    def flaky_download(layer, target, deadline):
        attempts.append(layer["digest"])
        if failures:
            precedent.fail(failures.pop())
        download(layer, target, deadline)

    runtime.client.download = flaky_download
    runtime.clock = clock = Ticking()
    assert len(runtime.layers()) == 2
    assert attempts == [digest(LAYER_A)] * 5 + [digest(LAYER_B)] and clock.sleeps == [1.0, 2.0, 4.0, 8.0]
    # A wrong digest or a refusal is final at once; an unavailable Hub is final at the expiry.
    for failure, slept in (
        ("layer_digest_mismatch", False),
        ("layer_download_failed", False),
        ("layer_download_unavailable", True),
    ):
        shutil.rmtree(runtime.reserved / "state/layers")
        runtime.kernel.loops = 0
        runtime.clock = clock = Ticking()
        runtime.client.download = lambda layer, target, deadline, failure=failure: precedent.fail(failure)
        assert code(runtime.layers) == failure
        assert (3600 - init.RETRY_CAP <= clock.now - NOW <= 3600) if slept else clock.sleeps == []


# --- Hub calls that PID 1 makes itself (review R5) ------------------------------------------------


def silent_hub():
    """A TCP listener that never accepts: the kernel completes the connection and nothing answers."""
    import socket

    listener = socket.create_server(("127.0.0.1", 0), backlog=8)
    port = listener.getsockname()[1]
    return listener, lambda timeout: http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)


def test_the_replay_at_boot_and_the_error_report_of_a_failed_boot_have_a_total_deadline(tmp_path, monkeypatch):
    """The boot sequence and `lifecycle` called the Hub in PID 1 with per-operation timeouts only:
    three attempts of 15 s per socket operation against a Hub that accepts and says nothing."""
    import time

    from palimpsest_local import hub_instance_supervisor as supervision

    monkeypatch.setattr(precedent, "read_regular", lambda path, private=False, maximum=0: open(path, "rb").read())
    listener, connect = silent_hub()
    lines = []
    try:
        value = init.HubClient(spec(expires_at=int(time.time()) + 3600), connect=connect)
        value.ledger = init.ResultLedger(str(tmp_path / "result.json"))
        value.isolate = lambda call: supervision.call_bounded(
            call, seconds=0.5, console=lambda name, **fields: lines.append(name)
        )
        started = time.time()
        assert value.report("error", "guest_execution_failed", stderr="oci-root init failed at layers: x") is False
        assert value.ledger.load()["state"] == "pending" and value.replay() == init.UNANSWERED
        assert time.time() - started < 10 and lines == ["hub-call", "hub-call"]
    finally:
        listener.close()


def test_only_the_network_part_of_a_delivery_leaves_pid_1(hub, tmp_path, monkeypatch):
    monkeypatch.setattr(precedent, "read_regular", lambda path, private=False, maximum=0: open(path, "rb").read())
    value = client(hub)
    value.ledger = init.ResultLedger(str(tmp_path / "result.json"))
    isolated = []

    def isolate(call):
        isolated.append(json.loads((tmp_path / "result.json").read_text())["state"])
        return call()

    value.isolate = isolate
    assert value.report("ready", stdout="up") is True
    # Sealed before the call, acknowledged after it, both by the caller itself.
    assert isolated == ["pending"] and value.ledger.load()["state"] == "acknowledged" and len(hub.puts) == 1
    value.isolate = lambda call: init.UNANSWERED  # No process, or killed at the deadline.
    other = client(hub)
    other.ledger, other.isolate = init.ResultLedger(str(tmp_path / "other.json")), value.isolate
    assert other.report("ready") is False and other.ledger.load()["state"] == "pending" and len(hub.puts) == 1


def test_the_boot_sequence_gives_its_deadline_to_every_client_it_creates(assembled, monkeypatch):
    from palimpsest_local import hub_instance_supervisor as supervision

    Hub.answers = [False]
    assembled.client.report("ready", stdout="up")
    calls = []
    again = assembled.again()
    again.isolate = lambda call: calls.append("isolated") or call()
    again.state()
    again.identify()  # The replay of the pending result.
    assert calls == ["isolated"] and again.client.isolate is again.isolate and again.undelivered is False
    # What the carrier passes is the supervisor's bounded child.
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    monkeypatch.setattr(init, "raise_file_limit", lambda: None)
    seen = {}
    monkeypatch.setattr(supervision, "call_bounded", lambda call, **options: seen.update(options, call=call) or "x")
    runtime, _, _ = init.start()
    assert runtime.isolate("the call") == "x" and seen["call"] == "the call" and seen["console"] is init.console


# --- root assembly with injected kernel effects ---------------------------------------------------


def test_identity_files_are_written_in_the_root_and_a_symlink_is_replaced_never_followed(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    init.write_identity_files(str(root), "web-1", b"nameserver 192.0.2.53\n")
    assert (root / "etc/resolv.conf").read_bytes() == b"nameserver 192.0.2.53\n"
    assert (root / "etc/hostname").read_text() == "web-1\n" and "127.0.1.1 web-1" in (root / "etc/hosts").read_text()
    assert stat.S_IMODE((root / "etc/resolv.conf").stat().st_mode) == 0o644
    # An image link is replaced by a regular file; its target outside the root is not written.
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (root / "etc/hosts").unlink()
    (root / "etc/hosts").symlink_to(outside)
    init.write_identity_files(str(root), "web-1", b"")
    assert outside.read_text() == "keep" and not (root / "etc/hosts").is_symlink()
    assert "127.0.1.1 web-1" in (root / "etc/hosts").read_text()
    assert sorted(os.listdir(root / "etc")) == ["hostname", "hosts", "resolv.conf"]  # No temporary file is left.
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "etc").symlink_to(tmp_path)
    assert code(init.write_identity_files, str(linked), "web-1", b"") == "unsafe_runtime_network_directory"
    assert code(init.write_identity_files, str(root), "web-1", b"x" * 65537) == "runtime_network_file_limit"
    # A name that cannot be replaced by a file (a non-empty directory) is refused on a first boot.
    (root / "etc/hostname").unlink()
    (root / "etc/hostname").mkdir()
    (root / "etc/hostname/x").write_text("x")
    assert code(init.write_identity_files, str(root), "web-1", b"") == "unsafe_runtime_network_file"
    assert not [name for name in os.listdir(root / "etc") if "palimpsest" in name]


def test_a_reboot_replaces_a_resolver_link_made_in_the_retained_root_and_never_stops_for_it(tmp_path):
    """Review N2: installing systemd-resolved in the instance must not stop its second boot."""
    root, notes = tmp_path / "root", []

    def warn(event, **fields):
        notes.append((event, fields))

    (root / "etc").mkdir(parents=True)
    # What systemd-resolved's package leaves: an absolute link that dangles before the root switch...
    (root / "etc/resolv.conf").symlink_to("/run/systemd/resolve/stub-resolv.conf")
    # ...and links that would leave the composed root if they were followed.
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (root / "etc/hosts").symlink_to("../../outside")
    (root / "etc/hostname").symlink_to(outside)
    init.write_identity_files(str(root), "web-1", b"nameserver 192.0.2.53\n", resuming=True, warn=warn)
    assert notes == [] and outside.read_text() == "keep"
    for name in ("resolv.conf", "hosts", "hostname"):
        assert not (root / "etc" / name).is_symlink() and (root / "etc" / name).is_file()
    assert (root / "etc/resolv.conf").read_bytes() == b"nameserver 192.0.2.53\n"
    assert sorted(os.listdir(tmp_path)) == ["outside", "root"]  # Nothing was created next to the root.
    # What cannot be replaced is reported and skipped; the other files are still written.
    (root / "etc/resolv.conf").unlink()
    (root / "etc/resolv.conf").mkdir()
    (root / "etc/resolv.conf/x").write_text("x")
    (root / "etc/hosts").write_text("stale")
    init.write_identity_files(str(root), "web-2", b"", resuming=True, warn=warn)
    assert notes == [("identity-files", {"written": 0, "code": "unsafe_runtime_network_file", "name": "resolv.conf"})]
    assert "127.0.1.1 web-2" in (root / "etc/hosts").read_text() and (root / "etc/hostname").read_text() == "web-2\n"
    # Even `/etc` itself turned into a link: warn, write nothing through it, continue.
    notes.clear()
    moved = tmp_path / "moved"
    moved.mkdir()
    (moved / "etc").symlink_to(tmp_path / "elsewhere")
    init.write_identity_files(str(moved), "web-1", b"", resuming=True, warn=warn)
    assert notes == [("identity-files", {"written": 0, "code": "unsafe_runtime_network_directory"})]
    assert not (tmp_path / "elsewhere").exists()


def test_compose_tells_the_identity_files_whether_this_is_a_reboot(assembled, monkeypatch):
    seen = []
    monkeypatch.setattr(
        init, "write_identity_files", lambda root, hostname, resolv, resuming=False: seen.append(resuming)
    )
    settle(assembled)
    again = assembled.again()
    again.state()
    again.identify()
    again.compose(again.layers())
    assert seen == [True]


def test_partition_is_resolved_from_sysfs_only(tmp_path):
    sysfs = tmp_path / "class/block"
    devices = tmp_path / "devices/virtio0/block/vda"
    (devices / "vda2").mkdir(parents=True)
    (devices / "vda2/partition").write_text("2\n")
    sysfs.mkdir(parents=True)
    (sysfs / "vda").symlink_to(devices)
    (sysfs / "vda2").symlink_to(devices / "vda2")
    assert init.partition_of("/dev/vda2", str(sysfs)) == ("/dev/vda", 2)
    assert code(init.partition_of, "/dev/vda", str(sysfs)) == "state_partition"  # A whole disk.
    assert code(init.partition_of, "/dev/../x", str(sysfs)) == "state_partition"


class Kernel:
    """Records what PID 1 would ask of the kernel and of the carrier's helpers."""

    def __init__(self):
        self.calls = []
        self.loops = 0
        self.plant = None

    def mount(self, source, target, filesystem=None, flags=0, data=None):
        self.calls.append(("mount", source, target, filesystem, flags, data))
        if filesystem == "squashfs" and self.plant is not None:
            os.makedirs(os.path.join(target, self.plant))

    def run(self, argv, timeout=30, data=None, accept=(0,)):
        self.calls.append(("run", tuple(argv), data))
        if argv[0] == "/sbin/losetup":
            self.loops += 1
            return f"/dev/loop{self.loops}\n"
        return ""


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    reserved = tmp_path / ".palimpsest"
    (reserved / "state").mkdir(parents=True)
    monkeypatch.setattr(init, "RESERVED_ROOT", str(reserved))
    monkeypatch.setattr(init, "STATE", str(reserved / "state"))
    monkeypatch.setattr(init, "NEWROOT", str(tmp_path / "newroot"))
    (tmp_path / "dev").mkdir()
    monkeypatch.setattr(init, "DEV", str(tmp_path / "dev"), raising=False)
    monkeypatch.setattr(precedent, "_mount_entry", lambda path, filesystem=None, ro=False: {"fstype": filesystem})
    monkeypatch.setattr(precedent, "_unique_label", lambda label, filesystem: "/dev/vda2")
    monkeypatch.setattr(init, "partition_of", lambda device: ("/dev/vda", 2))
    monkeypatch.setattr(init, "resize_partition", lambda disk, number: kernel.calls.append(("resize", disk, number)))
    monkeypatch.setattr(precedent, "read_regular", lambda path, private=False, maximum=0: open(path, "rb").read())
    kernel = Kernel()
    downloads = []

    class Client:
        def __init__(self, bound):
            self.spec = bound

        def resolve(self):
            pass

        def download(self, layer, target, deadline):
            downloads.append((layer["digest"], target, deadline))
            with open(target, "xb") as output:
                output.write({digest(LAYER_A): LAYER_A, digest(LAYER_B): LAYER_B}[layer["digest"]])

    value = init.Runtime(
        syscalls=kernel,
        run=kernel.run,
        fetch=metadata(),
        client=Client,
        clock=SimpleNamespace(time=lambda: NOW, sleep=lambda seconds: None),
        set_hostname=lambda name: kernel.calls.append(("sethostname", name)),
    )
    value.kernel, value.downloads, value.reserved = kernel, downloads, reserved
    return value


def test_first_boot_grows_the_state_partition_once_then_downloads_verifies_and_composes(runtime, tmp_path):
    runtime.state()
    assert runtime.resuming is False and runtime.partial is False
    assert not [call for call in runtime.kernel.calls if call[0] == "run"]  # Nothing is changed before identify.
    runtime.identify()
    runtime.grow()
    assert [call[1] for call in runtime.kernel.calls if call[0] == "run"] == [
        ("/bin/busybox", "umount", init.STATE),
        ("/sbin/sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", "-N", "2", "/dev/vda"),
        ("/sbin/e2fsck", "-f", "-p", "/dev/vda2"),
        ("/sbin/resize2fs", "/dev/vda2"),
    ]
    grow = next(call for call in runtime.kernel.calls if call[0] == "run" and call[1][0] == "/sbin/sfdisk")
    assert grow[2] == b", +\n"  # Keep the start, take the rest of the disk.
    # The partition is grown while unmounted and mounted again afterwards.
    kinds = [call[1][0] if call[0] == "run" else call[0] for call in runtime.kernel.calls]
    assert kinds == ["mount", "/bin/busybox", "/sbin/sfdisk", "resize", "/sbin/e2fsck", "/sbin/resize2fs", "mount"]
    assert ("resize", "/dev/vda", 2) in runtime.kernel.calls
    assert runtime.spec["instance_id"] == INSTANCE and runtime.keys == [public_key()]
    mounts = runtime.layers()
    assert [item[0] for item in runtime.downloads] == [digest(LAYER_A), digest(LAYER_B)]
    assert all(item[2] == NOW + 3600 for item in runtime.downloads)
    assert mounts == [f"{init.RESERVED_ROOT}/lower/0", f"{init.RESERVED_ROOT}/lower/1"]
    squash = [call for call in runtime.kernel.calls if call[0] == "mount" and call[3] == "squashfs"]
    assert [call[1] for call in squash] == ["/dev/loop1", "/dev/loop2"]
    assert all(call[4] & precedent.MS_RDONLY for call in squash)
    runtime.resolv = b"nameserver 192.0.2.53\n"
    identity = runtime.compose(mounts)
    overlay = next(call for call in runtime.kernel.calls if call[0] == "mount" and call[3] == "overlay")
    # OverlayFS wants the topmost layer first: the last OCI layer.
    assert overlay[5] == (f"lowerdir={mounts[1]}:{mounts[0]},upperdir={init.STATE}/upper,workdir={init.STATE}/work")
    assert identity == (os.stat(init.NEWROOT).st_dev, os.stat(init.NEWROOT).st_ino)
    assert (tmp_path / "newroot/etc/hostname").read_text() == "web-1\n"
    runtime.retain()
    retained = json.loads((runtime.reserved / "state/boot.json").read_text())
    assert retained["hostname"] == "web-1" and "capability" not in retained["spec"]
    assert CAPABILITY not in (runtime.reserved / "state/boot.json").read_text()
    assert stat.S_IMODE((runtime.reserved / "state/boot.json").stat().st_mode) == 0o600


def settle(runtime):
    """The first ready result was delivered: what a later boot finds on the state partition."""
    body = json.dumps({"instance_id": INSTANCE, "status": "ready"})
    record = {"state": "acknowledged", "status": "ready", "body": body}
    (runtime.reserved / "state/result.json").write_text(json.dumps(record))
    os.chmod(runtime.reserved / "state/result.json", 0o600)


def test_partition_resize_tells_the_kernel_only_a_new_length(tmp_path, monkeypatch):
    """A GPU boot has another partition of the disk mounted; the whole table cannot be re-read then."""
    import ctypes
    import fcntl

    table = bytearray(512)
    table[510:] = b"\x55\xaa"
    init.struct.pack_into("<II", table, 446 + 32 + 8, 4096, 9000)
    disk = tmp_path / "vda"
    disk.write_bytes(table)
    start = tmp_path / "sys/vda/vda3/start"
    start.parent.mkdir(parents=True)
    start.write_text("4096\n")
    seen = []

    def ioctl(fd, request, argument):
        operation, flags, size, address = init.struct.unpack("iiiP", argument)
        seen.append((request, operation, flags, init.struct.unpack_from("=qqi", ctypes.string_at(address, size))))

    monkeypatch.setattr(fcntl, "ioctl", ioctl)
    init.resize_partition(str(disk), 3, str(tmp_path / "sys"))
    assert seen == [(0x1269, 3, 0, (4096 * 512, 9000 * 512, 3))]
    start.write_text("2048\n")  # Never moved: the kernel and the table must agree on the start.
    with pytest.raises(init.BootError) as moved:
        init.resize_partition(str(disk), 3, str(tmp_path / "sys"))
    assert moved.value.code == "state_partition_table" and len(seen) == 1
    assert init.partition_name("/dev/vda", 3) == "vda3" and init.partition_name("/dev/nvme0n1", 3) == "nvme0n1p3"


def test_reboot_reuses_layers_and_upper_without_download_growth_or_capability(runtime, tmp_path):
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.compose(runtime.layers())
    runtime.retain()
    settle(runtime)
    (runtime.reserved / "state/upper/written-by-workload").write_text("kept")
    again = init.Runtime(
        syscalls=runtime.kernel, run=runtime.kernel.run, fetch=metadata(user_data={"spent": True}), client=None
    )
    runtime.kernel.calls.clear()
    runtime.downloads.clear()
    again.state()
    assert again.resuming is True and not [call for call in runtime.kernel.calls if call[0] == "run"]
    again.identify()
    assert again.client is None and "capability" not in again.spec and again.hostname == "web-1"
    mounts = again.layers()
    assert runtime.downloads == [] and len(mounts) == 2
    again.compose(mounts)
    assert (runtime.reserved / "state/upper/written-by-workload").read_text() == "kept"
    # A changed retained layer is never mounted.
    with open(runtime.reserved / "state/layers/1.squashfs", "r+b") as layer:
        layer.write(b"XXXX")
    third = init.Runtime(syscalls=runtime.kernel, run=runtime.kernel.run, fetch=metadata(), client=None)
    third.state()
    third.identify()
    runtime.kernel.calls.clear()
    assert code(third.layers) == "file_hash"
    assert [call[2] for call in runtime.kernel.calls if call[3:4] == ("squashfs",)] == [f"{init.RESERVED_ROOT}/lower/0"]


def test_reboot_refuses_another_instances_state_and_a_missing_upper(runtime):
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.compose(runtime.layers())
    runtime.retain()
    settle(runtime)
    other = {"meta": {"palimpsest_instance_id": "12345678-1234-4234-8234-123456789abd"}}
    moved = init.Runtime(syscalls=runtime.kernel, run=runtime.kernel.run, fetch=metadata(other), client=None)
    moved.state()
    assert code(moved.identify) == "resume_identity_mismatch"
    again = init.Runtime(syscalls=runtime.kernel, run=runtime.kernel.run, fetch=metadata(), client=None)
    again.state()
    again.identify()
    os.rmdir(runtime.reserved / "state/work/")
    assert code(again.compose, again.layers()) == "resume_writable_layer_missing"


def test_reboot_with_a_restart_policy_keeps_only_the_restart_status_client(runtime):
    restart = {"policy": "unless-stopped", "capability": "restart-capability-" + "y" * 24}
    runtime.fetch = metadata(user_data=document(spec=spec(restart=restart)))
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.compose(runtime.layers())
    runtime.retain()
    settle(runtime)
    bound = []
    again = init.Runtime(
        syscalls=runtime.kernel,
        run=runtime.kernel.run,
        fetch=metadata(),
        client=lambda value: bound.append(value) or Hub(value),
    )
    again.state()
    again.identify()
    assert bound[0]["restart"] == restart and bound[0]["capability"] == ""


def test_prepare_mounts_terminals_and_shared_memory_under_dev_and_a_read_only_carrier_view(runtime, monkeypatch):
    made = []
    monkeypatch.setattr(precedent, "_mkdir", made.append)
    monkeypatch.setattr(precedent, "_mount_entry", lambda path, filesystem=None, ro=False: {"fstype": "rootfs"})
    runtime.prepare()
    mounts = [call for call in runtime.kernel.calls if call[0] == "mount"]
    kinds = [(call[2], call[3]) for call in mounts if call[3]]
    assert kinds[:6] == [
        ("/proc", "proc"),
        ("/sys", "sysfs"),
        ("/dev", "devtmpfs"),
        ("/dev/pts", "devpts"),  # Without it an interactive SSH session gets no terminal.
        ("/dev/shm", "tmpfs"),
        ("/run", "tmpfs"),
    ]
    assert made.index("/dev") < made.index("/dev/pts")
    view = [call for call in mounts if call[2] == init.CARRIER_VIEW]
    assert view[0][4] == precedent.MS_BIND and view[1][4] & precedent.MS_RDONLY
    assert [call[1][1] for call in runtime.kernel.calls if call[0] == "run"] == list(init.MODULES)


def test_prepare_links_the_standard_stream_names_that_devtmpfs_does_not_have(runtime, tmp_path, monkeypatch):
    """Review N3: an image that logs to /dev/stdout (nginx) or uses /dev/fd needs these names."""
    monkeypatch.setattr(precedent, "_mkdir", lambda path: None)
    monkeypatch.setattr(precedent, "_mount_entry", lambda path, filesystem=None, ro=False: {"fstype": "rootfs"})
    (tmp_path / "dev/stderr").write_text("already there")  # Never replaced.
    runtime.prepare()
    dev = tmp_path / "dev"
    assert {name: os.readlink(dev / name) for name in ("fd", "stdin", "stdout")} == {
        "fd": "/proc/self/fd",
        "stdin": "/proc/self/fd/0",
        "stdout": "/proc/self/fd/1",
    }
    assert (dev / "stderr").read_text() == "already there" and dict(init.DEV_LINKS)["stderr"] == "/proc/self/fd/2"
    runtime.prepare()  # Idempotent.


def test_the_state_partition_is_awaited_for_a_bounded_time_but_an_ambiguous_label_is_not(runtime, monkeypatch):
    attempts, slept = [], []
    now = [NOW]

    def later(label, filesystem):
        attempts.append(label)
        if len(attempts) < 3:
            precedent.fail("label_not_exclusive")
        return "/dev/sda2"

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    runtime.clock = SimpleNamespace(time=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(precedent, "_unique_label", later)
    runtime.state()
    assert runtime.device == "/dev/sda2" and len(attempts) == 3 and slept == [0.5, 0.5]
    monkeypatch.setattr(precedent, "_unique_label", lambda label, filesystem: precedent.fail("label_filesystem"))
    assert code(runtime.state) == "label_filesystem"
    monkeypatch.setattr(precedent, "_unique_label", lambda label, filesystem: precedent.fail("label_not_exclusive"))
    started = now[0]
    assert code(runtime.state) == "label_not_exclusive" and init.STATE_WAIT <= now[0] - started <= init.STATE_WAIT + 1


def test_quiesce_remounts_the_root_and_the_state_read_only_and_survives_a_refusal(runtime, monkeypatch):
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    monkeypatch.setattr(os, "sync", lambda: lines.append(("sync", {})))
    runtime.quiesce()
    flags = precedent.MS_REMOUNT | precedent.MS_RDONLY
    assert runtime.kernel.calls == [
        ("mount", None, "/", None, flags, None),
        ("mount", None, init.STATE, None, flags, None),
    ]
    assert lines == [("sync", {}), ("sync", {}), ("state", {"readonly": 1})]
    runtime.kernel.mount = lambda *args, **kwargs: precedent.fail("mount_failed")
    lines.clear()
    runtime.quiesce()
    assert lines[-1] == ("state", {"readonly": 0})


def test_the_dhcp_resolver_is_installed_in_the_initramfs_before_the_hub_name_is_resolved(
    runtime, tmp_path, monkeypatch
):
    """Review P1-2: glibc reads /etc/resolv.conf; udhcpc's callback only writes /run/resolv.conf."""
    (tmp_path / "net/lo").mkdir(parents=True)
    (tmp_path / "net/eth0").mkdir()
    monkeypatch.setattr(init, "NET_SYSFS", str(tmp_path / "net"))
    monkeypatch.setattr(init, "DHCP_SCRIPT", str(tmp_path / "udhcpc-script"))
    monkeypatch.setattr(init, "DHCP_RESOLV", str(tmp_path / "run-resolv.conf"))
    monkeypatch.setattr(init, "RESOLVER", str(tmp_path / "etc/resolv.conf"))
    run = runtime.kernel.run

    def helper(argv, timeout=30, data=None, accept=(0,)):
        if "udhcpc" in argv:
            assert argv[argv.index("-i") + 1] == "eth0" and argv[argv.index("-s") + 1] == init.DHCP_SCRIPT
            (tmp_path / "run-resolv.conf").write_bytes(b"nameserver 192.0.2.53\n")
        return run(argv, timeout, data)

    runtime.run = helper
    seen = []

    class Client:
        def __init__(self, bound):
            self.origin = bound["origin"]

        def resolve(self):
            # What the real client does here: resolve the Hub's host name with the C library.
            host, _ = init.validate_origin(self.origin)
            seen.append((host, open(init.RESOLVER, "rb").read()))

    runtime.client_factory = Client
    runtime.network()
    assert runtime.resolv == b"nameserver 192.0.2.53\n"
    assert stat.S_IMODE(os.stat(init.RESOLVER).st_mode) == 0o644
    runtime.state()
    runtime.identify()
    assert seen == [("hub.example.test", b"nameserver 192.0.2.53\n")]
    # More than one NIC is refused before DHCP.
    (tmp_path / "net/eth1").mkdir()
    assert code(runtime.network) == "network_interface"


# --- transient network failures (review N1) -------------------------------------------------------


class Ticking:
    """A clock that only moves when PID 1 sleeps, so waits are counted instead of spent."""

    def __init__(self, now=NOW):
        self.now, self.sleeps = now, []

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def flaky(failures, failure="metadata_status", fetch=None):
    """Metadata that fails `failures[path suffix]` times with a transient code before answering."""
    fetch = fetch or metadata()
    remaining, calls = dict(failures), []

    def answer(path, maximum=65536):
        name = path.rsplit("/", 1)[1]
        calls.append(name)
        if remaining.get(name, 0) > 0:
            remaining[name] -= 1
            precedent.fail(failure)
        return fetch(path, maximum)

    answer.calls = calls
    return answer


@pytest.mark.parametrize("failure", ["metadata_status", "metadata_unavailable"])
def test_a_first_boot_retries_transient_metadata_failures_with_a_bounded_doubling_delay(runtime, failure):
    """Review N1: one 503 from the metadata proxy must not hold the instance forever."""
    runtime.clock = Ticking()
    runtime.fetch = flaky({"user_data": 6, "meta_data.json": 2}, failure)
    runtime.state()
    runtime.identify()
    assert runtime.spec["instance_id"] == INSTANCE and runtime.keys == [public_key()]
    assert runtime.fetch.calls == ["user_data"] * 7 + ["meta_data.json"] * 3
    # 1, 2, 4, 8, then the cap; the second request starts over.
    assert runtime.clock.sleeps == [1.0, 2.0, 4.0, 8.0, 15.0, 15.0, 1.0, 2.0]


def test_a_first_boot_gives_up_on_metadata_at_a_fixed_bound_then_at_the_expiry_once_known(runtime, monkeypatch):
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    # The expiry is unknown until the user data was read: the fixed bound applies.
    runtime.clock = clock = Ticking()
    runtime.fetch = flaky({"user_data": 10**6})
    runtime.state()
    runtime.patience = clock.now + init.UNKNOWN_EXPIRY_WAIT  # What network() sets on a first boot.
    assert code(runtime.identify) == "metadata_status"
    assert init.UNKNOWN_EXPIRY_WAIT - init.RETRY_CAP <= clock.now - NOW <= init.UNKNOWN_EXPIRY_WAIT
    # The user data named the expiry (NOW + 3600): the wait for the second document ends there.
    runtime.clock = clock = Ticking()
    runtime.fetch = flaky({"meta_data.json": 10**6})
    runtime.patience = clock.now + init.UNKNOWN_EXPIRY_WAIT
    assert code(runtime.identify) == "metadata_status"
    assert 3600 - init.RETRY_CAP <= clock.now - NOW <= 3600
    # What is not transient is never retried.
    runtime.clock = clock = Ticking()
    runtime.fetch = flaky({"user_data": 10**6}, "metadata_size")
    assert code(runtime.identify) == "metadata_size" and clock.sleeps == []


def test_a_user_data_document_that_expires_while_metadata_is_retried_is_refused(runtime):
    runtime.clock = Ticking(NOW + 3590)
    runtime.fetch = flaky({"user_data": 5})  # 1 + 2 + 4 + 8 + 15 seconds pass before it answers.
    runtime.state()
    assert code(runtime.identify) == "bootstrap_expired"


def test_a_reboot_keeps_retrying_metadata_without_a_bound(assembled, monkeypatch):
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    settle(assembled)
    again = assembled.again(fetch=flaky({"meta_data.json": 500}))
    again.clock = clock = Ticking()
    again.state()
    again.patience = None  # What network() sets on a reboot.
    again.identify()
    assert again.spec["instance_id"] == INSTANCE and clock.now - NOW > 2 * init.UNKNOWN_EXPIRY_WAIT
    # A long wait leaves a bounded trace: attempts 1, 2, 4, ... 256.
    assert [fields["attempt"] for event, fields in lines if event == "retry"] == [2**n for n in range(9)]


def test_dhcp_is_retried_for_a_bounded_time_on_a_first_boot_and_without_a_bound_on_a_reboot(
    runtime, tmp_path, monkeypatch
):
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    (tmp_path / "net/lo").mkdir(parents=True)
    (tmp_path / "net/eth0").mkdir()
    monkeypatch.setattr(init, "NET_SYSFS", str(tmp_path / "net"))
    monkeypatch.setattr(init, "DHCP_SCRIPT", str(tmp_path / "udhcpc-script"))
    monkeypatch.setattr(init, "DHCP_RESOLV", str(tmp_path / "run-resolv.conf"))
    monkeypatch.setattr(init, "RESOLVER", str(tmp_path / "etc/resolv.conf"))
    attempts = []

    def helper(failures, failure="command_failed"):
        def run(argv, timeout=30, data=None, accept=(0,)):
            if "udhcpc" not in argv:
                return ""
            attempts.append(runtime.clock.now)
            if len(attempts) <= failures:
                precedent.fail(failure)  # No lease: udhcpc -n exits 1, or the helper timed out.
            (tmp_path / "run-resolv.conf").write_bytes(b"nameserver 192.0.2.53\n")
            return ""

        return run

    runtime.clock = Ticking()
    runtime.run = helper(4, "command_timeout")
    runtime.network()
    assert len(attempts) == 5 and runtime.resolv == b"nameserver 192.0.2.53\n"
    assert runtime.patience == NOW + init.UNKNOWN_EXPIRY_WAIT
    # A first boot stops at the fixed bound: the expiry is not known before there is a network.
    attempts.clear()
    runtime.clock = Ticking()
    runtime.run = helper(10**6)
    assert code(runtime.network) == "command_failed" and runtime.stage == "network_dhcp"
    assert init.UNKNOWN_EXPIRY_WAIT - init.RETRY_CAP <= runtime.clock.now - NOW <= init.UNKNOWN_EXPIRY_WAIT
    # A reboot has nothing to give up for.
    attempts.clear()
    runtime.clock = Ticking()
    runtime.resuming = True
    runtime.run = helper(300)
    runtime.network()
    assert len(attempts) == 301 and runtime.patience is None


# --- the power button while the boot sequence waits (review R3) -----------------------------------


class Watch:
    """`PowerWatch` double: the key is pressed during wait number `press`."""

    def __init__(self, press):
        self.press, self.waits = press, []

    def wait(self, seconds):
        self.waits.append(seconds)
        return len(self.waits) == self.press


def test_a_power_button_press_during_an_unbounded_metadata_outage_powers_off(assembled, monkeypatch):
    """A reboot retries without a bound and only slept: Nova's stop ran into its timeout."""
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    monkeypatch.setattr(os, "sync", lambda: None)
    settle(assembled)
    again = assembled.again(fetch=flaky({"meta_data.json": 10**6}))
    off = []
    again.watch, again.power_off = Watch(4), lambda: off.append(len(assembled.kernel.calls))
    assembled.kernel.calls.clear()
    again.state()
    again.patience = None  # What network() sets on a reboot.
    assert code(again.identify) == "power_off_failed"  # Only because this power-off returns.
    assert again.watch.waits == [1.0, 2.0, 4.0, 8.0] and len(again.fetch.calls) == 4  # Not one request more.
    assert ("power-button", {"pressed": 1, "stage": "metadata"}) in lines and again.stage == "power_off"
    remounts = [call[2] for call in assembled.kernel.calls if call[0] == "mount" and call[4] & precedent.MS_RDONLY]
    assert remounts == ["/", init.STATE] and off == [len(assembled.kernel.calls)]  # Closed, then off.
    # PID 1 then holds without an error result: nothing failed, and a first boot must stay repeatable.
    life = Life(boot=boot_error("power_off_failed"))
    life.runtime.boot = lambda: (
        setattr(life.runtime, "stage", "power_off"),
        life.stage("boot", {"boot": boot_error("power_off_failed")})(),
    )
    assert life.run() == 1 and life.reports == [] and life.order[-1] == "hold"
    # A quiesce that fails does not keep the machine on.
    broken = assembled.again(fetch=flaky({"meta_data.json": 10**6}))
    broken.watch, broken.power_off = Watch(1), lambda: off.append("off")
    broken.quiesce = lambda: (_ for _ in ()).throw(RuntimeError("remount"))
    broken.state()
    assert code(broken.identify) == "power_off_failed" and off[-1] == "off"


def test_every_retried_wait_of_the_boot_sequence_reads_the_power_button(runtime, monkeypatch):
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    monkeypatch.setattr(os, "sync", lambda: None)
    runtime.client_factory = Hub
    runtime.power_off = lambda: None
    # Metadata on a first boot, then the Hub's name.
    runtime.watch = Watch(2)
    runtime.fetch = flaky({"user_data": 10**6})
    runtime.state()
    runtime.patience = NOW + 600
    assert code(runtime.identify) == "power_off_failed" and len(runtime.watch.waits) == 2
    runtime.watch, runtime.fetch, Hub.unresolved = Watch(3), metadata(), 10**6
    assert code(runtime.identify) == "power_off_failed" and len(runtime.watch.waits) == 3
    Hub.unresolved = 0
    # Without a watch (unit tests, tools) the clock sleeps as before.
    runtime.watch = None
    runtime.clock = clock = Ticking()
    runtime.fetch = flaky({"user_data": 2})
    runtime.identify()
    assert clock.sleeps == [1.0, 2.0]


# --- durable first-boot states (review P1-5) ------------------------------------------------------
#
# absent -> assembled (boot.json) -> result pending (result.json) -> result acknowledged


class Hub:
    """Client double that keeps the real ledger behaviour of `HubClient.report`/`replay`."""

    answers: list = []
    sent: list = []

    unresolved = 0  # How many lookups of the Hub's name fail before one succeeds.

    def __init__(self, bound):
        self.spec, self.reported, self.ledger = bound, False, None

    def resolve(self):
        if Hub.unresolved > 0:
            Hub.unresolved -= 1
            precedent.fail("origin_unresolved")

    download = None
    result_body = init.HubClient.result_body
    seal = init.HubClient.seal
    report = init.HubClient.report
    replay = init.HubClient.replay

    deliver = init.HubClient.deliver
    settle = init.HubClient.settle
    unsettled = False
    observe = init.HubClient.observe
    unanswered, addresses = 0, []

    def send(self, body, attempts=1):
        """`answers`: True (acknowledged), False (no answer) or an outcome of `HubClient.send`."""
        Hub.sent.append(body)
        answer = Hub.answers.pop(0) if Hub.answers else True
        return {True: init.ACKNOWLEDGED, False: init.UNANSWERED}.get(answer, answer)


@pytest.fixture
def assembled(runtime):
    """A first boot up to the verified assembly, with the ledger-aware client double."""
    Hub.answers, Hub.sent, Hub.unresolved = [], [], 0
    downloads = runtime.client_factory

    class Client(Hub):
        def __init__(self, bound):
            super().__init__(bound)
            self.download = downloads(bound).download

    runtime.client_factory = Client
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.compose(runtime.layers())
    runtime.retain()
    runtime.again = lambda fetch=None, now=NOW: init.Runtime(
        syscalls=runtime.kernel,
        run=runtime.kernel.run,
        fetch=fetch or metadata(),
        client=Client,
        clock=SimpleNamespace(time=lambda: now, sleep=lambda seconds: None),
    )
    return runtime


def ledger(runtime):
    path = runtime.reserved / "state/result.json"
    return json.loads(path.read_text()) if path.exists() else None


def test_a_reset_before_the_assembly_is_redone_from_empty_while_the_bootstrap_is_valid(runtime):
    (runtime.reserved / "state/layers").mkdir()
    (runtime.reserved / "state/layers/0.squashfs").write_bytes(b"half a layer")
    (runtime.reserved / "state/upper").mkdir()
    (runtime.reserved / "state/lost+found").mkdir()
    runtime.state()
    assert runtime.resuming is False and runtime.partial is True
    assert (runtime.reserved / "state/layers/0.squashfs").exists()  # Untouched until the instance is identified.
    runtime.identify()
    runtime.grow()
    assert sorted(os.listdir(runtime.reserved / "state")) == ["lost+found"]
    assert len(runtime.layers()) == 2 and len(runtime.downloads) == 2


def test_a_reset_before_the_assembly_is_held_once_the_bootstrap_has_expired(runtime):
    (runtime.reserved / "state/layers").mkdir()
    runtime.clock = SimpleNamespace(time=lambda: NOW + 3600, sleep=lambda seconds: None)
    runtime.state()
    assert code(runtime.identify) == "bootstrap_expired"
    assert (runtime.reserved / "state/layers").is_dir() and runtime.client is None


def test_the_assembly_is_retained_before_the_root_switch_and_a_result_is_pending_before_it_is_sent(assembled):
    retained = json.loads((assembled.reserved / "state/boot.json").read_text())
    assert CAPABILITY not in json.dumps(retained) and ledger(assembled) is None
    Hub.answers = [False]
    assert assembled.client.report("ready", stdout="up") is False
    assert ledger(assembled)["state"] == "pending" and ledger(assembled)["status"] == "ready"
    assert ledger(assembled)["body"].encode() == Hub.sent[0] and CAPABILITY not in json.dumps(ledger(assembled))
    assert stat.S_IMODE((assembled.reserved / "state/result.json").stat().st_mode) == 0o600
    # The decided result cannot be replaced by a different one.
    assert code(assembled.client.report, "error", "command_failed") == "result_already_decided"
    assert assembled.client.replay() == init.ACKNOWLEDGED and ledger(assembled)["state"] == "acknowledged"
    assert Hub.sent[1] == Hub.sent[0] and len(Hub.sent) == 2


def test_a_reboot_before_any_result_runs_the_first_result_again_with_the_capability_from_metadata(assembled):
    again = assembled.again()
    again.state()
    again.identify()
    assert again.resuming is True and again.result_settled is False and again.undelivered is False
    assert again.spec["capability"] == CAPABILITY and again.client.ledger is again.ledger
    assembled.downloads.clear()
    again.compose(again.layers())
    assert assembled.downloads == []  # Verified layers are reused, never fetched again.
    # After the capability expired there is nothing to report with: held, never served unreported.
    late = assembled.again(now=NOW + 3600)
    late.state()
    assert code(late.identify) == "bootstrap_expired"
    # A different instance's user data is refused.
    changed = document(spec=spec(command=["/other"]))
    moved = assembled.again(fetch=metadata(user_data=changed))
    moved.state()
    assert code(moved.identify) == "resume_identity_mismatch"


def test_a_lost_ready_report_is_replayed_identically_on_the_next_boot(assembled):
    Hub.answers = [False]
    assembled.client.report("ready", stdout="up")
    again = assembled.again()
    again.state()
    again.identify()
    assert again.result_settled is True and again.undelivered is False
    assert Hub.sent == [Hub.sent[0]] * 2 and ledger(assembled)["state"] == "acknowledged"
    # Still unreachable: the workload is served and the supervisor keeps trying until the expiry.
    assembled2 = ledger(assembled)
    assembled2["state"] = "pending"
    (assembled.reserved / "state/result.json").write_text(json.dumps(assembled2))
    Hub.answers = [False]
    third = assembled.again()
    third.state()
    third.identify()
    assert third.result_settled is True and third.undelivered is True and third.spec["capability"] == CAPABILITY


def test_a_pending_ready_result_is_replayed_after_the_expiry_and_a_refusal_is_left_to_the_supervisor(assembled):
    """Review N6: the Hub may have stored the result when only its 204 was lost."""
    Hub.answers = [False]
    assembled.client.report("ready", stdout="up")
    body = Hub.sent[0]
    # The Hub stored it: after the expiry it acknowledges the identical bytes, and the guest serves.
    Hub.answers = [True]
    late = assembled.again(now=NOW + 3600)
    late.state()
    late.identify()
    assert late.result_settled is True and late.undelivered is False
    assert Hub.sent == [body, body] and ledger(assembled)["state"] == "acknowledged"
    # No answer after the expiry: nothing is known, so serve and let the supervisor keep asking.
    pending = ledger(assembled)
    pending["state"] = "pending"
    (assembled.reserved / "state/result.json").write_text(json.dumps(pending))
    Hub.answers = [False]
    silent = assembled.again(now=NOW + 3600)
    silent.state()
    silent.identify()
    assert silent.undelivered is True and silent.spec["expires_at"] == NOW + 3600
    # The Hub (or a proxy in front of it) refuses the replay after the expiry. Review R7: one refusal
    # decides nothing; the workload is served and the supervisor counts refusals over time.
    Hub.answers = [init.REFUSED]
    refused = assembled.again(now=NOW + 3600)
    refused.state()
    refused.identify()  # Used to raise result_undelivered on this single answer.
    assert refused.undelivered is True and refused.result_settled is True
    assert ledger(assembled)["state"] == "pending" and Hub.sent[-1] == body
    # A refusal before the expiry is not final: the supervisor retries until then.
    Hub.answers = [init.REFUSED]
    early = assembled.again()
    early.state()
    early.identify()
    assert early.undelivered is True
    # The exception is for a decided result only: without one, an expired capability still holds.
    (assembled.reserved / "state/result.json").unlink()
    undecided = assembled.again(now=NOW + 3600)
    undecided.state()
    assert code(undecided.identify) == "bootstrap_expired"


def test_an_acknowledged_ready_result_resumes_without_any_report_or_capability(assembled):
    assembled.client.report("ready")
    Hub.sent.clear()
    again = assembled.again(fetch=metadata(user_data={"spent": True}), now=NOW + 10**6)
    again.state()
    again.identify()
    assert again.result_settled is True and again.undelivered is False and Hub.sent == []
    assert again.client is None and "capability" not in again.spec


def test_a_full_state_partition_does_not_turn_the_hubs_acknowledgement_into_a_failed_boot(assembled, monkeypatch):
    """Review R1: `result.json` cannot be rewritten; the Hub has the result and the workload is verified."""
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    Hub.answers = [False]
    assembled.client.report("ready", stdout="up")
    body = Hub.sent[0]
    write = init.write_private

    def full(path, data, mode=0o600):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(init, "write_private", full)
    Hub.answers = [True]
    again = assembled.again()
    again.state()
    again.identify()  # Used to raise OSError here: PID 1 held a healthy, acknowledged instance.
    assert again.result_settled is True and again.undelivered is False and again.unsettled is True
    assert Hub.sent == [body, body] and ledger(assembled)["state"] == "pending"
    assert ("result-state", {"recorded": 0}) in lines
    again.compose(again.layers())  # The verified assembly is mounted as on any reboot.
    # The supervisor gets the client and repeats only the local write.
    assert again.client.unsettled is True
    monkeypatch.setattr(init, "write_private", write)
    again.client.settle()
    assert ledger(assembled)["state"] == "acknowledged" and len(Hub.sent) == 2
    # The same in the call that a failed boot uses (`report`): the answer is the Hub's.
    (assembled.reserved / "state/result.json").unlink()
    monkeypatch.setattr(init.ResultLedger, "acknowledge", lambda self: full(self.path, b""))
    fresh = assembled.again()
    fresh.state()
    fresh.identify()
    assert fresh.client.report("ready") is True and fresh.client.unsettled is True


@pytest.mark.parametrize("delivered", [True, False])
def test_a_first_boot_that_reported_an_error_is_never_run_again(assembled, delivered):
    Hub.answers = [delivered]
    assembled.client.report("error", "command_failed", exit_code=3)
    Hub.sent.clear()
    again = assembled.again()
    again.state()
    assert code(again.identify) == "first_boot_failed"
    assert len(Hub.sent) == (0 if delivered else 1) and ledger(assembled)["state"] == "acknowledged"
    assert again.client is None or again.client.reported is True  # No second, different report.


def test_an_error_reported_before_the_assembly_also_blocks_a_second_first_boot(runtime):
    Hub.answers, Hub.sent = [True], []
    runtime.client_factory = Hub
    runtime.state()
    runtime.identify()
    runtime.client.report(
        "error", "guest_execution_failed", stderr="oci-root init failed at layers: layer_digest_mismatch"
    )
    again = init.Runtime(
        syscalls=runtime.kernel, run=runtime.kernel.run, fetch=metadata(), client=Hub, clock=runtime.clock
    )
    again.state()
    assert again.resuming is False and code(again.identify) == "first_boot_failed"


def test_an_unreadable_result_record_is_refused(assembled):
    (assembled.reserved / "state/result.json").write_text(json.dumps({"state": "acknowledged", "status": "ready"}))
    again = assembled.again()
    assert code(again.state) == "result_state_invalid"


def test_boot_retains_the_assembly_only_on_a_first_boot_and_before_switching(runtime, monkeypatch):
    order = []
    for name in ("prepare", "network", "state", "identify", "grow", "layers", "compose", "retain", "switch"):
        monkeypatch.setattr(runtime, name, lambda *args, name=name: order.append(name) or (1, 2))
    runtime.spec = spec()
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    runtime.hostname = "web-1"
    runtime.boot()
    # The kernel's host name is set once the metadata named it (P3): `hostname` must not print "(none)".
    assert ("sethostname", "web-1") in runtime.kernel.calls
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    runtime.set_hostname = lambda name: (_ for _ in ()).throw(PermissionError(1, "denied"))
    runtime.name_host()  # A refusal is a console line, not a failed boot.
    assert lines == [("hostname", {"set": 0})]
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    # The state is read before the network: whether this is a reboot decides how long DHCP waits (N1).
    assert order == ["prepare", "state", "network", "identify", "grow", "layers", "compose", "retain", "switch"]
    order.clear()
    runtime.resuming = True
    runtime.boot()
    assert order == ["prepare", "state", "network", "identify", "layers", "compose", "switch"]


def test_a_layer_that_contains_the_reserved_directory_is_refused_before_the_overlay(runtime):
    runtime.state()
    runtime.identify()
    runtime.kernel.plant = ".palimpsest"
    assert code(runtime.layers) == "reserved_path_present"
    assert not [call for call in runtime.kernel.calls if call[3:4] == ("overlay",)]


def test_first_boot_checks_capacity_for_layers_and_writable_space_before_downloading(runtime, monkeypatch):
    runtime.state()
    runtime.identify()
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_bavail=1, f_frsize=4096))
    assert code(runtime.layers) == "guest_disk_capacity_insufficient"
    assert runtime.downloads == []
    # The sum the Hub's admission mirrors (review N4): layers, the upper and the fixed margin.
    needed = init.capacity_needed(runtime.spec)
    assert needed == len(LAYER_A) + len(LAYER_B) + 1024**3 + 256 * 1024**2
    monkeypatch.setattr(os, "statvfs", lambda path: SimpleNamespace(f_bavail=needed - 1, f_frsize=1))
    assert code(runtime.layers) == "guest_disk_capacity_insufficient"


def fresh_mount(path):
    """An empty /run as `Runtime.prepare` mounts it: mode 0755 whatever the umask of the test is."""
    path.mkdir()
    path.chmod(0o755)


@pytest.fixture
def switch_run(runtime, tmp_path, monkeypatch):
    root = Path(init.NEWROOT)
    root.mkdir()
    live = tmp_path / "run"
    fresh_mount(live)
    monkeypatch.setattr(init, "RUN", str(live), raising=False)
    monkeypatch.setattr(init, "DHCP_SCRIPT", str(live / "udhcpc-script"))
    monkeypatch.setattr(init, "DHCP_RESOLV", str(live / "resolv.conf"))
    monkeypatch.setattr(init, "relocate_imports", lambda prefix: None)

    def move(syscalls, newroot, identity):
        # A normal directory is a valid target for the shared MS_MOVE helper.
        precedent._mkdir(str(root / "run"))
        (root / "run").rename(root / "covered-run")
        live.rename(root / "run")

    monkeypatch.setattr(precedent, "switch_actual_root", move)
    return root, live, runtime.switch


def test_run_seeds_mariadb_directory_and_keeps_runtime_files_ephemeral(switch_run, runtime, monkeypatch):
    root, live, switch = switch_run
    image_run = root / "run"
    mysql = image_run / "mysqld"
    mysql.mkdir(parents=True)
    mysql.chmod(0o770)
    (image_run / "resolv.conf").write_text("image file")
    (image_run / "resolv.conf").chmod(0o640)
    (image_run / "link").symlink_to("../outside")
    (image_run / "absolute").symlink_to("/etc")
    (image_run / "loop").symlink_to(".")
    (root / "outside").write_text("untouched")
    (root / "var").mkdir()
    (root / "var/run").symlink_to("../run")
    os.mkfifo(image_run / "fifo")
    # Simulate SquashFS's non-root UID/GID and record fchown without requiring root in the tests.
    owner = (999, 997)
    native_stat, native_chown = os.fstat, os.fchown

    def fstat(fd):
        info = native_stat(fd)
        if info.st_ino == mysql_inode:
            return SimpleNamespace(st_mode=info.st_mode, st_uid=owner[0], st_gid=owner[1])
        return info

    def fchown(fd, uid, gid):
        if (uid, gid) == owner:
            observed.append((native_stat(fd).st_ino, uid, gid))
        else:
            native_chown(fd, uid, gid)

    mysql_inode = mysql.stat().st_ino
    observed = []
    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "fchown", fchown)
    for boot in range(2):
        (live / "udhcpc-script").write_text("initramfs script")
        (live / "resolv.conf").write_text("DHCP bytes")
        switch((7, 9))
        assert image_run.joinpath("resolv.conf").read_text() == "image file"
        assert stat.S_IMODE(image_run.joinpath("resolv.conf").stat().st_mode) == 0o640
        assert stat.S_IMODE(mysql.stat().st_mode) == 0o770
        assert observed[-1] == (mysql.stat().st_ino, *owner)
        assert not (image_run / "udhcpc-script").exists()
        assert not (image_run / "fifo").exists()
        assert (image_run / "link").readlink() == Path("../outside")
        assert (image_run / "absolute").readlink() == Path("/etc")
        assert (image_run / "loop").is_symlink()
        assert (root / "outside").read_text() == "untouched"
        assert (root / "var/run/mysqld").samefile(mysql)
        assert not (mysql / "stale.pid").exists()
        if boot == 0:
            (mysql / "stale.pid").touch()
            image_run.rename(root / "lost-tmpfs")  # The kernel discards it on reset.
            (root / "covered-run").rename(image_run)
            fresh_mount(live)
            runtime.resuming = True


@pytest.mark.parametrize("kind", ["missing", "broken-link", "directory-link", "regular"])
def test_run_with_no_image_directory_never_uses_a_link_target(switch_run, kind):
    root, live, switch = switch_run
    outside = root / "outside"
    outside.mkdir()
    (outside / "untouched").touch()
    target = root / "run"
    if kind == "regular":
        target.write_text("not a directory")
    elif kind.endswith("-link"):
        target.symlink_to(outside if kind == "directory-link" else root / "missing")
    (live / "resolv.conf").touch()
    for boot in range(2):
        switch((7, 9))
        assert target.is_dir() and not target.is_symlink() and list(target.iterdir()) == []
        assert stat.S_IMODE(target.stat().st_mode) == 0o755
        assert list(outside.iterdir()) == [outside / "untouched"]
        if boot == 0:
            target.rmdir()
            (root / "covered-run").rename(target)
            fresh_mount(live)


def reset(root, live):
    """A hard reset: the kernel discards the tmpfs and the retained root shows its own /run again."""
    shutil.rmtree(root / "run")
    (root / "covered-run").rename(root / "run")
    fresh_mount(live)


@pytest.fixture
def lines(monkeypatch):
    found = []
    monkeypatch.setattr(init, "console", lambda event, **fields: found.append((event, fields)))
    return found


@pytest.mark.parametrize(
    ("problem", "reason"),
    [
        ("oversized", "run_seed_limit"),
        ("entries", "run_seed_limit"),
        ("depth", "run_seed_limit"),
        ("read", "run_seed_failed"),
        ("write", "run_seed_failed"),
        ("memory", "run_seed_failed"),
    ],
)
def test_a_run_that_cannot_be_seeded_is_left_empty_and_never_stops_the_boot(
    switch_run, runtime, monkeypatch, lines, problem, reason
):
    root, live, switch = switch_run
    inner = root / "run/mysqld"
    inner.mkdir(parents=True)  # Seeded before its content fails, so there is always a partial copy.
    (root / "run/image-controlled-name").touch()
    if problem == "oversized":
        with open(inner / "big", "wb") as stream:
            stream.truncate(init.RUN_MAX_BYTES + 1)
    elif problem == "entries":
        for index in range(init.RUN_MAX_ENTRIES):
            (inner / str(index)).touch()
    elif problem == "depth":
        inner.joinpath(*["d"] * init.RUN_MAX_DEPTH).mkdir(parents=True)
    else:
        (inner / "link").symlink_to("target")

        def broken(*args, **kwargs):
            assert (live / "mysqld").is_dir()
            raise (
                MemoryError if problem == "memory" else OSError(errno.ENOSPC if problem == "write" else errno.EIO, "x")
            )

        monkeypatch.setattr(os, "symlink" if problem == "write" else "readlink", broken)
    for boot in range(2):
        lines.clear()
        switch((7, 9))  # Reaches the root switch, on the first boot and on a reboot.
        assert list((root / "run").iterdir()) == []
        assert stat.S_IMODE((root / "run").stat().st_mode) == 0o755
        assert lines == [("run-seed", {"seeded": 0, "code": reason})]
        if boot == 0:
            reset(root, live)
            runtime.resuming = True


def test_a_partial_seed_is_cleared_without_following_links(tmp_path):
    outside = tmp_path / "outside"
    (outside / "kept").mkdir(parents=True)
    live = tmp_path / "live"
    (live / "a/b").mkdir(parents=True)
    (live / "a/b/file").touch()
    for parent in (live, live / "a"):
        (parent / "link").symlink_to(outside)
        (parent / "broken").symlink_to("missing")
    init.clear_directory(str(live))
    assert list(live.iterdir()) == [] and (outside / "kept").is_dir()


def test_a_partial_seed_that_cannot_be_removed_is_hidden_below_a_fresh_tmpfs(switch_run, runtime, monkeypatch, lines):
    root, live, switch = switch_run
    (root / "run/a/b").mkdir(parents=True)
    monkeypatch.setattr(init, "RUN_MAX_ENTRIES", 1)
    monkeypatch.setattr(init, "clear_directory", lambda path: (_ for _ in ()).throw(OSError(errno.EIO, "x")))
    switch((7, 9))
    flags = precedent.MS_NOSUID | precedent.MS_NODEV
    assert runtime.kernel.calls[0] == ("mount", "tmpfs", str(live), "tmpfs", flags, "mode=0755")
    assert lines == [("run-seed", {"seeded": 0, "code": "run_seed_limit"})]


def test_a_read_only_upper_leaves_a_replaced_run_to_the_switch_helper(switch_run, monkeypatch, lines):
    root, live, switch = switch_run
    (root / "outside").mkdir()
    (root / "run").symlink_to("outside")
    unlink = os.unlink

    def read_only(path, *args, **kwargs):
        if os.fspath(path) == str(root / "run"):
            raise OSError(errno.EROFS, "x")
        unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", read_only)
    # The seed goes on; the shared helper then refuses a link as its mount point, as it always did.
    assert code(switch, (7, 9)) == "mountpoint"
    assert lines == [("run-seed", {"seeded": 0, "code": "run_seed_failed"})]
    assert list(live.iterdir()) == []


@pytest.mark.parametrize("mode", [0o700, 0o000, 0o1777])
def test_the_run_mount_itself_stays_root_owned_and_open_whatever_the_image_says(switch_run, monkeypatch, mode):
    root, live, switch = switch_run
    (root / "run/mysqld").mkdir(parents=True)
    (root / "run/mysqld").chmod(0o750)
    # Mode 0 would refuse this unprivileged test, not PID 1: report it instead of setting it.
    image, mount = (root / "run").stat().st_ino, live.stat().st_ino
    native_stat, owned = os.fstat, []

    def fstat(fd):
        info = native_stat(fd)
        if info.st_ino == image:
            return SimpleNamespace(st_mode=stat.S_IFDIR | mode, st_uid=999, st_gid=999)
        return info

    monkeypatch.setattr(os, "fstat", fstat)
    monkeypatch.setattr(os, "fchown", lambda fd, uid, gid: owned.append(native_stat(fd).st_ino))
    switch((7, 9))
    seeded = root / "run"
    assert stat.S_IMODE(seeded.stat().st_mode) == 0o755 and mount not in owned
    assert stat.S_IMODE((seeded / "mysqld").stat().st_mode) == 0o750
    assert owned == [(seeded / "mysqld").stat().st_ino]


@pytest.mark.parametrize("failure", [None, errno.EIO])
def test_an_entry_with_an_acl_is_seeded_for_its_owner_only(switch_run, monkeypatch, lines, failure):
    root, live, switch = switch_run
    shared = root / "run/shared"
    shared.mkdir(parents=True)
    (root / "run/plain").touch()
    (root / "run/plain").chmod(0o664)
    (shared / "file").touch()
    (shared / "file").chmod(0o664)
    shared.chmod(0o775)
    marked = {shared.stat().st_ino, (shared / "file").stat().st_ino}

    def getxattr(fd, name):
        assert name == "system.posix_acl_access"
        if os.fstat(fd).st_ino not in marked:
            raise OSError(errno.ENODATA, "x")
        if failure is not None:
            raise OSError(failure, "x")
        return b"acl"

    monkeypatch.setattr(os, "getxattr", getxattr, raising=False)
    switch((7, 9))
    seeded = root / "run"
    if failure is not None:  # Not known to be free of an ACL: nothing is seeded.
        assert list(seeded.iterdir()) == [] and lines[0][1]["code"] == "run_seed_failed"
        return
    # The group bits of such an entry are the ACL's mask, not what its group may do.
    assert stat.S_IMODE((seeded / "shared").stat().st_mode) == 0o700
    assert stat.S_IMODE((seeded / "shared/file").stat().st_mode) == 0o600
    assert stat.S_IMODE((seeded / "plain").stat().st_mode) == 0o664


@pytest.mark.skipif(not hasattr(os, "setxattr"), reason="Linux extended attributes")
def test_a_real_acl_does_not_widen_the_seeded_entry(switch_run):
    root, live, switch = switch_run
    secret = root / "run/secret"
    secret.parent.mkdir(parents=True)
    secret.touch()
    # Version 2: user::rw-, user:12345:rw-, group::---, mask::rw-, other::---
    entries = ((1, 6, 0xFFFFFFFF), (2, 6, 12345), (4, 0, 0xFFFFFFFF), (16, 6, 0xFFFFFFFF), (32, 0, 0xFFFFFFFF))
    acl = struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)
    try:
        os.setxattr(secret, "system.posix_acl_access", acl)
    except OSError as error:
        if error.errno != errno.ENOTSUP:
            raise
        pytest.skip("the temporary file system has no POSIX ACLs")
    assert stat.S_IMODE(secret.stat().st_mode) == 0o660
    switch((7, 9))
    assert stat.S_IMODE((root / "run/secret").stat().st_mode) == 0o600


def test_the_reserved_directory_moves_into_the_composed_root_before_the_root_switch(runtime, monkeypatch, tmp_path):
    order = []
    monkeypatch.setattr(
        precedent, "switch_actual_root", lambda syscalls, newroot, expected: order.append(("switch", newroot, expected))
    )
    os.makedirs(init.NEWROOT)
    live = tmp_path / "run"
    live.mkdir()
    monkeypatch.setattr(init, "RUN", str(live), raising=False)
    monkeypatch.setattr(init, "DHCP_SCRIPT", str(live / "udhcpc-script"))
    monkeypatch.setattr(init, "DHCP_RESOLV", str(live / "resolv.conf"))
    # Recorded, not run: it rewrites the import system of the whole interpreter (tested in a child).
    monkeypatch.setattr(init, "relocate_imports", lambda prefix: order.append(("relocate", prefix)))
    runtime.switch((7, 9))
    move = runtime.kernel.calls[-1]
    assert move == (
        "mount",
        init.RESERVED_ROOT,
        os.path.join(init.NEWROOT, ".palimpsest"),
        None,
        precedent.MS_MOVE,
        None,
    )
    assert order == [("switch", init.NEWROOT, (7, 9)), ("relocate", init.CARRIER_VIEW)]
    # An image path at that name that is not a plain directory is never mounted over.
    os.rmdir(os.path.join(init.NEWROOT, ".palimpsest"))
    os.symlink("/etc", os.path.join(init.NEWROOT, ".palimpsest"))
    assert code(runtime.switch, (7, 9)) == "reserved_path_present"


RELOCATION = """
import importlib, os, sys
from palimpsest_local import hub_instance_root as init
view = sys.argv[1]
# Before the switch the package was imported from /palfake/lib; that path is gone from the root.
sys.path.insert(0, view + "/palfake/lib")
import palpkg.inner
sys.path[0] = "/palfake/lib"
for name in ("palpkg", "palpkg.inner"):
    sys.modules[name].__path__[:] = [e.removeprefix(view) for e in sys.modules[name].__path__]
importlib.invalidate_caches()
sys.path_importer_cache.clear()
try:
    importlib.import_module("palpkg.late")
    raise SystemExit("found without relocation")
except ModuleNotFoundError:
    pass
init.relocate_imports(view)
init.relocate_imports(view)  # Idempotent.
assert sys.path[0] == view + "/palfake/lib", sys.path[0]
assert sys.modules["palpkg"].__path__ == [view + "/palfake/lib/palpkg"]
assert importlib.import_module("palpkg.late").VALUE == 1
assert importlib.import_module("palpkg.inner.later").VALUE == 2
assert importlib.import_module("palflat").VALUE == 3
# The case from the guest: a codec of the already imported `encodings` package, loaded late.
assert "x".encode("cp1140") and "encodings.cp1140" in sys.modules
assert sys.modules["encodings"].__path__[0].startswith(view + "/")
print("relocated")
"""


def test_already_imported_packages_find_their_submodules_at_the_new_location(tmp_path):
    """Found in the first carrier boot: after the switch `encodings.ascii` could not be imported.

    Run in a child interpreter, because the relocation rewrites every loaded package. The view is a
    directory through which the whole real root stays reachable, as the carrier view is.
    """
    view = tmp_path / "view"
    view.mkdir()
    for name in os.listdir("/"):
        (view / name).symlink_to("/" + name)
    package = view / "palfake/lib/palpkg"
    (package / "inner").mkdir(parents=True)
    (package / "__init__.py").write_text("")
    (package / "inner/__init__.py").write_text("")
    (package / "late.py").write_text("VALUE = 1\n")
    (package / "inner/later.py").write_text("VALUE = 2\n")
    (view / "palfake/lib/palflat.py").write_text("VALUE = 3\n")
    source = os.path.dirname(os.path.dirname(os.path.abspath(init.__file__)))
    done = subprocess.run(
        [__import__("sys").executable, "-B", "-c", RELOCATION, str(view)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        env={"PYTHONPATH": source, "PATH": os.environ.get("PATH", "")},
    )
    assert done.returncode == 0 and done.stdout.strip() == "relocated", done.stderr[-2000:]


def test_only_a_linux_root_pid_1_runs_and_failures_expose_fixed_codes_only(monkeypatch, capsys):
    monkeypatch.setattr(precedent, "_runtime_identity", lambda: ("linux", 0, 4242))
    assert init.main() == 1 and "PID 1 required" in capsys.readouterr().err
    assert init.failure_code(ValueError("secret " + CAPABILITY)) == "guest_execution_failed"
    try:
        precedent.fail("layer_digest_mismatch")
    except precedent.BootError as error:
        assert init.failure_code(error) == "layer_digest_mismatch"


def test_a_failure_before_the_guarded_life_is_printed_and_held_instead_of_ending_pid_1(monkeypatch):
    """Review P3: sibling imports and the Runtime constructor ran outside the failure guard."""
    monkeypatch.setattr(precedent, "_runtime_identity", lambda: ("linux", 0, 1))
    lines, held, lived = [], [], []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    monkeypatch.setattr(precedent, "retain_pid1", lambda: held.append(True))
    monkeypatch.setattr(init, "lifecycle", lambda *args, **kwargs: lived.append(True))
    monkeypatch.setattr(init, "raise_file_limit", lambda: (65536, 1048576))

    def broken(*args, **kwargs):
        raise RuntimeError("secret " + CAPABILITY)

    monkeypatch.setattr(init, "Runtime", broken)
    assert init.main() == 1 and held == [True] and lived == []
    assert lines[0] == ("limits", {"nofile": "65536:1048576"})
    event, fields = lines[1]
    assert event == "failed" and fields["stage"] == "startup" and fields["code"] == "guest_execution_failed"
    assert fields["error"] == "RuntimeError" and CAPABILITY not in repr(lines)

    def missing():
        raise ImportError("No module named 'hub_instance_ssh'")

    lines.clear()
    monkeypatch.setattr(init, "start", missing)
    assert init.main() == 1 and held == [True, True] and lived == []
    assert lines[0][1]["stage"] == "startup" and lines[0][1]["error"] == "ImportError"
    # Even a console that fails does not end PID 1.
    monkeypatch.setattr(init, "console", broken)
    assert init.main() == 1 and len(held) == 3


def test_the_guarded_life_gets_a_hold_that_obeys_the_power_button(monkeypatch):
    from palimpsest_local import hub_instance_supervisor as supervision

    monkeypatch.setattr(precedent, "_runtime_identity", lambda: ("linux", 0, 1))
    monkeypatch.setattr(init, "console", lambda *args, **fields: None)
    monkeypatch.setattr(init, "raise_file_limit", lambda: None)
    made = {}
    monkeypatch.setattr(
        init, "Runtime", lambda **parts: made.update(parts) or SimpleNamespace(quiesce="quiesce of this runtime")
    )
    seen = {}
    monkeypatch.setattr(init, "lifecycle", lambda runtime, **parts: seen.update(parts, runtime=runtime) or 1)
    monkeypatch.setattr(supervision, "hold", lambda **arguments: seen.update(held=arguments))
    assert init.main() == 1
    seen["hold"]()
    assert seen["held"]["quiesce"] == "quiesce of this runtime" and seen["power_off"] is supervision.power_off
    # The boot sequence gets the same power-off and a watch on the power button (review R3).
    assert isinstance(made["watch"], supervision.PowerWatch) and made["power_off"] is supervision.power_off


def test_the_open_file_limit_is_raised_and_never_lowered():
    def limits(soft, hard, refuse=False):
        calls = []

        def setrlimit(kind, pair):
            if refuse:
                raise ValueError("not allowed")
            calls.append((kind, pair))

        return SimpleNamespace(
            RLIMIT_NOFILE=7, RLIM_INFINITY=-1, getrlimit=lambda kind: (soft, hard), setrlimit=setrlimit, calls=calls
        )

    kernel = limits(1024, 4096)  # What the kernel gives init.
    assert init.raise_file_limit(kernel) == (65536, 1048576) and kernel.calls == [(7, (65536, 1048576))]
    assert init.raise_file_limit(limits(1024, 524288)) == (65536, 1048576)
    assert init.raise_file_limit(limits(1048576, 1048576)) == (1048576, 1048576)
    assert init.raise_file_limit(limits(100000, -1)) == (100000, -1)
    assert init.raise_file_limit(limits(1024, 2**30)) == (65536, 2**30)
    assert init.raise_file_limit(limits(1024, 4096, refuse=True)) is None


# --- the whole life of PID 1 (review P1-3) --------------------------------------------------------


def boot_error(value):
    error = precedent.BootError(value)
    error.code = value
    return error


class Life:
    """`lifecycle` with every stage injectable. `hold` stands for the endless reaping loop."""

    def __init__(self, **stages):
        self.events, self.reports, self.order = [], [], []
        self.runtime = SimpleNamespace(
            stage="prepare_mounts",
            keys=["k"],
            client=self,
            boot=self.stage("boot", stages),
            quiesce=self.stage("quiesce", stages),
        )
        self.spec = {"capability": CAPABILITY}
        self.reported = False
        self.kwargs = {
            "prepare": self.stage("prepare", stages),
            "start_ssh": self.stage("ssh", stages),
            "supervise": self.stage("supervise", stages),
            "power_off": self.stage("power_off", stages),
            "hold": lambda: self.order.append("hold"),
            "console": lambda event, **fields: self.events.append((event, fields)),
        }
        self.broken_report = stages.get("report")

    def stage(self, name, stages):
        def call(*args):
            self.order.append(name)
            if name in stages:
                raise stages[name]

        return call

    def report(self, status, code=None, *, exit_code=None, stdout="", stderr=""):
        self.reports.append((status, code, stderr))
        if self.broken_report is not None:
            raise self.broken_report
        return True

    def run(self):
        return init.lifecycle(self.runtime, **self.kwargs)


def test_a_clean_shutdown_powers_off_and_a_power_off_that_returns_is_held_not_exited():
    life = Life()
    assert life.run() == 1
    assert life.order == ["boot", "prepare", "ssh", "supervise", "quiesce", "power_off", "hold"]
    assert life.reports == []
    assert life.events == [("failed", {"stage": "power_off", "code": "power_off_failed"})]
    life = Life(power_off=OSError(1, "EPERM"))
    assert life.run() == 1 and life.order[-2:] == ["power_off", "hold"] and life.reports == []


@pytest.mark.parametrize(
    ("stage", "error", "expected", "reported"),
    [
        ("boot", boot_error("layer_digest_mismatch"), "layer_digest_mismatch", "guest_execution_failed"),
        ("boot", boot_error("command_timeout"), "command_timeout", "guest_setup_timeout"),
        # An image whose OCI user does not exist: found when the supervisor is prepared.
        ("prepare", ValueError("invalid_runtime_identity"), "invalid_runtime_identity", "guest_execution_failed"),
        ("prepare", ValueError("text with " + CAPABILITY), "guest_execution_failed", "guest_execution_failed"),
        ("ssh", RuntimeError("x"), "guest_execution_failed", "guest_execution_failed"),
        ("supervise", MemoryError(), "guest_execution_failed", "guest_execution_failed"),
        ("supervise", SystemExit(3), "guest_execution_failed", "guest_execution_failed"),
        ("supervise", KeyboardInterrupt(), "guest_execution_failed", "guest_execution_failed"),
        ("supervise", ValueError("result_undelivered"), "result_undelivered", "guest_execution_failed"),
    ],
)
def test_a_failure_at_any_stage_is_printed_reported_once_and_held(stage, error, expected, reported):
    life = Life(**{stage: error})
    assert life.run() == 1
    assert life.order[-1] == "hold" and "power_off" not in life.order
    assert life.order[: life.order.index("hold")][-1] == stage  # Nothing after the failed stage ran.
    ((event, fields),) = life.events
    assert event == "failed" and fields["code"] == expected and CAPABILITY not in str(fields)
    if isinstance(error, precedent.BootError):
        assert set(fields) == {"stage", "code"}
    else:
        # Bounded origin of an unexpected exception: its class and file:line, never its message.
        assert fields["error"] == type(error).__name__ and fields["at"].startswith("test_hub_instance_root.py:")
    ((status, code_, stderr),) = life.reports
    assert (status, code_) == ("error", reported) and stderr.endswith(": " + expected) and CAPABILITY not in stderr


def test_a_sealed_result_or_a_spent_capability_is_not_reported_again_and_a_failing_report_still_holds():
    life = Life(supervise=RuntimeError("after ready"))
    life.reported = True
    assert life.run() == 1 and life.reports == [] and life.order[-1] == "hold"
    life = Life(supervise=RuntimeError("after reboot"))
    life.spec = {"capability": ""}
    assert life.run() == 1 and life.reports == [] and life.order[-1] == "hold"
    life = Life(boot=boot_error("mount_failed"), report=OSError("network gone"))
    assert life.run() == 1 and life.order[-1] == "hold"
    assert [fields["code"] for _, fields in life.events] == ["mount_failed", "report_failed"]
    life = Life(boot=boot_error("metadata_unavailable"))
    life.runtime.client = None
    assert life.run() == 1 and life.order == ["boot", "hold"]


# --- layer downloads: a certificate, a total deadline, the power button (review S2) ---------------


def test_a_certificate_that_does_not_verify_is_final_and_never_retried(runtime, tmp_path):
    """The old source called it `layer_download_unavailable` and asked again until the expiry."""
    import ssl

    def unverified(timeout):
        raise ssl.SSLCertVerificationError(1, "certificate verify failed: self-signed certificate")

    layer, target = spec()["layers"][0], tmp_path / "0.squashfs"
    value = init.HubClient(spec(), connect=unverified, clock=SimpleNamespace(time=lambda: NOW))
    assert code(value.download, layer, str(target), NOW + 60) == "hub_certificate_invalid" and not target.exists()
    assert "hub_certificate_invalid" not in init.LAYER_TRANSIENT
    # Another TLS failure (a reset during the handshake) is still a Hub that is not there.
    value.connect = lambda timeout: (_ for _ in ()).throw(ssl.SSLError(1, "handshake failure"))
    assert code(value.download, layer, str(target), NOW + 60) == "layer_download_unavailable"
    # The boot sequence does not wait for it once.
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.patience = runtime.spec["expires_at"]
    runtime.client.download = value.download = init.HubClient(spec(), connect=unverified).download
    runtime.clock = clock = Ticking()
    assert code(runtime.layers) == "hub_certificate_invalid" and clock.sleeps == []


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs the openssl command for a throwaway certificate")
def test_the_hubs_name_is_verified_against_its_certificate_on_a_real_connection(tmp_path, monkeypatch):
    """A layer is taken from a server whose certificate names the Hub, and from no other."""
    import ssl

    def certificate(name):
        key, pem = tmp_path / (name + ".key"), tmp_path / (name + ".pem")
        argv = ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=" + name]
        argv += ["-addext", "subjectAltName=DNS:" + name, "-keyout", str(key), "-out", str(pem)]
        subprocess.run(argv, check=True, capture_output=True, timeout=60)
        return key, pem

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(LAYER_A)))
            self.end_headers()
            self.wfile.write(LAYER_A)

    servers = {}
    for name in ("hub.example.test", "other.example.test"):
        key, pem = certificate(name)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(pem, key)
        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers[name] = (server, pem)
    trust = tmp_path / "bundle.pem"
    trust.write_text("".join(pem.read_text() for _, pem in servers.values()))  # Both issuers are trusted.
    real = init.tls_context
    monkeypatch.setattr(init, "tls_context", lambda bound: real(bound, str(trust)))
    layer = spec()["layers"][0]
    try:
        for name, expected in (("hub.example.test", None), ("other.example.test", "hub_certificate_invalid")):
            port = servers[name][0].server_port
            value = init.HubClient(spec(origin=f"https://hub.example.test:{port}"))
            value.addresses = [(2, ("127.0.0.1", port))]
            target = tmp_path / (name + ".squashfs")
            if expected is None:
                value.download(layer, str(target), value.clock.time() + 60)
                assert target.read_bytes() == LAYER_A
            else:
                assert code(value.download, layer, str(target), value.clock.time() + 60) == expected
                assert not target.exists()
    finally:
        for server, _ in servers.values():
            server.shutdown()
            server.server_close()


def trickling_hub(seconds):
    """Answers a GET with the right length and then one byte every 0.1 s for `seconds`."""
    import socket

    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        try:
            connection, _ = listener.accept()
            connection.recv(65536)
            connection.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(LAYER_A)}\r\n\r\n".encode())
            for index in range(int(seconds * 10)):
                connection.sendall(LAYER_A[index : index + 1])
                threading.Event().wait(0.1)
            connection.close()
        except OSError:
            pass

    threading.Thread(target=serve, daemon=True).start()
    port = listener.getsockname()[1]
    return listener, lambda timeout: http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)


def test_a_hub_that_trickles_a_layer_is_noticed_at_the_deadline_not_at_the_end_of_the_megabyte(tmp_path):
    """The old source read a megabyte at a time and looked at the deadline only after each."""
    import time

    listener, connect = trickling_hub(4)
    try:
        value = init.HubClient(spec(), connect=connect)
        started = time.monotonic()
        target = tmp_path / "0.squashfs"
        assert code(value.download, spec()["layers"][0], str(target), time.time() + 0.5) == "layer_download_failed"
        assert time.monotonic() - started < 2.5 and not target.exists()
    finally:
        listener.close()


@pytest.fixture
def forked(monkeypatch):
    """Children forked by the code under test. Other tests in this process may have left their own."""
    children, fork = [], os.fork

    def recorded():
        pid = fork()
        if pid:
            children.append(pid)
        return pid

    monkeypatch.setattr(os, "fork", recorded)
    return children


def assert_collected(children):
    assert children
    for pid in children:
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


def test_a_layer_download_in_pid_1_has_a_total_deadline_and_reads_the_power_button(tmp_path, forked):
    """Per-operation timeouts add up without a bound; the whole attempt runs in a child that is killed."""
    import time

    target = tmp_path / "0.squashfs"

    def kept():
        target.write_bytes(LAYER_A)

    assert init.download_bounded(kept, seconds=30, target=str(target)) is False and target.read_bytes() == LAYER_A
    # Never over a layer that was kept: nothing is started and the file stays, as in `download`.
    with pytest.raises(FileExistsError):
        init.download_bounded(lambda: precedent.fail("layer_download_failed"), seconds=30, target=str(target))
    assert target.read_bytes() == LAYER_A
    target.unlink()
    # The child's own verdict comes back as its code, and nothing of the attempt is left.
    for failure in (*init.LAYER_CODES, "something_else"):

        def failed(failure=failure):
            target.write_bytes(b"partial")
            precedent.fail(failure)

        expected = failure if failure in init.LAYER_CODES else "layer_download_failed"
        cpu = time.process_time()
        assert (
            code(init.download_bounded, lambda: time.sleep(0.5) or failed(), seconds=30, target=str(target)) == expected
        )
        assert not target.exists() and time.process_time() - cpu < 0.3  # Waiting sleeps; it does not spin.

    # A Hub that never finishes: killed at the deadline, final, collected.
    def endless():
        target.write_bytes(b"partial")
        time.sleep(60)

    started = time.monotonic()
    assert code(init.download_bounded, endless, seconds=0.4, target=str(target)) == "layer_download_deadline"
    assert time.monotonic() - started < 5 and not target.exists()
    assert "layer_download_deadline" not in init.LAYER_TRANSIENT
    assert_collected(forked)  # No child is left behind.
    # The power button during the download: the child is killed first, then the caller is told.
    polls = []
    started = time.monotonic()
    pressed = init.download_bounded(
        endless, seconds=60, target=str(target), pressed=lambda seconds: polls.append(seconds) or len(polls) == 3
    )
    assert pressed is True and len(polls) == 3 and time.monotonic() - started < 5 and not target.exists()
    assert_collected(forked)


def test_the_boot_sequence_downloads_layers_in_the_bounded_child_and_obeys_the_power_button(
    runtime, monkeypatch, forked
):
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))
    monkeypatch.setattr(os, "sync", lambda: None)
    monkeypatch.setattr(init, "raise_file_limit", lambda: None)
    assert init.start()[0].bound is init.download_bounded  # What the carrier uses.
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.bound = init.download_bounded
    assert len(runtime.layers()) == 2 and runtime.downloads == []  # Not in this process: in the child.
    first = runtime.reserved / "state/layers/0.squashfs"
    assert first.read_bytes() == LAYER_A
    # A press while a layer is being fetched: the child is stopped, the disk closed, the power cut.
    shutil.rmtree(runtime.reserved / "state/layers")
    runtime.kernel.loops = 0

    def endless(layer, target, deadline):
        open(target, "xb").write(b"partial")
        threading.Event().wait(60)

    runtime.client.download = endless
    off = []
    runtime.watch, runtime.power_off = Watch(2), lambda: off.append(runtime.stage)
    assert code(runtime.layers) == "power_off_failed"  # Only because this power-off returns.
    assert ("power-button", {"pressed": 1, "stage": "layers"}) in lines and off == ["power_off"]
    assert not first.exists() and ("state", {"readonly": 1}) in lines
    assert_collected(forked)


# --- the stub resolver believes only an answer to its own question (review S3) --------------------


def wire(name):
    return b"".join(bytes([len(label)]) + label.encode() for label in name.split(".")) + b"\x00"


def record(owner, kind, data, klass=1):
    """One resource record; `owner` and a CNAME's `data` are names or ready wire bytes."""
    import struct

    owner = wire(owner) if isinstance(owner, str) else owner
    data = wire(data) if isinstance(data, str) else data
    return owner + struct.pack(">HHIH", kind, klass, 60, len(data)) + data


def dns_reply(records=(), *, ident=b"\x12\x34", name="hub.example.test", kind=1, klass=1, flags=0x8180, count=None):
    import struct

    header = ident + struct.pack(">HHHHH", flags, 1, len(records) if count is None else count, 0, 0)
    return header + wire(name) + struct.pack(">HH", kind, klass) + b"".join(records)


A, B, EVIL = bytes([192, 0, 2, 10]), bytes([192, 0, 2, 11]), bytes([203, 0, 113, 66])
HUB = "hub.example.test"


def answers(reply, **changes):
    options = {"ident": b"\x12\x34", "question": wire(HUB), "kind": 1, "size": 4, **changes}
    return init.dns_answers(reply, options["ident"], options["question"], options["kind"], options["size"])


def test_a_dns_reply_is_used_only_when_it_answers_the_question_that_was_asked():
    """The old source checked the id and the response bit, and took every A record of the answer
    section: for any owner, of any class, from a truncated reply, up to where the bytes broke off."""
    good = dns_reply([record(HUB, 1, A), record(b"\xc0\x0c", 1, B)])
    assert answers(good) == [A, B]
    assert answers(dns_reply([record("HUB.Example.TEST", 1, A)], name="Hub.EXAMPLE.test")) == [A]  # Case.
    # Not an answer to this query: the caller goes on listening.
    assert answers(good, ident=b"\x12\x35") is None
    assert answers(dns_reply([record(HUB, 1, A)], flags=0x0100)) is None  # A query, not a response.
    assert answers(dns_reply([record(HUB, 1, A)], flags=0xA980)) is None  # Another opcode.
    assert answers(dns_reply([record("evil.example.test", 1, EVIL)], name="evil.example.test")) is None
    assert answers(dns_reply([record(HUB, 28, A)], kind=28)) is None  # The AAAA question, asked for A.
    assert answers(dns_reply([record(HUB, 1, A)], klass=3)) is None  # Class CHAOS.
    assert answers(good[:20]) is None  # The question itself is cut.
    two = bytearray(good)
    two[5] = 2
    assert answers(bytes(two)) is None  # Two questions.
    # Ours, and nothing of it is used.
    assert answers(dns_reply([record(HUB, 1, A)], flags=0x8380)) == []  # TC: truncated.
    assert answers(dns_reply([record(HUB, 1, A)], flags=0x8182)) == []  # SERVFAIL with a record.
    assert answers(dns_reply([record(HUB, 1, A)], count=2)) == []  # The second record is missing.
    assert answers(dns_reply([record(HUB, 1, A)])[:-2]) == []  # The address is cut.
    assert answers(dns_reply([record(HUB, 1, A), record(HUB, 1, A + B)])) == []  # An A record of 8 bytes.
    assert answers(dns_reply([record(HUB, 1, A), record(b"\x45abc", 1, B)])) == []  # No such label type.
    # Records that are well-formed and not for us are passed over.
    assert answers(dns_reply([record("other.example.test", 1, EVIL), record(HUB, 1, A)])) == [A]
    assert answers(dns_reply([record(HUB, 1, EVIL, klass=3), record(HUB, 1, A)])) == [A]
    assert answers(dns_reply([record(HUB, 28, b"\x00" * 16), record(HUB, 1, A)])) == [A]
    assert answers(dns_reply([record("other.example.test", 1, EVIL)])) == []


def test_aliases_are_followed_from_the_name_that_was_asked_within_bounds():
    chain = [record(HUB, 5, "edge.cdn.test"), record("edge.cdn.test", 5, "node.cdn.test")]
    assert answers(dns_reply([*chain, record("node.cdn.test", 1, A), record("node.cdn.test", 1, B)])) == [A, B]
    assert answers(dns_reply([record("node.cdn.test", 1, A), *reversed(chain)])) == [A]  # In any order.
    # An address for a name the chain does not end at is not the Hub's: not the first name's, not a stranger's.
    assert answers(dns_reply([*chain, record(HUB, 1, EVIL), record("x.cdn.test", 1, EVIL)])) == []
    # An alias in another class, a loop, two targets and a chain that is too long give nothing.
    assert answers(dns_reply([record(HUB, 5, "edge.cdn.test", klass=3), record("edge.cdn.test", 1, EVIL)])) == []
    loop = [record(HUB, 5, "a.test"), record("a.test", 5, HUB), record(HUB, 1, EVIL), record("a.test", 1, EVIL)]
    assert answers(dns_reply(loop)) == []
    assert answers(dns_reply([record(HUB, 5, "a.test"), record(HUB, 5, "b.test"), record("b.test", 1, EVIL)])) == []
    names = [HUB, *(f"n{index}.test" for index in range(init.DNS_ALIASES + 1))]
    long = [record(names[index], 5, names[index + 1]) for index in range(len(names) - 1)]
    assert answers(dns_reply([*long, record(names[-1], 1, EVIL)])) == []
    assert answers(dns_reply([*long[:-1], record(names[-2], 1, A)])) == [A]  # Exactly the bound.
    # An alias target that does not fill its record, or runs beyond it, is malformed.
    assert answers(dns_reply([record(HUB, 5, wire("a.test") + b"\x00"), record("a.test", 1, EVIL)])) == []
    assert answers(dns_reply([record(HUB, 5, b"\x01a\x04test"), record("a.test", 1, EVIL)])) == []


def test_compression_pointers_must_point_backwards_and_names_are_bounded():
    reply = dns_reply([record(b"\xc0\x0c", 1, A)])
    owner = len(reply) - 16
    assert answers(reply) == [A] and init._dns_name(reply, owner) == (HUB.encode(), owner + 2)
    for target in (owner, owner + 2, len(reply) + 5, 0, 4):  # Itself, forwards, outside, into the header.
        bent = reply[:owner] + bytes([0xC0 | target >> 8, target & 0xFF]) + reply[owner + 2 :]
        assert init._dns_name(bent, owner) is None and answers(bent) == [], target
    # Two pointers that point at each other end at once: each must go further back than the last.
    assert init._dns_name(b"\x00" * 12 + b"\xc0\x0e\xc0\x0c", 14) is None
    assert init._dns_name(b"\x00" * 12 + b"\x3fabc", 12) is None  # A label beyond the message.
    assert init._dns_name(b"\x00" * 12 + (b"\x3f" + b"a" * 63) * 4 + b"\x00", 12) is None  # 257 bytes.
    assert init._dns_name(b"\x00" * 12 + wire("a.b"), 12) == (b"a.b", 17)
    assert init._dns_name(b"\x00" * 12 + b"\x01a", 12) is None  # No end.


def test_a_datagram_that_is_not_the_answer_does_not_end_the_lookup(monkeypatch):
    """The old source read one datagram: anything that arrived first was the answer, or the failure."""
    import socket

    channel = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    channel.bind(("127.0.0.1", 0))
    channel.settimeout(0.1)
    forged = {"left": 0}

    def serve():
        while True:
            try:
                query, sender = channel.recvfrom(4096)
            except TimeoutError:
                continue  # Closing the socket does not wake a blocked recvfrom on Linux.
            except OSError:
                return
            kind = query[-4:-2]
            other = bytes([query[0] ^ 0xFF, query[1]])
            # First: another transaction id, then the right id for another name. Then the answer.
            channel.sendto(other + query[2:] + record(b"\xc0\x0c", 1, EVIL), sender)
            evil = dns_reply([record(b"\xc0\x0c", 1, EVIL)], ident=query[:2], name="evil.example.test")
            channel.sendto(evil, sender)
            for _ in range(forged["left"]):
                channel.sendto(evil, sender)
            found = [record(b"\xc0\x0c", 1, A)] if kind == b"\x00\x01" else []
            channel.sendto(dns_reply(found, ident=query[:2], kind=int.from_bytes(kind, "big")), sender)

    threading.Thread(target=serve, daemon=True).start()
    monkeypatch.setattr(init, "DNS_PORT", channel.getsockname()[1])
    try:
        assert init.dns_lookup(HUB, 443, ["127.0.0.1"], timeout=2) == [(2, ("192.0.2.10", 443))]
        # Not without a bound: a server that sends only other answers is given up.
        forged["left"] = init.DNS_DATAGRAMS
        with pytest.raises(OSError):
            init.dns_lookup(HUB, 443, ["127.0.0.1"], timeout=2)
    finally:
        channel.close()


def test_the_hubs_name_is_looked_up_again_when_calls_keep_getting_no_answer(hub, runtime, tmp_path, monkeypatch):
    """The old source kept the first addresses for the life of the instance."""
    monkeypatch.setattr(init, "tls_context", lambda bound: "context")
    monkeypatch.setattr(precedent, "read_regular", lambda path, private=False, maximum=0: open(path, "rb").read())
    old, new = [(2, ("192.0.2.10", 443))], [(2, ("192.0.2.20", 443))]
    channel, asked = dns_server({"hub.example.test": ["192.0.2.20"]})
    monkeypatch.setattr(init, "DNS_PORT", channel.getsockname()[1])
    try:
        value = init.HubClient(spec())
        value.addresses, value.nameservers = list(old), ["127.0.0.1"]
        # Two calls without an answer, an answer in between: the addresses stay.
        for outcome in (init.UNANSWERED, init.UNANSWERED, init.REFUSED, init.UNANSWERED, init.UNANSWERED):
            value.observe(outcome)
        assert value.connect(1).pinned_addresses == old and asked == []
        # The third in a row: the next call asks the DHCP name servers and connects where they say.
        value.observe(init.UNANSWERED)
        assert value.addresses is None and value.fallback == old and value.unanswered == 0
        connection = value.connect(1)
        assert connection.pinned_addresses == new and connection.host == "hub.example.test"
        assert len(asked) == 2 and value.addresses == new  # Kept by the process that looked it up.
        # In PID 1 the call runs in a child, so PID 1 itself keeps no address: every call asks once.
        value.addresses = None
        value.nameservers = []  # The name service is down: the call uses the addresses it had.
        assert value.connect(1).pinned_addresses == old and value.addresses is None
        value.fallback = None
        with pytest.raises(OSError):
            value.connect(1)
    finally:
        channel.close()
    # Who tells it: a delivery, with or without a child, ...
    told = []
    value = client(hub)
    value.ledger = init.ResultLedger(str(tmp_path / "result.json"))
    value.observe = told.append
    hub.status = [503, 204]
    assert value.deliver(value.seal("ready"), attempts=1) == init.UNANSWERED
    value.isolate = lambda call: call()
    assert value.deliver(value.pending(), attempts=1) == init.ACKNOWLEDGED and told == ["unanswered", "acknowledged"]
    # ... a restart report through its return value, ...
    restart = {"policy": "unless-stopped", "capability": "restart-capability-" + "y" * 24}
    hub.status = [204, 503]
    assert client(hub, restart=restart).report_restart(1, 1, "running") is True
    assert client(hub, restart=restart).report_restart(1, 1, "running") is False
    assert client(hub).report_restart(1, 1, "running") is None
    refused = init.HubClient(spec(restart=restart), connect=lambda timeout: (_ for _ in ()).throw(OSError()))
    assert refused.report_restart(1, 1, "backoff") is False
    # ... and every attempt at a layer.
    runtime.state()
    runtime.identify()
    runtime.grow()
    runtime.patience = runtime.spec["expires_at"]
    download, failures = runtime.client.download, ["layer_download_unavailable"] * 3
    runtime.client.download = lambda *a: precedent.fail(failures.pop()) if failures else download(*a)
    runtime.client.observe = told.append
    runtime.clock = Ticking()
    told.clear()
    assert len(runtime.layers()) == 2 and told == ["unanswered"] * 3 + ["acknowledged"] * 2
    runtime.client.download = lambda *a: precedent.fail("layer_digest_mismatch")
    shutil.rmtree(runtime.reserved / "state/layers")
    told.clear()
    assert code(runtime.layers) == "layer_digest_mismatch" and told == []  # The Hub answered.
