"""Stochastic reward net of concurrent VM deployment on a Ceph-backed OpenStack. Usage: model.py [REPLICAS]

Reads inputs/*.csv (extract.py), writes results/. Net for N simultaneous VMs (tokens):
  Prequest --Tvolume--> Pvolume_ready --Tnova--> Pactive --Tguest--> Pdone     (absorbing when #Pdone = N)
  Pok --Tstall--> Pstall --Trecover--> Pok                                    (Ceph, independent)
Marking-dependent mean time per token, n = tokens in that stage:
  Tvolume, Tnova: a + b*n        (control-plane queueing)
  Tguest: "knee" max(D, n*S) or "linear" D + n*S   (D = uncontended delay, S = shared-resource demand per VM);
          the better in-sample fit is used per path, both are reported; rate * phi in Pstall
Timed transitions are Erlang-k (method of phases), so the expanded net is a CTMC. simulate() plays that CTMC;
exact() solves it numerically for small nets and is used to check simulate().
"""
import csv
import itertools
import json
import math
import sys
from pathlib import Path

import numpy as np
from scipy.optimize import minimize

HERE = Path(__file__).resolve().parent
PHASES = (3, 9, 30)  # Erlang orders; chosen from within-batch coefficients of variation (about .5, .3, .1-.2)
SIZES = (1, 2, 4, 10, 20)
PATHS = ("golden", "layer")
LAWS = ("knee", "linear")  # th[6]: 0 or 1


def read(name):
    with (HERE / "inputs" / f"{name}.csv").open() as f:
        return [{k: _num(v) for k, v in r.items()} for r in csv.DictReader(f)]


def _num(v):
    try:
        return float(v)
    except ValueError:
        return v


def mean_time(stage, th, n):
    n = np.maximum(n, 1)
    if stage == 2 and not th[6]:
        return np.maximum(th[4], n * th[5])
    return th[2 * stage] + th[2 * stage + 1] * n


def simulate(th, n, reps, rng, ceph=None, phases=PHASES, trace=None, stall=False):
    """Completion times [reps, n] and per-stage means. ceph=(rate to stall, rate to recover, phi); trace=[(t, slow)...]:
    sampled states; a change is placed uniformly between the two samples that bracket it (interval censoring)."""
    stage, phase = np.zeros((reps, n), int), np.zeros((reps, n), int)
    t, out, entered, spent = np.zeros(reps), np.zeros((reps, n)), np.zeros((reps, n)), np.zeros((reps, n, 3))
    lam, mu, phi = ceph or (0.0, 0.0, 1.0)
    slow = np.full(reps, stall) if stall in (True, False) else rng.random(reps) < stall
    ks, rows = np.array([*phases, 1]), np.arange(reps)
    if trace:
        times, flags = np.array([x[0] for x in trace]), np.array([x[1] for x in trace], bool)
        jitter = rng.random((reps, len(trace) - 1)) * np.diff(times)
        edges = np.hstack([np.zeros((reps, 1)), np.where(np.diff(flags.astype(int)) != 0, times[:-1] + jitter, times[1:]), np.full((reps, 1), np.inf)])
        seg = np.zeros(reps, int)
        slow = np.full(reps, flags[0])
    while True:
        live = (stage < 3).any(1)
        if not live.any():
            return out, spent.mean((0, 1))
        rate = np.zeros((reps, n))
        for s in range(3):
            here = stage == s
            r = phases[s] / mean_time(s, th, here.sum(1))
            rate += here * (np.where(slow, r * phi, r) if s == 2 else r)[:, None]
        flip = np.zeros(reps) if trace else np.where(slow, mu, lam)
        cum = np.cumsum(rate, 1)
        total = cum[:, -1] + flip
        dt = rng.exponential(size=reps) / np.maximum(total, 1e-300)
        if trace:  # memoryless, so a segment boundary simply restarts the clock
            nxt = edges[rows, np.minimum(seg + 1, len(flags))]
            cross = live & (t + dt >= nxt)
            t = np.where(cross, nxt, np.where(live, t + dt, t))
            seg += cross
            slow = flags[np.minimum(seg, len(flags) - 1)]
            fire = live & ~cross
        else:
            t = np.where(live, t + dt, t)
            fire = live
        u = rng.random(reps) * total
        is_flip = fire & (u >= cum[:, -1])
        if not trace:
            slow ^= is_flip
        i = rows[fire & ~is_flip]
        j = (cum[i] <= u[i, None]).sum(1)
        phase[i, j] += 1
        adv = phase[i, j] >= ks[stage[i, j]]
        i, j = i[adv], j[adv]
        spent[i, j, stage[i, j]] = t[i] - entered[i, j]
        entered[i, j], phase[i, j] = t[i], 0
        stage[i, j] += 1
        fin = stage[i, j] == 3
        out[i[fin], j[fin]] = t[i[fin]]


