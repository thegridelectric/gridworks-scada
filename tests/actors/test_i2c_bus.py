"""Actor-level tests for the I2cBus serialized executor.

The pinned test layout declares the i2c-bus node (axiom 6 forces exactly
one), so the fixture boots straight off the pair.
"""

import sys
import uuid
from pathlib import Path

import pytest

from actors.i2c_bus import I2cBus
from drivers import ads1115, mcp4728
from drivers.sim_i2c import SimI2c
from gwsproto.enums import I2cOperation
from gwsproto.named_types import (
    I2cBitAddress,
    I2cReadBit,
    I2cReadBurst,
    I2cReadBytes,
    I2cReadReg,
    I2cRegAddress,
    I2cResult,
    I2cWriteBit,
    I2cWriteByte,
    I2cWriteReg,
)
from gwproto.message import Message
from gwsproto.data_classes.components import ScadaBoardComponent
from gwsproto.named_types import ScadaDeviceTypeGt
from scada_app import ScadaApp

BUS_NAME = "i2c-bus"
REQUESTER = "gw108-thermistor-reader"


class FakeSMBus:
    """Byte-level register store; block ops mirror the big-endian contract."""

    def __init__(self) -> None:
        self.bytes: dict[tuple[int, int], int] = {}
        self.bare_bytes: dict[int, int] = {}
        self.raise_on: set[str] = set()

    def write_byte(self, addr: int, value: int) -> None:
        self._check("write_byte")
        self.bare_bytes[addr] = value

    def _check(self, op: str) -> None:
        if op in self.raise_on:
            raise OSError(f"simulated {op} failure")

    def read_byte_data(self, addr: int, reg: int) -> int:
        self._check("read_byte_data")
        return self.bytes.get((addr, reg), 0)

    def write_byte_data(self, addr: int, reg: int, value: int) -> None:
        self._check("write_byte_data")
        self.bytes[(addr, reg)] = value

    def write_i2c_block_data(self, addr: int, reg: int, data: list[int]) -> None:
        self._check("write_i2c_block_data")
        for i, b in enumerate(data):
            self.bytes[(addr, reg + i)] = b

    def read_i2c_block_data(self, addr: int, reg: int, n: int) -> list[int]:
        self._check("read_i2c_block_data")
        return [self.bytes.get((addr, reg + i), 0) for i in range(n)]


@pytest.fixture
def bus_app(tmp_path: Path) -> ScadaApp:
    settings = ScadaApp.get_settings()
    # The pinned layout declares the i2c-bus node (gw.nolan.layout axiom 6
    # forces exactly one); boot straight off the fixture pair.
    settings.paths.mkdirs()
    app = ScadaApp(app_settings=settings)
    app.instantiate()
    return app


@pytest.fixture
def bus(bus_app: ScadaApp) -> I2cBus:
    actor = I2cBus(BUS_NAME, bus_app)
    actor.i2c = FakeSMBus()
    actor.sent: list[tuple[str, I2cResult]] = []
    actor._send_to = lambda dst, payload, src=None: actor.sent.append(
        (dst.name, payload)
    )
    return actor


def message(payload) -> Message:
    return Message(Src=REQUESTER, Dst=BUS_NAME, Payload=payload)


def trigger() -> str:
    return str(uuid.uuid4())


def test_backend_follows_board_record(bus_app: ScadaApp) -> None:
    """The fixture's board record is SimGw108, so the bus builds SimI2c with
    the record's thermistor ADCs; the same record renamed Gw108RevB is a real
    board. No runtime flag is consulted."""
    layout = bus_app.hardware_layout
    board = layout.scada_board()
    assert board.simulated
    actor = I2cBus(BUS_NAME, bus_app)
    assert isinstance(actor.i2c, SimI2c)
    assert set(actor.i2c.adcs) == {
        a.I2cAddress for a in board.device_type.ThermistorAdcs
    }
    real_record = ScadaDeviceTypeGt.model_validate(
        {**board.device_type.model_dump(by_alias=True), "DeviceType": "Gw108RevB"}
    )
    assert not ScadaBoardComponent(board.gt, real_record).simulated


def real_board(bus_app: ScadaApp, bus_list: list[dict]) -> ScadaBoardComponent:
    """The fixture's board as a real Gw108RevB with the given BusList."""
    board = bus_app.hardware_layout.scada_board()
    record = ScadaDeviceTypeGt.model_validate(
        {
            **board.device_type.model_dump(by_alias=True),
            "DeviceType": "Gw108RevB",
            "BusList": bus_list,
        }
    )
    return ScadaBoardComponent(board.gt, record)


