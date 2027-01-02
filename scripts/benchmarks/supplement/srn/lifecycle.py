"""Stochastic reward nets of the whole process: build -> publish -> deploy (one or many VMs) -> execute -> update.

Usage: lifecycle.py   (after model.py; reads inputs/*.csv and results/summary.json, writes results/lifecycle.json)

Every net here is small enough to be solved exactly: explore() expands the reachable markings, then linear equations give
absorption probabilities, conditional mean times and steady-state rewards. Only the N-VM deployment is simulated (model.py).

Work net, one token: step 1 -> step 2 -> ... -> done, next to the Ceph net  Pok <-> Pstall.
  each step is Erlang-k with its calm mean; in Pstall its rate is multiplied by phi and it fails with hazard h.
  a failed step is retried while attempts are left, otherwise the token goes to the absorbing place `failed`.
"""
import json
import math
from collections import defaultdict
from pathlib import Path

import model
import numpy as np
from scipy.sparse import csr_matrix
from scipy.sparse.linalg import spsolve

HERE = Path(__file__).resolve().parent
OK, STALL = 0, 1
ARMS = ("layer", "golden-patch", "golden-fresh")
VARIANTS = 4
# What each method builds, in order, per change (layer-reuse-cost.md).
CHANGES = {
    "initial": {"layer": ["build-base"] + ["build-variant"] * 4, "golden-fresh": ["build-golden"] * 4,
                "golden-patch": ["build-golden"] + ["patch-model"] * 3},
    "change_model": {"layer": ["build-variant"], "golden-fresh": ["build-golden"], "golden-patch": ["patch-model"]},
    "change_common": {"layer": ["build-base"], "golden-fresh": ["build-golden"] * 4, "golden-patch": ["patch-common"] * 4},
}


def explore(start, moves):
    """Reachable markings and the sparse rate matrix R (without diagonal). moves(m) yields (rate, next marking)."""
    index, order, i, j, r = {s: n for n, s in enumerate(start)}, list(start), [], [], []
    for m in order:
        for rate, nxt in moves(m):
            if rate <= 0:
                continue
            if nxt not in index:
                index[nxt] = len(order)
                order.append(nxt)
            i.append(index[m])
            j.append(index[nxt])
            r.append(rate)
    n = len(order)
    return index, order, csr_matrix((r, (i, j)), shape=(n, n))


def absorb(index, order, rates, good):
    """Per marking: P(absorbed in a marking satisfying `good`) and E[time to absorption; good]."""
    out = np.asarray(rates.sum(1)).ravel()
    live = out > 0
    a = (csr_matrix((out[live], (range(live.sum()),) * 2)) - rates[live][:, live]).tocsc()
    end = np.array([float(good(m)) for m in order])
    p, t = end.copy(), np.zeros(len(order))
    p[live] = spsolve(a, rates[live][:, ~live] @ end[~live])
    t[live] = spsolve(a, p[live])
    return p, t


def steady(rates):
    n = rates.shape[0]
    q = (rates - csr_matrix((np.asarray(rates.sum(1)).ravel(), (range(n),) * 2))).T.tolil()
    q[0, :] = 1
    b = np.zeros(n)
    b[0] = 1
    return spsolve(q.tocsc(), b)


def work(steps, env, gate=False, wait=False):
    """steps: [(mean, k, hazard, attempts)]. env: (lam, mu, phi, P(start in stall)).
    gate: do not start a step while Ceph is stalled. wait: after a failure, retry only when Ceph is calm again.
    Returns P(success), E[time | success], P(Ceph is stalled at completion | success)."""
    lam, mu, phi, pi = env

    def moves(m):
        if m[0] in ("done", "failed"):
            return
        s, k, tries, z, idle = m
        yield (mu, (s, k, tries, OK, 0)) if z else (lam, (s, k, tries, STALL, int(gate and k == 0)))
        if idle:
            return
        mean, order, hazard, attempts = steps[s]
        nxt = (s, k + 1, tries, z, 0) if k + 1 < order else ("done", z) if s + 1 == len(steps) else (s + 1, 0, 1, z, int(gate and z))
        yield order / mean * (phi if z else 1), nxt
        if z:
            yield hazard, (s, 0, tries + 1, z, int(gate or wait)) if tries < attempts else ("failed",)

    start = [(0, 0, 1, OK, 0), (0, 0, 1, STALL, int(gate))]
    index, order, rates = explore(start, moves)
    p, t = absorb(index, order, rates, lambda m: m[0] == "done")
    bad, _ = absorb(index, order, rates, lambda m: m == ("done", STALL))
    mix = np.array([1 - pi, pi])
    ok = float(mix @ p[:2])
    return ok, float(mix @ t[:2]) / ok, float(mix @ bad[:2]) / ok


