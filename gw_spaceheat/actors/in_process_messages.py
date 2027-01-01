"""Messages actors send the scada inside one process. None crosses a
process boundary, so none is a sema word."""

from typing import Literal

from gwsproto.property_format import SpaceheatName
from pydantic import BaseModel


class ChannelSubscribe(BaseModel):
    """The sender asks the scada to forward this channel's readings, and
    its flatline, as they arrive. In-process, with no sema word."""

    ChannelName: SpaceheatName
    TypeName: Literal["channel.subscribe"] = "channel.subscribe"
    Version: Literal["000"] = "000"


class MachineStateSubscribe(BaseModel):
    """The sender asks the scada to forward the states of the machine this
    node reports, as they arrive, starting with the latest one the scada
    holds. The node name rather than the machine's handle, since a handle
    moves with the command tree. In-process, with no sema word."""

    NodeName: SpaceheatName
    TypeName: Literal["machine.state.subscribe"] = "machine.state.subscribe"
    Version: Literal["000"] = "000"


class BreakServiceContract(BaseModel):
    """The cold watch's latch has fired with the stores empty: a critical
    zone has been cold for the whole latch and the buffer (and, at an
    AllTanks house, the store) is empty. A scada holding a dispatch
    contract refuses dispatch with ServiceContractBroken and ends the
    contract. In-process, with no sema word."""

    Cause: str
    TypeName: Literal["break.service.contract"] = "break.service.contract"
    Version: Literal["000"] = "000"


class HeatPumpDown(BaseModel):
    """Local control's heat pump monitor has seen the heat pump called
    without running: the first failure of an outage. A scada holding a
    dispatch contract ends it with ServiceContractBroken. In-process, with no
    sema word."""

    Cause: str
    TypeName: Literal["heat.pump.down"] = "heat.pump.down"
    Version: Literal["000"] = "000"


class HouseCold(BaseModel):
    """The cold watch's latch holds with the stores empty, the same look
    that breaks a dispatch contract, sent on every pass it holds: the
    local control leaves Normal or ScadaBlind for its cold state, and a
    repeat moves nothing. In-process, with no sema word."""

    Cause: str
    TypeName: Literal["house.cold"] = "house.cold"
    Version: Literal["000"] = "000"


class HouseWarm(BaseModel):
    """No critical zone is cold, after a HouseCold: the local control
    leaves its cold state when it is off-peak. In-process, with no sema
    word."""

    TypeName: Literal["house.warm"] = "house.warm"
    Version: Literal["000"] = "000"
