"""Add up the compressed layer sizes of registry images from their manifests, without downloading layers.

The Hub runs this file as a short-lived child (see build_size.py) instead of using a thread: a blocked DNS
lookup or a server that trickles its headers cannot be cancelled inside a thread, but a process can be ended.
The timer below ends it wherever it is blocked, even when the Hub itself has gone away. The child gets no
Hub environment, uses no proxy or credentials, and follows no redirect.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import re
import signal
import ssl
import sys
from urllib.parse import urlencode, urlsplit

MAX_DOCUMENT = 4 * 1024 * 1024
OPERATION_SECONDS = 1.5  # Each connect, TLS handshake step or read.
INDEXES = ("application/vnd.docker.distribution.manifest.list.v2+json", "application/vnd.oci.image.index.v1+json")
MANIFESTS = ("application/vnd.docker.distribution.manifest.v2+json", "application/vnd.oci.image.manifest.v1+json")
# A registry may send its anonymous-token request only to itself or to the authority named here.
TOKEN_HOSTS = {"registry-1.docker.io": "auth.docker.io"}


class Registry:
    def __init__(self, tls=None):
        self.tls = tls or ssl.create_default_context()
        self.connections, self.tokens = {}, {}

    def get(self, host, path, headers):
        connection = self.connections.get(host)
        if connection is None:
            connection = http.client.HTTPSConnection(host, timeout=OPERATION_SECONDS, context=self.tls)
            self.connections[host] = connection
        connection.request("GET", path, headers={"Accept-Encoding": "identity", **headers})
        response = connection.getresponse()
        body = response.read(MAX_DOCUMENT + 1)
        if len(body) > MAX_DOCUMENT:
            raise ValueError("registry document is too large")
        return response.status, response.headers, body

    def token(self, host, repository, challenge):
        fields = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
        realm = urlsplit(fields.get("realm", ""))
        if not challenge.lower().startswith("bearer ") or realm.scheme != "https":
            raise ValueError("unsupported registry authentication")
        if realm.netloc not in (host, TOKEN_HOSTS.get(host)):
            raise ValueError("registry token authority is not allowed")
        query = {"service": fields.get("service", ""), "scope": f"repository:{repository}:pull"}
        status, _, body = self.get(realm.netloc, f"{realm.path or '/'}?{urlencode(query)}", {})
        document = json.loads(body) if status == 200 else {}
        value = document.get("token") or document.get("access_token")
        if not isinstance(value, str) or not re.fullmatch(r"[\x21-\x7e]{1,16384}", value):
            raise ValueError("registry refused an anonymous token")
        return value

    def manifest(self, host, repository, reference):
        path = f"/v2/{repository}/manifests/{reference}"
        for attempt in range(2):
            headers = {"Accept": ", ".join(INDEXES + MANIFESTS)}
            if (host, repository) in self.tokens:
                headers["Authorization"] = "Bearer " + self.tokens[host, repository]
            status, answer, body = self.get(host, path, headers)
            if status != 401 or attempt:
                break
            self.tokens[host, repository] = self.token(host, repository, answer.get("WWW-Authenticate", ""))
        if status != 200:
            raise ValueError("registry manifest is unavailable")
        if reference.startswith("sha256:") and "sha256:" + hashlib.sha256(body).hexdigest() != reference:
            raise ValueError("registry manifest digest mismatch")
        document = json.loads(body)
        kind = document.get("mediaType", answer.get("Content-Type", "").split(";", 1)[0].strip())
        if document.get("schemaVersion") != 2 or kind not in INDEXES + MANIFESTS:
            raise ValueError("unsupported registry manifest")
        return kind, document

    def layer_bytes(self, host, repository, reference, platform):
        kind, document = self.manifest(host, repository, reference)
        if kind in INDEXES:
            system, architecture = platform.split("/")
            children = [
                item["digest"]
                for item in document["manifests"]
                if (item.get("platform") or {}).get("os") == system
                and (item.get("platform") or {}).get("architecture") == architecture
            ]
            if len(children) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", children[0]):
                raise ValueError("registry index does not name one image for the platform")
            kind, document = self.manifest(host, repository, children[0])
            if kind not in MANIFESTS:
                raise ValueError("nested registry index")
        sizes = [layer["size"] for layer in document["layers"]]
        if any(type(size) is not int or size < 0 for size in sizes):
            raise ValueError("invalid registry layer size")
        return sum(sizes)


def total(request, registry):
    size = 0
    for host, repository, reference in request["images"]:
        size += registry.layer_bytes(host, repository, reference, request["platform"])
        if size >= request["enough"]:
            break
    return size


def main():
    signal.setitimer(signal.ITIMER_REAL, float(sys.argv[1]))
    print(total(json.load(sys.stdin), Registry()))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # The parent treats every failure alike; never echo registry responses.
        sys.exit(1)
