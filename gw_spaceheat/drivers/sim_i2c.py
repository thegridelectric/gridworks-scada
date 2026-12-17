"""Fake-chip i2c backend: the register-level fidelity dial.

Presents the smbus2 subset the I2cBus actor uses (byte + big-endian block
ops) over a per-address register store, so the real relay/bus/reader actors
run their genuine choreography against a fake board. Addresses registered as
TCA9555 expanders get chip-faithful semantics: power-on-reset defaults
(outputs 0xFF, config 0xFF = all inputs), and input ports that mirror the
output flip-flops ONLY where the config register says output — a floating
(input-configured) pin reads the float level, which is how the 07-16 field
incident's "writes read back fine while pins float" behavior reproduces.
Addresses registered as PCF8575 expanders are a register-less sixteen-bit
port: a two-byte write sets it, a two-byte read returns it, power-on is
all-high.

Fault injection is the chaos lever: EIO per address (transient count or
permanent) and garbled reads (bit-flipped data for N reads).
"""

import time
from errno import EIO

from drivers import ads1115, mcp4728, tca9555

# What every simulated thermistor channel reads. The figure the reader's
# former in-actor sim branch returned, kept so a sim boot classifies the
# same way it always did.
SIM_THERMISTOR_VOLTS = 0.2
# That figure as the conversion register holds it, one LSB being 125 µV.
SIM_THERMISTOR_RAW = int(SIM_THERMISTOR_VOLTS * 32768 / ads1115.FULL_SCALE_VOLTS)


class SimTca9555:
    """One expander's register file with chip-faithful input-port reads."""

    FLOAT_LEVEL = 0

    def __init__(self) -> None:
        self.power_on_reset()

    def power_on_reset(self) -> None:
        self.registers: dict[int, int] = {
            tca9555.INPUT_PORT_0: 0x00,
            tca9555.INPUT_PORT_1: 0x00,
            tca9555.OUTPUT_PORT_0: 0xFF,
            tca9555.OUTPUT_PORT_1: 0xFF,
            4: 0x00,  # polarity inversion ports, untouched by our code
            5: 0x00,
            tca9555.CONFIG_PORT_0: 0xFF,
            tca9555.CONFIG_PORT_1: 0xFF,
        }

    def read(self, register: int) -> int:
        if register in (tca9555.INPUT_PORT_0, tca9555.INPUT_PORT_1):
            output = self.registers[register + 2]
            config = self.registers[register + 6]
            float_byte = 0xFF if self.FLOAT_LEVEL else 0x00
            # configured-as-output bits (config 0) mirror the flip-flop;
            # input-configured bits (config 1) read the float level
            return (output & ~config & 0xFF) | (float_byte & config)
        return self.registers.get(register, 0)

    def write(self, register: int, value: int) -> None:
        if register in (tca9555.INPUT_PORT_0, tca9555.INPUT_PORT_1):
            return  # input ports are read-only on the chip
        self.registers[register] = value & 0xFF


class SimPcf8575:
    """One PCF8575's quasi-bidirectional port: no registers, one word. A
    read returns what was last written (the relay board's inputs never
    pull a driven pin), power-on reset leaves every pin high."""

    def __init__(self) -> None:
        self.power_on_reset()

    def power_on_reset(self) -> None:
        self.port: list[int] = [0xFF, 0xFF]

    def read_bytes(self, length: int) -> list[int]:
        return list(self.port[:length])

    def write_bytes(self, data: list[int]) -> None:
        for i, value in enumerate(data[:2]):
            self.port[i] = value & 0xFF


