"""sema_to_dc — load the dc layout the scada runs from its authored artifacts.

The gen machinery lives in tlayouts (the authoring home, on the sema snapshot);
scada consumes its two authored artifacts per home:

    gw.house0.layout.json ⊕ gw.operational.params.json
        ──load_layout──▶ HydronicLayout

The layout word decodes to its typed sema word and is handed straight to
`HydronicLayout.from_sema` — the runtime layout holds the word, so there is no
dict round-trip. `assemble_runtime_layout` validates the two assembly checks
against the raw artifacts before decode: assembly coverage (the ops file covers
every channel the static layout declares) and the poll floor (PollPeriodMs ≥
the device type's MinPollPeriodMs; the layout owns the floor, the ops file owns
PollPeriodMs). Capture tuning stays on the ops artifact's CaptureTuningList and
is threaded through (typed) to HydronicLayout.capture_tuning_by_channel.
"""

import json
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from gwsproto.data_classes.hydronic_layout import HydronicLayout
from gwsproto.enums import ActorClass, GNodeClass, SiegLoopStrategy, TaValidationState
from gwsproto.named_types import (
    ElementBackup,
    House0FamilyParams,
    House0NoSiegFamilyParams,
    House0Layout,
    House0NoSiegLayout,
    I2cDacOutputComponentGt,
    NolanFamilyParams,
    NolanLayout,
    OperationalParams,
    PicoTankModuleComponentGt,
    SimPicoTankModuleComponentGt,
    TaDeed,
)
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
)
from gwsproto.property_format import LeftRightDotStr

# The authored static artifact names its sema layout type; dispatch on it.
SemaLayout = House0Layout | House0NoSiegLayout | NolanLayout
SEMA_LAYOUT_BY_TYPENAME: dict[LeftRightDotStr, type[SemaLayout]] = {
    word.type_name_value(): word for word in (House0Layout, House0NoSiegLayout, NolanLayout)
}

# The ONLY layout ⊕ family-params pairings a scada may boot. The operational
# params carry a FamilyParams block whose TypeName names the layout family; a
# crossed pair would tune one family's plant with the other family's knobs.
# The pairing is checked at load and a mismatch refuses the boot outright.
# Keys and values are TypeNames (left.right.dot vocabulary), validated at load.
APPROVED_PAIRS: dict[LeftRightDotStr, LeftRightDotStr] = TypeAdapter(
    dict[LeftRightDotStr, LeftRightDotStr]
).validate_python(
    {
        House0Layout.type_name_value(): House0FamilyParams.type_name_value(),
        House0NoSiegLayout.type_name_value(): House0NoSiegFamilyParams.type_name_value(),
        NolanLayout.type_name_value(): NolanFamilyParams.type_name_value(),
    }
)


def check_approved_pair(layout_type_name: str, family_type_name: str) -> None:
    """Refuse any layout ⊕ family-params pairing outside APPROVED_PAIRS.
    Raises ValueError naming both words and the one partner that is allowed."""
    expected = APPROVED_PAIRS.get(layout_type_name)
    if expected is None:
        raise ValueError(
            f"Layout word {layout_type_name!r} has no approved family-params "
            f"partner. Approved pairs: {APPROVED_PAIRS}."
        )
    if family_type_name != expected:
        raise ValueError(
            f"Mismatched artifact pair: layout {layout_type_name!r} SHALL be paired "
            f"with {expected!r}, got family params {family_type_name!r}. "
            f"Approved pairs: {APPROVED_PAIRS}. Scada will not start."
        )


def check_scada_alias(
    word: SemaLayout, ops_word: OperationalParams
) -> None:
    """The ops word names the Scada it tunes; refuse a pair whose ScadaAlias is
    not the alias of the layout's Scada GNode."""
    layout_aliases = [
        g.Alias for g in word.GNodes if g.GNodeClass == GNodeClass.Scada.value
    ]
    if layout_aliases != [ops_word.ScadaAlias]:
        raise ValueError(
            f"Mismatched artifact pair: operational params ScadaAlias "
            f"{ops_word.ScadaAlias!r} is not the layout's Scada GNode alias "
            f"{layout_aliases}. Scada will not start."
        )


