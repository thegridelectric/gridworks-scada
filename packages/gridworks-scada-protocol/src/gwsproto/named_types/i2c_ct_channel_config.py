from typing import Literal

from pydantic import PositiveFloat

from gwsproto.enums import I2cAdcChannel
from gwsproto.property_format import SpaceheatName
from gwsproto.type_helpers.gwsproto_sema_type import GwsprotoSemaType


class I2cCtChannelConfig(GwsprotoSemaType):
    """Sema: https://schemas.electricity.works/types/i2c.ct.channel.config/000"""

    ChannelName: SpaceheatName
    AdcChannel: I2cAdcChannel
    VoltsPerAmp: PositiveFloat

    TypeName: Literal["i2c.ct.channel.config"] = "i2c.ct.channel.config"
    Version: Literal["000"] = "000"
