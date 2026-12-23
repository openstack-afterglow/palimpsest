"""Checks of the exact nets against closed forms. Run: pytest test_lifecycle.py"""
import math

import lifecycle as lc
import numpy as np
import pytest

CALM = (0.0, 1.0, .1, 0.0)


def test_without_stalls_steps_add_up_and_always_succeed():
    p, t, z = lc.work([(100, 5, .1, 1), (30, 1, .1, 1)], CALM)
    assert (p, z) == (pytest.approx(1), pytest.approx(0)) and t == pytest.approx(130)


def test_permanent_stall_races_progress_against_the_hazard():
    # exponential step at rate phi/T against hazard h: success = (phi/T)/(phi/T + h), time = 1/(phi/T + h) either way
    env = (0.0, 0.0, .1, 1.0)
    p, t, z = lc.work([(100, 1, .004, 1)], env)
    assert p == pytest.approx(.001 / .005) and t == pytest.approx(200) and z == pytest.approx(1)
    assert lc.work([(100, 1, .004, 2)], env)[0] == pytest.approx(1 - .8**2)


def test_slowdown_without_failures_costs_the_expected_time():
    # long exponential step, fast-mixing Ceph net: effective rate = availability + phi * (1 - availability)
    lam, mu, phi = 3.0, 1.0, .2
    _, t, _ = lc.work([(1000, 1, 0, 1)], (lam, mu, phi, .75))
    assert t == pytest.approx(1000 / (.25 + .75 * phi), rel=.01)


def test_gating_beats_an_immediate_retry_when_stalls_outlast_the_hazard():
    env = (1 / 4000, 1 / 300, .08, .07)
    step = (1500, 20, 1 / 250, 2)
    now, later = lc.work([step], env), lc.work([step], env, gate=True, wait=True)
    assert later[0] > now[0] > lc.work([(*step[:3], 1)], env)[0]


def test_absorption_matches_simulation():
    env, steps, rng = (1 / 200, 1 / 50, .1, .2), [(60, 2, 1 / 80, 2), (40, 1, 1 / 80, 1)], np.random.default_rng(0)
    done, times = 0, []
    for _ in range(12000):
        s = k = 0
        tries, z, t = 1, rng.random() < .2, 0.0
        while True:
            mean, order, h, most = steps[s]
            r = np.array([env[1] if z else env[0], order / mean * (.1 if z else 1), h if z else 0])
            t += rng.exponential(1 / r.sum())
            e = rng.choice(3, p=r / r.sum())
            if e == 0:
                z = not z
            elif e == 1:
                k += 1
                if k == order:
                    s, k, tries = s + 1, 0, 1
                    if s == 2:
                        done += 1
                        times.append(t)
                        break
            elif tries < most:
                k, tries = 0, tries + 1
            else:
                break
    p, t, _ = lc.work(steps, env)
    assert abs(done / 12000 - p) < 4 * math.sqrt(p * (1 - p) / 12000)
    assert abs(np.mean(times) - t) < 4 * np.std(times) / math.sqrt(len(times))


def test_upkeep_without_model_changes_is_an_on_off_process():
    # idle until a change (rate a), then T of work during which further common changes are absorbed
    fresh, busy = lc.upkeep(500, 1, 1 / 2000, 0, CALM)
    assert fresh == pytest.approx(2000 / 2500) and fresh + busy == pytest.approx(1)


def test_wilson_interval():
    assert np.allclose(lc.wilson(7, 9), [.4526, .9368], atol=1e-3)