def deed_grants_dispatch(deed: TaDeed | None, layout: HydronicLayout) -> bool:
    """A deed on file grants this terminal asset standing to trade when its
    TaId and TaAlias both name the layout's terminal asset and a TaValidator
    has attested something about it (ValidationState not UnValidated)."""
    if deed is None:
        return False
    if deed.TaId != layout.terminal_asset_g_node_id:
        return False
    if deed.TaAlias != layout.terminal_asset_g_node_alias:
        return False
    return deed.ValidationState != TaValidationState.UnValidated


def zero_ten_power_on_volts_times_ten(ops: OperationalParams, node_name: str) -> int:
    """The power-on level of the 0-10V output driven by `node_name`, in volts
    times ten. Raises when the ops word
    names no level for the node: a DAC-backed output boots only with one."""
    for entry in ops.ZeroTenPowerOnList:
        if entry.NodeName == node_name:
            return entry.PowerOnVoltsTimesTen
    raise ValueError(
        f"{ops.TypeName} carries no zero.ten.power.on entry for {node_name}"
    )


def check_zero_ten_power_on(word: SemaLayout, ops_word: OperationalParams) -> None:
    """The ops word states a power-on level for each 0-10 V output the
    layout drives from a board DAC, and for no other node. Raises naming the
    nodes on one side only: a DAC-backed output boots only with its level,
    and a level for a node the layout does not drive is a typo or a stale
    entry."""
    dac_components = {
        c.ComponentId for c in word.Components if isinstance(c, I2cDacOutputComponentGt)
    }
    layout_outputs = {n.Name for n in word.ShNodes if n.ComponentId in dac_components}
    listed = {entry.NodeName for entry in ops_word.ZeroTenPowerOnList}
    if listed == layout_outputs:
        return
    raise ValueError(
        "ZeroTenPowerOnList does not match the layout's 0-10 V outputs: "
        f"missing {sorted(layout_outputs - listed)}, "
        f"not in the layout {sorted(listed - layout_outputs)}. Scada will not start."
    )


def check_sieg_loop_strategy(ops_word: OperationalParams) -> None:
    """The loader refuses a strategy the scada cannot run yet. Raises on
    LwtControl, which is not built."""
    family = ops_word.FamilyParams
    if (
        isinstance(family, House0FamilyParams)
        and family.SiegLoopStrategy is SiegLoopStrategy.LwtControl
    ):
        raise ValueError(
            f"{family.TypeName} names SiegLoopStrategy LwtControl, which the scada "
            "cannot run."
        )


def check_energized_standby_relays(ops_word: OperationalParams, static: dict[str, Any]) -> None:
    """Every EnergizedStandbyRelays name is a Relay ShNode of the static
    layout whose boot handle sits directly under the tree root: one of the
    relays local control's normal node claims, not a relay under a command
    node (hp-boss, the sieg loop, the pico cycler). Raises on any other name."""
    nodes = {n["Name"]: n for n in static.get("ShNodes") or []}
    for name in ops_word.EnergizedStandbyRelays:
        node = nodes.get(name)
        if node is None or node.get("ActorClass") != ActorClass.Relay.value:
            raise ValueError(
                f"EnergizedStandbyRelays names {name!r}, which is not a Relay ShNode of the layout"
            )
        handle = node.get("Handle") or name
        if handle.count(".") != 1:
            raise ValueError(
                f"EnergizedStandbyRelays names {name!r}, whose boot handle {handle!r} is not "
                "directly under the tree root (a relay under a command node is that node's)"
            )


def check_backup_when_cold(word: SemaLayout, ops_word: OperationalParams) -> None:
    """UsesBackupWhenCold true in the params requires a Backup in the
    layout with InService true, and at a Nolan layout an element backup:
    the Nolan machine has no boiler branch. Raises on a pair that would
    send a cold house to a backup it does not have."""
    if not ops_word.UsesBackupWhenCold:
        return
    backup = word.Hydronic.Backup
    if backup is None:
        raise ValueError(
            "UsesBackupWhenCold is true in the operational params but the layout "
            "declares no Hydronic.Backup"
        )
    if not backup.InService:
        raise ValueError(
            f"UsesBackupWhenCold is true in the operational params but the layout's "
            f"{backup.TypeName} has InService false"
        )
    if isinstance(word, NolanLayout) and not isinstance(backup, ElementBackup):
        raise ValueError(
            f"UsesBackupWhenCold needs an element backup at a Nolan layout, not "
            f"{backup.TypeName}: a Nolan machine has no other backup to go to"
        )


