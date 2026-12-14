import math

from drivers import ads1115
from ct_reading import burst_shape, mean_removed_rms_microamps


def test_continuous_config_is_2v048_at_860_sps() -> None:
    word = ads1115.continuous_config_word("P1", 860)
    assert word == (0b101 << 12) | (0b010 << 9) | (0b111 << 5) | 0b00011
    assert word & 0x8100 == 0


def test_five_cycles_at_860_sps_stays_inside_the_burst_bound() -> None:
    count, interval_us = burst_shape(860)
    assert (count, interval_us) == (72, 1163)
    assert count * interval_us <= 250_000


def test_a_one_amp_sine_on_the_bias_is_a_million_microamps() -> None:
    volts_per_amp = 0.235
    rms_volts = volts_per_amp
    peak = rms_volts * math.sqrt(2)
    bias = 1.65
    lsb = ads1115.CT_FULL_SCALE_VOLTS / 32768
    codes = [
        int(round((bias + peak * math.sin(2 * math.pi * i / 72)) / lsb))
        for i in range(72)
    ]
    assert abs(mean_removed_rms_microamps(codes, volts_per_amp) - 1_000_000) < 2000


def test_the_bias_alone_is_zero_current() -> None:
    code = int(round(1.65 / (ads1115.CT_FULL_SCALE_VOLTS / 32768)))
    assert mean_removed_rms_microamps([code] * 72, 0.235) == 0