def upkeep(common, single, rate_common, rate_model, env, k=4):
    """Steady state of a repository with one builder. common/single: seconds of work for a common or a one-model change.
    Marking: (common pending, models pending, job, phase, Ceph). A pending common change absorbs further ones.
    Returns P(every variant is current), fraction of time the builder works."""
    lam, mu, phi, _ = env

    def moves(m):
        c, v, job, ph, z = m
        yield (mu, (c, v, job, ph, OK)) if z else (lam, (c, v, job, ph, STALL))
        if not c:
            yield rate_common, (1, v, job or "c", ph, z)
        if v < VARIANTS:
            yield rate_model * (1 - v / VARIANTS), (c, v + 1, job or "m", ph, z)
        if job:
            r = k / (common if job == "c" else single) * (phi if z else 1)
            if ph + 1 < k:
                yield r, (c, v, job, ph + 1, z)
            else:
                c2, v2 = (0, v) if job == "c" else (c, v - 1)
                yield r, (c2, v2, "c" if c2 else "m" if v2 else "", 0, z)

    _, order, rates = explore([(0, 0, "", 0, OK)], moves)
    p = steady(rates)
    return float(sum(x for x, m in zip(p, order, strict=True) if not m[2])), float(sum(x for x, m in zip(p, order, strict=True) if m[2]))


def wilson(ok, n, z=1.96):
    c, w = (ok + z * z / 2) / (n + z * z), z * math.sqrt(ok * (n - ok) / n + z * z / 4) / (n + z * z)
    return [c - w, c + w]


def parameters(rows, ceph):
    """Calm means and Erlang orders per step; hazards = failures / stalled seconds; slowdown implied by finished stalled builds."""
    calm, slow, fails = defaultdict(list), defaultdict(float), defaultdict(int)
    extra = exposure = 0.0
    for r in rows:
        if r["stall_s"] == "" or r["run"] == "reuse-pilot2" and not r["ok"]:  # that failure was a harness bug
            continue
        kind = "upload" if r["step"] == "upload" else "build"
        slow[kind] += r["stall_s"]
        fails[kind] += not r["ok"]
        if r["ok"] and not r["stall_s"]:
            calm[r["step"]].append(r["seconds"])
    for r in rows:
        if r["ok"] and r["stall_s"] not in ("", 0.0) and r["step"] in calm:
            extra += r["seconds"] - np.mean(calm[r["step"]])
            exposure += r["stall_s"]
    hazard = {k: fails[k] / slow[k] for k in slow}
    step = {s: {"n": len(d), "mean_s": float(np.mean(d)), "cv": (cv := float(np.std(d) / np.mean(d))), "k": min(40, max(1, round(1 / cv**2)))}
            for s, d in calm.items()}
    return step, hazard, {"failures": dict(fails), "stalled_s": dict(slow), "stalled_builds_phi": 1 - extra / exposure, "cluster_io_phi": ceph["phi"]}


