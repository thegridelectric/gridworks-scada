"""ZeroTenOutputer on the board DAC path: layout resolution (DacName against
the board record), the mux+DAC write choreography run through the REAL I2cBus
actor over the SimI2c register model, Multi-Write-only assertion (EEPROM
untouched) that reports the level, the boot EEPROM verify (mismatch ->
reprogram -> re-verify), dispatch -> Multi-Write of the commanded level ->
heartbeat re-assert of that level, and failure containment (a bus fault
becomes a throttled Glitch, never a crash). Plus House0's three outputs on
the same arm: each resolves against the Krida board record's DAC entries
(GP8403 modules at 94 and 95 on the real record, MCP4728s at the same
addresses on the sim record, no mux either way); the sim pair drives them
through the real bus actor over SimI2c, and the GP8403 write path is checked
byte for byte against what the multiplexer used to put on the wire.

The fixtures' boards are simulated, where the app puts a drive that only
keeps the level behind each output. These tests put the board's DAC drive
there instead, onto the bus's fake chips; the last tests are the outputer
as a simulated house runs it.

The Nolan fixture carries `secondary-010v` on Dac2 channel C (power-on code
76 volts times ten = code 3040).
"""

import asyncio
import json
import time
import uuid
from pathlib import Path

import pytest

from actors.i2c_bus import I2cBus
from actors.zero_ten_outputer import ZeroTenOutputer
from dac_drives import (
    DAC_FACTS,
    I2cDacDrive,
    KeptLevelDrive,
    code_from_volts_times_ten,
    volts_times_ten_from_code,
)
from drivers import gp8403, mcp4728
from gwproto.message import Message
from gwsproto.enums import I2cDacChannel, I2cDacType, I2cOperation
from gwsproto.named_types import (
    ActuatorsReady,
    AnalogDispatch,
    I2cRegAddress,
    I2cResult,
    I2cWriteByte,
    I2cWriteReg,
    SingleReading,
)
from plant import Heard, LevelDrive, LevelSet, Prepared
from scada_app import ScadaApp
from tests.utils.on_bus import outputer_on_bus

CONFIG = Path(__file__).parent.parent / "config"
NODE = "secondary-010v"
BUS_NAME = "i2c-bus"
MUX_ADDRESS = 0x70
MUX_NAME = "DacMux"
DAC_ADDRESS = 0x60
DAC2_MUX_CHANNEL = 2
CHANNEL_C = 2
C_VOLTS_TIMES_TEN = 76  # the ops word's power-on level for secondary-010v
C_RAW = 3040  # 7.6 V of a 10.24 V full scale
DISPATCH_VOLTS_TIMES_TEN = 50
DISPATCH_RAW = 2000  # 5.0 V of a 10.24 V full scale

HOUSE0_PAIRS = {
    "house0-willow": ("gw.house0.willow.layout.json", "gw.house0.willow.operational.params.json"),
    "house0-orange": ("gw.house0.orange.layout.json", "gw.house0.orange.operational.params.json"),
}
# node -> (DAC address, channel index); the wiring the multiplexer had
HOUSE0_OUTPUTS = {
    "dist-010v": (94, 0),
    "primary-010v": (94, 1),
    "store-010v": (95, 0),
}
HOUSE0_POWER_ON = {"dist-010v": 20, "primary-010v": 40, "store-010v": 0}


def make_app(layout: str | Path, ops: str) -> ScadaApp:
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = CONFIG / layout
    settings.paths.operational_params = CONFIG / ops
    settings.paths.mkdirs()
    app = ScadaApp(app_settings=settings)
    app.instantiate()
    return app


@pytest.fixture
def rig() -> tuple[ZeroTenOutputer, I2cBus, list]:
    app = make_app("gw.nolan.layout.json", "gw.nolan.operational.params.json")
    bus = I2cBus(BUS_NAME, app)
    out, _ = outputer_on_bus(app, NODE)
    out.warnings = []
    out.send_warning = lambda summary, details="": out.warnings.append(summary)
    sent: list = []

    # direct cross-wiring: bus ops run the real bus handler; bus replies
    # resolve the outputer's pending futures; everything else is captured
    def out_send(dst, payload, src=None):
        if dst.name == BUS_NAME:
            bus.process_message(Message(Src=NODE, Dst=BUS_NAME, Payload=payload))
        else:
            sent.append(payload)

    out._send_to = out_send
    bus._send_to = lambda dst, payload, src=None: (
        out.process_message(Message(Src=BUS_NAME, Dst=NODE, Payload=payload))
        if dst.name == NODE
        else None
    )
    return out, bus, sent


