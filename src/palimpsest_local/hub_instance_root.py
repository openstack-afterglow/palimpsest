"""PID 1 of the generic Hub `oci-root` carrier. Locally exercised in QEMU TCG, not KVM or Nova.

A Hub instance created with `runtime_mode="oci-root"` boots a credential-free carrier image. This
initramfs program reads the instance's own Nova metadata, downloads each published SquashFS layer
from the Hub with the single-use bootstrap capability, verifies size and SHA-256, composes
OverlayFS with the upper on the boot volume and makes that overlay the actual root. It then hands
over to `hub_instance_supervisor`, which stays PID 1.

Differences from `nova_ceph_boot` (the reviewed precedent whose mount, root-switch and file
verification helpers are reused unchanged): no per-run seed, no credentials in the image, no CephFS,
no time bound on the workload, and a retained state partition so that a reboot returns to the same
upper. There is never a fallback to the `oci-chroot` runner: a failure is reported and held.

Unit tests exercise pure functions and injected syscalls. The local TCG harness exercises DHCP,
SquashFS, OverlayFS, MS_MOVE and partition growth with the pinned kernel, not Nova hardware/config.

All imports are stdlib; the file runs from `/bootstrap` next to its two sibling modules.
"""

from __future__ import annotations

import errno
import hashlib
import http.client
import importlib
import json
import os
import re
import shutil
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

try:  # Package import in tests and tools; flat files in the carrier's /bootstrap.
    from . import nova_ceph_boot as precedent
except ImportError:  # Flat files in the carrier; covered by the carrier staging test.
    # `python3 -I` does not put the script's directory on sys.path, so the siblings are named here.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import nova_ceph_boot as precedent

BOOTSTRAP_SCHEMA = "palimpsest.instance.oci-root.bootstrap.v1"
CARRIER_CONTRACT = "palimpsest.instance.oci-root.carrier.v1"
# The one directory of the composed root that belongs to the carrier. The Hub admits only images
# whose layers were converted under the policy that refuses this tree; `assemble` checks again.
RESERVED_NAME = ".palimpsest"
RESERVED_ROOT = "/" + RESERVED_NAME
STATE_LABEL = "PAL-STATE"
STATE = RESERVED_ROOT + "/state"
# Read-only bind of the initramfs, so that the carrier's static tools and Python library stay
# reachable under the reserved directory after the root switch.
CARRIER_VIEW = RESERVED_ROOT + "/carrier"
# Output of the image's command: `workload.log` and one rotated `workload.log.1`, 16 MiB each.
WORKLOAD_LOG = STATE + "/log/workload.log"
NEWROOT = "/newroot"
METADATA_HOST = "169.254.169.254"
CA_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
NET_SYSFS = "/sys/class/net"
DEV = "/dev"
# devtmpfs holds device nodes only. Programs and images expect these names too: nginx's official
# image logs to /dev/stdout and /dev/stderr, shells use /dev/fd for process substitution.
DEV_LINKS = (
    ("fd", "/proc/self/fd"),
    ("stdin", "/proc/self/fd/0"),
    ("stdout", "/proc/self/fd/1"),
    ("stderr", "/proc/self/fd/2"),
)
RUN = "/run"
DHCP_SCRIPT = RUN + "/udhcpc-script"
DHCP_RESOLV = RUN + "/resolv.conf"
RUN_MAX_BYTES = 16 * 1024**2
RUN_MAX_ENTRIES = 4096
RUN_MAX_DEPTH = 64
RUN_ACL = "system.posix_acl_access"
# The initramfs' own resolver file: the C library reads it when the Hub's host name is resolved.
RESOLVER = "/etc/resolv.conf"
MAX_USER_DATA = 65536
MAX_LAYERS = 128
MAX_OUTPUT = 8192
MAX_RESULT_BODY = 70000
CAPACITY_MARGIN = 256 * 1024**2
STATE_WAIT = 30.0
# Transient failures of the network around a booting guest (no DHCP answer yet, the metadata
# proxy answering 503) are retried with a doubling delay instead of being held forever.
RETRY_FIRST = 1.0
RETRY_CAP = 15.0
# A first boot is worth waiting for only while its bootstrap capability is valid. Until the user
# data has been read that expiry is unknown, so this fixed bound applies. A reboot has no expiry.
UNKNOWN_EXPIRY_WAIT = 600.0
METADATA_TRANSIENT = frozenset({"metadata_status", "metadata_unavailable"})
BLKPG, BLKPG_RESIZE_PARTITION = 0x1269, 3  # linux/blkpg.h
DHCP_TRANSIENT = frozenset({"command_failed", "command_timeout"})
# The Hub's name not resolving and the Hub not answering a layer request are the same kind of
# failure: a first boot retries them until the bootstrap capability expires. What the Hub or the
# bytes themselves refuse (a 4xx, a wrong size or digest) is `layer_download_failed` or
# `layer_digest_mismatch` and is never retried.
ORIGIN_TRANSIENT = frozenset({"origin_unresolved"})
LAYER_TRANSIENT = frozenset({"layer_download_unavailable"})
# The Hub's certificate did not verify (untrusted issuer, another name, expired). Asking again
# does not change that, and whoever answered is not known to be the Hub: final, never retried.
HUB_CERTIFICATE = "hub_certificate_invalid"
# What one layer download can end with, by position in the exit status of `download_bounded`'s child.
LAYER_CODES = ("layer_download_unavailable", "layer_download_failed", "layer_digest_mismatch", HUB_CERTIFICATE)
# The whole download, whatever the Hub sends and however slowly, did not end by its deadline.
LAYER_DEADLINE = "layer_download_deadline"
DNS_PORT = 53
DNS_ALIASES = 8  # CNAME records followed from the name that was asked.
DNS_DATAGRAMS = 8  # Datagrams read for one query before it counts as unanswered.
# Hub calls in a row without an answer after which the cached addresses of the Hub are given up
# and its name is asked of the DHCP name servers again.
RESOLVE_AFTER = 3
MODULES = ("virtio_pci", "virtio_blk", "virtio_scsi", "sd_mod", "ext4", "loop", "squashfs", "overlay", "virtio_net")
KEY_TYPES = (
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
)
_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}\Z")
_CAPABILITY = re.compile(r"[A-Za-z0-9_-]{32,128}\Z")
_HOSTNAME = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\Z")
SPEC_REQUIRED = frozenset(
    {
        "instance_id",
        "origin",
        "capability",
        "expires_at",
        "layers",
        "mode",
        "runtime_mode",
        "runtime",
        "writable_bytes",
        "command",
        "readiness_argv",
        "ca_certificates",
        "name",
    }
)
SPEC_OPTIONAL = frozenset({"restart", "stop_signal"})
# Retained for a reboot: everything except the spent single-use capability and its expiry.
RETAINED_KEYS = (SPEC_REQUIRED | SPEC_OPTIONAL) - {"capability", "expires_at"}

fail = precedent.fail
BootError = precedent.BootError


def console(event: str, **fields) -> None:
    """One bounded line per event. Values are fixed codes or validated identifiers, never secrets."""
    text = "palimpsest-init: " + event
    for key, value in fields.items():
        text += f" {key}={str(value)[:256]}"
    try:
        with open("/dev/console", "w", encoding="utf-8", errors="replace") as stream:
            stream.write(text.replace("\n", " ") + "\n")
    except OSError:
        print(text, file=sys.stderr, flush=True)


def retrying(call, *, clock, until, transient, announce=lambda attempt, code: None, wait=None):
    """Repeat `call` while it fails with one of the `transient` codes; any other failure is raised.

    `until()` is the time after which the last failure is raised, or None to keep trying. It is
    asked again after every failure because the bound can become known while waiting. `announce`
    is called for attempts 1, 2, 4, 8, ... so that a long wait leaves a bounded trace. `wait`
    replaces the clock's sleep between attempts: PID 1 passes one that also reads the power button.
    """
    delay, attempt = RETRY_FIRST, 0
    while True:
        try:
            return call()
        except BootError as error:
            limit = until()
            if error.code not in transient or (limit is not None and clock.time() + delay >= limit):
                raise
            attempt += 1
            if attempt & (attempt - 1) == 0:
                announce(attempt, error.code)
        (wait if wait is not None else clock.sleep)(delay)
        delay = min(delay * 2, RETRY_CAP)


def _argv(value, code: str, *, required: bool) -> list[str]:
    if (
        not isinstance(value, list)
        or len(value) > 128
        or any(not isinstance(item, str) or "\x00" in item or len(item.encode()) > 4096 for item in value)
        or sum(len(item.encode()) for item in value) > 16384
        or (required and not value)
        or (value and not value[0])
    ):
        fail(code)
    return value


def validate_origin(origin) -> tuple[str, int]:
    """The Hub's canonical HTTPS origin: host and port only."""
    precedent._text(origin, "origin", 512)
    try:
        parsed = urlsplit(origin)
        port = parsed.port or 443
    except ValueError:
        fail("origin")
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or "@" in parsed.netloc
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or origin != origin.strip()
        or origin.endswith("/")
    ):
        fail("origin")
    return parsed.hostname, port


