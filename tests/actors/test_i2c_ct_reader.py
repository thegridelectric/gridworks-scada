"""When a CT sample is forwarded.

The reader bursts every poll. A sample reaches the scada on the first
reading, at the next capture-period boundary, and when the microamps
have moved by at least the channel's async-capture delta.
"""

from actors.i2c_ct_reader import report_due

PERIOD_S = 300
DELTA = 100_000


def test_the_first_sample_is_forwarded() -> None:
    assert report_due(1_000.0, 250, None, None, PERIOD_S, DELTA)


def test_a_stable_reading_waits_for_the_next_capture_period() -> None:
    assert not report_due(1_010.0, 490_000, 1_000.0, 490_000, PERIOD_S, DELTA)
    assert not report_due(1_100.0, 560_000, 1_000.0, 490_000, PERIOD_S, DELTA)


def test_a_move_of_the_delta_is_forwarded_inside_the_period() -> None:
    assert report_due(1_010.0, 590_000, 1_000.0, 490_000, PERIOD_S, DELTA)
    assert report_due(1_010.0, 390_000, 1_000.0, 490_000, PERIOD_S, DELTA)


def test_the_capture_boundary_forwards_an_unchanged_reading() -> None:
    assert report_due(1_200.0, 490_000, 1_000.0, 490_000, PERIOD_S, DELTA)


def test_without_a_delta_only_the_period_forwards() -> None:
    assert not report_due(1_010.0, 1_000_000, 1_000.0, 250, PERIOD_S, None)
    assert report_due(1_200.0, 250, 1_000.0, 250, PERIOD_S, None)