def dispatch(out: ZeroTenOutputer, value: int) -> Message:
    """The boot boss commanding the outputer: wire source and FromHandle
    both the boss's, as the outputer requires."""
    boss = out.layout.node_by_handle(".".join(out.node.handle.split(".")[:-1]))
    return Message(
        Src=boss.name,
        Dst=out.name,
        Payload=AnalogDispatch(
            FromHandle=boss.handle,
            ToHandle=out.node.handle,
            AboutName=out.name,
            Value=value,
            TriggerId=str(uuid.uuid4()),
            UnixTimeMs=int(time.time() * 1000),
        ),
    )


def test_registered_actor_instantiates(rig) -> None:
    out, _, _ = rig
    node = out.layout.node(NODE)
    assert node is not None
    assert node.component is out.dac
    assert out.monitored_names


def test_resolves_from_board_record(rig) -> None:
    out, _, _ = rig
    at = out.drive.at
    assert at.dac.I2cAddress == DAC_ADDRESS
    assert at.dac.MuxName == MUX_NAME
    assert at.dac.MuxChannel == DAC2_MUX_CHANNEL
    assert at.channel == CHANNEL_C
    assert out.power_on_level == C_VOLTS_TIMES_TEN
    assert out.target_level == C_VOLTS_TIMES_TEN
    assert out.drive.code(out.power_on_level) == C_RAW


def test_assert_target_is_multi_write_only_and_reports(rig) -> None:
    out, bus, sent = rig
    dac = bus.i2c.dacs[DAC2_MUX_CHANNEL]
    asyncio.run(out.assert_target())
    assert dac.register[CHANNEL_C] == [C_RAW, 1, 0]
    assert dac.register[0] == [0, 0, 0]  # the unwired channels are untouched
    # Multi-Write never touches EEPROM — the wear/default-clobber guard
    assert dac.eeprom[CHANNEL_C] == [0, 0, 0]
    assert not out.warnings
    assert [r for r in sent if isinstance(r, SingleReading)] == [
        r for r in sent
    ]
    assert sent[-1].ChannelName == NODE
    assert sent[-1].Value == C_VOLTS_TIMES_TEN


def test_boot_verify_reprograms_then_stays_clean(rig) -> None:
    out, bus, _ = rig
    dac = bus.i2c.dacs[DAC2_MUX_CHANNEL]
    details: list[str] = []
    out.send_warning = lambda summary, details_="", **kw: (
        out.warnings.append(summary),
        details.append(kw.get("details", details_)),
    )
    assert asyncio.run(out.prepare_output())
    assert dac.eeprom[CHANNEL_C] == [C_RAW, 1, 0]
    assert dac.register[CHANNEL_C] == [C_RAW, 1, 0]
    assert out.warnings == ["i2c-dac-eeprom-reprogrammed"]
    # the glitch names the output, what the chip held and what the ops word
    # declares
    assert details[0] == (
        f"{NODE}: channel C EEPROM (code, vref, gain) read (0, 0, 0), "
        f"ops ({C_RAW}, 1, 0); reprogrammed and re-verified"
    )
    # a chip already carrying the declared defaults verifies silently
    out.warnings.clear()
    assert asyncio.run(out.prepare_output())
    assert out.warnings == []


def test_dispatch_sets_level_and_heartbeat_holds_it(rig) -> None:
    out, bus, sent = rig
    dac = bus.i2c.dacs[DAC2_MUX_CHANNEL]
    out.process_message(dispatch(out, DISPATCH_VOLTS_TIMES_TEN))
    assert out.target_level == DISPATCH_VOLTS_TIMES_TEN
    assert out.wake.is_set()
    asyncio.run(out.assert_target())
    assert dac.register[CHANNEL_C] == [DISPATCH_RAW, 1, 0]
    assert dac.eeprom[CHANNEL_C] == [0, 0, 0]
    assert sent[-1].Value == DISPATCH_VOLTS_TIMES_TEN
    # the chip forgets; the heartbeat re-asserts the LAST COMMANDED level,
    # not the power-on one
    dac.power_on_reset()
    asyncio.run(out.assert_target())
    assert dac.register[CHANNEL_C] == [DISPATCH_RAW, 1, 0]