def validate_spec(spec, *, retained: bool = False) -> dict:
    """The guest input of one instance. `retained` is the copy kept for a reboot (no capability)."""
    required = SPEC_REQUIRED - ({"capability", "expires_at"} if retained else set())
    if not isinstance(spec, dict) or not required <= spec.keys() or set(spec) - required - SPEC_OPTIONAL:
        # `gpu`, `cluster` and `session_report` are refused by the Hub for this mode; a carrier that
        # received them must not silently ignore them.
        fail("spec_fields")
    precedent._uuid(spec["instance_id"])
    validate_origin(spec["origin"])
    if spec["mode"] != "oci-chroot" or spec["runtime_mode"] != "oci-root":
        fail("spec_mode")
    if not isinstance(spec["name"], str) or not _NAME.fullmatch(spec["name"]):
        fail("spec_name")
    layers = spec["layers"]
    if not isinstance(layers, list) or not 1 <= len(layers) <= MAX_LAYERS:
        fail("layers")
    for layer in layers:
        if not isinstance(layer, dict) or set(layer) != {"digest", "size_bytes"}:
            fail("layer_fields")
        precedent._digest(layer["digest"])
        if type(layer["size_bytes"]) is not int or not 0 < layer["size_bytes"] < 2**63:
            fail("layer_size")
    writable = spec["writable_bytes"]
    if type(writable) is not int or not 1024**3 <= writable <= 4096 * 1024**3:
        fail("invalid_writable_capacity")
    _argv(spec["command"], "spec_command", required=True)
    _argv(spec["readiness_argv"], "spec_readiness", required=False)
    runtime = spec["runtime"]
    if not isinstance(runtime, dict) or set(runtime) != {"entrypoint", "cmd", "env", "working_dir", "user"}:
        fail("runtime_fields")
    # The Hub already resolved entrypoint/cmd into `command`; only env, cwd and user are used here.
    precedent.runtime_vector(runtime, spec["command"])
    certificates = spec["ca_certificates"]
    if (
        not isinstance(certificates, list)
        or len(certificates) > 4
        or any(
            not isinstance(item, str) or len(item) > 65536 or "-----BEGIN CERTIFICATE-----" not in item
            for item in certificates
        )
    ):
        fail("ca_certificates")
    if "stop_signal" in spec and (type(spec["stop_signal"]) is not int or not 1 <= spec["stop_signal"] <= 64):
        fail("spec_stop_signal")
    restart = spec.get("restart")
    if restart is not None and (
        not isinstance(restart, dict)
        or set(restart) != {"policy", "capability"}
        or restart["policy"] != "unless-stopped"
        or not isinstance(restart["capability"], str)
        or not _CAPABILITY.fullmatch(restart["capability"])
    ):
        fail("spec_restart")
    if not retained:
        if not isinstance(spec["capability"], str) or not _CAPABILITY.fullmatch(spec["capability"]):
            fail("spec_capability")
        if type(spec["expires_at"]) is not int or spec["expires_at"] <= 0:
            fail("spec_expiry")
    return spec


def validate_bootstrap(document, *, now=None) -> dict:
    """Nova user data as rendered by the Hub's `instance_oci_root.render_user_data`.

    `now` is a time or a callable returning one: the expiry is compared when the document is
    validated, which can be long after a retried metadata request was first sent.
    """
    if not isinstance(document, dict) or set(document) != {"schema", "contract", "reserved_root", "spec"}:
        fail("bootstrap_fields")
    if document["schema"] != BOOTSTRAP_SCHEMA or document["contract"] != CARRIER_CONTRACT:
        fail("bootstrap_contract")
    if document["reserved_root"] != "/" + RESERVED_NAME:
        fail("bootstrap_reserved_root")
    spec = validate_spec(document["spec"])
    if spec["expires_at"] <= (time.time() if now is None else now() if callable(now) else now):
        fail("bootstrap_expired")
    return spec


def retained_spec(spec: dict) -> dict:
    return {key: spec[key] for key in sorted(RETAINED_KEYS) if key in spec}


# --- Nova metadata --------------------------------------------------------------------------------


def metadata_fetch(path: str, maximum: int = MAX_USER_DATA) -> bytes:
    """One request. `metadata_status` and `metadata_unavailable` are transient: see `retrying`."""
    connection = http.client.HTTPConnection(METADATA_HOST, timeout=5)
    try:
        connection.request("GET", path, headers={"Connection": "close"})
        response = connection.getresponse()
        if response.status != 200:
            fail("metadata_status")
        content = response.read(maximum + 1)
        if len(content) > maximum:
            fail("metadata_size")
        return content
    except (OSError, http.client.HTTPException):
        fail("metadata_unavailable")
    finally:
        connection.close()


def authorized_keys(public_keys) -> list[str]:
    """Nova key pair public keys as bare `type base64` lines: no options, no comments."""
    import base64

    if public_keys is None:
        return []
    if not isinstance(public_keys, dict) or len(public_keys) > 16:
        fail("ssh_public_keys")
    lines = []
    for value in public_keys.values():
        if not isinstance(value, str) or len(value) > 8192 or any(c in value for c in "\x00\r"):
            fail("ssh_public_key")
        parts = value.strip().split()
        if len(parts) < 2 or parts[0] not in KEY_TYPES or "\n" in value.strip():
            fail("ssh_public_key")
        try:
            blob = base64.b64decode(parts[1], validate=True)
        except ValueError:
            fail("ssh_public_key")
        declared = len(parts[0]).to_bytes(4, "big") + parts[0].encode()
        if not blob.startswith(declared) or len(blob) <= len(declared):
            fail("ssh_public_key")
        line = parts[0] + " " + parts[1]
        if line not in lines:
            lines.append(line)
    return lines


def key_fingerprint(line: str) -> str:
    """OpenSSH's `SHA256:` fingerprint of a `type base64` public key line."""
    import base64

    blob = base64.b64decode(line.split()[1], validate=True)
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def read_metadata(fetch=metadata_fetch, *, now=None, known=lambda spec: None) -> dict:
    """This instance's spec, SSH keys and hostname. The metadata UUID must be the spec's instance.

    `known` is told the validated spec before the second request, so that a caller that retries
    can bound the rest of its wait by the spec's expiry.
    """
    spec = validate_bootstrap(precedent.strict_json(fetch("/openstack/latest/user_data")), now=now)
    known(spec)
    meta = precedent.strict_json(fetch("/openstack/latest/meta_data.json"))
    if (meta.get("meta") or {}).get("palimpsest_instance_id") != spec["instance_id"]:
        # Nova's own server UUID is not the Hub instance id; the Hub's marker in server metadata is.
        fail("metadata_identity")
    hostname = str(meta.get("hostname") or meta.get("name") or "").split(".")[0].lower()
    if not _HOSTNAME.fullmatch(hostname):
        hostname = "palimpsest-" + spec["instance_id"][:8]
    return {"spec": spec, "authorized_keys": authorized_keys(meta.get("public_keys")), "hostname": hostname}