class SimMcp4728:
    """One MCP4728's four channels, modeling the three operations the DAC
    writer uses: Multi-Write (0x40 family — input register only), Single
    Write (0x58 family — input register AND EEPROM), and the 24-byte
    sequential read. Each channel holds (value, vref, gain) for both the
    input register and EEPROM; power-on loads the input register from
    EEPROM, as the chip does."""

    def __init__(self) -> None:
        # channel index -> [value 0-4095, vref 0|1, gain 0|1]
        self.eeprom: dict[int, list[int]] = {c: [0, 0, 0] for c in range(4)}
        self.register: dict[int, list[int]] = {c: [0, 0, 0] for c in range(4)}
        # channel -> (pending eeprom entry, monotonic ready time): the
        # chip's ~50 ms EEPROM write cycle, during which reads return the
        # OLD data (the 2026-08-12 bench finding — an immediate re-verify
        # after Single Write reads stale EEPROM)
        self._pending_eeprom: dict[int, tuple[list[int], float]] = {}

    def _settle_eeprom(self) -> None:
        now = time.monotonic()
        for channel in [
            c for c, (_, ready) in self._pending_eeprom.items() if now >= ready
        ]:
            self.eeprom[channel] = self._pending_eeprom.pop(channel)[0]

    def power_on_reset(self) -> None:
        self._settle_eeprom()
        self.register = {c: list(v) for c, v in self.eeprom.items()}

    def write(self, command: int, data: list[int]) -> None:
        self._settle_eeprom()
        base = command & 0xF8
        channel = (command >> 1) & 0x03
        if base == mcp4728.MULTI_WRITE_BASE:
            self.register[channel] = list(mcp4728.decode_data(data[0], data[1]))
        elif base == mcp4728.SINGLE_WRITE_BASE:
            decoded = list(mcp4728.decode_data(data[0], data[1]))
            self.register[channel] = list(decoded)
            self._pending_eeprom[channel] = (
                list(decoded),
                time.monotonic() + mcp4728.EEPROM_WRITE_TIME_S,
            )
        # other command families are not modeled

    def read_bytes(self, length: int) -> list[int]:
        """The chip's sequential read: per channel, 3 bytes of input
        register then 3 bytes of EEPROM (status byte 0 — parsers use the
        two data bytes). A channel mid-EEPROM-write reports its old data."""
        self._settle_eeprom()
        out: list[int] = []
        for channel in range(4):
            for entry in (self.register[channel], self.eeprom[channel]):
                hi, lo = mcp4728.encode_data(entry[0], entry[1], entry[2])
                out.extend([0x00, hi, lo])
        return out[:length]


class SimAds1115:
    """One ADS1115's single-shot dance over the big-endian block ops: a
    config write starts a conversion, the config reads back as written
    (conversion complete, OS set), and the conversion register holds
    SIM_THERMISTOR_VOLTS whatever the mux."""

    POR_DEFAULT_CONFIG = 0x8583

    def __init__(self) -> None:
        self.config = self.POR_DEFAULT_CONFIG
        # A settable sequence of conversion-register words, consumed one per
        # read; empty means every read returns SIM_THERMISTOR_RAW.
        self.codes: list[int] = []

    def write(self, register: int, data: list[int]) -> None:
        if register == ads1115.CONFIG_REG and len(data) >= 2:
            self.config = (data[0] << 8) | data[1]

    def read(self, register: int, length: int) -> list[int]:
        if register == ads1115.CONFIG_REG:
            word = self.config
        elif register == ads1115.CONVERSION_REG:
            word = self.codes.pop(0) if self.codes else SIM_THERMISTOR_RAW
        else:
            word = 0
        return [(word >> 8) & 0xFF, word & 0xFF][:length]