def test_two_drives_on_different_mux_channels_cannot_cross(rig) -> None:
    """The bug and the fix. Sent as the old client sent it, select 1, select
    2, write to 0x60, the write meant for DAC 1 reaches DAC 2. Sent as muxed
    ops, the outputer's drive on channel 2 and a second drive on channel 1
    each reach their own chip whatever the order."""
    out, bus, _ = rig
    dac1, dac2 = bus.i2c.dacs[1], bus.i2c.dacs[DAC2_MUX_CHANNEL]

    def to_bus(payload) -> None:
        bus.process_message(Message(Src=NODE, Dst=BUS_NAME, Payload=payload))

    for channel in (1, DAC2_MUX_CHANNEL):
        to_bus(I2cWriteByte(Bus=BUS_NAME, I2cAddress=MUX_ADDRESS, Value=1 << channel, TriggerId=str(uuid.uuid4())))
    to_bus(
        I2cWriteReg(
            Bus=BUS_NAME,
            Address=I2cRegAddress(I2cAddress=DAC_ADDRESS, RegisterIndex=mcp4728.command(mcp4728.MULTI_WRITE_BASE, 0)),
            NumBytes=2,
            Value=0x0111,
            TriggerId=str(uuid.uuid4()),
        )
    )
    assert dac1.register[0] == [0, 0, 0]
    assert dac2.register[0] != [0, 0, 0]

    dac1_record = next(d for d in bus.layout.scada_board().device_type.Dacs if d.MuxChannel == 1)
    drive1 = I2cDacDrive(out.drive.at._replace(dac=dac1_record, channel_letter=I2cDacChannel.A))
    drive1.attach(out._send_to)
    bus._send_to_outputer = bus._send_to
    bus._send_to = lambda dst, payload, src=None: (
        None if drive1.hears(payload) is Heard.Taken else bus._send_to_outputer(dst, payload, src)
    )
    dac1.power_on_reset()
    dac2.power_on_reset()
    asyncio.run(drive1.set(10))
    asyncio.run(out.drive.set(DISPATCH_VOLTS_TIMES_TEN))
    assert dac1.register[0][0] == code_from_volts_times_ten(10, DAC_FACTS[out.drive.at.dac.DacType])
    assert dac2.register[CHANNEL_C][0] == DISPATCH_RAW
    assert dac1.register[CHANNEL_C] == [0, 0, 0] and dac2.register[0] == [0, 0, 0]


def test_dispatch_out_of_range_is_ignored(rig) -> None:
    out, _, _ = rig
    out.process_message(dispatch(out, 101))
    assert out.target_level == C_VOLTS_TIMES_TEN
    assert not out.wake.is_set()


def test_dispatch_full_scale_holds_at_the_top_code(rig) -> None:
    """10 V on the gw108's MCP4728 (10.24 V full scale) is code 4000; on a
    10 V full-scale chip it is the top code 4095, never 4096 (masked to 0)."""
    out, bus, sent = rig
    dac = bus.i2c.dacs[DAC2_MUX_CHANNEL]
    out.process_message(dispatch(out, 100))
    assert out.drive.code(out.target_level) == 4000
    asyncio.run(out.assert_target())
    assert dac.register[CHANNEL_C] == [4000, 1, 0]
    assert sent[-1].Value == 100
    for facts in DAC_FACTS.values():
        assert code_from_volts_times_ten(100, facts) <= facts.codes - 1
        assert volts_times_ten_from_code(code_from_volts_times_ten(100, facts), facts) == 100


def test_bus_fault_contained_throttled_and_heals(rig) -> None:
    out, bus, sent = rig
    details: list[str] = []
    out.send_warning = lambda summary, details_="", **kw: (
        out.warnings.append(summary),
        details.append(kw.get("details", details_)),
    )
    bus.i2c.inject_fault(MUX_ADDRESS, count=None)
    asyncio.run(out.assert_target())
    assert out.warnings == ["i2c-dac-write-failed"]
    assert details[0].startswith(f"{NODE}: volts x10 {C_VOLTS_TIMES_TEN} (code {C_RAW}): ")
    assert sent == [], "a set that did not take reports no level"
    asyncio.run(out.assert_target())
    assert len(out.warnings) == 1  # once per failure streak
    bus.i2c.clear_faults()
    asyncio.run(out.assert_target())
    assert bus.i2c.dacs[DAC2_MUX_CHANNEL].register[CHANNEL_C] == [C_RAW, 1, 0]
    bus.i2c.inject_fault(MUX_ADDRESS, count=None)
    asyncio.run(out.assert_target())
    assert len(out.warnings) == 2  # a new streak warns again