# --- Hub client -----------------------------------------------------------------------------------


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to addresses resolved once, verified against the Hub's host name.

    After the root switch the resolver libraries and `/etc` belong to the image, which may have
    none. The name is therefore resolved in the initramfs and only the addresses are used later.
    """

    def __init__(self, host, port, addresses, *, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self.pinned_addresses = addresses
        self.pinned_context = context

    def connect(self):
        failure = OSError("no pinned address")
        for family, address in self.pinned_addresses:
            raw = socket.socket(family, socket.SOCK_STREAM)
            try:
                raw.settimeout(self.timeout)
                raw.connect(address)
            except OSError as error:
                raw.close()
                failure = error
                continue
            self.sock = self.pinned_context.wrap_socket(raw, server_hostname=self.host)
            return
        raise failure


def resolve_origin(host: str, port: int, resolver=socket.getaddrinfo) -> list[tuple]:
    try:
        found = resolver(host, port, type=socket.SOCK_STREAM)
    except OSError:
        fail("origin_unresolved")
    addresses = list(dict.fromkeys((item[0], item[4]) for item in found))[:8]
    if not addresses:
        fail("origin_unresolved")
    return addresses


def name_servers(resolv: bytes) -> list[str]:
    """The `nameserver` addresses of a resolver file, as DHCP gave them."""
    found = []
    for line in resolv.decode("ascii", errors="replace").splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver" and _literal(parts[1]) is not None:
            found.append(parts[1])
    return found[:3]


def _literal(host: str):
    for family in (socket.AF_INET, socket.AF_INET6):
        try:
            socket.inet_pton(family, host)
            return family
        except (OSError, ValueError):
            pass
    return None


def _dns_name(message: bytes, offset: int) -> tuple[bytes, int] | None:
    """The domain name at `offset`: lower-case labels joined by dots, and the offset after it.

    None when it is malformed: a label beyond the message, a label type other than plain or
    pointer, more than 255 bytes, or a compression pointer that does not point strictly before
    the piece that holds it (so a chain of pointers always ends).
    """
    labels, after, floor, length = [], None, offset, 0
    while offset < len(message):
        size = message[offset]
        if size & 0xC0 == 0xC0:
            if offset + 1 >= len(message):
                return None
            target = (size & 0x3F) << 8 | message[offset + 1]
            after = offset + 2 if after is None else after
            if not 12 <= target < floor:
                return None
            offset = floor = target
        elif size & 0xC0:
            return None
        elif size == 0:
            return b".".join(labels), offset + 1 if after is None else after
        else:
            length += size + 1
            if offset + 1 + size > len(message) or length > 254:
                return None
            labels.append(message[offset + 1 : offset + 1 + size].lower())
            offset += 1 + size
    return None


def dns_answers(reply: bytes, ident: bytes, question: bytes, kind: int, size: int) -> list[bytes] | None:
    """The addresses a DNS reply gives for our one question; nothing else is believed.

    `question` is the name as it was sent (wire format), `kind` and `size` the record type and
    its address length. None: this datagram does not answer that query (another transaction
    id, not a response, another opcode, not exactly our name, type and class IN as its one
    question); the caller goes on listening. Otherwise the reply is ours and is used as a whole
    or not at all: a truncated reply (TC), an error code, and anything malformed in the answer
    section (a name, a length beyond the datagram, an address of the wrong size, two targets
    for one alias, an alias loop or more than `DNS_ALIASES` hops) give no address.

    Of the answer records only class IN counts. CNAME records are followed from the name that
    was asked, and an address is taken only from a record owned by the name that chain ends at.
    """
    if len(reply) < 12 or reply[:2] != ident:
        return None
    flags, questions, answers = struct.unpack(">HHH", reply[2:8])
    asked, wanted = _dns_name(reply, 12), _dns_name(question, 0)
    if not flags & 0x8000 or flags & 0x7800 or questions != 1 or asked is None or wanted is None:
        return None
    if asked[0] != wanted[0] or reply[asked[1] : asked[1] + 4] != struct.pack(">HH", kind, 1):
        return None
    if flags & 0x020F:  # TC: there is no TCP fallback here, and half an answer is not one. Or RCODE.
        return []
    offset, aliases, addresses = asked[1] + 4, {}, []
    for _ in range(answers):
        owner = _dns_name(reply, offset)
        if owner is None or owner[1] + 10 > len(reply):
            return []
        record, klass, _, length = struct.unpack(">HHIH", reply[owner[1] : owner[1] + 10])
        data = owner[1] + 10
        offset = data + length
        if offset > len(reply):
            return []
        if klass != 1:
            continue
        if record == 5:
            target = _dns_name(reply[:offset], data)
            if target is None or target[1] != offset or aliases.setdefault(owner[0], target[0]) != target[0]:
                return []
        elif record == kind:
            if length != size:
                return []
            addresses.append((owner[0], reply[data:offset]))
    name, hops = wanted[0], 0
    while name in aliases:
        name, hops = aliases[name], hops + 1
        if hops > DNS_ALIASES:
            return []
    return [raw for owner, raw in addresses if owner == name]


def dns_lookup(host: str, port: int, servers: list[str], *, timeout: float = 3.0) -> list[tuple]:
    """Addresses of `host` asked of the DHCP name servers directly: A and AAAA over UDP.

    For a resolution that has to happen after the root switch. There the C library would read
    the image's `/etc/nsswitch.conf` and `/etc/resolv.conf` and could load the image's resolver
    libraries into this process; the image may also have none. This asks the servers DHCP named
    and nothing of the image. It is a stub: no search list, no TCP for truncated replies, no
    `/etc/hosts`. Raises OSError when there is no address; callers treat that as no answer.

    Each query waits `timeout` in total for its answer and reads at most `DNS_DATAGRAMS`
    datagrams: one that does not answer this query (see `dns_answers`) is skipped, not taken
    for the answer. The addresses are only where to connect; who answers there is decided by
    the TLS verification of the Hub's name.
    """
    family = _literal(host)
    if family is not None:
        return [(family, (host, port))]
    try:
        labels = host.rstrip(".").encode("ascii").split(b".")
    except UnicodeError:
        raise OSError("host name") from None
    if any(not 0 < len(label) < 64 for label in labels):
        raise OSError("host name")
    question = b"".join(bytes([len(label)]) + label for label in labels) + b"\x00"
    found = []
    for server in servers:
        server_family = _literal(server)
        if server_family is None:
            continue
        for kind, family, size in ((1, socket.AF_INET, 4), (28, socket.AF_INET6, 16)):
            ident = os.urandom(2)
            query = ident + b"\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00" + question + struct.pack(">HH", kind, 1)
            try:
                with socket.socket(server_family, socket.SOCK_DGRAM) as channel:
                    channel.connect((server, DNS_PORT))  # Only this server's replies are received.
                    channel.send(query)
                    until, answers = time.monotonic() + timeout, None
                    for _ in range(DNS_DATAGRAMS):
                        channel.settimeout(max(0.001, until - time.monotonic()))
                        answers = dns_answers(channel.recv(4096), ident, question, kind, size)
                        if answers is not None or time.monotonic() >= until:
                            break
            except OSError:
                continue
            for raw in answers or ():
                found.append((family, (socket.inet_ntop(family, raw), port)))
        if found:
            break
    if not found:
        raise OSError("origin unresolved")
    return list(dict.fromkeys(found))[:8]


def tls_context(spec: dict, bundle: str = CA_BUNDLE) -> ssl.SSLContext:
    """The carrier's public CA bundle plus the operator's instance CAs. Verification is never off."""
    context = ssl.create_default_context(cafile=bundle)
    for certificate in spec["ca_certificates"]:
        context.load_verify_locations(cadata=certificate)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    return context


# Outcomes of sending the first result. Also the exit statuses of the supervisor's sending child.
ACKNOWLEDGED, UNANSWERED, REFUSED = "acknowledged", "unanswered", "refused"


class HubClient:
    """The three guest calls of the instance-bootstrap API. `connect` is injected in tests.

    Creating a client does not need the Hub's name to resolve. `resolve()` asks the C library
    in the initramfs and raises `origin_unresolved`, which the boot retries or tolerates (see
    `Runtime.identify`). A client that is still unresolved when it connects asks the DHCP name
    servers itself (`dns_lookup`), every time until one call succeeds in the process that keeps
    the client; that is how a reboot whose name service was down for a moment still reports.

    Addresses do not stay right for ever: a Hub can move. `observe` is told the outcome of every
    call by the process that keeps the client (calls themselves run in children that cannot
    tell it more). After `RESOLVE_AFTER` unanswered calls in a row the cached addresses are
    given up, and every later call asks the DHCP name servers first: one lookup per call,
    within that call's deadline. If the lookup gives nothing the call uses the addresses it
    had. The TLS verification of the Hub's name is the same for every address.
    """

    def __init__(self, spec: dict, *, connect=None, clock=time, resolver=socket.getaddrinfo):
        self.spec = spec
        self.clock = clock
        self.reported = False
        self.ledger = None
        # The Hub acknowledged the result but the ledger could not be rewritten (see `deliver`).
        self.unsettled = False
        # `hub_instance_supervisor.call_bounded` in PID 1: runs a network call in a child with a
        # total deadline and returns its outcome. None: the call runs in this process.
        self.isolate = None
        host, port = validate_origin(spec["origin"])
        self.host, self.port, self.resolver = host, port, resolver
        self.addresses: list[tuple] | None = None
        self.nameservers: list[str] = []  # From DHCP; set by the boot sequence.
        self.unanswered = 0  # Calls in a row without an answer, as `observe` was told.
        self.fallback: list[tuple] | None = None  # The addresses that were given up.
        if connect is None:
            context = tls_context(spec)

            def connect(timeout):
                addresses = self.addresses
                if addresses is None:
                    try:
                        addresses = self.addresses = dns_lookup(host, port, self.nameservers)
                    except OSError:
                        if not self.fallback:
                            raise
                        addresses = self.fallback  # For this call; the next one asks again.
                return PinnedHTTPSConnection(host, port, addresses, timeout=timeout, context=context)

        else:
            self.addresses = []  # An injected connection needs no name.
        self.connect = connect
        self.base = "/v1/instance-bootstrap/" + spec["instance_id"]

    def resolve(self) -> None:
        """Resolve the Hub's name with the C library. Only before the root switch."""
        if self.addresses is None:
            self.addresses = resolve_origin(self.host, self.port, self.resolver)

    def observe(self, outcome: str) -> None:
        """The outcome of one Hub call, told by the process that keeps this client."""
        if outcome != UNANSWERED:
            self.unanswered = 0
            return
        self.unanswered += 1
        if self.unanswered >= RESOLVE_AFTER and self.addresses:
            self.fallback, self.addresses, self.unanswered = self.addresses, None, 0

    def download(self, layer: dict, target: str, deadline: float) -> None:
        """Stream one layer to an exclusively created file; keep it only when size and digest match.

        One attempt. `layer_download_unavailable` is a Hub that could not be reached or did not
        answer properly (no connection, a timeout, a transfer that ended early, 5xx, 408, 425,
        429) and is
        worth another attempt. Everything else is final: a certificate that does not verify
        (`hub_certificate_invalid`), another status, a declared or received size other than the
        layer's, the deadline, a local write error, a wrong digest.

        `deadline` is a wall-clock time (the capability's expiry). The body is read one socket
        read at a time, so a Hub that trickles bytes is noticed at the deadline, which is also
        kept on the monotonic clock. Connecting and the response header are bounded per socket
        operation only: the total bound of PID 1 is `download_bounded`.
        """
        limit = time.monotonic() + (deadline - self.clock.time())
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        kept = False
        connection = None
        try:
            connection = self.connect(30)
            connection.request(
                "GET",
                self.base + "/layers/" + layer["digest"],
                headers={"Authorization": "Bearer " + self.spec["capability"], "Connection": "close"},
            )
            response = connection.getresponse()
            if response.status >= 500 or response.status in (408, 425, 429):
                fail("layer_download_unavailable")
            declared = response.getheader("Content-Length")
            if response.status != 200 or (declared is not None and declared != str(layer["size_bytes"])):
                fail("layer_download_failed")
            digest = hashlib.sha256()
            count = 0
            while True:
                # At most one read of the socket: `read` would wait until the whole megabyte came.
                chunk = response.read1(1024 * 1024)
                if not chunk:
                    break
                count += len(chunk)
                if count > layer["size_bytes"] or self.clock.time() >= deadline or time.monotonic() >= limit:
                    fail("layer_download_failed")
                digest.update(chunk)
                try:
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(fd, view) :]
                except OSError:
                    fail("layer_download_failed")  # The state partition, not the Hub.
            if count < layer["size_bytes"]:
                fail("layer_download_unavailable")  # The transfer ended early; the size was right.
            if "sha256:" + digest.hexdigest() != layer["digest"]:
                fail("layer_digest_mismatch")
            try:
                os.fsync(fd)
            except OSError:
                fail("layer_download_failed")
            kept = True
        except ssl.SSLCertVerificationError:
            fail(HUB_CERTIFICATE)
        except (OSError, http.client.HTTPException):
            fail("layer_download_unavailable")
        finally:
            if connection is not None:
                connection.close()
            os.close(fd)
            if not kept:
                os.unlink(target)

    def _put(self, path: str, body: bytes, token: str) -> int:
        connection = self.connect(15)
        try:
            connection.request(
                "PUT",
                self.base + path,
                body=body,
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/json",
                    "Connection": "close",
                },
            )
            response = connection.getresponse()
            response.read(1024)
            return response.status
        finally:
            connection.close()

    def result_body(self, status: str, code, exit_code, stdout: str, stderr: str) -> bytes:
        token = self.spec["capability"]
        data = {
            "instance_id": self.spec["instance_id"],
            "status": status,
            "exit_code": exit_code,
            "stdout": stdout[:MAX_OUTPUT].replace(token, "[redacted bootstrap capability]")[:MAX_OUTPUT],
            "stderr": stderr[:MAX_OUTPUT].replace(token, "[redacted bootstrap capability]")[:MAX_OUTPUT],
            "error_code": code,
        }

        def serialize():
            return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()

        body = serialize()
        if len(body) > MAX_RESULT_BODY:
            # JSON escapes can expand a capture beyond the Hub's byte bound: trim only that channel.
            channel = max(("stdout", "stderr"), key=lambda name: len(json.dumps(data[name]).encode()))
            output = data[channel]
            low, high = 0, len(output)
            while low < high:
                middle = (low + high + 1) // 2
                data[channel] = output[:middle]
                if len(serialize()) <= MAX_RESULT_BODY:
                    low = middle
                else:
                    high = middle - 1
            data[channel] = output[:low]
            body = serialize()
        return body

    def seal(self, status: str, code=None, *, exit_code=None, stdout: str = "", stderr: str = "") -> bytes:
        """Decide the one first result and record it as pending. Returns the exact body to send.

        The record is durable before the first byte is sent, so that a lost reply or a power loss
        leaves a pending result that the next boot replays instead of an instance that never
        reports. A different second result is refused. Without a ledger (state not mounted yet)
        only an error can be reported.
        """
        self.reported = True
        body = self.result_body(status, code, exit_code, stdout, stderr)
        if self.ledger is not None:
            try:
                self.ledger.pending(status, body)
            except OSError:
                if status != "error":
                    raise
        elif status != "error":
            fail("result_state_unavailable")
        return body

    def send(self, body: bytes, attempts: int = 1) -> str:
        """Network only: PUT the identical body. Returns `ACKNOWLEDGED`, `REFUSED` or `UNANSWERED`.

        204 is the only acknowledgement. `REFUSED` is an answer that will not change by asking
        again (the Hub does not know this capability, or holds a different result); `UNANSWERED`
        is everything else: no connection, no reply, a server error.

        Nothing on the state partition is touched, so the supervisor can run this in a child
        process and kill it at a deadline. Execution is never retried, only these bytes.
        """
        outcome = UNANSWERED
        for attempt in range(attempts):
            try:
                status = self._put("/result", body, self.spec["capability"])
                if status == 204:
                    return ACKNOWLEDGED
                outcome = REFUSED if 400 <= status < 500 and status not in (408, 425, 429) else UNANSWERED
            except (OSError, http.client.HTTPException):
                outcome = UNANSWERED
            if attempt + 1 == attempts or self.clock.time() + 2 >= self.spec["expires_at"]:
                break
            self.clock.sleep(1)
        return outcome

    def settle(self) -> None:
        """The Hub acknowledged the pending result."""
        if self.ledger is not None:
            self.ledger.acknowledge()

    def pending(self) -> bytes | None:
        """The body that is still to be acknowledged, as recorded; None when there is none."""
        record = self.ledger.load() if self.ledger is not None else None
        return record["body"].encode() if record is not None and record["state"] == "pending" else None

    def report(self, status: str, code=None, *, exit_code=None, stdout: str = "", stderr: str = "") -> bool:
        """Seal and deliver: up to three attempts, in PID 1 within one total deadline (`isolate`).

        Used where nothing else needs PID 1 (a failed boot that then holds). The supervisor's
        loop uses `seal`, `send` and `settle` separately so that a silent Hub cannot stop it.
        """
        sealed = self.seal(status, code, exit_code=exit_code, stdout=stdout, stderr=stderr)
        return self.deliver(sealed) == ACKNOWLEDGED

    def replay(self) -> str:
        """Send the pending result again, byte for byte: one attempt, the outcome of `send`.

        The expiry of the capability is not looked at here. The Hub acknowledges an identical
        replay of a result it already stored even after the expiry, and refuses everything else.
        """
        self.reported = True
        record = self.ledger.load() if self.ledger is not None else None
        if record is None:
            return UNANSWERED
        if record["state"] == "acknowledged":
            return ACKNOWLEDGED
        return self.deliver(record["body"].encode(), attempts=1)

    def deliver(self, body: bytes, attempts: int = 3) -> str:
        """Send, and record an acknowledgement. The outcome is the Hub's answer in every case.

        `settle` rewrites `result.json`; on a full or read-only state partition that raises
        OSError. The Hub has the result all the same, so the answer is returned and `unsettled`
        tells the caller that only the local record is missing: the supervisor writes it later.
        """
        if self.isolate is None:
            outcome = self.send(body, attempts)
        else:
            # Only the network part leaves this process; the ledger is written here, by PID 1.
            outcome = self.isolate(lambda: self.send(body, attempts))
        self.observe(outcome)
        if outcome == ACKNOWLEDGED:
            try:
                self.settle()
            except OSError:
                self.unsettled = True
        return outcome

    def report_restart(self, restarts: int, last_exit_code: int, state: str) -> bool | None:
        """Observation only: restarting never depends on the Hub being reachable. Network only.

        Never raises. False: nothing answered (the caller tells `observe`); None: nothing to send.
        """
        restart = self.spec.get("restart")
        if restart is None:
            return None
        body = json.dumps(
            {
                "instance_id": self.spec["instance_id"],
                "restarts": restarts,
                "last_exit_code": last_exit_code,
                "state": state,
            },
            separators=(",", ":"),
        ).encode()
        try:
            return self._put("/restart-status", body, restart["capability"]) < 500
        except (OSError, http.client.HTTPException):
            return False


