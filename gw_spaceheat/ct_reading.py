"""Mean-removed RMS of one CT burst, in microamps.

The samples sit on the board's bias. The mean of the burst is that bias;
the RMS of what remains is the current, scaled by the channel's volts per
amp. Frequency is not estimated: the burst is five cycles of 60 Hz at the
reader's data rate, and every sample counts equally.
"""

import math

from drivers import ads1115

MAINS_HZ = 60
CYCLES = 5


def burst_shape(data_rate_sps: int) -> tuple[int, int]:
    """How many conversion-register reads, and the microseconds between
    them, for five cycles at this data rate."""
    count = round(CYCLES * data_rate_sps / MAINS_HZ)
    interval_us = round(1_000_000 / data_rate_sps)
    return count, interval_us


def mean_removed_rms_microamps(codes: list[int], volts_per_amp: float) -> int:
    """Integer microamps of the mean-removed RMS of one ±2.048 V burst."""
    if not codes:
        raise ValueError("a burst with no samples has no RMS")
    volts = [ads1115.ct_volts_from_raw(code) for code in codes]
    mean = sum(volts) / len(volts)
    mean_square = sum((v - mean) ** 2 for v in volts) / len(volts)
    return int(round(math.sqrt(mean_square) / volts_per_amp * 1_000_000))
