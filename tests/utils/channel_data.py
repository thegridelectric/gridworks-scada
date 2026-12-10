"""Setting up a channel's latest value or read time in a test.

ScadaData.record_latest is the only writer of both, and takes them
together. A test that wants to change only one keeps the other as it is.
"""

from actors.scada_data import ScadaData


def set_latest_value(data: ScadaData, channel_name: str, value: int | None) -> None:
    """Change the channel's latest value; its read time stays as it is."""
    data.record_latest(channel_name, value, data.latest_read_unix_ms(channel_name))


def set_latest_read_time(
    data: ScadaData, channel_name: str, read_unix_ms: int | None
) -> None:
    """Change when the channel was last read; its value stays as it is."""
    data.record_latest(channel_name, data.latest_value(channel_name), read_unix_ms)