def download_bounded(call, *, seconds: float, target: str, pressed=None, reap: float = 10.0) -> bool:
    """One layer download in a child of PID 1 with a total deadline. True: the power button.

    `HubClient.download` bounds single socket operations and looks at its deadline between
    reads of the body. A Hub that accepts the connection and trickles the TLS handshake or the
    response header could still keep PID 1 in one call far beyond the expiry, and PID 1 could
    not read the power button meanwhile. So `call` (one download attempt, which writes
    `target`) runs in a forked child. This process waits for it, asks `pressed(seconds)`
    between looks, and kills the child `seconds` from now on the monotonic clock.

    Returns False when the child kept the layer; the caller verifies the file itself. Raises
    the child's own failure code, `LAYER_DEADLINE` at the deadline (final), and
    `layer_download_unavailable` when no child could be forked. When `pressed` says so the
    child is killed and collected, `target` is removed and True is returned. Without `pressed`
    the waits only sleep.

    `target` must not exist, as for `download`: what is removed after a failure is then only
    what this attempt wrote, never a layer that was kept before.
    """
    if os.path.lexists(target):
        raise FileExistsError(target)
    try:
        pid = os.fork()
    except OSError:
        fail("layer_download_unavailable")
    if pid == 0:
        status = 1
        try:
            for name in ("SIGTERM", "SIGINT", "SIGPWR"):
                if hasattr(signal, name):
                    signal.signal(getattr(signal, name), signal.SIG_DFL)
            call()
            status = 0
        except BootError as error:
            status = 10 + LAYER_CODES.index(error.code) if error.code in LAYER_CODES else 1
        except BaseException:
            status = 1
        os._exit(status)
    until, stopped, status = time.monotonic() + seconds, None, 1 << 8
    while True:
        try:
            done, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            done, status = pid, 1 << 8
        if done == pid:
            break
        if stopped is not None:
            if time.monotonic() >= until:
                break  # Not collected in time; whoever reaps next takes it.
            time.sleep(0.02)
            continue
        if time.monotonic() >= until:
            stopped = LAYER_DEADLINE
        elif pressed is None:
            time.sleep(0.05)
        elif pressed(0.05):
            stopped = "power"
        if stopped is not None:
            until = time.monotonic() + reap
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
    if stopped is None and code == 0:
        return False
    try:
        os.unlink(target)  # A killed child leaves what it had written so far.
    except OSError:
        pass
    if stopped == "power":
        return True
    if stopped is not None:
        fail(stopped)
    fail(LAYER_CODES[code - 10] if 10 <= code < 10 + len(LAYER_CODES) else "layer_download_failed")


# --- Root assembly --------------------------------------------------------------------------------


def write_private(path: str, data: bytes, mode: int = 0o600) -> None:
    temporary = path + ".tmp"
    # This name can come from the image or a cut-short boot. Never open its old inode:
    # a FIFO can block PID 1 and a hard link can make O_TRUNC affect another file.
    try:
        os.unlink(temporary)
    except FileNotFoundError:
        pass
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(temporary, path)
    directory = os.open(os.path.dirname(path) or ".", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(directory)  # The rename itself must survive a power loss.
    finally:
        os.close(directory)


class ResultLedger:
    """The first result on the state partition: absent, `pending`, then `acknowledged`.

    `pending` holds the exact body that was (or was about to be) sent; it contains no capability.
    Together with `boot.json` (the verified assembly) these are the durable states of a first boot.
    """

    def __init__(self, path: str):
        self.path = path

    def load(self) -> dict | None:
        if not os.path.lexists(self.path):
            return None
        try:
            record = precedent.strict_json(precedent.read_regular(self.path, private=True, maximum=2 * MAX_RESULT_BODY))
            body = json.loads(record["body"])
            valid = (
                set(record) == {"state", "status", "body"}
                and record["state"] in ("pending", "acknowledged")
                and record["status"] in ("ready", "error")
                and len(record["body"].encode()) <= MAX_RESULT_BODY
                and isinstance(body, dict)
                and body.get("status") == record["status"]
            )
        except (BootError, OSError, ValueError, KeyError, TypeError, AttributeError):
            valid = False
        if not valid:
            fail("result_state_invalid")
        return record

    def _write(self, state: str, status: str, body: str) -> None:
        write_private(self.path, precedent.canonical({"state": state, "status": status, "body": body}))

    def pending(self, status: str, body: bytes) -> None:
        current = self.load()
        if current is not None:
            if current["body"].encode() != body:
                fail("result_already_decided")
            return
        self._write("pending", status, body.decode())

    def acknowledge(self) -> None:
        current = self.load()
        if current is not None and current["state"] != "acknowledged":
            self._write("acknowledged", current["status"], current["body"])


def replace_file_at(directory: int, name: str, data: bytes, mode: int = 0o644) -> None:
    """Put a new regular file at `name` in an open directory without opening what is there now.

    The bytes go to a new file in the same directory, which is then renamed over `name`. A rename
    replaces a symbolic link itself and never resolves it, so nothing is written to its target.
    """
    temporary = f".{name}.palimpsest-new"
    try:
        os.unlink(temporary, dir_fd=directory)  # Left by a boot that was cut between the two steps.
    except FileNotFoundError:
        pass
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=directory)
    try:
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fchmod(fd, mode)
        finally:
            os.close(fd)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    except OSError:
        try:
            os.unlink(temporary, dir_fd=directory)
        except OSError:
            pass
        raise


