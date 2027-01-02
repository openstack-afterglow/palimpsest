"""The place of a build on the time line, without the deletions that the stage clock had included. Run: pytest"""
import extract_steps as x
import pytest

STAGE = {"id": "u0-layer", "stage": "initial", "builds": [{"seconds": 100}, {"seconds": 120}, {"seconds": 110}]}


def test_usual_deletions_are_shared_and_the_checks_end_the_stage():
    got = [at for at, _ in x.starts({**STAGE, "ready_s": 339, "verified_s": 400}, 5400, [])]
    assert got == [pytest.approx(5000), pytest.approx(5103), pytest.approx(5226)]


def test_a_deletion_that_was_given_up_moves_only_the_later_builds():
    got = [at for at, _ in x.starts({**STAGE, "ready_s": 706, "verified_s": 800}, 5800, [5470])]
    assert got == [pytest.approx(5000), pytest.approx(5470), pytest.approx(5593)]


def test_waiting_that_does_not_add_up_is_refused():
    with pytest.raises(SystemExit):
        list(x.starts({**STAGE, "ready_s": 706, "verified_s": 800}, 5800, []))


def test_a_change_loses_the_wait_from_both_times():
    row = {"rep": 0, "stage": "initial", "arm": "layer", "ready_s": 109.0, "verified_s": 200.0, "builds": [{"seconds": 100.0, "allocated_bytes": 2**20}]}
    assert (x.change(row)["ready_s"], x.change(row)["verified_s"], x.change(row)["removed_s"]) == (100.0, 191.0, 9.0)
