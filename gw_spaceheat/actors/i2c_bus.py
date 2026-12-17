import asyncio
import time
from typing import Any, Literal, Optional, Sequence

from gwproto.message import Message
from gwproactor import MonitoredName
from gwproactor.message import PatInternalWatchdogMessage
from pydantic import BaseModel
from result import Ok, Err, Result

from actors.sh_node_actor import ShNodeActor
from drivers import tca9555
from drivers.sim_i2c import SimI2c
from scada_app_interface import ScadaAppInterface

from gwsproto.data_classes.components import I2cRelayComponent
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.enums import I2cExpanderType, I2cOperation, LogLevel
from gwsproto.property_format import NonNegativeInt, PascalCase
from gwsproto.named_types import (
    Glitch,
    I2cMux,
    I2cReadBit,
    I2cReadBurst,
    I2cReadBytes,
    I2cReadReg,
    I2cResult,
    I2cWriteBit,
    I2cWriteByte,
    I2cWriteReg,
)


class ExpanderReinitialized(BaseModel):
    """Process-internal notice from the bus actor to the i2c relay actors:
    the expander at I2cAddress lost and regained its configuration (the
    OPS-452 reset, just repaired), so re-assert your target NOW rather than
    at the next verify pass — 0x21 carries the critical cooling actuators.
    Never crosses the broker: an intra-app signal (the
    PatInternalWatchdogMessage family), not a sema word — the TypeName
    exists only to satisfy the message envelope."""

    I2cAddress: NonNegativeInt
    TypeName: Literal["expander.reinitialized"] = "expander.reinitialized"


class ExpanderCheckRequested(BaseModel):
    """Process-internal request from an i2c relay actor to the bus actor:
    an actuation on the expander at I2cAddress just failed (write error,
    readback error or readback mismatch), so run the config-register reset
    check for that expander now rather than at the next heartbeat. The
    mirror of ExpanderReinitialized; never crosses the broker."""

    I2cAddress: NonNegativeInt
    TypeName: Literal["expander.check.requested"] = "expander.check.requested"