def write_identity_files(root: str, hostname: str, resolv: bytes, *, resuming: bool = False, warn=None) -> None:
    """`/etc/resolv.conf`, `/etc/hosts` and `/etc/hostname`, in the upper layer only.

    A symbolic link at one of these names is replaced, never followed: before the root switch its
    absolute target would resolve against the initramfs, and a relative one could leave the
    composed root. That link can come from the image or, on a reboot, from what was installed in
    the retained root since (systemd-resolved links `/etc/resolv.conf` to its stub file).

    A first boot refuses what it cannot write. A reboot reports it through `warn` and continues
    with the files it has: the instance was already serving with them.
    """
    if len(resolv) > 65536:
        fail("runtime_network_file_limit")
    warn = warn if warn is not None else console
    etc = os.path.join(root, "etc")
    try:
        if os.path.islink(etc):
            raise OSError("symbolic link")
        os.makedirs(etc, mode=0o755, exist_ok=True)
        directory = os.open(etc, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        if not resuming:
            fail("unsafe_runtime_network_directory")
        warn("identity-files", written=0, code="unsafe_runtime_network_directory")
        return
    try:
        hosts = f"127.0.0.1 localhost\n::1 localhost ip6-localhost ip6-loopback\n127.0.1.1 {hostname}\n".encode()
        for name, data in (("resolv.conf", resolv), ("hosts", hosts), ("hostname", (hostname + "\n").encode())):
            try:
                replace_file_at(directory, name, data)
            except OSError:
                if not resuming:
                    fail("unsafe_runtime_network_file")
                warn("identity-files", written=0, code="unsafe_runtime_network_file", name=name)
    finally:
        os.close(directory)


def run_tool(argv: list[str], *, timeout: float = 30, data: bytes | None = None, accept=(0,)) -> str:
    """A carrier helper with bounded time and output; its stderr never reaches the console."""
    try:
        done = subprocess.run(
            argv, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=timeout, check=False
        )
    except subprocess.TimeoutExpired:
        fail("command_timeout")
    except OSError:
        fail("command_failed")
    if done.returncode not in accept or len(done.stdout) > precedent.MAX_JSON:
        fail("command_failed")
    return done.stdout.decode("utf-8", errors="replace")


def partition_of(device: str, sysfs: str = "/sys/class/block") -> tuple[str, int]:
    """The whole disk and partition number of a partition device, from sysfs only."""
    name = os.path.basename(device)
    if not precedent._SAFE_NAME.fullmatch(name):
        fail("state_partition")
    try:
        number = int(Path(sysfs, name, "partition").read_text().strip())
        disk = os.path.basename(os.path.dirname(os.path.realpath(os.path.join(sysfs, name))))
    except (OSError, ValueError):
        fail("state_partition")
    if number < 1 or not precedent._SAFE_NAME.fullmatch(disk) or not os.path.isdir(os.path.join(sysfs, disk)):
        fail("state_partition")
    return "/dev/" + disk, number


def resize_partition(disk: str, number: int, sysfs: str = "/sys/class/block") -> None:
    """Tell the kernel the size the MBR now has for one unmounted partition (BLKPG_RESIZE_PARTITION).

    Unlike re-reading the table this works while another partition of the disk is mounted. The
    start must be the one the kernel already uses: only the length may differ.
    """
    import ctypes
    import fcntl

    try:
        fd = os.open(disk, os.O_RDWR | os.O_CLOEXEC)
        try:
            table = os.pread(fd, 512, 0)
            if len(table) != 512 or table[510:] != b"\x55\xaa" or not 1 <= number <= 4:
                fail("state_partition_table")
            start, sectors = struct.unpack_from("<II", table, 446 + 16 * (number - 1) + 8)
            used = int(Path(sysfs, os.path.basename(disk), partition_name(disk, number), "start").read_text())
            if start != used or not sectors:
                fail("state_partition_table")
            # struct blkpg_partition: start and length in bytes, number, two unused 64-byte names.
            part = ctypes.create_string_buffer(struct.pack("=qqi128x4x", start * 512, sectors * 512, number), 152)
            fcntl.ioctl(fd, BLKPG, struct.pack("iiiP", BLKPG_RESIZE_PARTITION, 0, 152, ctypes.addressof(part)))
        finally:
            os.close(fd)
    except (OSError, ValueError):
        fail("state_partition_resize")


def partition_name(disk: str, number: int) -> str:
    """The kernel's name of a partition: vda + 3 is vda3, nvme0n1 + 3 is nvme0n1p3."""
    name = os.path.basename(disk)
    return f"{name}{'p' if name[-1:].isdigit() else ''}{number}"


def capacity_needed(spec: dict) -> int:
    """Free bytes the grown state partition must have before a first boot downloads anything.

    The Hub's admission (`instance_oci_root.require_capacity`) estimates what a boot volume of a
    given size leaves free and requires this same sum of it, so that a volume the Hub admits is
    not refused here after it was allocated.
    """
    return sum(layer["size_bytes"] for layer in spec["layers"]) + spec["writable_bytes"] + CAPACITY_MARGIN


def dev_links(directory: str) -> None:
    """The standard-stream names of `/dev` as links into procfs; they move with `/dev` at the switch."""
    for name, target in DEV_LINKS:
        path = os.path.join(directory, name)
        if not os.path.lexists(path):
            os.symlink(target, path)


def relocate_imports(prefix: str) -> None:
    """Point this interpreter's import system at the initramfs' new location.

    After the root switch the standard library is reachable only below the carrier view. Changing
    `sys.path` is not enough: a package that is already imported (`encodings`, `json`, `http`)
    finds its further submodules through its own `__path__`. Found in the first carrier boot,
    where opening a file with `encoding="ascii"` raised LookupError after the switch.
    """

    def moved(entries):
        return [prefix + e if e.startswith("/") and not e.startswith(prefix + "/") else e for e in entries]

    sys.path[:] = moved(sys.path)
    for module in list(sys.modules.values()):
        spec = getattr(module, "__spec__", None)
        for holder in (getattr(module, "__path__", None), getattr(spec, "submodule_search_locations", None)):
            if isinstance(holder, list):
                holder[:] = moved(holder)
    sys.path_importer_cache.clear()
    importlib.invalidate_caches()


def has_acl(descriptor: int) -> bool:
    getxattr = getattr(os, "getxattr", None)
    if getxattr is None:  # Portable tests; the carrier is Linux.
        return False
    try:
        getxattr(descriptor, RUN_ACL)
    except OSError as error:
        if error.errno in (errno.ENODATA, errno.ENOTSUP):
            return False
        raise
    return True


def clear_directory(path: str) -> None:
    """Remove everything below `path`, never what a link points to. The directory itself stays."""
    with os.scandir(path) as children:
        found = list(children)
    for child in found:
        if child.is_dir(follow_symlinks=False):
            shutil.rmtree(child.path)
        else:
            os.unlink(child.path)


def seed_run(source: str, target: str) -> None:
    """Snapshot the image directory into a fresh tmpfs before MS_MOVE, without resolving links.

    No workload is running. Only ordinary directories, symlinks and files are copied, with
    numeric ownership and mode (the mount stays nosuid,nodev). Hard links become separate files.
    The mount's own owner and mode are not the image's: a private /run would lock out a workload
    that is not root. A failure leaves a partial copy, which the caller removes.
    """
    entries, size = 0, 0
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW

    def charge(count: int) -> None:
        nonlocal size
        size += count
        if size > RUN_MAX_BYTES:
            fail("run_seed_limit")

    def attrs(dst: int, src: int, info) -> None:
        mode = stat.S_IMODE(info.st_mode)
        if has_acl(src):
            # The ACL is not copied. The group bits are then its mask, and without it users and
            # groups it denies would fall under "other": keep the owner's access only.
            mode &= ~0o077
        os.fchown(dst, info.st_uid, info.st_gid)
        os.fchmod(dst, mode)

    def copy_dir(src: int, dst: int, depth: int) -> None:
        nonlocal entries
        if depth > RUN_MAX_DEPTH:
            fail("run_seed_limit")
        with os.scandir(src) as children:
            for child in children:
                entries += 1  # Even skipped special files count against the traversal budget.
                if entries > RUN_MAX_ENTRIES:
                    fail("run_seed_limit")
                name = child.name
                info = child.stat(follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    os.mkdir(name, 0o700, dir_fd=dst)
                    src_child = os.open(name, dir_flags, dir_fd=src)
                    try:
                        dst_child = os.open(name, dir_flags, dir_fd=dst)
                        try:
                            copy_dir(src_child, dst_child, depth + 1)
                            attrs(dst_child, src_child, os.fstat(src_child))
                        finally:
                            os.close(dst_child)
                    finally:
                        os.close(src_child)
                elif stat.S_ISLNK(info.st_mode):
                    link = os.readlink(name, dir_fd=src)
                    charge(len(os.fsencode(link)))
                    os.symlink(link, name, dir_fd=dst)
                    os.chown(name, info.st_uid, info.st_gid, dir_fd=dst, follow_symlinks=False)
                elif stat.S_ISREG(info.st_mode):
                    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=src), "rb") as inp:
                        opened = os.fstat(inp.fileno())
                        if not stat.S_ISREG(opened.st_mode):
                            fail("run_seed_failed")
                        charge(opened.st_size)
                        content = inp.read(opened.st_size + 1)
                        if len(content) != opened.st_size:
                            fail("run_seed_failed")
                        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                        with os.fdopen(os.open(name, flags, 0o600, dir_fd=dst), "wb") as out:
                            out.write(content)
                            out.flush()
                            attrs(out.fileno(), inp.fileno(), opened)

    try:
        info = os.lstat(source)
    except FileNotFoundError:
        return  # The switch helper creates the mount point.
    if not stat.S_ISDIR(info.st_mode):
        os.unlink(source)  # Gives up the name in the upper, never follows a top-level symlink.
        return
    src = os.open(source, dir_flags)
    try:
        dst = os.open(target, dir_flags)
        try:
            copy_dir(src, dst, 0)
        finally:
            os.close(dst)
    finally:
        os.close(src)