def test_adapter_number_comes_from_the_record(
    bus_app: ScadaApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real board opens the adapter its BusList entry names, not a literal."""
    opened: list[int] = []

    class FakeSmbus2:
        @staticmethod
        def SMBus(bus_number: int) -> FakeSMBus:
            opened.append(bus_number)
            return FakeSMBus()

    monkeypatch.setitem(sys.modules, "smbus2", FakeSmbus2)
    board = real_board(
        bus_app,
        [{"Name": "DefaultBus", "BusNumber": 3, "TypeName": "i2c.bus", "Version": "000"}],
    )
    monkeypatch.setattr(bus_app.hardware_layout, "scada_board", lambda: board)
    actor = I2cBus(BUS_NAME, bus_app)
    assert actor.bus_number == 3
    assert opened == [3]


def test_a_record_with_two_buses_fails_the_boot_with_the_reason(
    bus_app: ScadaApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record may declare two buses; this actor drives one and has no
    rule for which, so it refuses rather than opening the first."""
    board = real_board(
        bus_app,
        [
            {"Name": "DefaultBus", "BusNumber": 1, "TypeName": "i2c.bus", "Version": "000"},
            {"Name": "SecondBus", "BusNumber": 3, "TypeName": "i2c.bus", "Version": "000"},
        ],
    )
    monkeypatch.setattr(bus_app.hardware_layout, "scada_board", lambda: board)

    with pytest.raises(ValueError, match="declares 2 buses in BusList"):
        I2cBus(BUS_NAME, bus_app)


def test_registered_actor_instantiates(bus_app: ScadaApp) -> None:
    node = bus_app.hardware_layout.node(BUS_NAME)
    assert node is not None
    assert BUS_NAME in bus_app.raw_proactor.get_communicator_names()


def test_write_bit_read_modify_write(bus: I2cBus) -> None:
    bus.i2c.bytes[(0x20, 0x02)] = 0b0100_0001
    result = bus.process_message(
        message(
            I2cWriteBit(
                Bus=BUS_NAME,
                Address=I2cBitAddress(I2cAddress=0x20, RegisterIndex=0x02, BitIndex=3),
                Value=1,
                TriggerId=trigger(),
            )
        )
    )
    assert result.is_ok()
    assert bus.i2c.bytes[(0x20, 0x02)] == 0b0100_1001
    dst, reply = bus.sent[-1]
    assert dst == REQUESTER
    assert reply.Success and reply.Value == 1
    assert reply.Operation == I2cOperation.WriteBit


def test_read_bit(bus: I2cBus) -> None:
    bus.i2c.bytes[(0x21, 0x00)] = 0b0000_0100
    tid = trigger()
    bus.process_message(
        message(
            I2cReadBit(
                Bus=BUS_NAME,
                Address=I2cBitAddress(I2cAddress=0x21, RegisterIndex=0x00, BitIndex=2),
                TriggerId=tid,
            )
        )
    )
    _, reply = bus.sent[-1]
    assert reply.Success and reply.Value == 1
    assert reply.TriggerId == tid


def test_reg_word_ops_are_big_endian(bus: I2cBus) -> None:
    # ADS1115 config-style word: 0x8583 must land high byte first
    bus.process_message(
        message(
            I2cWriteReg(
                Bus=BUS_NAME,
                Address=I2cRegAddress(I2cAddress=0x49, RegisterIndex=0x01),
                NumBytes=2,
                Value=0x8583,
                TriggerId=trigger(),
            )
        )
    )
    assert bus.i2c.bytes[(0x49, 0x01)] == 0x85
    assert bus.i2c.bytes[(0x49, 0x02)] == 0x83

    bus.process_message(
        message(
            I2cReadReg(
                Bus=BUS_NAME,
                Address=I2cRegAddress(I2cAddress=0x49, RegisterIndex=0x01),
                NumBytes=2,
                TriggerId=trigger(),
            )
        )
    )
    _, reply = bus.sent[-1]
    assert reply.Success and reply.Value == 0x8583
    assert reply.Operation == I2cOperation.ReadReg


def test_failure_reports_error_not_crash(bus: I2cBus) -> None:
    bus.i2c.raise_on.add("read_i2c_block_data")
    result = bus.process_message(
        message(
            I2cReadReg(
                Bus=BUS_NAME,
                Address=I2cRegAddress(I2cAddress=0x49, RegisterIndex=0x00),
                NumBytes=2,
                TriggerId=trigger(),
            )
        )
    )
    assert result.is_ok()
    _, reply = bus.sent[-1]
    assert not reply.Success
    assert reply.Value is None
    assert "read_i2c_block_data" in reply.Error


def test_write_byte_is_register_less(bus: I2cBus) -> None:
    bus.process_message(
        message(
            I2cWriteByte(
                Bus=BUS_NAME, I2cAddress=0x70, Value=0x04, TriggerId=trigger()
            )
        )
    )
    assert bus.i2c.bare_bytes[0x70] == 0x04
    assert bus.i2c.bytes == {}  # no register write happened
    _, reply = bus.sent[-1]
    assert reply.Success and reply.Value == 0x04
    assert reply.Operation == I2cOperation.WriteByte


def test_read_bytes_via_sim_backend(bus: I2cBus) -> None:
    # the bare sequential receive has a sim-native implementation; drive
    # the mux + DAC model end to end through bus ops
    bus.i2c = SimI2c(
        mux_address=0x70, dac_address=0x60, dac_mux_channels=(2,)
    )
    bus.i2c.dacs[2].eeprom[0] = [123, 1, 0]
    bus.process_message(
        message(
            I2cWriteByte(
                Bus=BUS_NAME, I2cAddress=0x70, Value=1 << 2, TriggerId=trigger()
            )
        )
    )
    bus.process_message(
        message(
            I2cReadBytes(
                Bus=BUS_NAME,
                I2cAddress=0x60,
                NumBytes=mcp4728.READ_LEN,
                TriggerId=trigger(),
            )
        )
    )
    _, reply = bus.sent[-1]
    assert reply.Success and reply.Operation == I2cOperation.ReadBytes
    assert reply.Value is None and len(reply.Bytes) == mcp4728.READ_LEN
    hi, lo = mcp4728.eeprom_data(reply.Bytes, 0)
    assert mcp4728.decode_data(hi, lo) == (123, 1, 0)


def test_wrong_bus_name_rejected(bus: I2cBus) -> None:
    bus.process_message(
        message(
            I2cReadBit(
                Bus="some-other-bus",
                Address=I2cBitAddress(I2cAddress=0x20, RegisterIndex=0, BitIndex=0),
                TriggerId=trigger(),
            )
        )
    )
    _, reply = bus.sent[-1]
    assert not reply.Success
    assert "some-other-bus" in reply.Error


def test_unknown_requester_is_err(bus: I2cBus) -> None:
    result = bus.process_message(
        Message(
            Src="not-a-node",
            Dst=BUS_NAME,
            Payload=I2cReadBit(
                Bus=BUS_NAME,
                Address=I2cBitAddress(I2cAddress=0x20, RegisterIndex=0, BitIndex=0),
                TriggerId=trigger(),
            ),
        )
    )
    assert result.is_err()


# --- the actor owns the mux select ---------------------------------------------

MUX = "DacMux"  # the fixture board record's TCA9548A at 0x70, 8 channels


def sim_bus(bus: I2cBus, channels: tuple[int, ...]) -> SimI2c:
    bus.i2c = SimI2c(mux_address=0x70, dac_address=0x60, dac_mux_channels=channels)
    return bus.i2c


def muxed_write(channel: int, value: int, mux: str = MUX) -> I2cWriteReg:
    return I2cWriteReg(
        Bus=BUS_NAME,
        Address=I2cRegAddress(I2cAddress=0x60, RegisterIndex=mcp4728.MULTI_WRITE_BASE),
        NumBytes=2,
        Value=value,
        MuxName=mux,
        MuxChannel=channel,
        TriggerId=trigger(),
    )


def test_muxed_writes_reach_their_own_dacs(bus: I2cBus) -> None:
    """Two muxed writes to the same DAC address on channels 1 and 2 each land
    on their own chip: the actor selects inside the one message."""
    sim = sim_bus(bus, (1, 2))
    bus.process_message(message(muxed_write(1, 0x0111)))
    bus.process_message(message(muxed_write(2, 0x0222)))
    assert all(reply.Success for _, reply in bus.sent[-2:])
    assert sim.dacs[1].register[0] != sim.dacs[2].register[0]
    assert sim.mux_select == 1 << 2


def test_muxed_read_bytes_selects_first(bus: I2cBus) -> None:
    sim = sim_bus(bus, (1, 2))
    sim.dacs[1].eeprom[0] = [123, 1, 0]
    sim.mux_select = 1 << 2
    bus.process_message(
        message(
            I2cReadBytes(
                Bus=BUS_NAME,
                I2cAddress=0x60,
                NumBytes=mcp4728.READ_LEN,
                MuxName=MUX,
                MuxChannel=1,
                TriggerId=trigger(),
            )
        )
    )
    _, reply = bus.sent[-1]
    assert reply.Success
    hi, lo = mcp4728.eeprom_data(reply.Bytes, 0)
    assert mcp4728.decode_data(hi, lo) == (123, 1, 0)


def test_unknown_mux_name_is_refused_before_the_bus(bus: I2cBus) -> None:
    sim = sim_bus(bus, (1,))
    bus.process_message(message(muxed_write(1, 0x0111, mux="NoSuchMux")))
    _, reply = bus.sent[-1]
    assert not reply.Success and "NoSuchMux" in reply.Error
    assert sim.dacs[1].register[0] == [0, 0, 0] and sim.mux_select == 0


def test_mux_channel_beyond_the_record_is_refused_before_the_bus(bus: I2cBus) -> None:
    sim = sim_bus(bus, (1,))
    channels = bus._muxes[MUX].Channels
    bus.process_message(message(muxed_write(channels, 0x0111)))
    _, reply = bus.sent[-1]
    assert not reply.Success and f"beyond its {channels} channels" in reply.Error
    assert sim.mux_select == 0


def test_failed_select_is_the_ops_error(bus: I2cBus) -> None:
    sim = sim_bus(bus, (1,))
    sim.inject_fault(0x70)
    bus.process_message(message(muxed_write(1, 0x0111)))
    _, reply = bus.sent[-1]
    assert not reply.Success and "select failed" in reply.Error
    assert sim.dacs[1].register[0] == [0, 0, 0]


# ---- the burst read (OPS-703) ----

ADC = 0x48  # the CT ADS1115 of the Rev C record, behind DacMux channel 4


def burst(count: int = 5, interval_us: int = 1000, mux: str | None = MUX, channel: int | None = 4) -> I2cReadBurst:
    return I2cReadBurst(
        Bus=BUS_NAME,
        Address=I2cRegAddress(I2cAddress=ADC, RegisterIndex=ads1115.CONVERSION_REG),
        NumBytes=2,
        Count=count,
        IntervalUs=interval_us,
        MuxName=mux,
        MuxChannel=channel,
        TriggerId=trigger(),
    )


def adc_sim(bus: I2cBus, codes: list[int]) -> SimI2c:
    bus.i2c = SimI2c(mux_address=0x70, dac_address=0x60, dac_mux_channels=(1,), adc_addresses=(ADC,))
    bus.i2c.adcs[ADC].codes = list(codes)
    return bus.i2c


def test_burst_reads_count_words_in_order_with_paced_offsets(bus: I2cBus) -> None:
    """One message, Count reads of the conversion register: the words come
    back in order, the offsets start at zero and climb by about IntervalUs,
    and the mux channel was selected first."""
    sim = adc_sim(bus, [32767, 32700, 32640, 32580, 32520])
    bus.process_message(message(burst(count=5, interval_us=2000)))
    _, reply = bus.sent[-1]
    assert reply.Success and reply.Operation == I2cOperation.ReadBurst
    assert reply.Values == [32767, 32700, 32640, 32580, 32520]
    assert reply.OffsetsUs[0] < 200 and len(reply.OffsetsUs) == 5
    assert all(b > a for a, b in zip(reply.OffsetsUs, reply.OffsetsUs[1:]))
    assert reply.OffsetsUs[-1] >= 4 * 2000
    assert reply.StartUnixMs is not None
    assert sim.mux_select == 1 << 4


def test_burst_on_the_root_bus_sends_no_select(bus: I2cBus) -> None:
    sim = adc_sim(bus, [1, 2, 3])
    bus.process_message(message(burst(count=3, mux=None, channel=None)))
    _, reply = bus.sent[-1]
    assert reply.Success and reply.Values == [1, 2, 3]
    assert sim.mux_select == 0


def test_burst_with_unknown_mux_is_refused_before_the_bus(bus: I2cBus) -> None:
    sim = adc_sim(bus, [1, 2, 3])
    bus.process_message(message(burst(count=3, mux="NoSuchMux")))
    _, reply = bus.sent[-1]
    assert not reply.Success and "NoSuchMux" in reply.Error
    assert reply.Values is None and sim.adcs[ADC].codes == [1, 2, 3]


def test_failed_burst_reports_the_read_and_no_samples(bus: I2cBus) -> None:
    sim = adc_sim(bus, [1, 2, 3, 4])
    sim.inject_fault(ADC, count=None)
    bus.process_message(message(burst(count=4)))
    _, reply = bus.sent[-1]
    assert not reply.Success and "burst read 0 of 4" in reply.Error
    assert reply.Values is None and reply.OffsetsUs is None and reply.StartUnixMs is None


def test_a_dac_write_after_a_burst_reselects_its_own_channel(bus: I2cBus) -> None:
    """The burst leaves channel 4 open; the next muxed DAC write selects
    channel 1 for itself and reaches its DAC."""
    sim = adc_sim(bus, [7, 7, 7])
    bus.process_message(message(burst(count=3)))
    bus.process_message(message(muxed_write(1, 0x0111)))
    _, reply = bus.sent[-1]
    assert reply.Success
    assert sim.mux_select == 1 << 1 and sim.dacs[1].register[0] != [0, 0, 0]