def check_hp_traits(word: SemaLayout) -> None:
    """A Nolan layout's hp-odu device type has an HP_TRAITS row: the
    heat-pump threshold machine runs on its lines whichever local control
    is selected. Raises naming the device type, the supported heat pumps
    and where the row goes."""
    # actors imports this module, so a top-level import of the table would cycle.
    from actors.hp_boss.sensing import HP_TRAITS

    if not isinstance(word, NolanLayout):
        return
    node = next(n for n in word.ShNodes if n.Name == HSNN.hp_odu)
    component = next(c for c in word.Components if c.ComponentId == node.ComponentId)
    if component.DeviceType not in HP_TRAITS:
        raise ValueError(
            f"hp-odu device type {component.DeviceType} has no heat-pump traits; "
            f"supported: {', '.join(sorted(HP_TRAITS))}. Measure the unit and add "
            "its row to HP_TRAITS in actors/hp_boss/sensing.py."
        )


def check_tank_capture_deltas(word: SemaLayout, ops_word: OperationalParams) -> None:
    """A tank pico reads one voltage per depth and reports the depth's
    temperature channel and micro-volt channel together, so the pair has
    one asynchronous trigger: the temperature channel's AsyncCaptureDelta,
    in CelsiusTimes100, which the tank actor translates to the micro-volt
    threshold the pico is told. The pico has one threshold for its three
    depths. So, for every tank-module node: no micro-volt channel's tuning
    states a delta, and the three temperature channels' deltas are present
    and equal, disabled or not, since a disabled pico that posts is still
    answered. Raises naming the channel."""
    tuning_by_channel = {t.ChannelName: t for t in ops_word.CaptureTuningList}
    tank_components = {
        c.ComponentId
        for c in word.Components
        if isinstance(c, (PicoTankModuleComponentGt, SimPicoTankModuleComponentGt))
    }
    for node in word.ShNodes:
        if node.ComponentId not in tank_components:
            continue
        deltas: dict[str, int | None] = {}
        for depth in (1, 2, 3):
            micro_v = f"{node.Name}-depth{depth}-micro-v"
            tuning = tuning_by_channel.get(micro_v)
            if tuning is not None and tuning.AsyncCaptureDelta is not None:
                raise ValueError(
                    f"tank capture delta: {micro_v!r} states an AsyncCaptureDelta; the "
                    "trigger is the depth's temperature channel's, in CelsiusTimes100"
                )
            temp = f"{node.Name}-depth{depth}-device"
            if temp in tuning_by_channel:
                deltas[temp] = tuning_by_channel[temp].AsyncCaptureDelta
        missing = sorted(name for name, delta in deltas.items() if delta is None)
        if missing:
            raise ValueError(
                f"tank capture delta: {missing} state no AsyncCaptureDelta; a tank "
                "pico's temperature channels each state one"
            )
        if len(set(deltas.values())) > 1:
            raise ValueError(
                f"tank capture delta: {node.Name}'s temperature channels state "
                f"different deltas {deltas}; the pico has one threshold for its depths"
            )


def decode_operational_params(ops: dict[str, Any]) -> OperationalParams:
    """Decode the operational-params artifact."""
    type_name = ops.get("TypeName")
    if type_name != OperationalParams.type_name_value():
        raise ValueError(
            f"Operational params TypeName {type_name!r} is not "
            f"{OperationalParams.type_name_value()!r}."
        )
    return OperationalParams.model_validate(ops)


