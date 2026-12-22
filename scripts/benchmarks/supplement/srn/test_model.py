"""Checks against answers known without the model. Run: pytest test_model.py"""
import model
import numpy as np

TH = np.array([4, 1, 18, 2, 50, 10.0, 0])


def rng():
    return np.random.default_rng(0)


def test_one_token_is_the_sum_of_its_stage_means():
    done, stages = model.simulate(TH, 1, 4000, rng())
    assert np.allclose(stages, [5, 20, 50], rtol=.03) and abs(done.mean() - 75) < 1


def test_guest_stage_has_a_knee_at_d_over_s():
    assert model.mean_time(2, TH, np.array([1, 5, 10])).tolist() == [50, 50, 100]
    linear = np.append(TH[:6], 1)
    assert model.mean_time(2, linear, np.array([1, 5, 10])).tolist() == [60, 100, 150]


def test_permanent_stall_divides_the_guest_rate_by_phi():
    _, stages = model.simulate(TH, 1, 4000, rng(), ceph=(0, 0, .1), stall=True)
    assert np.allclose(stages, [5, 20, 500], rtol=.03)


def test_exact_solver_known_answers():
    # exponential stages, one token: 75; a permanent stall adds 9 * 50
    assert abs(model.exact(TH, 1, (0, 0, .1), (1, 1, 1), 0) - 75) < 1e-9
    assert abs(model.exact(TH, 1, (0, 0, .1), (1, 1, 1), 1) - 525) < 1e-9


def test_simulation_agrees_with_the_exact_solution():
    ceph = (2e-3, 8e-3, .1)
    span = model.simulate(TH, 3, 20000, rng(), ceph, (1, 2, 1), stall=.3)[0].max(1)
    assert abs(span.mean() - model.exact(TH, 3, ceph, (1, 2, 1), .3)) < 4 * span.std() / np.sqrt(len(span))


def test_replayed_trace_equals_permanent_states():
    a = model.simulate(TH, 2, 4000, rng(), (1, 1, .1), trace=[(0.0, 1), (30.0, 1)])[0].mean()
    b = model.simulate(TH, 2, 4000, rng(), (0, 0, .1), stall=True)[0].mean()
    assert abs(a / b - 1) < .02


def test_a_sampled_change_falls_between_its_two_samples():
    # guest alone, about 1 s long at full speed, never progressing in a stall: finishing before the change needs change > ~1 s
    th = np.array([1e-6, 0, 1e-6, 0, 1.0, 0, 0])
    done = model.simulate(th, 1, 8000, rng(), (1, 1, 1e-9), trace=[(0.0, 0), (10.0, 1), (100.0, 0)])[0][:, 0]
    assert abs((done > 10).mean() - .1) < .02 and done.max() < 105