class SimI2c:
    """smbus2-surface fake bus: SimTca9555 at TCA9555 expander addresses,
    SimPcf8575 at PCF8575 expander addresses, optional SimMcp4728s behind a
    TCA9548A-style mux or directly at their own addresses, SimAds1115 at
    thermistor ADC addresses, a plain register store elsewhere. Not
    thread-safe; the I2cBus actor serializes."""

    def __init__(
        self,
        expander_addresses: tuple[int, ...] = (),
        pcf8575_addresses: tuple[int, ...] = (),
        mux_address: int | None = None,
        dac_address: int | None = None,
        dac_mux_channels: tuple[int, ...] = (),
        dac_addresses: tuple[int, ...] = (),
        adc_addresses: tuple[int, ...] = (),
    ) -> None:
        self.expanders: dict[int, SimTca9555] = {
            addr: SimTca9555() for addr in expander_addresses
        }
        self.pcf8575s: dict[int, SimPcf8575] = {
            addr: SimPcf8575() for addr in pcf8575_addresses
        }
        self.adcs: dict[int, SimAds1115] = {
            addr: SimAds1115() for addr in adc_addresses
        }
        self.mux_address = mux_address
        self.dac_address = dac_address
        self.mux_select: int = 0
        self.dacs: dict[int, SimMcp4728] = {
            channel: SimMcp4728() for channel in dac_mux_channels
        }
        # DACs on the bus itself (no mux), by address
        self.muxless_dacs: dict[int, SimMcp4728] = {
            addr: SimMcp4728() for addr in dac_addresses
        }
        self.registers: dict[tuple[int, int], int] = {}
        # address -> remaining EIO count; None = fail until cleared
        self._faults: dict[int, int | None] = {}
        # address -> remaining garbled-read count
        self._garbles: dict[int, int] = {}

    def _routed_dac(self) -> SimMcp4728:
        """The DAC the current mux selection routes to; a bus with no
        single selected, present channel behaves as an absent device."""
        selected = [c for c in self.dacs if self.mux_select == (1 << c)]
        if len(selected) != 1:
            raise OSError(EIO, "no single DAC behind current mux selection")
        return self.dacs[selected[0]]

    # ---- fault injection ----

    def inject_fault(self, address: int, count: int | None = None) -> None:
        """Ops on the address raise EIO `count` times (None = until
        clear_faults) — the dac3 failure shapes."""
        self._faults[address] = count

    def inject_read_garble(self, address: int, count: int = 1) -> None:
        """The next `count` reads on the address return bit-flipped data —
        the single-garbled-read shape the confirm re-read guard exists for."""
        self._garbles[address] = count

    def clear_faults(self) -> None:
        self._faults.clear()
        self._garbles.clear()

    def power_on_reset(self, address: int) -> None:
        """Simulate the OPS-452 mid-run reset on one expander."""
        if address in self.pcf8575s:
            self.pcf8575s[address].power_on_reset()
            return
        self.expanders[address].power_on_reset()

    # ---- fault plumbing ----

    def _check_fault(self, address: int) -> None:
        if address not in self._faults:
            return
        remaining = self._faults[address]
        if remaining is None:
            raise OSError(EIO, "simulated permanent i2c fault")
        if remaining > 0:
            self._faults[address] = remaining - 1
            raise OSError(EIO, "simulated transient i2c fault")
        del self._faults[address]

    def _garble(self, address: int, value: int) -> int:
        remaining = self._garbles.get(address, 0)
        if remaining > 0:
            self._garbles[address] = remaining - 1
            return value ^ 0xFF
        return value

    # ---- the smbus2 subset the I2cBus actor uses ----

    def write_byte(self, address: int, value: int) -> None:
        self._check_fault(address)
        if address == self.mux_address:
            self.mux_select = value & 0xFF
            return
        self.registers[(address, -1)] = value & 0xFF

    def read_bytes(self, address: int, length: int) -> list[int]:
        """Bare sequential receive (the real backend's i2c_rdwr read)."""
        self._check_fault(address)
        if address == self.dac_address:
            values = self._routed_dac().read_bytes(length)
        elif address in self.muxless_dacs:
            values = self.muxless_dacs[address].read_bytes(length)
        elif address in self.pcf8575s:
            values = self.pcf8575s[address].read_bytes(length)
        else:
            values = [
                self.registers.get((address, i), 0) for i in range(length)
            ]
        return [self._garble(address, v) for v in values]

    def write_bytes(self, address: int, data: list[int]) -> None:
        """Bare sequential send (the real backend's i2c_rdwr write): the
        PCF8575 port word, or a plain store elsewhere."""
        self._check_fault(address)
        if address in self.pcf8575s:
            self.pcf8575s[address].write_bytes(data)
            return
        for i, value in enumerate(data):
            self.registers[(address, i)] = value & 0xFF

    def read_byte_data(self, address: int, register: int) -> int:
        self._check_fault(address)
        if address in self.expanders:
            value = self.expanders[address].read(register)
        else:
            value = self.registers.get((address, register), 0)
        return self._garble(address, value)

    def write_byte_data(self, address: int, register: int, value: int) -> None:
        self._check_fault(address)
        if address in self.expanders:
            self.expanders[address].write(register, value)
        else:
            self.registers[(address, register)] = value & 0xFF

    def read_i2c_block_data(
        self, address: int, register: int, length: int
    ) -> list[int]:
        self._check_fault(address)
        if address in self.expanders:
            values = [
                self.expanders[address].read(register + i)
                for i in range(length)
            ]
        elif address in self.adcs:
            values = self.adcs[address].read(register, length)
        else:
            values = [
                self.registers.get((address, register + i), 0)
                for i in range(length)
            ]
        return [self._garble(address, v) for v in values]

    def write_i2c_block_data(
        self, address: int, register: int, data: list[int]
    ) -> None:
        self._check_fault(address)
        if address in self.expanders:
            for i, value in enumerate(data):
                self.expanders[address].write(register + i, value)
        elif address == self.dac_address:
            self._routed_dac().write(register, data)
        elif address in self.muxless_dacs:
            self.muxless_dacs[address].write(register, data)
        elif address in self.adcs:
            self.adcs[address].write(register, data)
        else:
            for i, value in enumerate(data):
                self.registers[(address, register + i)] = value & 0xFF