def exact(th, n, ceph, phases, stall):
    """Mean time to absorption by backward substitution over (tokens per phase, Ceph state). stall = P(start in Pstall)."""
    m = sum(phases)
    owner = [s for s, k in enumerate(phases) for _ in range(k)]
    lam, mu, phi = ceph
    states = [c for c in itertools.product(range(n + 1), repeat=m) if sum(c) <= n]
    states.sort(key=lambda c: sum((m - i) * x for i, x in enumerate(c)))  # every firing lowers this potential
    value = {(0,) * m: (0.0, 0.0)}
    for c in states[1:]:
        inside = [sum(x for x, o in zip(c, owner, strict=False) if o == s) for s in range(3)]
        a, b = np.zeros((2, 2)), np.ones(2)
        for z, (out_rate, other) in enumerate(((lam, 1), (mu, 0))):
            a[z, z] += out_rate
            a[z, other] -= out_rate
            for i, x in enumerate(c):
                if x:
                    s = owner[i]
                    r = x * phases[s] / float(mean_time(s, th, inside[s])) * (phi if z and s == 2 else 1)
                    d = list(c)
                    d[i] -= 1
                    if i + 1 < m:
                        d[i + 1] += 1
                    a[z, z] += r
                    b[z] += r * value[tuple(d)][z]
        value[c] = tuple(np.linalg.solve(a, b))
    start = value[(n,) + (0,) * (m - 1)]
    return (1 - stall) * start[0] + stall * start[1]


def batches(vms):
    groups = {}
    for r in vms:
        groups.setdefault((r["run"], r["batch"]), []).append(r)
    return [{"run": k[0], "batch": k[1], "path": g[0]["path"], "c": int(g[0]["c"]), "t0": g[0]["t0"], "n": len(g),
             "slow": any(r["ceph_slow"] not in ("", 0.0) for r in g),
             "stage": [float(np.mean([r[x] for r in g])) for x in ("volume_s", "nova_s", "guest_s")],
             "makespan": max(r["total_s"] for r in g)} for k, g in groups.items()]


def fit(data, law, reps=60):
    """Return (th, weighted log-SSE of the guest stage). Least squares on log mean stage times, one stage after another, common random numbers."""
    target = {c: np.mean([b["stage"] for b in data if b["c"] == c], 0) for c in sorted({b["c"] for b in data})}
    weight = {c: math.sqrt(sum(b["c"] == c for b in data)) for c in target}
    th = np.array([4.0, 0.2, 18.0, 0.9, 50.0, 5.0, LAWS.index(law)])
    for s in range(3):
        def loss(x, s=s):
            if min(x) < 0:
                return 1e3 - 1e3 * min(x)
            trial = th.copy()
            trial[2 * s:2 * s + 2] = x
            return sum((weight[c] * math.log(simulate(trial, c, reps, np.random.default_rng(7))[1][s] / target[c][s])) ** 2 for c in target)
        best = minimize(loss, th[2 * s:2 * s + 2], method="Nelder-Mead", options={"maxfev": 70, "xatol": .01, "fatol": 1e-4})
        th[2 * s:2 * s + 2] = best.x
    return th, float(best.fun)


def ceph_fit(rows, rng):
    runs, start = [], rows[0]["t"]
    for a, b in zip(rows, rows[1:], strict=False):
        if a["slow"] != b["slow"]:
            runs.append((int(a["slow"]), b["t"] - start))
            start = b["t"]
    runs = runs[1:]  # the first sojourn is left-censored, the last one right-censored
    ok, bad = ([d for s, d in runs if s == z] for z in (0, 1))

    def io(z):
        return float(np.mean([r["read_mib_s"] + r["write_mib_s"] for r in rows if r["slow"] == z]))

    boot = [(x := np.mean(rng.choice(ok, len(ok)))) / (x + np.mean(rng.choice(bad, len(bad)))) for _ in range(4000)]
    up, down = float(np.mean(ok)), float(np.mean(bad))
    return {"hours": rows[-1]["t"] / 3600, "samples": len(rows), "stalls": len(bad), "mean_ok_s": up, "mean_stall_s": down,
            "cv_ok": float(np.std(ok) / up), "cv_stall": float(np.std(bad) / down), "availability": up / (up + down),
            "availability_ci95": [float(x) for x in np.quantile(boot, (.025, .975))],
            "sampled_ok_fraction": float(np.mean([r["slow"] == 0 for r in rows])), "io_ok_mib_s": io(0), "io_stall_mib_s": io(1), "phi": io(1) / io(0)}