class Runtime:
    """The boot sequence up to the actual root. Every kernel effect goes through `syscalls`/`run`."""

    def __init__(
        self,
        *,
        syscalls=None,
        run=None,
        fetch=metadata_fetch,
        client=HubClient,
        clock=time,
        set_hostname=None,
        watch=None,
        power_off=None,
        isolate=None,
        bound=None,
    ):
        self.syscalls = syscalls if syscalls is not None else precedent.Syscalls()
        self.set_hostname = set_hostname if set_hostname is not None else getattr(socket, "sethostname", None)
        self.run = run if run is not None else run_tool
        self.fetch = fetch
        self.client_factory = client
        self.clock = clock
        # `hub_instance_supervisor.PowerWatch` and `power_off`; without them waits only sleep.
        self.watch = watch
        self.power_off = power_off
        self.isolate = isolate  # Given to every client: see `HubClient.isolate`.
        # `download_bounded` in PID 1: a layer download in a child with a total deadline, during
        # which the power button is read. None: the download runs in this process.
        self.bound = bound
        self.stage = "prepare_mounts"
        self.spec = None
        self.client = None
        self.keys: list[str] = []
        self.hostname = ""
        self.resuming = False
        self.resolv = b""
        # Durable first-boot states, read in `state()` and decided in `identify()`.
        self.partial = False  # Leftovers of a first boot that was reset before its assembly.
        self.ledger = None
        self.result = None
        self.result_settled = False  # A ready result was decided: the supervisor must not decide again.
        self.undelivered = False  # ...but the Hub has not acknowledged it yet.
        self.unsettled = False  # The Hub acknowledged it in this boot; the ledger still says pending.
        self.device = None
        # Until when a first boot keeps retrying DHCP and metadata; None on a reboot: no bound.
        self.patience: float | None = None

    # 1. Pseudo-filesystems, private propagation, kernel modules.
    def prepare(self) -> None:
        flags = precedent.MS_NOSUID | precedent.MS_NODEV
        for target, filesystem, mount_flags, options in (
            ("/proc", "proc", flags, None),
            ("/sys", "sysfs", flags, None),
            ("/dev", "devtmpfs", precedent.MS_NOSUID, "mode=0755"),
            # Terminals for SSH sessions and POSIX shared memory; both move with /dev at the switch.
            ("/dev/pts", "devpts", precedent.MS_NOSUID | precedent.MS_NOEXEC, "gid=5,mode=0620,ptmxmode=0666"),
            ("/dev/shm", "tmpfs", flags, "mode=1777"),
            (RUN, "tmpfs", flags, "mode=0755"),
            (RESERVED_ROOT, "tmpfs", flags, "mode=0700"),
        ):
            precedent._mkdir(target)
            self.syscalls.mount(filesystem, target, filesystem, mount_flags, options)
        dev_links(DEV)
        self.syscalls.mount(None, "/", flags=precedent.MS_PRIVATE | precedent.MS_REC)
        if precedent._mount_entry("/")["fstype"] not in {"rootfs", "ramfs", "tmpfs"}:
            fail("initramfs_required")
        precedent._mkdir(CARRIER_VIEW)
        self.syscalls.mount("/", CARRIER_VIEW, flags=precedent.MS_BIND)
        self.syscalls.mount(
            None, CARRIER_VIEW, flags=precedent.MS_REMOUNT | precedent.MS_BIND | precedent.MS_RDONLY | flags
        )
        self.stage = "prepare_modules"
        for module in MODULES:
            self.run(["/sbin/modprobe", module])

    def _retry(self, stage: str, call, transient):
        return retrying(
            call,
            clock=self.clock,
            until=lambda: self.patience,
            transient=transient,
            announce=lambda attempt, code: console("retry", stage=stage, attempt=attempt, code=code),
            wait=self._wait,
        )

    def _wait(self, seconds: float) -> None:
        """Between retries: sleep, and obey the power button. A reboot retries without a bound,
        so without this a Nova stop during a metadata outage would run into its timeout."""
        if self.watch is None or self.power_off is None:
            self.clock.sleep(seconds)
        elif self.watch.wait(seconds):
            self._power_button()

    def _pressed(self, seconds: float) -> bool:
        """Wait `seconds` of real time for a child; True as soon as the power button is pressed."""
        if self.watch is None or self.power_off is None:
            time.sleep(seconds)
            return False
        return bool(self.watch.wait(seconds))

    def _download(self, layer: dict, path: str) -> None:
        """One attempt for one layer, until the capability expires at the latest."""
        deadline = self.spec["expires_at"]
        observe = getattr(self.client, "observe", lambda outcome: None)
        try:
            if self.bound is None:
                self.client.download(layer, path, deadline)
            elif self.bound(
                lambda: self.client.download(layer, path, deadline),
                seconds=deadline - self.clock.time(),
                target=path,
                pressed=self._pressed,
            ):
                self._power_button()
        except BootError as error:
            if error.code in LAYER_TRANSIENT:
                observe(UNANSWERED)  # Repeated: the Hub's name is looked up again (`HubClient.observe`).
            raise
        observe(ACKNOWLEDGED)

    def _power_button(self) -> None:
        """Pressed while booting: close the disk and power off. Nothing of the image runs yet.

        A first boot that is cut here starts over at the next boot, as after any reset before
        its assembly. If the power-off does not happen PID 1 holds (stage `power_off`), where no
        error result is sent: nothing failed.
        """
        console("power-button", pressed=1, stage=self.stage)
        self.stage = "power_off"
        try:
            self.quiesce()
        except Exception:
            pass
        self.power_off()
        fail("power_off_failed")

    def _metadata(self, path: str, maximum: int = MAX_USER_DATA) -> bytes:
        """Nova metadata with retries: a 503 or a refused connection is common right after boot."""
        return self._retry("metadata", lambda: self.fetch(path, maximum), METADATA_TRANSIENT)

    def _expiry_known(self, spec: dict) -> None:
        if not self.resuming:
            self.patience = spec["expires_at"]

    # 3. One NIC, DHCP; the resolver file is copied into the composed root later.
    def network(self) -> None:
        """Runs after `state()`: whether this is a first boot decides how long to wait.

        A first boot retries DHCP for `UNKNOWN_EXPIRY_WAIT` and metadata until the bootstrap
        expiry once the user data named it. A reboot of an assembled instance retries without a
        bound: it has nothing to give up for, and its network can come back long after the guest.
        """
        self.patience = None if self.resuming else self.clock.time() + UNKNOWN_EXPIRY_WAIT
        self.stage = "network_interface"
        interfaces = sorted(p.name for p in Path(NET_SYSFS).iterdir() if p.name != "lo")
        if len(interfaces) != 1 or not precedent._SAFE_NAME.fullmatch(interfaces[0]):
            fail("network_interface")
        script = DHCP_SCRIPT
        Path(script).write_text(precedent.dhcp_script())
        os.chmod(script, 0o700)
        self.run(["/bin/busybox", "ip", "link", "set", "lo", "up"])
        self.run(["/bin/busybox", "ip", "link", "set", interfaces[0], "up"])
        self.stage = "network_dhcp"
        console("dhcp", interface=interfaces[0], bounded=int(self.patience is not None))
        argv = ["/bin/busybox", "udhcpc", "-n", "-q", "-t", "5", "-T", "3", "-O", "121", "-O", "249"]
        argv += ["-i", interfaces[0], "-s", script]
        # One run gives up after about 15 seconds without an offer; a port can be wired later.
        self._retry("network_dhcp", lambda: self.run(argv, timeout=25), DHCP_TRANSIENT)
        self.resolv = precedent.read_regular(DHCP_RESOLV, maximum=65536)
        console("network", interface=interfaces[0], nameservers=self.resolv.count(b"nameserver "))
        # udhcpc's callback writes under /run only. Without this copy the Hub's host name is looked
        # up with no name server and every instance with a named origin fails `origin_unresolved`.
        os.makedirs(os.path.dirname(RESOLVER), mode=0o755, exist_ok=True)
        write_private(RESOLVER, self.resolv, 0o644)

    # 2. The state partition holds layers, the upper, host keys and the retained spec.
    def _mount_state(self, device: str) -> None:
        self.syscalls.mount(device, STATE, "ext4", precedent.MS_NOSUID | precedent.MS_NODEV, "errors=remount-ro")
        precedent._mount_entry(STATE, "ext4")

    def state(self) -> None:
        """Mount the state partition and read which durable state the instance is in.

        Nothing is changed here: what to do with leftovers is decided after `identify()`.
        """
        self.stage = "state_partition"
        self.device = self._state_device()
        precedent._mkdir(STATE)
        self._mount_state(self.device)
        self.ledger = ResultLedger(STATE + "/result.json")
        self.result = self.ledger.load()
        self.resuming = os.path.lexists(STATE + "/boot.json")
        self.partial = not self.resuming and bool(set(os.listdir(STATE)) - {"lost+found", "result.json"})

    def _state_device(self) -> str:
        """The one `PAL-STATE` partition. A SCSI disk can appear after its driver module returned."""
        until = self.clock.time() + STATE_WAIT
        while True:
            try:
                return precedent._unique_label(STATE_LABEL, "ext4")
            except BootError as error:
                # Only "no such device yet" is worth waiting for; two devices or a wrong type is not.
                if error.code not in ("label_not_exclusive", "command_failed") or self.clock.time() >= until:
                    raise
            self._wait(0.5)

    def grow(self) -> None:
        """First boot only, after the instance is identified: empty the partition and grow it.

        Without `boot.json` the root was never switched, so anything on the partition was written by
        PID 1 itself during a first boot that was reset. It is removed and the first boot starts
        over; `identify()` has already established that the bootstrap capability is still valid.
        The builder ships a minimal last partition and the boot volume is larger. Growing is
        idempotent, so repeating it after a reset is safe; it never runs on a reboot.
        """
        self.stage = "state_grow"
        for name in sorted(set(os.listdir(STATE)) - {"lost+found", "result.json"}) if self.partial else ():
            path = os.path.join(STATE, name)
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path)
            else:
                os.unlink(path)
        disk, number = partition_of(self.device)
        self.run(["/bin/busybox", "umount", STATE])
        # A GPU boot has the driver partition of this disk mounted. sfdisk refuses a disk in use and
        # the kernel refuses to re-read its table, so the table is written and only this partition's
        # new size is told to the kernel.
        self.run(
            ["/sbin/sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", "-N", str(number), disk],
            data=b", +\n",
            timeout=60,
        )
        resize_partition(disk, number)
        # 1: errors were corrected, which is what a reset in the middle of a resize leaves.
        self.run(["/sbin/e2fsck", "-f", "-p", self.device], timeout=600, accept=(0, 1))
        self.run(["/sbin/resize2fs", self.device], timeout=600)
        self._mount_state(self.device)
        size = os.statvfs(STATE)
        console("state", device=self.device, grown=1, bytes=size.f_blocks * size.f_frsize)

    def _client(self, spec: dict, *, ledger: bool = True):
        client = self.client_factory(spec)
        if ledger:
            client.ledger = self.ledger
        client.nameservers = name_servers(self.resolv)
        client.isolate = self.isolate
        return client

    def _resolve(self, client, *, wait: bool) -> bool:
        """Resolve the Hub's name for `client`. False: not now, and the boot goes on without it.

        `wait` is a first boot: nothing can be done without the Hub, so the lookup is retried
        like DHCP and metadata until the bootstrap capability expires. Otherwise the instance
        was assembled before, and one failed lookup must not hold it: the workload is started
        and the calls that still need the Hub resolve the name themselves when they are made.
        """
        if wait:
            self._retry("origin", client.resolve, ORIGIN_TRANSIENT)
            return True
        try:
            client.resolve()
            return True
        except BootError as error:
            if error.code not in ORIGIN_TRANSIENT:
                raise
            console("origin", resolved=0, deferred=1)
            return False

    # 4. Which instance this is, and where its first boot stands.
    def identify(self) -> None:
        """Nova metadata, compared with what the state partition retains.

        | boot.json | result.json        | action                                                    |
        |-----------|--------------------|-----------------------------------------------------------|
        | absent    | absent             | first boot (after a reset: from empty again)              |
        | any       | error              | replay while pending and unexpired; hold first_boot_failed |
        | present   | absent             | reuse the assembly; run the first result again            |
        | present   | ready, pending     | replay; serve; keep replaying until the Hub answers       |
        | present   | ready, acknowledged| serve; no report, no capability                           |

        The Hub's name: a first boot retries the lookup until the capability expires. On a reboot
        one failed lookup is a console line (`origin resolved=0 deferred=1`): the replay of this
        boot is skipped, the workload starts, and the supervisor's calls resolve the name later.

        Every row but the last needs the bootstrap capability from the user data. A result that is
        not decided yet needs it unexpired: after the expiry the Hub has failed the instance
        (`bootstrap_expired`), so PID 1 holds with a console reason instead of serving a workload
        the Hub does not know. A pending result is replayed whatever the expiry says, because the
        Hub may have stored it when only its reply was lost; it then acknowledges the identical
        bytes again. A refusal of the replay is left to the supervisor, which holds with
        `result_undelivered` only after repeated refusals after the expiry: then the Hub never
        had the result and calls the instance failed.
        """
        self.stage = "metadata"
        now = self.clock.time  # Asked when the user data is validated, after any retries.
        result = self.result
        if result is not None and result["status"] == "error":
            if result["state"] == "pending":
                try:
                    self.client = self._client(read_metadata(self._metadata, now=0)["spec"])
                    if self._resolve(self.client, wait=False):
                        self.client.replay()
                except BootError:
                    pass
            fail("first_boot_failed")
        if not self.resuming:
            observed = read_metadata(self._metadata, now=now, known=self._expiry_known)
            self.spec, self.keys, self.hostname = observed["spec"], observed["authorized_keys"], observed["hostname"]
            self.client = self._client(self.spec)
            self._resolve(self.client, wait=True)
            return
        retained = precedent.strict_json(precedent.read_regular(STATE + "/boot.json", private=True))
        self.spec = validate_spec(retained.get("spec"), retained=True)
        meta = precedent.strict_json(self._metadata("/openstack/latest/meta_data.json"))
        if (meta.get("meta") or {}).get("palimpsest_instance_id") != self.spec["instance_id"]:
            fail("resume_identity_mismatch")
        self.keys = authorized_keys(meta.get("public_keys"))
        self.hostname = retained.get("hostname")
        if not isinstance(self.hostname, str) or not _HOSTNAME.fullmatch(self.hostname):
            fail("resume_state_invalid")
        self.result_settled = result is not None
        if result is not None and result["state"] == "acknowledged":
            if self.spec.get("restart") is not None:
                # Only the restart-status observation outlives the spent bootstrap capability.
                self.client = self._client({**self.spec, "capability": "", "expires_at": 0}, ledger=False)
                # Unresolved: restart reports are observations and find the name when they are sent.
                self._resolve(self.client, wait=False)
            return
        # The first result is undecided or unacknowledged: the capability is needed once more.
        try:
            # `now=0`: a pending result is replayed with an expired capability too (see above).
            observed = read_metadata(self._metadata, now=now if result is None else 0)["spec"]
        except BootError:
            if result is None:
                raise
            fail("result_undelivered")
        if retained_spec(observed) != self.spec:
            fail("resume_identity_mismatch")
        self.spec = observed
        self.client = self._client(observed)
        if not self._resolve(self.client, wait=False):
            # The workload is started first. A pending result is replayed by the supervisor, a
            # result that is still to be decided is reported by it; both look the name up then.
            self.undelivered = result is not None
            return
        if result is not None:
            outcome = self.client.replay()
            self.undelivered = outcome != ACKNOWLEDGED
            # A full state partition: acknowledged, not recorded. The workload is served anyway.
            self.unsettled = outcome == ACKNOWLEDGED and bool(getattr(self.client, "unsettled", False))
            if self.unsettled:
                console("result-state", recorded=0)
            # A refusal, also after the expiry, is not decided here: one 404 can be a proxy's. The
            # supervisor keeps replaying and stops the workload only for repeated refusals.

    def name_host(self) -> None:
        """The kernel's host name, as `/etc/hostname` says. Without it `hostname` prints `(none)`.

        The name was validated as one DNS label. A refusal is a console line, not a failed boot.
        """
        try:
            self.set_hostname(self.hostname)
        except (OSError, TypeError):
            console("hostname", set=0)

    def _layer_path(self, index: int) -> str:
        return f"{STATE}/layers/{index}.squashfs"

    # 5. Layers: downloaded once, verified on every boot, mounted read-only.
    def layers(self) -> list[str]:
        self.stage = "layers"
        spec = self.spec
        if self.resuming:
            if os.path.islink(STATE + "/layers") or not os.path.isdir(STATE + "/layers"):
                fail("resume_state_invalid")
        else:
            available = os.statvfs(STATE)
            if available.f_bavail * available.f_frsize < capacity_needed(spec):
                fail("guest_disk_capacity_insufficient")
            os.mkdir(STATE + "/layers", 0o700)
        mounts = []
        for index, layer in enumerate(spec["layers"]):
            path = self._layer_path(index)
            if not self.resuming:
                self._retry("layers", lambda layer=layer, path=path: self._download(layer, path), LAYER_TRANSIENT)
            # Also after a download: the bytes that get mounted are the bytes on disk.
            precedent.verify_file(path, layer["digest"], layer["size_bytes"])
            source = "retained" if self.resuming else "hub"
            console("layer", index=index, digest=layer["digest"], bytes=layer["size_bytes"], source=source, verified=1)
            target = f"{RESERVED_ROOT}/lower/{index}"
            precedent._mkdir(target)
            loop = self.run(["/sbin/losetup", "--find", "--show", "--read-only", "--", path]).strip()
            if not re.fullmatch(r"/dev/loop[0-9]+", loop):
                fail("loop_device")
            flags = precedent.MS_RDONLY | precedent.MS_NOSUID | precedent.MS_NODEV
            self.syscalls.mount(loop, target, "squashfs", flags)
            precedent._mount_entry(target, "squashfs", ro=True)
            if os.path.lexists(os.path.join(target, RESERVED_NAME)):
                # Admission should have refused this image. Never hide an image's own files.
                fail("reserved_path_present")
            mounts.append(target)
        return mounts

    # 6. OverlayFS with the upper on the state partition; a reboot reuses it, never recreates it.
    def compose(self, mounts: list[str]) -> tuple[int, int]:
        self.stage = "overlay"
        for name in ("upper", "work"):
            path = f"{STATE}/{name}"
            if self.resuming:
                if os.path.islink(path) or not os.path.isdir(path):
                    fail("resume_writable_layer_missing")
            else:
                os.mkdir(path, 0o755)
        options = f"lowerdir={precedent.overlay_lowers(mounts)},upperdir={STATE}/upper,workdir={STATE}/work"
        if len(options.encode()) >= 4096:
            fail("overlay_option_limit")
        precedent._mkdir(NEWROOT)
        self.syscalls.mount("overlay", NEWROOT, "overlay", 0, options)
        precedent._mount_entry(NEWROOT, "overlay")
        write_identity_files(NEWROOT, self.hostname, self.resolv, resuming=self.resuming)
        root = os.stat(NEWROOT)
        return root.st_dev, root.st_ino

    def _seed_run(self) -> None:
        """The image's /run, or an empty one: what an image or a full disk holds never stops a boot."""
        try:
            # DHCP is finished. Its resolver bytes are held in memory and in /etc/resolv.conf, and
            # neither initramfs-only file belongs to the workload's /run.
            for leftover in (DHCP_SCRIPT, DHCP_RESOLV):
                Path(leftover).unlink(missing_ok=True)
            seed_run(os.path.join(NEWROOT, "run"), RUN)
            return
        except Exception as error:
            code = error.code if isinstance(error, BootError) else "run_seed_failed"
        try:
            clear_directory(RUN)
        except Exception:
            # Never a partial seed: hide it below another tmpfs, which is then the mount that moves.
            self.syscalls.mount("tmpfs", RUN, "tmpfs", precedent.MS_NOSUID | precedent.MS_NODEV, "mode=0755")
        console("run-seed", seeded=0, code=code)

    # 7. The carrier's directory moves into the composed root, then the root itself is switched.
    def switch(self, identity: tuple[int, int]) -> None:
        self.stage = "switch_root"
        target = os.path.join(NEWROOT, RESERVED_NAME)
        if os.path.islink(target) or (os.path.lexists(target) and not os.path.isdir(target)):
            fail("reserved_path_present")
        self._seed_run()
        os.makedirs(target, mode=0o700, exist_ok=True)
        self.syscalls.mount(RESERVED_ROOT, target, flags=precedent.MS_MOVE)
        precedent.switch_actual_root(self.syscalls, NEWROOT, identity)
        # Later imports and helper executions resolve through the read-only carrier view.
        relocate_imports(CARRIER_VIEW)

    def quiesce(self) -> None:
        """Before power-off, with every other process gone: flush and stop writing to the disk.

        The composed root and then the state partition are remounted read-only so that the next
        boot finds a cleanly closed ext4. Best effort: the result is a console line, and a refusal
        (something still holds a file open for writing) leaves the journal to recover it.
        """
        os.sync()
        clean = 1
        for target in ("/", STATE):
            try:
                self.syscalls.mount(None, target, flags=precedent.MS_REMOUNT | precedent.MS_RDONLY)
            except BootError:
                clean = 0
        os.sync()
        console("state", readonly=clean)

    def retain(self) -> None:
        """The verified assembly: what a reboot needs, without the bootstrap capability."""
        document = {"spec": retained_spec(self.spec), "hostname": self.hostname}
        write_private(STATE + "/boot.json", precedent.canonical(document))

    def boot(self) -> None:
        self.prepare()
        self.state()
        self.network()
        self.identify()
        self.name_host()
        console("instance", id=self.spec["instance_id"], resume=int(self.resuming), layers=len(self.spec["layers"]))
        if not self.resuming:
            self.grow()
        identity = self.compose(self.layers())
        if not self.resuming:
            # The verified assembly is durable before the root is switched and anything of the
            # image runs: from here a reboot reuses the layers and the upper.
            self.retain()
        self.switch(identity)
        console("root", fstype="overlay", lowers=len(self.spec["layers"]), resume=int(self.resuming))
        self.stage = "running"