def test_verify_read_failure_warns_and_returns_false(rig) -> None:
    out, bus, _ = rig
    bus.i2c.inject_fault(DAC_ADDRESS, count=None)
    assert not asyncio.run(out.prepare_output())
    assert not asyncio.run(out.prepare_output())
    assert out.warnings == ["i2c-dac-eeprom-read-failed"], "once per failure streak"
    bus.i2c.clear_faults()
    assert asyncio.run(out.prepare_output())
    assert out.warnings == ["i2c-dac-eeprom-read-failed", "i2c-dac-eeprom-reprogrammed"]


@pytest.mark.parametrize("pair", sorted(HOUSE0_PAIRS))
def test_every_house0_output_resolves_against_the_krida_record(pair: str) -> None:
    """Both House0 fixtures: one component per output naming the board's
    DAC, no mux, the ops word's power-on level; the chip is the sim record's."""
    app = make_app(*HOUSE0_PAIRS[pair])
    chip = I2cDacType.Mcp4728
    for name, (address, channel) in HOUSE0_OUTPUTS.items():
        out, drive = outputer_on_bus(app, name)
        at = drive.at
        assert out.dac is app.hardware_layout.node(name).component
        assert out.dac.board_component is app.hardware_layout.scada_board()
        assert at.dac.DacType == chip
        assert at.dac.I2cAddress == address
        assert at.channel == channel
        assert at.dac.MuxName is None and at.dac.MuxChannel is None
        assert at.bus_node.name == BUS_NAME
        assert out.config.ChannelName == name
        level = HOUSE0_POWER_ON[name]
        assert out.power_on_level == level
        assert drive.code(level) == round(
            level / 10 / drive.facts.full_scale_volts * drive.facts.codes
        )
        assert out.target_level == out.power_on_level
        assert out.monitored_names


def house0_sim_rig(name: str) -> tuple[ZeroTenOutputer, I2cBus, list]:
    app = make_app(*HOUSE0_PAIRS["house0-orange"])
    bus = I2cBus(BUS_NAME, app)
    out, _ = outputer_on_bus(app, name)
    out.warnings = []
    out.send_warning = lambda summary, details="": out.warnings.append(summary)
    sent: list = []

    def out_send(dst, payload, src=None):
        if dst.name == BUS_NAME:
            bus.process_message(Message(Src=name, Dst=BUS_NAME, Payload=payload))
        else:
            sent.append(payload)

    out._send_to = out_send
    bus._send_to = lambda dst, payload, src=None: (
        out.process_message(Message(Src=BUS_NAME, Dst=name, Payload=payload))
        if dst.name == name
        else None
    )
    return out, bus, sent


def test_house0_sim_drives_muxless_dacs_through_the_bus() -> None:
    """The sim House0 board places its two MCP4728s directly on the bus;
    each output's boot verify and assert reach its own chip and channel,
    and nothing selects a mux."""
    for name, (address, channel) in HOUSE0_OUTPUTS.items():
        out, bus, sent = house0_sim_rig(name)
        assert bus.i2c.mux_address is None and bus.i2c.dacs == {}
        assert set(bus.i2c.muxless_dacs) == {94, 95}
        dac = bus.i2c.muxless_dacs[address]
        power_on_code = out.drive.code(out.power_on_level)
        assert asyncio.run(out.prepare_output())
        assert dac.eeprom[channel] == [power_on_code, 1, 0]
        out.process_message(dispatch(out, DISPATCH_VOLTS_TIMES_TEN))
        asyncio.run(out.assert_target())
        assert dac.register[channel] == [DISPATCH_RAW, 1, 0]
        assert dac.eeprom[channel] == [power_on_code, 1, 0]
        assert sent[-1].ChannelName == name
        assert sent[-1].Value == DISPATCH_VOLTS_TIMES_TEN
        # a fresh sim chip holds no power-on level: verify reprograms it once
        assert out.warnings == ["i2c-dac-eeprom-reprogrammed"]
    # the other chip's channels are untouched by store-010v
    assert bus.i2c.muxless_dacs[94].register[0] == [0, 0, 0]


