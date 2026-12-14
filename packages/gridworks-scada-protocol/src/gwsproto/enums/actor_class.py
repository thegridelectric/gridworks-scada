from enum import auto

from gwsproto.enums.gw_str_enum import SemaEnum


class ActorClass(SemaEnum):
    """Sema: https://schemas.electricity.works/enums/gw1.actor.class/015"""

    NoActor = auto()
    PrimaryScada = auto()
    SecondaryScada = auto()
    PowerMeter = auto()  # Primary power meter
    LocalControl = auto()
    LeafAlly = auto()
    DerivedGenerator = auto()
    FiveVBoss = auto()
    PicoCycler = auto()
    HpBoss = auto()
    I2cRelayMultiplexer = auto()
    I2cZeroTenMultiplexer = auto()
    Hubitat = auto()
    Relay = auto()
    MultipurposeSensor = auto()
    HoneywellThermostat = auto()
    ApiTankModule = auto()
    ApiFlowModule = auto()
    ZeroTenOutputer = auto()
    ApiBtuMeter = auto()
    SiegLoop = auto()
    GpioSensor = auto()
    I2cBus = auto()
    I2cRelayBoard = auto()
    I2cThermistorReader = auto()
    SimSensorActor = auto()
    SimRelayActor = auto()
    I2cDacWriter = auto()
    HpTwin = auto()
    HpWatch = auto()
    ColdWatch = auto()
    I2cCtReader = auto()

    @classmethod
    def default(cls) -> "ActorClass":
        return cls.NoActor

    @classmethod
    def values(cls) -> list[str]:
        return [elt.value for elt in cls]

    @classmethod
    def enum_name(cls) -> str:
        return "gw1.actor.class"

    @classmethod
    def enum_version(cls) -> str:
        return "015"
