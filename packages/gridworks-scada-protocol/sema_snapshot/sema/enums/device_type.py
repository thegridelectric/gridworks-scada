from enum import auto

from sema_snapshot.sema.enums.gw_str_enum import SemaEnum


class DeviceType(SemaEnum):
    """Sema: https://schemas.electricity.works/enums/gw1.device.type/000"""

    EgaugePowerMeter = auto()
    GridworksTsnap1ScadaBoard = auto()
    HubitatC7Hub = auto()
    Amphenol10kThermistor = auto()
    OmegaFtb8010FlowMeter = auto()
    HoneywellT6Thermostat = auto()
    TewaThermistor = auto()
    EkmFlowMeter = auto()
    KridaDoubleRelayBoard16 = auto()
    GridworksPicoFlowHall = auto()
    GridworksPicoFlowReed = auto()
    SaierFlowSensor = auto()
    DfrobotDualAnalogOut = auto()
    GridworksTankModule3 = auto()
    Gw101 = auto()
    Gw108RevB = auto()
    AbstractWebServer = auto()
    Gw108I2cRelay = auto()
    Gw108GpioRelay = auto()
    SamsungAE055FCYDCG = auto()
    SamsungAE055FEYMCG = auto()
    Gw108Adc = auto()
    MitsubishiWUZSA48NMZ = auto()
    MitsubishiERSFNM6E = auto()
    LGARUM048GSS5 = auto()
    LGARNH423K3A4 = auto()
    SamsungAM048TXMDCH = auto()
    SamsungAM048CNBFCB = auto()
    ArcticMAHRW030ZA = auto()
    Gw108RevC = auto()
    YhdcSct013100 = auto()
    MagnelabSct0300050 = auto()
    YhdcSct006 = auto()

    @classmethod
    def default(cls) -> "DeviceType":
        return cls.EgaugePowerMeter

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "gw1.device.type"

    @classmethod
    def enum_version(cls) -> str:
        return "000"