class I2cBus(ShNodeActor):
    """
    Exclusive serialized executor for a single named I2C bus.

    All I2C-backed components must route bus operations through this actor;
    each `I2cResult` returns to the requesting node (`Header.Src`).

    Owns the OPS-452 expander guard: adopt-or-init at boot (ops error
    "initializing" until it completes), a config-register reset check each
    heartbeat and on a relay's request after a failed actuation, with
    clear-then-configure repair.

    2-byte register operations are big-endian (register devices like the
    ADS1115 present their 16-bit registers high byte first), NOT SMBus
    little-endian word order — hence block ops, never `read_word_data`.
    """

    BUS_LOOP_S = 60

    def __init__(self, name: str, services: ScadaAppInterface):
        super().__init__(name, services)

        self.bus_name = self.node.name

        # The board's expanders by resolved address (fixed on the record or
        # field-chosen on the component), and which of them are TCA9555s:
        # the register-file init and reset guard apply to those alone; a
        # PCF8575 has no configuration register to clear or watch.
        board = self.layout.scada_board()
        # This actor drives one adapter, the record's one BusList entry,
        # never a literal. A record may declare several buses; until each
        # bus node binds to its own entry, a board with more than one has
        # no rule for which this actor opens, so it fails the boot.
        if len(board.device_type.BusList) != 1:
            raise ValueError(
                f"{self.bus_name}: {board.device_type.DeviceType} declares "
                f"{len(board.device_type.BusList)} buses in BusList; this bus "
                "actor drives exactly one and has no rule for which to open"
            )
        self.bus_number: int = board.device_type.BusList[0].BusNumber
        self._expander_types: dict[int, I2cExpanderType] = {
            board.expander_address(expander): expander.ExpanderType
            for expander in board.device_type.Expanders
        }
        self._expander_addresses: tuple[int, ...] = tuple(
            address
            for address, expander_type in self._expander_types.items()
            if expander_type == I2cExpanderType.Tca9555
        )
        # The board's muxes by name: a muxed op names its mux in the
        # record's words and the actor opens the channel.
        self._muxes: dict[PascalCase, I2cMux] = {m.MuxName: m for m in board.device_type.Muxes}
        self._guard_pending = False
        # Expander addresses with a requested reset check in flight; a
        # burst of failing relays on one expander produces one check.
        self._checks_in_flight: set[int] = set()

        # The relays to poke for immediate re-assert after a reset repair.
        # Each filters by its own expander address.
        self._i2c_relay_nodes = [
            n
            for n in self.layout.nodes.values()
            if isinstance(n.component, I2cRelayComponent)
        ]

        self.i2c: Optional[Any] = None
        self._stop_requested = False

        # Backend selection happens exactly once, here, from the layout:
        # the board record's DeviceType says whether the silicon is real
        # (Gw108RevB) or simulated (SimGw108). Never from a runtime flag.
        if board.simulated:
            record = board.device_type
            self.i2c = SimI2c(
                expander_addresses=self._expander_addresses,
                pcf8575_addresses=tuple(
                    address
                    for address, expander_type in self._expander_types.items()
                    if expander_type == I2cExpanderType.Pcf8575
                ),
                mux_address=record.Muxes[0].I2cAddress if record.Muxes else None,
                dac_address=next(
                    (d.I2cAddress for d in record.Dacs if d.MuxName is not None),
                    None,
                ),
                dac_mux_channels=tuple(
                    d.MuxChannel for d in record.Dacs if d.MuxChannel is not None
                ),
                dac_addresses=tuple(
                    d.I2cAddress for d in record.Dacs if d.MuxName is None
                ),
                adc_addresses=tuple(a.I2cAddress for a in record.ThermistorAdcs),
            )
        else:
            try:
                import smbus2
                self.i2c = smbus2.SMBus(self.bus_number)
            except Exception as e:
                self.i2c = None
                self._send_glitch(
                    "i2c-bus-init-failed", str(e), LogLevel.Critical
                )

    def _send_glitch(self, summary: str, details: str, level: LogLevel) -> None:
        self._send_to(
            self.ltn,
            Glitch(
                FromGNodeAlias=self.layout.scada_g_node_alias,
                Node=self.name,
                Type=level,
                Summary=summary,
                Details=details,
            ),
        )

    def process_message(self, message: Message) -> Result[bool, BaseException]:
        payload = message.Payload

        reply_to = self.layout.node(message.Header.Src)
        if reply_to is None:
            return Err(
                ValueError(
                    f"I2cBus {self.name} received {type(payload).__name__} from "
                    f"unknown node {message.Header.Src}"
                )
            )

        if isinstance(payload, I2cWriteBit):
            return self._handle_write_bit(payload, reply_to)

        if isinstance(payload, I2cReadBit):
            return self._handle_read_bit(payload, reply_to)

        if isinstance(payload, I2cWriteReg):
            return self._handle_write_reg(payload, reply_to)

        if isinstance(payload, I2cReadReg):
            return self._handle_read_reg(payload, reply_to)

        if isinstance(payload, I2cWriteByte):
            return self._handle_write_byte(payload, reply_to)

        if isinstance(payload, I2cReadBytes):
            return self._handle_read_bytes(payload, reply_to)

        if isinstance(payload, I2cReadBurst):
            return self._handle_read_burst(payload, reply_to)

        if isinstance(payload, ExpanderCheckRequested):
            return self._handle_check_request(payload, reply_to)

        return Err(
            ValueError(
                f"I2cBus {self.name} received unexpected payload {type(payload)}"
            )
        )

    def _reply(
        self,
        reply_to: ShNode,
        bus: str,
        trigger_id: str,
        operation: I2cOperation,
        value: int | None,
        error: str | None,
        bytes_: list[int] | None = None,
        burst: tuple[int, list[int], list[int]] | None = None,
    ) -> Result[bool, BaseException]:
        start_ms, offsets_us, values = burst if burst is not None else (None, None, None)
        self._send_to(
            reply_to,
            I2cResult(
                Bus=bus,
                Operation=operation,
                Value=value if error is None else None,
                Bytes=bytes_ if error is None else None,
                StartUnixMs=start_ms if error is None else None,
                OffsetsUs=offsets_us if error is None else None,
                Values=values if error is None else None,
                Success=error is None,
                Error=error,
                CreatedMs=int(time.time() * 1000),
                TriggerId=trigger_id,
            ),
        )
        return Ok(True)

    def _op_error(self, bus: str) -> str | None:
        if bus != self.bus_name:
            return f"bus {bus} routed to bus actor {self.bus_name}"
        if self.i2c is None:
            return "no i2c backend"
        if self._guard_pending:
            return "bus initializing: expander guard has not completed"
        return None

    def _handle_write_bit(
        self, cmd: I2cWriteBit, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        value: int | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            a = cmd.Address
            try:
                if self._is_pcf8575(a.I2cAddress):
                    port = self._receive_bytes(a.I2cAddress, 2)
                    port[a.RegisterIndex] = self._set_bit(
                        port[a.RegisterIndex], a.BitIndex, cmd.Value
                    )
                    self._send_bytes(a.I2cAddress, port)
                else:
                    current = self.i2c.read_byte_data(a.I2cAddress, a.RegisterIndex)
                    self.i2c.write_byte_data(
                        a.I2cAddress,
                        a.RegisterIndex,
                        self._set_bit(current, a.BitIndex, cmd.Value),
                    )
                value = cmd.Value
            except Exception as e:
                error = str(e)
        return self._reply(
            reply_to, cmd.Bus, cmd.TriggerId, I2cOperation.WriteBit, value, error
        )

    @staticmethod
    def _set_bit(byte: int, bit_index: int, value: int) -> int:
        if value == 1:
            return byte | (1 << bit_index)
        return byte & ~(1 << bit_index) & 0xFF

    def _is_pcf8575(self, address: int) -> bool:
        return self._expander_types.get(address) == I2cExpanderType.Pcf8575

    def _port_byte(self, address: int, register_index: int) -> int:
        """One byte of a PCF8575's port word: the chip has no registers, so
        a RegisterIndex addresses the low (0) or high (1) byte of the one
        two-byte read."""
        return self._receive_bytes(address, 2)[register_index]

    def _handle_read_bit(
        self, cmd: I2cReadBit, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        value: int | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            a = cmd.Address
            try:
                if self._is_pcf8575(a.I2cAddress):
                    current = self._port_byte(a.I2cAddress, a.RegisterIndex)
                else:
                    current = self.i2c.read_byte_data(a.I2cAddress, a.RegisterIndex)
                value = (current >> a.BitIndex) & 0x01
            except Exception as e:
                error = str(e)
        return self._reply(
            reply_to, cmd.Bus, cmd.TriggerId, I2cOperation.ReadBit, value, error
        )

    def _select_mux(self, cmd: I2cWriteReg | I2cReadBytes | I2cReadBurst) -> str | None:
        """Open the mux channel a muxed op names, checked against the board
        record first; None when the op is not muxed or the channel is open,
        else the error. Nothing goes on the bus for a name or channel the
        record does not have."""
        if cmd.MuxName is None or cmd.MuxChannel is None:
            return None
        mux = self._muxes.get(cmd.MuxName)
        if mux is None:
            return (
                f"mux {cmd.MuxName} is not on the board record "
                f"(muxes: {sorted(self._muxes) or 'none'})"
            )
        if cmd.MuxChannel >= mux.Channels:
            return (
                f"mux {cmd.MuxName} channel {cmd.MuxChannel} is beyond its "
                f"{mux.Channels} channels"
            )
        try:
            self.i2c.write_byte(mux.I2cAddress, 1 << cmd.MuxChannel)
        except Exception as e:
            return f"mux {cmd.MuxName} select failed: {e}"
        return None

    def _handle_write_reg(
        self, cmd: I2cWriteReg, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        value: int | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            error = self._select_mux(cmd)
        if error is None:
            a = cmd.Address
            try:
                if cmd.NumBytes == 1:
                    self.i2c.write_byte_data(a.I2cAddress, a.RegisterIndex, cmd.Value)
                    value = cmd.Value
                else:
                    self.i2c.write_i2c_block_data(
                        a.I2cAddress,
                        a.RegisterIndex,
                        [(cmd.Value >> 8) & 0xFF, cmd.Value & 0xFF],
                    )
                    value = cmd.Value
            except Exception as e:
                error = str(e)
        return self._reply(
            reply_to, cmd.Bus, cmd.TriggerId, I2cOperation.WriteReg, value, error
        )

    def _handle_read_reg(
        self, cmd: I2cReadReg, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        value: int | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            a = cmd.Address
            try:
                if self._is_pcf8575(a.I2cAddress) and cmd.NumBytes == 1:
                    value = self._port_byte(a.I2cAddress, a.RegisterIndex)
                elif cmd.NumBytes == 1:
                    value = self.i2c.read_byte_data(a.I2cAddress, a.RegisterIndex)
                else:
                    b = self.i2c.read_i2c_block_data(a.I2cAddress, a.RegisterIndex, 2)
                    value = (b[0] << 8) | b[1]
            except Exception as e:
                error = str(e)
        return self._reply(
            reply_to, cmd.Bus, cmd.TriggerId, I2cOperation.ReadReg, value, error
        )

    def _handle_write_byte(
        self, cmd: I2cWriteByte, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        value: int | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            try:
                self.i2c.write_byte(cmd.I2cAddress, cmd.Value)
                value = cmd.Value
            except Exception as e:
                error = str(e)
        return self._reply(
            reply_to, cmd.Bus, cmd.TriggerId, I2cOperation.WriteByte, value, error
        )

    def _receive_bytes(self, address: int, num_bytes: int) -> list[int]:
        """Bare sequential receive — no register pointer. Two genuine
        implementations: the sim backend reads its register model directly;
        smbus2 needs an i2c_rdwr read message (read_i2c_block_data would
        send a command byte first, which is a different wire protocol)."""
        if isinstance(self.i2c, SimI2c):
            return self.i2c.read_bytes(address, num_bytes)
        import smbus2
        msg = smbus2.i2c_msg.read(address, num_bytes)
        self.i2c.i2c_rdwr(msg)
        return list(msg)

    def _send_bytes(self, address: int, data: list[int]) -> None:
        """Bare sequential send — no register pointer; the PCF8575 port
        write. Same two implementations as _receive_bytes."""
        if isinstance(self.i2c, SimI2c):
            self.i2c.write_bytes(address, data)
            return
        import smbus2
        self.i2c.i2c_rdwr(smbus2.i2c_msg.write(address, data))

    def _handle_read_bytes(
        self, cmd: I2cReadBytes, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        bytes_: list[int] | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            error = self._select_mux(cmd)
        if error is None:
            try:
                bytes_ = self._receive_bytes(cmd.I2cAddress, cmd.NumBytes)
            except Exception as e:
                error = str(e)
        return self._reply(
            reply_to,
            cmd.Bus,
            cmd.TriggerId,
            I2cOperation.ReadBytes,
            None,
            error,
            bytes_=bytes_,
        )

    def _handle_read_burst(
        self, cmd: I2cReadBurst, reply_to: ShNode
    ) -> Result[bool, BaseException]:
        """Count reads of one register at IntervalUs spacing, inside this one
        message handling: nothing else runs on the bus between two reads.
        A read that raises ends the burst with the index and the error; a
        failed burst reports no samples."""
        burst: tuple[int, list[int], list[int]] | None = None
        error = self._op_error(cmd.Bus)
        if error is None:
            error = self._select_mux(cmd)
        if error is None:
            a = cmd.Address
            offsets_us: list[int] = []
            values: list[int] = []
            start_ms = int(time.time() * 1000)
            t0 = time.perf_counter()
            for i in range(cmd.Count):
                wait = t0 + i * cmd.IntervalUs / 1_000_000 - time.perf_counter()
                if wait > 0:
                    time.sleep(wait)
                offset_us = int((time.perf_counter() - t0) * 1_000_000)
                try:
                    data = self.i2c.read_i2c_block_data(a.I2cAddress, a.RegisterIndex, cmd.NumBytes)
                except Exception as e:
                    error = f"burst read {i} of {cmd.Count} failed: {e}"
                    break
                offsets_us.append(offset_us)
                values.append(int.from_bytes(bytes(data), "big"))
            if error is None:
                burst = (start_ms, offsets_us, values)
        return self._reply(
            reply_to,
            cmd.Bus,
            cmd.TriggerId,
            I2cOperation.ReadBurst,
            None,
            error,
            burst=burst,
        )

    # ---- the OPS-452 expander guard ----

    def _read_config_regs(self, address: int) -> tuple[int, int]:
        return (
            self.i2c.read_byte_data(address, tca9555.CONFIG_PORT_0),
            self.i2c.read_byte_data(address, tca9555.CONFIG_PORT_1),
        )

    def _clear_then_configure(self, address: int) -> None:
        """The mandatory init order (the 07-18 POR experiment): POR outputs
        are all-1s, so configuring before clearing would drive every relay
        ON."""
        for register in (
            tca9555.OUTPUT_PORT_0,
            tca9555.OUTPUT_PORT_1,
            tca9555.CONFIG_PORT_0,
            tca9555.CONFIG_PORT_1,
        ):
            self.i2c.write_byte_data(address, register, 0x00)

    def _register_snapshot(self) -> str:
        """Full forensic dump of every expander — logged with a reset
        Critical so the evidence lives in the glitch, not in ad-hoc reads."""
        parts = []
        for address in self._expander_addresses:
            try:
                parts.append(
                    f"0x{address:02x}["
                    f"in0={self.i2c.read_byte_data(address, tca9555.INPUT_PORT_0):08b}"
                    f" in1={self.i2c.read_byte_data(address, tca9555.INPUT_PORT_1):08b}"
                    f" out2={self.i2c.read_byte_data(address, tca9555.OUTPUT_PORT_0):08b}"
                    f" out3={self.i2c.read_byte_data(address, tca9555.OUTPUT_PORT_1):08b}"
                    f" cfg6={self.i2c.read_byte_data(address, tca9555.CONFIG_PORT_0):08b}"
                    f" cfg7={self.i2c.read_byte_data(address, tca9555.CONFIG_PORT_1):08b}]"
                )
            except Exception as e:  # noqa: PERF203
                parts.append(f"0x{address:02x}[read failed: {e}]")
        return " ".join(parts)

    async def _init_expanders(self) -> None:
        """Adopt-or-init at boot: config regs already all-outputs is a warm
        takeover (a running hack or a restart left the outputs driving —
        leave them, so relay pin-adoption inherits latched holds); anything
        else is POR or damage — clear-then-configure to safe-off."""
        try:
            for address in self._expander_addresses:
                try:
                    cfg0, cfg1 = self._read_config_regs(address)
                except Exception as e:
                    self._send_glitch(
                        "i2c-expander-init-failed",
                        f"0x{address:02x}: config-register read failed: {e}",
                        LogLevel.Critical,
                    )
                    continue
                if cfg0 == 0 and cfg1 == 0:
                    self.log(
                        f"expander 0x{address:02x}: already configured — "
                        "warm takeover, outputs left driving"
                    )
                    continue
                try:
                    self._clear_then_configure(address)
                    self._send_glitch(
                        "i2c-expander-initialized",
                        f"0x{address:02x} config regs were "
                        f"0x{cfg0:02x}/0x{cfg1:02x} (POR or damage); cleared "
                        "to safe-off and configured as outputs",
                        LogLevel.Warning,
                    )
                except Exception as e:
                    self._send_glitch(
                        "i2c-expander-init-failed",
                        f"0x{address:02x}: clear-then-configure failed: {e}",
                        LogLevel.Critical,
                    )
        finally:
            self._guard_pending = False

    def _handle_check_request(
        self, request: ExpanderCheckRequested, requester: ShNode
    ) -> Result[bool, BaseException]:
        """A relay met a failed actuation: check its expander now. One check
        per expander at a time; a burst of failing relays joins the one in
        flight. Declined while the boot guard runs (the guard is the check)
        and for an address with no configuration register to read."""
        address = request.I2cAddress
        if self.i2c is None or self._guard_pending:
            return Ok(False)
        if address not in self._expander_addresses:
            self.log(
                f"check requested by {requester.name} for 0x{address:02x}, "
                "not a TCA9555 on this bus"
            )
            return Ok(False)
        if address in self._checks_in_flight:
            return Ok(True)
        self._checks_in_flight.add(address)
        task = asyncio.create_task(
            self._check_expander(address),
            name=f"i2c-bus-check-0x{address:02x}",
        )
        task.add_done_callback(
            lambda _t, a=address: self._checks_in_flight.discard(a)
        )
        self.services.add_task(task)
        return Ok(True)

    async def _check_expanders(self) -> None:
        """The heartbeat reset guard over every expander on the bus."""
        for address in self._expander_addresses:
            await self._check_expander(address)

    async def _check_expander(self, address: int) -> None:
        """The reset check for one expander: any nonzero config bit means
        our outputs are not driving. Confirm with a second read 0.5 s later
        so a single garbled read cannot fire a false Critical or a repair.
        A reset is repaired and every relay on the expander is told to
        re-assert."""
        try:
            cfg0, cfg1 = self._read_config_regs(address)
        except Exception as e:
            self._send_glitch(
                "i2c-expander-check-failed",
                f"0x{address:02x}: config-register read failed: {e}",
                LogLevel.Warning,
            )
            return
        if cfg0 == 0 and cfg1 == 0:
            return
        await asyncio.sleep(0.5)
        try:
            cfg0, cfg1 = self._read_config_regs(address)
        except Exception as e:
            self._send_glitch(
                "i2c-expander-check-failed",
                f"0x{address:02x}: confirm re-read failed: {e}",
                LogLevel.Warning,
            )
            return
        if cfg0 == 0 and cfg1 == 0:
            self.log(
                f"expander 0x{address:02x}: config-register read glitch "
                "— nonzero once, clean on confirm re-read (not a reset)"
            )
            return
        self._send_glitch(
            "i2c-expander-reset",
            f"0x{address:02x} config regs 0x{cfg0:02x}/0x{cfg1:02x} — "
            "pins floating (the OPS-452 signature). Re-initializing; "
            "relays on the expander re-assert now. Registers at "
            f"detection: {self._register_snapshot()}",
            LogLevel.Critical,
        )
        try:
            self._clear_then_configure(address)
            self.log(f"expander 0x{address:02x} re-initialized")
        except Exception as e:
            self._send_glitch(
                "i2c-expander-reinit-failed",
                f"0x{address:02x}: {e}",
                LogLevel.Critical,
            )
            return
        for node in self._i2c_relay_nodes:
            self._send_to(node, ExpanderReinitialized(I2cAddress=address))

    @property
    def monitored_names(self) -> Sequence[MonitoredName]:
        return [MonitoredName(self.name, self.BUS_LOOP_S * 2)]

    def start(self) -> None:
        if self._expander_addresses and self.i2c is not None:
            self._guard_pending = True
            self.services.add_task(
                asyncio.create_task(
                    self._init_expanders(), name="i2c-bus-init-guard"
                )
            )
        self.services.add_task(
            asyncio.create_task(self._heartbeat(), name="i2c-bus-heartbeat")
        )

    async def _heartbeat(self) -> None:
        while not self._stop_requested:
            self._send(PatInternalWatchdogMessage(src=self.name))
            if (
                not self._guard_pending
                and self.i2c is not None
                and self._expander_addresses
            ):
                await self._check_expanders()
            await asyncio.sleep(self.BUS_LOOP_S)

    def stop(self) -> None:
        self._stop_requested = True

    async def join(self) -> None:
        ...