def gp8403_board_copy(layout_path: Path, tmp_path: Path) -> Path:
    """A copy of a sim House0 layout whose board record's DACs are GP8403 —
    the JSON edited at the wire boundary and reloaded through the layout's own
    validation."""
    d = json.loads(layout_path.read_text())
    for record in d["DeviceTypes"]:
        for dac in record.get("Dacs", []):
            dac["DacType"] = I2cDacType.Gp8403.value
    out = tmp_path / layout_path.name
    out.write_text(json.dumps(d, indent=2) + "\n")
    return out


def test_gp8403_writes_the_multiplexer_wire_bytes(tmp_path: Path) -> None:
    """The real House0 record's GP8403 arm: the range register once at boot,
    then the code word (code in bits 4-15, low byte first on the wire) to the
    channel's output register at the module address, no mux — byte for byte
    what the retired multiplexer's `write_word_data` calls put on the bus.
    The suite holds only simulated layouts (MCP4728 sim records), so the arm
    runs on the willow pair with its board record's DACs declared GP8403 —
    the one field the chip arm turns on."""
    layout, ops = HOUSE0_PAIRS["house0-willow"]
    app = make_app(gp8403_board_copy(CONFIG / layout, tmp_path), ops)
    out, drive = outputer_on_bus(app, "primary-010v")  # Dfr1 channel B -> reg 0x04
    writes: list[I2cWriteReg] = []

    async def bus_ok(payload):
        writes.append(payload)
        return I2cResult(
            Bus=BUS_NAME,
            Operation=I2cOperation.WriteReg,
            Value=payload.Value,
            Success=True,
            UnixTimeMs=int(time.time() * 1000),
            TriggerId=payload.TriggerId,
        )

    drive.bus.op = bus_ok
    out.warnings = []
    out.send_warning = lambda summary, details="": out.warnings.append(summary)
    sent: list = []
    out._send_to = lambda dst, payload, src=None: sent.append(payload)

    assert not drive.facts.supports_power_on_store
    assert asyncio.run(out.prepare_output())  # no EEPROM to verify: the range alone
    asyncio.run(out.assert_target())  # the ops power-on level: 4.0 V

    def wire(w: I2cWriteReg) -> tuple[int, int, int, int]:
        return (w.Address.I2cAddress, w.Address.RegisterIndex, w.Value >> 8, w.Value & 0xFF)

    code = round(40 / 10 / gp8403.FULL_SCALE_VOLTS * gp8403.CODES)
    assert code == 1638
    word = code << 4
    assert [wire(w) for w in writes] == [
        (94, gp8403.RANGE_REG, gp8403.RANGE_10V, 0x00),
        (94, gp8403.OUTPUT_REG[1], word & 0xFF, word >> 8),
    ]
    assert all(w.NumBytes == 2 for w in writes)
    assert sent[-1] == SingleReading(
        ChannelName="primary-010v", Value=40, ScadaReadTimeUnixMs=sent[-1].ScadaReadTimeUnixMs
    )
    assert not out.warnings

    # full scale: the top 12-bit code, not 4096 masked to 0 (beech 2026-09-13
    # wrote 0 V for 10 V)
    out.process_message(dispatch(out, 100))
    assert drive.code(out.target_level) == 4095
    asyncio.run(out.assert_target())
    assert wire(writes[-1]) == (94, gp8403.OUTPUT_REG[1], 0xF0, 0xFF)
    assert sent[-1].Value == 100
    assert not out.warnings


def test_outputer_reports_ready_on_start() -> None:
    """Each output is a required actuator: it tells the scada it is up
    when its heartbeat task starts."""
    app = make_app(*HOUSE0_PAIRS["house0-orange"])
    out = ZeroTenOutputer("dist-010v", app)
    sent: list = []
    out._send_to = lambda dst, payload, src=None: sent.append((dst.name, payload))
    out.services.add_task = lambda task: task.cancel()

    async def run():
        out.start()

    asyncio.run(run())
    assert sent == [(out.primary_scada.name, ActuatorsReady())]


# The 24-byte read i2ctransfer took on honeysuckle's Dac2 after the 2026-09-05
# bench boot: channel C input register and EEPROM both 0x8b 0xcc (code 3020,
# internal VREF, gain 1), the power-on code the layout declared then. The ops
# word now says 7.6 V (code 3040), so the same bytes are a mismatch.
BENCH_READ_2026_09_05 = [
    0xC0, 0x80, 0x00, 0xC8, 0x80, 0x00,
    0xD0, 0x80, 0x00, 0xD8, 0x80, 0x00,
    0xE0, 0x8B, 0xCC, 0xE8, 0x8B, 0xCC,
    0xF0, 0x80, 0x00, 0xF8, 0x80, 0x00,
]


