from collections.abc import Sequence
from typing import Literal, Self

from pydantic import PositiveInt, model_validator

from gwsproto.named_types.i2c_ct_channel_config import I2cCtChannelConfig
from gwsproto.property_format import PascalCase
from gwsproto.type_helpers.component_base import BoardResidentComponentBase


class I2cCtReaderComponentGt(BoardResidentComponentBase):
    """Sema: https://schemas.electricity.works/types/i2c.ct.reader.component.gt/000"""

    AdcName: PascalCase
    DataRateSps: PositiveInt
    ConfigList: Sequence[I2cCtChannelConfig]

    TypeName: Literal["i2c.ct.reader.component.gt"] = "i2c.ct.reader.component.gt"
    Version: Literal["000"] = "000"

    @model_validator(mode="after")
    def check_axiom_1(self) -> Self:
        """
        Axiom 1: ChannelNameUniqueness
        Channel names SHALL be unique across the ConfigList.
        """
        channel_names = [config.ChannelName for config in self.ConfigList]
        if len(channel_names) != len(set(channel_names)):
            raise ValueError(
                "Axiom 1 (ChannelNameUniqueness) failed: channel names must be "
                "unique across the ConfigList."
            )
        return self
