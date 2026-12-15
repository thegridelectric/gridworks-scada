"""The LTN reads the store's tank count off the layout.lite it receives."""
import json
from pathlib import Path

from gwsproto.data_classes.layout_lite_dc import LayoutLiteDc
from gwsproto.named_types import LayoutLite, ResidentialTouTariff


CONFIG = Path(__file__).parent.parent / "config"
TARIFF = json.loads((CONFIG / "gw.nolan.operational.params.json").read_text())["Tariff"]


def node(name: str, actor_class: str) -> dict:
    return {
        "ActorClass": actor_class,
        "ActorHierarchyName": "s" if name == "s" else f"s.{name}",
        "DisplayName": name,
        "Name": name,
        "ShNodeId": f"00000000-0000-4000-8000-00000000000{len(name)}",
        "TypeName": "spaceheat.node.gt",
        "Version": "303",
    }


def test_layout_lite_dc_counts_store_tanks_from_sh_nodes() -> None:
    gt = LayoutLite(
        FromGNodeAlias="hw1.isone.me.versant.keene.beech.scada",
        CreatedMs=1728651445746,
        MessageId="1302c0f8-1983-43b2-90d2-61678d731db3",
        HardwareLayoutTypeName="gw.house0.layout",
        ZoneList=[],
        CriticalZoneList=[],
        ShNodes=[
            node("s", "PrimaryScada"),
            node("tank1", "ApiTankModule"),
            node("tank2", "ApiTankModule"),
        ],
        DataChannels=[],
        DerivedChannels=[],
        StateMachines=[],
        Tariff=ResidentialTouTariff.model_validate(TARIFF),
    )
    assert LayoutLiteDc(gt).total_store_tanks == 2
    assert LayoutLiteDc(gt.model_copy(update={"ShNodes": [gt.ShNodes[0]]})).total_store_tanks == 0