def assemble_runtime_layout(
    static: dict[str, Any], ops: dict[str, Any]
) -> dict[str, Any]:
    """Validate the static layout against the ops file's capture.tuning
    coverage and poll floor; return the static layout unchanged (capture
    tuning is never spliced onto components — see module docstring)."""
    tuning_by_channel = {t["ChannelName"]: t for t in ops["CaptureTuningList"]}

    # assembly coverage: ops covers every channel the static layout declares
    declared = {c["Name"] for c in static.get("DataChannels") or []}
    missing = sorted(declared - set(tuning_by_channel))
    if missing:
        raise ValueError(
            f"assembly coverage failed: no capture.tuning for channel(s) {missing}"
        )

    # poll floor: layout owns MinPollPeriodMs (via the device type); ops owns PollPeriodMs
    floor_by_device_type = {
        dt["DeviceType"]: dt["MinPollPeriodMs"]
        for dt in static.get("DeviceTypes") or []
        if "MinPollPeriodMs" in dt
    }

    nodes_by_component: dict[str, list[str]] = {}
    for node in static.get("ShNodes") or []:
        cid = node.get("ComponentId")
        if cid:
            nodes_by_component.setdefault(cid, []).append(node["Name"])

    for comp in static.get("Components") or []:
        capturing = set(nodes_by_component.get(comp["ComponentId"], []))
        captured = [
            c["Name"]
            for c in static.get("DataChannels") or []
            if c["CapturedByNodeName"] in capturing
        ]
        floor = floor_by_device_type.get(comp.get("DeviceType"))
        for name in captured:
            poll = tuning_by_channel[name].get("PollPeriodMs")
            if floor is not None and poll is not None and poll < floor:
                raise ValueError(
                    f"poll floor failed: channel '{name}' PollPeriodMs {poll} < "
                    f"MinPollPeriodMs {floor} of device type {comp['DeviceType']}"
                )
    return static


def ops_and_sema_to_dc(
    static_path: Path, ops_path: Path, **load_kwargs: Any
) -> HydronicLayout:
    """Load the dc HydronicLayout from the two authored artifacts. The pair
    SHALL be approved (see APPROVED_PAIRS); a mismatch raises. The layout word
    is handed to HydronicLayout.from_sema directly — no dict round-trip — and
    the capture tuning is taken (typed) from the operational-params word."""
    static = json.loads(Path(static_path).read_text())
    ops = json.loads(Path(ops_path).read_text())
    check_approved_pair(
        str(static.get("TypeName")),
        str((ops.get("FamilyParams") or {}).get("TypeName")),
    )
    # Validates assembly coverage + poll floor against the raw artifacts; raises.
    assemble_runtime_layout(static, ops)
    word = SEMA_LAYOUT_BY_TYPENAME[str(static["TypeName"])].model_validate(static)
    ops_word = decode_operational_params(ops)
    check_scada_alias(word, ops_word)
    check_sieg_loop_strategy(ops_word)
    check_energized_standby_relays(ops_word, static)
    check_hp_traits(word)
    check_backup_when_cold(word, ops_word)
    check_tank_capture_deltas(word, ops_word)
    check_zero_ten_power_on(word, ops_word)
    return HydronicLayout.from_sema(
        word, capture_tuning=ops_word.CaptureTuningList, **load_kwargs
    )


def load_layout(
    layout_path: Path | str,
    ops_path: Path | str,
    **load_kwargs: Any,
) -> HydronicLayout:
    """Load a runtime layout from the home's two authored artifacts. BOTH paths
    are passed in the same way — callers take them from settings.paths
    (hardware_layout and operational_params); neither filename is constructed
    here. The static artifact SHALL be sema-authored (its TypeName names a sema
    layout word) and the pair SHALL be approved (see APPROVED_PAIRS). Every app
    and tool loads through here."""
    type_name = json.loads(Path(layout_path).read_text()).get("TypeName")
    if type_name not in SEMA_LAYOUT_BY_TYPENAME:
        raise ValueError(
            f"{layout_path} has TypeName {type_name!r}; a layout must be "
            f"sema-authored, naming one of {sorted(SEMA_LAYOUT_BY_TYPENAME)}. "
            "Generate the layout ⊕ operational-params pair in tlayouts."
        )
    return ops_and_sema_to_dc(Path(layout_path), Path(ops_path), **load_kwargs)