# Fixed codes that reach PID 1 as a plain ValueError from the stdlib-only supervisor module.
_VALUE_CODES = frozenset({"invalid_runtime_identity", "result_undelivered"})


def failure_code(error: BaseException) -> str:
    """A fixed internal code, never arbitrary exception text."""
    if isinstance(error, BootError):
        return error.code
    if type(error) is ValueError and str(error) in _VALUE_CODES:
        return str(error)
    return "guest_execution_failed"


def failure_origin(error: BaseException) -> dict:
    """Where an unexpected exception came from: its class and the innermost file and line.

    Names and numbers from this program only. The exception's message is never printed: it can
    carry input text.
    """
    if isinstance(error, BootError):
        return {}
    frame = error.__traceback__
    while frame is not None and frame.tb_next is not None:
        frame = frame.tb_next
    where = "-"
    if frame is not None:
        where = os.path.basename(frame.tb_frame.f_code.co_filename)[:64] + ":" + str(frame.tb_lineno)
    return {"error": type(error).__name__[:64], "at": where}


def lifecycle(runtime, *, prepare, start_ssh, supervise, power_off, hold, console=console) -> int:
    """Everything PID 1 does, under one guard: PID 1 must never exit, because that panics the kernel.

    Any failure, at any stage and of any exception type, prints one bounded console line, sends the
    error result when none was sent and the bootstrap capability is still held, and then holds:
    `hold` reaps forever and keeps the disk as evidence. A power-off that fails or returns is held
    the same way. Only a real power-off ends this function, by never returning.
    """
    try:
        runtime.boot()
        runtime.stage = "supervisor"
        supervisor = prepare(runtime)
        runtime.stage = "ssh"
        start_ssh(runtime)
        runtime.stage = "supervise"
        supervise(supervisor)
        runtime.stage = "quiesce"
        runtime.quiesce()
        runtime.stage = "power_off"
        power_off()
        code, origin = "power_off_failed", {}  # It returned.
    except BaseException as error:
        code = "power_off_failed" if runtime.stage == "power_off" else failure_code(error)
        origin = failure_origin(error)
    try:
        console("failed", stage=runtime.stage, code=code, **origin)
        client = runtime.client
        if (
            runtime.stage != "power_off"
            and client is not None
            and client.spec.get("capability")
            and not getattr(client, "reported", False)
        ):
            # The Hub's result vocabulary is closed; the precise code stays on the console.
            reported = "guest_setup_timeout" if code == "command_timeout" else "guest_execution_failed"
            client.report("error", reported, stderr="oci-root init failed at " + runtime.stage + ": " + code)
    except BaseException:
        try:
            console("failed", stage="report", code="report_failed")
        except BaseException:
            pass
    hold()
    return 1