def reward(th, n, reps, ceph=None, stall=False, seed=11):
    done, stages = simulate(th, n, reps, np.random.default_rng(seed), ceph, stall=stall)
    span = done.max(1)
    return {"makespan": float(span.mean()), "se": float(span.std() / math.sqrt(reps)), "p95": float(np.quantile(span, .95)),
            "vm_mean": float(done.mean()), "vms_per_hour": float(3600 * n / span.mean()), "stages": [float(x) for x in stages]}


def save(name, table):
    with (HERE / "results" / name).open("w", newline="") as f:
        w = csv.DictWriter(f, list(max(table, key=len)), lineterminator="\n")
        w.writeheader()
        w.writerows([{k: round(v, 4) if isinstance(v, float) else v for k, v in r.items()} for r in table])


def main(reps=2000):
    (HERE / "results").mkdir(exist_ok=True)
    rng = np.random.default_rng(1)
    every, ceph_rows, failures = batches(read("vms")), read("ceph"), read("failures")
    c = ceph_fit(ceph_rows, rng)
    net, pi = (1 / c["mean_ok_s"], 1 / c["mean_stall_s"], c["phi"]), 1 - c["availability"]
    bad = {(f["run"], f["batch"]) for f in failures}
    whole = [b for b in every if (b["run"], b["batch"]) not in bad]
    normal = [b for b in whole if not b["slow"]]
    theta, summary, table, held, sens = {}, {"ceph": c, "phases": PHASES}, [], [], []
    small, e = np.array([4, .5, 20, 1, 50, 20.0, 0]), (2e-3, 8e-3, .1)
    sim = simulate(small, 3, 40000, np.random.default_rng(3), e, (1, 1, 2), stall=.2)[0].max(1)
    summary["solver_check"] = {"exact": float(exact(small, 3, e, (1, 1, 2), .2)), "simulated": float(sim.mean()), "se": float(sim.std() / 200)}
    for p in PATHS:
        mine = [b for b in normal if b["path"] == p]
        fits = {law: fit(mine, law) for law in LAWS}
        law = min(LAWS, key=lambda x: fits[x][1])
        theta[p] = fits[law][0]
        boots = []
        for _ in range(12):
            pick = [g[i] for size in SIZES if (g := [b for b in mine if b["c"] == size]) for i in rng.integers(len(g), size=len(g))]
            boots.append(fit(pick, law, 25)[0])
        ci = np.quantile(boots, (.025, .975), axis=0)
        summary[p] = {"theta": dict(zip(("volume_a", "volume_b", "nova_a", "nova_b", "guest_D", "guest_S"), map(float, theta[p]), strict=False)),
                      "bootstrap_range": ci.T.tolist()[:6], "guest_law": law,
                      "guest_fits": {x: {"D": float(f[0][4]), "S": float(f[0][5]), "log_sse": f[1]} for x, f in fits.items()},
                      "makespan_40_by_law": {x: reward(f[0], 40, reps)["makespan"] for x, f in fits.items()}, "batches": len(mine)}
        for n in (*SIZES, 40):
            obs = [b["makespan"] for b in mine if b["c"] == n]
            x, y = reward(theta[p], n, reps), reward(theta[p], n, reps, net, pi)
            table.append({"path": p, "vms": n, "batches": len(obs), "measured_s": float(np.mean(obs)) if obs else "",
                          "measured_min": min(obs, default=""), "measured_max": max(obs, default=""), "srn_no_stall_s": x["makespan"],
                          "srn_s": y["makespan"], "srn_se": y["se"], "srn_p95_s": y["p95"], "srn_vms_per_hour": y["vms_per_hour"],
                          "volume_s": x["stages"][0], "nova_s": x["stages"][1], "guest_s": x["stages"][2]})
        obs = float(np.mean([b["makespan"] for b in mine if b["c"] == 20]))
        for x in LAWS:
            guess = reward(fit([b for b in mine if b["c"] <= 10], x)[0], 20, reps)["makespan"]
            held.append({"test": f"20 VMs from a {x} fit on 1-10 VMs", "path": p, "vms": 20, "measured_s": obs, "srn_s": guess, "error_pct": 100 * (guess / obs - 1)})
        for name, change in (("base", {}), ("guest bottleneck demand S -50%", {5: .5}), ("uncontended guest time D -50%", {4: .5}),
                             ("Nova time -50%", {2: .5, 3: .5}), ("volume time -50%", {0: .5, 1: .5}), ("stall duration -50%", "mu"), ("stall frequency -50%", "lam")):
            th, cp, q = theta[p].copy(), net, pi
            if change == "mu":
                cp = (net[0], 2 * net[1], net[2])
            elif change == "lam":
                cp = (net[0] / 2, net[1], net[2])
            else:
                for i, k in change.items():
                    th[i] *= k
            q = cp[0] / (cp[0] + cp[1])
            for n in (4, 20):
                sens.append({"path": p, "vms": n, "change": name, "makespan_s": reward(th, n, reps, cp, q)["makespan"]})
    for b in whole:  # replay the recorded Ceph states: phi comes from cluster I/O only, never from these batches
        if b["slow"]:
            first = max(i for i, r in enumerate(ceph_rows) if r["t"] <= b["t0"])
            trace = [(max(0.0, r["t"] - b["t0"]), r["slow"]) for r in ceph_rows[first:first + 80]]
            spans = simulate(theta[b["path"]], b["c"], reps, np.random.default_rng(5), net, trace=trace)[0].max(1)
            done = spans.mean()
            held.append({"test": f"replayed Ceph stall {b['run']}/{b['batch']}", "path": b["path"], "vms": b["c"], "measured_s": b["makespan"],
                         "srn_s": float(done), "srn_p5_s": float(np.quantile(spans, .05)), "srn_p95_s": float(np.quantile(spans, .95)), "error_pct": 100 * (done / b["makespan"] - 1)})
    base = {(r["path"], r["vms"]): r["makespan_s"] for r in sens if r["change"] == "base"}
    for r in sens:
        r["change_pct"] = 100 * (r["makespan_s"] / base[r["path"], r["vms"]] - 1)
    total = sum(b["n"] for b in every) + len([f for f in failures if f["run"] != "main5"]) + 1
    summary["vm_attempts"], summary["vm_failures"] = total, {k: sum(f["cause"] == k for f in failures) for k in ("control_api", "vm_or_guest")}
    cold = {}
    for r in read("cold"):
        cold.setdefault(r["arm"], []).append(r)
    summary["cold"] = {a: {"n": len(g), "failed": int(sum(r["failed"] for r in g)), "artifact_ready_s": (m := float(np.mean([r["artifact_ready_s"] for r in g if r["artifact_ready_s"] != ""]))),
                           "all_computed_s": float(np.mean([r["all_computed_s"] for r in g if r["all_computed_s"] != ""])),
                           "p_stall_during_preparation": 1 - c["availability"] * math.exp(-m * net[0])} for a, g in cold.items()}
    save("makespan.csv", table)
    save("validation.csv", held)
    save("sensitivity.csv", sens)
    (HERE / "results/summary.json").write_text(json.dumps(summary, indent=1) + "\n")
    figure(table)


def figure(table):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, ax = plt.subplots(figsize=(6.4, 4))
    for p, color in (("golden", "#b8860b"), ("layer", "#1f6f8b")):
        g = [r for r in table if r["path"] == p]
        ax.plot([r["vms"] for r in g], [r["srn_no_stall_s"] for r in g], color=color, label=f"{p}: SRN, no Ceph stall")
        ax.plot([r["vms"] for r in g], [r["srn_s"] for r in g], "--", color=color, label=f"{p}: SRN with Ceph stalls")
        m = [r for r in g if r["batches"]]
        y = np.array([r["measured_s"] for r in m])
        ax.errorbar([r["vms"] for r in m], y, [y - [r["measured_min"] for r in m], [r["measured_max"] for r in m] - y], fmt="o", color=color, capsize=3, label=f"{p}: measured mean and range")
    ax.set(xlabel="VMs deployed at once", ylabel="until the last VM has computed (s)", ylim=0)
    ax.legend(fontsize=7)
    ax.grid(alpha=.3)
    fig.tight_layout()
    fig.savefig(HERE / "results/makespan.png", dpi=150)


if __name__ == "__main__":
    main(*map(int, sys.argv[1:]))