def test_verify_reads_the_bench_chip_bytes(rig) -> None:
    """The comparison, fed the exact bytes a real MCP4728 returned, decodes
    the chip's (code, vref, gain) and reports the code-only mismatch against
    the ops level."""
    out, _, _ = rig

    async def chip_read(payload):
        return I2cResult(
            Bus=BUS_NAME,
            Operation=I2cOperation.ReadBytes,
            Bytes=BENCH_READ_2026_09_05,
            Success=True,
            UnixTimeMs=int(time.time() * 1000),
            TriggerId=payload.TriggerId,
        )

    out.drive.bus.op = chip_read
    mismatch, detail = asyncio.run(out.drive.read_eeprom_mismatch(C_RAW))
    assert mismatch is True
    assert detail == f"EEPROM (code, vref, gain) read (3020, 1, 0), ops ({C_RAW}, 1, 0)"


# --- the outputer as a simulated house runs it --------------------------------


@pytest.mark.parametrize(
    ("layout", "ops", "outputs"),
    [
        ("gw.nolan.layout.json", "gw.nolan.operational.params.json", [NODE]),
        (*HOUSE0_PAIRS["house0-orange"], sorted(HOUSE0_OUTPUTS)),
    ],
)
def test_a_simulated_boards_output_keeps_its_level_and_touches_no_bus(
    layout: str, ops: str, outputs: list[str]
) -> None:
    app = make_app(layout, ops)
    for name in outputs:
        assert isinstance(app.plant.device(name, LevelDrive), KeptLevelDrive)
        out = ZeroTenOutputer(name, app)
        sent: list = []
        out._send_to = lambda dst, payload, src=None: sent.append((dst.name, payload))
        out.send_warning = lambda summary, details="": sent.append(("warning", summary))

        assert asyncio.run(out.prepare_output())
        asyncio.run(out.assert_target())
        out.process_message(dispatch(out, DISPATCH_VOLTS_TIMES_TEN))
        asyncio.run(out.assert_target())

        readings = [p for dst, p in sent if isinstance(p, SingleReading)]
        assert [(r.ChannelName, r.Value) for r in readings] == [
            (name, out.power_on_level),
            (name, DISPATCH_VOLTS_TIMES_TEN),
        ]
        assert BUS_NAME not in {dst for dst, _ in sent}
        assert not [p for dst, p in sent if dst == "warning"]


def test_a_board_that_is_not_simulated_has_its_dac_behind_each_output(tmp_path: Path) -> None:
    layout = tmp_path / "layout.json"
    layout.write_text(
        (CONFIG / "gw.nolan.layout.json").read_text().replace('"SimGw108"', '"Gw108RevB"')
    )
    settings = ScadaApp.get_settings()
    settings.paths.hardware_layout = layout
    settings.paths.operational_params = CONFIG / "gw.nolan.operational.params.json"
    drive = ScadaApp(app_settings=settings).plant.device(NODE, LevelDrive)

    assert isinstance(drive, I2cDacDrive)
    assert (drive.at.dac.I2cAddress, drive.at.dac.MuxName, drive.at.channel) == (
        DAC_ADDRESS,
        MUX_NAME,
        CHANNEL_C,
    )


def test_a_drive_whose_bus_never_answers_says_so_and_does_not_raise(rig) -> None:
    out, _, _ = rig
    drive = out.drive
    drive.bus.timeout_s = 0.01
    out._send_to = lambda dst, payload, src=None: None

    level_set = asyncio.run(drive.set(DISPATCH_VOLTS_TIMES_TEN))
    assert level_set.held is None
    assert [(s.summary, s.details, s.streak) for s in level_set.said] == [
        (
            "i2c-dac-write-failed",
            f"volts x10 {DISPATCH_VOLTS_TIMES_TEN} (code {DISPATCH_RAW}): bus op timeout",
            True,
        )
    ]
    prepared = asyncio.run(drive.prepare(C_VOLTS_TIMES_TEN))
    assert prepared == Prepared(
        False, tuple(prepared.said), ""
    ) and [s.summary for s in prepared.said] == ["i2c-dac-eeprom-read-failed"]
    assert asyncio.run(KeptLevelDrive().set(7)) == LevelSet(7, ())