def main():
    summary = json.loads((HERE / "results/summary.json").read_text())
    c, rows = summary["ceph"], model.read("steps-corrected")
    env = (1 / c["mean_ok_s"], 1 / c["mean_stall_s"], c["phi"], 1 - c["availability"])
    step, hazard, evidence = parameters(rows, c)

    def job(name, attempts=1):
        s = step[name]
        return s["mean_s"], s["k"], hazard["upload" if name == "upload" else "build"], attempts

    out = {"env": env, "steps": step, "hazard_per_stalled_s": hazard, "evidence": evidence}

    # Build -> publish -> deploy 4 -> computed, against the empty-cache campaign.
    theta = {p: np.array([*summary[p]["theta"].values(), model.LAWS.index(summary[p]["guest_law"])]) for p in model.PATHS}
    cold, phases = defaultdict(list), defaultdict(list)
    for r in model.read("cold"):
        cold[r["arm"]].append(r)
    for r in model.read("execution"):
        phases[r["arm"]].append(r)
    prepare = {"layer": [job("build-layer")], "golden": [job("build-golden"), job("upload", 2)], "docker-layer": [job("build-docker-layer")]}

    def deploy(path, n, stalled):
        return model.reward(theta[path], n, 1500, env[:3], stalled)["makespan"]

    out["empty_cache"] = []
    for arm, g in cold.items():
        p, t, z = work(prepare[arm], env)
        done = [r for r in g if not r["failed"]]
        row = {"arm": arm, "runs": len(g), "ok": len(done), "ok_ci95": wilson(len(done), len(g)), "srn_success": p, "srn_prepare_s": t,
               "measured_prepare_s": float(np.mean([r["artifact_ready_s"] for r in done])), "p_stall_at_deploy": z}
        if arm in theta:
            row["srn_total_s"] = t + deploy(arm, 4, z)
        row["measured_total_s"] = float(np.mean([r["all_computed_s"] for r in done]))
        row["measured_total_median_s"] = float(np.median([r["all_computed_s"] for r in done]))
        out["empty_cache"].append(row)

    # One VM, many VMs: total from an empty cache, and per VM when the artifact already exists.
    out["build_to_run"] = [{"path": p, "vms": n, "deploy_s": (d := deploy(p, n, env[3])), "prepare_s": (w := work(prepare[p], env))[1],
                            "success": w[0], "total_s": w[1] + d} for p in model.PATHS for n in model.SIZES]

    # Execution: where the guest time goes (4 VMs at once), medians per VM.
    out["execution_4_vms"] = [{"arm": a, "vms": len(g), **{k: float(np.median([r[k] for r in g])) for k in ("active_s", "boot_s", "prepare_s", "program_s", "matmul_s")}}
                              for a, g in phases.items()]

    # What to do about uploads that break when Ceph stalls.
    up = step["upload"]["mean_s"], step["upload"]["k"], hazard["upload"]
    out["upload_policy"] = [{"policy": name, **dict(zip(("success", "mean_s"), work([(*up, n)], env, gate, wait)[:2], strict=True))} for name, n, gate, wait in (
        ("one attempt", 1, False, False), ("two attempts, retry at once (used)", 2, False, False), ("two attempts, start and retry only when calm", 2, True, True),
        ("three attempts, start and retry only when calm", 3, True, True), ("five attempts, start and retry only when calm", 5, True, True))]
    out["upload_policy"].append({"policy": "one attempt, upload twice as fast", **dict(zip(("success", "mean_s"), work([(up[0] / 2, up[1], up[2], 1)], env)[:2], strict=True))})

    # Reuse and change cost. golden + upload: every new image also goes through Glance (scenario, not measured together).
    measured = defaultdict(list)
    for r in model.read("reuse-corrected"):
        measured[r["stage"], r["arm"]].append(r)
    out["changes"], cost = [], {}
    for change, arms in CHANGES.items():
        for arm in ARMS:
            p, t, _ = work([job(s) for s in arms[arm]], env)
            row = {"change": change, "arm": arm, "builds": len(arms[arm]), "srn_success": p, "srn_s": t, "n": len(measured[change, arm]),
                   "measured_median_s": float(np.median([r["ready_s"] for r in measured[change, arm]])),
                   "measured_mean_s": float(np.mean([r["ready_s"] for r in measured[change, arm]])),
                   "new_mib": float(np.mean([r["new_mib"] for r in measured[change, arm]]))}
            if arm != "layer":
                pairs = [x for s in arms[arm] for x in (job(s), job("upload", 2))]
                row["with_upload_success"], row["with_upload_s"] = work(pairs, env)[:2]
            cost[change, arm] = (t, row["new_mib"])
            out["changes"].append(row)

    # Break-even: after how many common changes has the layer method caught up with patched golden images?
    out["break_even"] = {}
    for i, unit in enumerate(("seconds", "mib")):
        behind = cost["initial", "layer"][i] - cost["initial", "golden-patch"][i]
        gain = cost["change_common", "golden-patch"][i] - cost["change_common", "layer"][i]
        out["break_even"][unit] = {"initial_deficit": behind, "gain_per_common_change": gain, "common_changes": max(0, math.ceil(behind / gain)) if gain > 0 else None}

    # Upkeep. The change rates are assumptions, not measurements.
    day = 86400
    out["upkeep"] = []
    for common, models in ((1 / 7, 1), (1, 4), (4, 24)):
        for arm in ARMS:
            jobs = [sum(step[s]["mean_s"] for s in CHANGES[x][arm]) for x in ("change_common", "change_model")]
            fresh, busy = upkeep(*jobs, common / day, models / day, env)
            out["upkeep"].append({"common_per_day": common, "models_per_day": models, "arm": arm, "all_current": fresh, "stale_min_per_day": 1440 * (1 - fresh),
                                  "builder_busy": busy, "new_gib_per_day": (common * cost["change_common", arm][1] + models * cost["change_model", arm][1]) / 1024})

    # Planned experiments that need this machinery: chance that the preparation succeeds.
    gold, image = work(prepare["golden"], env)[0], work(prepare["layer"], env)[0]
    out["planned"] = [{"experiment": "empty cache, per repetition", "all_three_arms_ok": gold * image * work(prepare["docker-layer"], env)[0]},
                      {"experiment": "GPU golden vs layer: one golden upload", "upload_ok_now": out["upload_policy"][1]["success"], "upload_ok_when_calm_3": out["upload_policy"][3]["success"]}]
    (HERE / "results/lifecycle.json").write_text(json.dumps(out, indent=1) + "\n")


if __name__ == "__main__":
    main()