# Open files of the workload and of SSH sessions, inherited from PID 1. The kernel starts init
# with 1024 (soft) and 4096 (hard), which a database or a proxy outgrows. The soft value stays
# moderate because some programs walk every possible descriptor; the hard value is the kernel's
# default ceiling (fs.nr_open), so a workload can raise its own limit.
FILE_LIMIT = (65536, 1048576)


def raise_file_limit(limits=None) -> tuple[int, int] | None:
    """Raise RLIMIT_NOFILE to `FILE_LIMIT`, never lowering it. None when it could not be changed."""
    try:
        if limits is None:
            import resource as limits
        soft, hard = limits.getrlimit(limits.RLIMIT_NOFILE)
        infinity = limits.RLIM_INFINITY
        wanted_hard = hard if hard == infinity or hard >= FILE_LIMIT[1] else FILE_LIMIT[1]
        wanted_soft = soft if soft == infinity or soft >= FILE_LIMIT[0] else FILE_LIMIT[0]
        if wanted_hard != infinity and (wanted_soft == infinity or wanted_soft > wanted_hard):
            wanted_soft = wanted_hard
        limits.setrlimit(limits.RLIMIT_NOFILE, (wanted_soft, wanted_hard))
        return wanted_soft, wanted_hard
    except (ImportError, OSError, ValueError):
        return None


def start() -> tuple:
    """Everything `main` needs before the guarded life begins: siblings, limits, the runtime.

    Imported before anything else can fail: a carrier that lacks a sibling must not get as far
    as a root switch.
    """
    try:
        from . import hub_instance_ssh as ssh
        from . import hub_instance_supervisor as supervisor
    except ImportError:  # Flat files in the carrier; covered by the carrier staging test.
        import hub_instance_ssh as ssh
        import hub_instance_supervisor as supervisor
    limit = raise_file_limit()
    console("limits", nofile="-" if limit is None else f"{limit[0]}:{limit[1]}")
    runtime = Runtime(
        watch=supervisor.PowerWatch(),
        power_off=supervisor.power_off,
        # The replay at boot and the error report of a failed boot: 30 s in total, in a child.
        isolate=lambda call: supervisor.call_bounded(call, console=console),
        # Layer downloads: a child that is killed at the expiry, with the power button read meanwhile.
        bound=download_bounded,
    )
    return runtime, ssh, supervisor


def main() -> int:
    if precedent._runtime_identity() != ("linux", 0, 1):
        print("palimpsest oci-root init refused: Linux root initramfs PID 1 required", file=sys.stderr)
        return 1
    try:
        runtime, ssh, supervisor = start()
    except BaseException as error:
        # Also guarded: a missing sibling module or a constructor that fails must not make PID 1
        # exit, because that panics the kernel and loses the console line.
        try:
            console("failed", stage="startup", code=failure_code(error), **failure_origin(error))
        except BaseException:
            pass
        precedent.retain_pid1()
        return 1
    return lifecycle(
        runtime,
        prepare=lambda runtime: supervisor.Supervisor.for_runtime(runtime, console=console, log=WORKLOAD_LOG),
        start_ssh=lambda runtime: ssh.start(runtime.keys, console=console),
        supervise=lambda value: value.run(),
        power_off=supervisor.power_off,
        # A held instance still powers off when Nova presses the button.
        hold=lambda: supervisor.hold(console=console, quiesce=runtime.quiesce),
    )


if __name__ == "__main__":
    raise SystemExit(main())
