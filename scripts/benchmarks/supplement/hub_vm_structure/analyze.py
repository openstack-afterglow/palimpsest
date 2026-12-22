"""Compare the Hub VM with two plain VMs. plain-a vs plain-b is the natural per-instance noise."""
import collections
import json
import sys
from pathlib import Path

out = Path(sys.argv[1])
A, B, H = (json.loads((out / f"{n}.json").read_text()) for n in ("plain-a", "plain-b", "hub"))


def fdiff(x, y):
    x, y = x["files"], y["files"]
    return {"only_first": set(x) - set(y), "only_second": set(y) - set(x), "changed": {p for p in set(x) & set(y) if x[p] != y[p]}}


noise, hub = fdiff(A, B), fdiff(A, H)
noisy = noise["only_first"] | noise["only_second"] | noise["changed"]
print("files plain-a/plain-b/hub:", len(A["files"]), len(B["files"]), len(H["files"]))
print("plain-a vs plain-b:", {k: len(v) for k, v in noise.items()})
print("plain-a vs hub    :", {k: len(v) for k, v in hub.items()})
for kind in ("only_first", "only_second", "changed"):
    real = sorted(p for p in hub[kind] - noisy)
    print(f"\n== hub-specific {kind}: {len(real)}")
    groups = collections.Counter("/".join(p.split("/")[:4]) for p in real)
    for g, n in groups.most_common(30):
        print(f"  {n:6d} {g}")
    print("  sample:", real[:45])
sysdirs = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/boot", "/opt", "/srv", "/home", "/root")
print("\nsystem dirs differing in hub (vs a):", sorted(p for k in hub.values() for p in k if p.startswith(sysdirs))[:40])
print("system dirs differing a vs b     :", sorted(p for k in noise.values() for p in k if p.startswith(sysdirs))[:40])
for key in ("os", "kernel", "cmdline", "pid1", "root_mount", "mounts", "losetup", "lsblk", "packages", "snaps", "running", "failed", "system_state",
            "enabled", "listen", "modules", "users", "sysctl", "routes", "processes", "ls_root", "cloud_init", "login_env"):
    a, b, h = (set(v[key].splitlines()) for v in (A, B, H))
    print(f"\n[{key}] a==b {a == b} | a==hub {a == h}")
    if a != h:
        print("   hub only:", sorted(h - a - b)[:25])
        print("   plain only:", sorted((a & b) - h)[:25])
print("\nMEM/DF")
for n, v in (("a", A), ("b", B), ("hub", H)):
    print(n, round(v["uptime_s"]), v["free"].splitlines()[1], "|", v["df"].splitlines()[-1], "|", v["ssh_session"].split())
print("\nLOGIN", H["login"])
for k, v in H["hub"].items():
    print(f"\n## {k}\n{v if isinstance(v, str) else json.dumps(v)}")
