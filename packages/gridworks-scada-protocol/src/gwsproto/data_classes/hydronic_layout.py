import typing
from collections import Counter, defaultdict
from dataclasses import dataclass
from functools import cached_property
from typing import Any, Iterable, List, Optional, TypeVar

from gwsproto.conversions.temperature import Temperature
from gwsproto.errors import DcError

import gwsproto.data_classes.components
from gwsproto.data_classes.components import Ads111xBasedComponent, Component
from gwsproto.data_classes.components.component import ComponentOnly
from gwsproto.data_classes.components.electric_meter_component import (
    ElectricMeterComponent,
)
from gwsproto.data_classes.components.scada_board_component import (
    ScadaBoardComponent,
)
from gwsproto.data_classes.data_channel import DataChannel
from gwsproto.data_classes.resolver import ComponentResolver
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.data_classes.derived_channel import DerivedChannel

from gwsproto.enums import ActorClass, GNodeClass, TelemetryName, Unit, EmissionMethod
from gwsproto.named_types import House0Layout, House0NoSiegLayout, NolanLayout

from gwsproto.named_types import (
    CaptureTuning,
    DataChannelGt,
    DerivedChannelGt,
    ElectricMeterDeviceTypeGt,
    GNodeGt,
    ScadaBoardComponentGt,
    SpaceheatNodeGt,
    ZoneCallCircuit,
)
from gwsproto.property_format import LeftRightDotStr, SpaceheatName, UUID4Str
from gwsproto.type_helpers.channel_named import ChannelNamed
from gwsproto.type_helpers.component_base import (
    BoardResidentComponentBase,
    ComponentBase,
    DeviceComponentBase,
)
from gwsproto.data_classes.components.web_server_component import WebServerComponent
from gwsproto.names.hydronic_spaceheat.helpers import store_tanks
from gwsproto.enums import SimDeviceType
from gwsproto.names.core.node_names import CoreNodeNames, ScadaWeb
from gwsproto.names.house0.node_names import House0NodeNames
from gwsproto.names.hydronic_spaceheat.node_names import (
    HydronicSpaceheatNodeNames as HSNN,
    TankNodeNames,
)
from gwsproto.names.nolan.node_names import NolanNodeNames
from gwsproto.names.hydronic_spaceheat.channel_names import HydronicSpaceheatChannelNames as HCN
from enum import Enum


@dataclass
class LoadError:
    type_name: str
    src_dict: dict[Any, Any]
    exception: Exception


class LoadArgs(typing.TypedDict):
    device_types: dict[str, Any]
    components: dict[str, Component[Any, Any]]
    nodes: dict[str, ShNode]
    data_channels: dict[str, DataChannel]
    derived_channels: dict[str, DerivedChannel]


# The one threshold parameter of a circulator-running DerivedChannel, named for
# the unit of its input: watts over a PowerW channel, microamps over a CT's
# CurrentRmsMicroAmps channel.
CIRCULATOR_RUNNING_THRESHOLD: dict[TelemetryName, str] = {
    TelemetryName.PowerW: "ThresholdW",
    TelemetryName.CurrentRmsMicroAmps: "ThresholdMicroAmps",
}


class ChannelRegistry:
    def __init__(
        self,
        *,
        data_channels: dict[str, DataChannel],
        derived_channels: dict[str, DerivedChannel],
    ):
        self.data = data_channels
        self.derived = derived_channels

    def get(self, name: SpaceheatName) -> DataChannel | DerivedChannel | None:
        return self.data.get(name) or self.derived.get(name)

    def unit(self, name: SpaceheatName) -> Unit | TelemetryName | None:
        ch = self.get(name)
        if ch is None:
            return None
        if isinstance(ch, DataChannel):
            return ch.TelemetryName
        if isinstance(ch, DerivedChannel):
            return ch.OutputUnit
        return None

    def temperature(self, name: SpaceheatName, raw: int) -> Temperature:
        """The raw value of temperature channel `name`, carrying the
        channel's encoding."""
        encoding = self.unit(name)
        if encoding is None:
            raise DcError(f"No channel named {name}")
        return Temperature(raw, encoding)

    def temperature_from_c(self, name: SpaceheatName, c: float) -> Temperature:
        """A Celsius measurement for temperature channel `name`, in the
        channel's encoding."""
        encoding = self.unit(name)
        if encoding is None:
            raise DcError(f"No channel named {name}")
        return Temperature.from_c(c, encoding)

    def temperature_from_f(self, name: SpaceheatName, f: float) -> Temperature:
        """A Fahrenheit measurement for temperature channel `name`, in the
        channel's encoding."""
        encoding = self.unit(name)
        if encoding is None:
            raise DcError(f"No channel named {name}")
        return Temperature.from_f(f, encoding)



HOUSE0_LAYOUT_TYPE_NAME = House0Layout.type_name_value()
HOUSE0_NO_SIEG_LAYOUT_TYPE_NAME = House0NoSiegLayout.type_name_value()
NOLAN_LAYOUT_TYPE_NAME = NolanLayout.type_name_value()


class LayoutBucket(str, Enum): 
    ADS111X = "Ads111xBased"
    ELECTRIC_METER = "ElectricMeter"
    OTHER = "Other"

    @property
    def device_type_list_name(self) -> str:
        """The single device-type record bucket."""
        return "DeviceTypes"

    @property
    def component_list_name(self) -> str:
        """e.g. OtherComponents"""
        return f"{self.value}Components"



T = TypeVar("T")


class HydronicLayout:
    layout: dict[Any, Any]
    device_types: dict[str, Any]
    components: dict[str, Component[Any, Any]]
    components_by_type: dict[type[Any], list[Component[Any, Any]]]
    nodes: dict[str, ShNode]
    nodes_by_component: dict[str, str]

    GT_SUFFIX = "Gt"

    @classmethod
    def load_device_types(
        cls,
        device_type_gts: list[Any],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> dict[str, Any]:
        if errors is None:
            errors = []
        device_types: dict[str, Any] = {}
        for dt in device_type_gts:
            try:
                device_types[dt.DeviceType] = dt
            except Exception as e:  # noqa: PERF203
                if raise_errors:
                    raise
                errors.append(LoadError("DeviceTypes", {}, e))
        return device_types

    @classmethod
    def get_data_class_name(cls, component_gt: ComponentBase) -> str:
        gt_class_name = component_gt.__class__.__name__
        if not gt_class_name.endswith(cls.GT_SUFFIX) or len(gt_class_name) <= len(
            cls.GT_SUFFIX
        ):
            raise DcError(  # noqa: TRY301
                f"Name of decoded component class ({gt_class_name}) "
                f"must end with <{cls.GT_SUFFIX}> "
                f"and be longer than {len(cls.GT_SUFFIX)} chars"
            )
        return gt_class_name[: -len(cls.GT_SUFFIX)]

    @classmethod
    def get_data_class_class(
        cls, component_gt: ComponentBase
    ) -> type[Component[Any, Any]]:
        return getattr(
            gwsproto.data_classes.components,
            cls.get_data_class_name(component_gt),
            ComponentOnly,
        )

    @classmethod
    def make_component(
        cls,
        component_gt: ComponentBase,
        device_type: Optional[Any] = None,
        **kwargs: Any,
    ) -> Component[Any, Any]:
        return cls.get_data_class_class(component_gt)(
            gt=component_gt, device_type=device_type, **kwargs
        )

    @classmethod
    def load_components(
        cls,
        component_gts: list[ComponentBase],
        device_types: dict[str, Any],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> dict[str, Component[Any, Any]]:
        if errors is None:
            errors = []

        components: dict[str, Component[Any, Any]] = {}
        # Boards first: a board-resident component is constructed WITH its
        # resolved board, so board_component is never in a half-set state.
        board_gts = [c for c in component_gts if isinstance(c, ScadaBoardComponentGt)]
        for component_gt in board_gts + [
            c for c in component_gts if not isinstance(c, ScadaBoardComponentGt)
        ]:
            try:
                # Join by the readable DeviceType. The specialized device-type record is
                # OPTIONAL — only device categories carrying category-level data open one
                # (electric.meter / ads111x / gw1.scada). A record-less category (web
                # server, hubitat, sim) resolves to None. The layout's DeviceTypeMembership
                # axiom is what guarantees a record IS present when a category needs it.
                # Board-resident components carry no DeviceType (they anchor to a
                # board via BoardComponentId); their device_type resolves to None here.
                device_type_gt = None
                if isinstance(component_gt, DeviceComponentBase):
                    device_type_gt = device_types.get(component_gt.DeviceType)
                kwargs: dict[str, Any] = {}
                if isinstance(component_gt, BoardResidentComponentBase):
                    board = components.get(component_gt.BoardComponentId)
                    if not isinstance(board, ScadaBoardComponent):
                        raise DcError(  # noqa: TRY301
                            f"Component <{component_gt.ComponentId}> anchors to board "
                            f"<{component_gt.BoardComponentId}>, which is "
                            + (
                                "not loaded"
                                if board is None
                                else "not a ScadaBoardComponent"
                            )
                        )
                    kwargs["board_component"] = board
                components[component_gt.ComponentId] = cls.make_component(
                    component_gt,
                    device_type_gt,
                    **kwargs,
                )
            except Exception as e:  # noqa: PERF203
                if raise_errors:
                    raise
                errors.append(LoadError("Component", {}, e))
        return components

    @classmethod
    def make_node(
        cls,
        node_dict: dict[str, Any] | SpaceheatNodeGt,
        components: dict[str, Component[Any, Any]],
    ) -> ShNode:
        if isinstance(node_dict, SpaceheatNodeGt):
            node_gt = node_dict
        else:
            try:
                node_gt = SpaceheatNodeGt.model_validate(node_dict)
            except Exception as e:
                raise DcError(f"trouble wi {node_dict}: {e}")
        if node_gt.ComponentId:
            component = components.get(node_gt.ComponentId)
            if component is None:
                raise ValueError(
                    f"ERROR. Component <{node_gt.ComponentId}> not loaded "
                    f"for node <{node_gt.Name}>"
                )
        else:
            component = None
        return ShNode(component=component, **node_gt.model_dump())

    @classmethod
    def load_nodes(
        cls,
        node_gts: list[SpaceheatNodeGt],
        components: dict[str, Component[Any, Any]],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
        included_node_names: Optional[set[str]] = None,
    ) -> dict[str, ShNode]:
        nodes = {}
        if errors is None:
            errors = []
        for node_gt in node_gts:
            try:
                if included_node_names is None or node_gt.Name in included_node_names:
                    nodes[node_gt.Name] = cls.make_node(node_gt, components)
            except Exception as e:  # noqa: PERF203
                if raise_errors:
                    raise
                errors.append(LoadError("ShNode", {}, e))
        return nodes

    @classmethod
    def make_channel(
        cls, channel_gt: DataChannelGt, nodes: dict[str, ShNode]
    ) -> DataChannel:
        return DataChannel(
            about_node=nodes[channel_gt.AboutNodeName],
            captured_by_node=nodes[channel_gt.CapturedByNodeName],
            **channel_gt.model_dump(by_alias=True, mode="json"),
        )

    @classmethod
    def make_derived_channel(
        cls,
        derived_gt: DerivedChannelGt,
        nodes: dict[str, ShNode],
    ) -> DerivedChannel:
        try:
            d = DerivedChannel(
                created_by_node=nodes[derived_gt.CreatedByNodeName],
                **derived_gt.model_dump(by_alias=True, mode="json"),
            )
        except Exception as e:
            raise DcError(f" trouble with {derived_gt.Name}: {e}")

        return d

    @classmethod
    def check_dc_id_uniqueness(
        cls,
        data_channels: dict[str, DataChannel],
    ) -> None:
        id_counter = Counter(dc.Id for dc in data_channels.values())
        dupes = [node_id for node_id, count in id_counter.items() if count > 1]
        if dupes:
            raise DcError(f"Duplicate dc.Id(s) found: {dupes}")

    @classmethod
    def check_node_channel_consistency(
        cls, nodes: dict[str, ShNode], data_channels: dict[str, DataChannel]
    ) -> None:
        capturing_classes = [
            ActorClass.PowerMeter,
            ActorClass.MultipurposeSensor,
        ]
        active_nodes = [
            node for node in nodes.values() if node.ActorClass in capturing_classes
        ]
        for node in active_nodes:
            if node.component is None:
                my_channel_names = []
            else:
                my_channel_names = [
                    config.ChannelName for config in node.component.gt.ConfigList
                ]
            my_channels = [
                dc for dc in data_channels.values() if dc.Name in my_channel_names
            ]
            for channel in my_channels:
                if channel.CapturedByNodeName != node.Name:
                    raise DcError(
                        f"Channel {channel} should have CapturedByNodeName {node.Name}"
                    )

    @classmethod
    def check_data_channel_consistency(
        cls,
        nodes: dict[str, ShNode],
        components: dict[str, Component[Any, Any]],
        data_channels: dict[str, DataChannel],
    ) -> None:
        cls.check_dc_id_uniqueness(data_channels)
        dc_names_by_component: set[str] = set()
        for c in components.values():
            # Only channel-named configs reference data channels. Bare
            # components (no sema ConfigList at all, e.g.
            # pico.btu.meter.component.gt) have no attribute here — their
            # channels bind via DataChannel.CapturedByNodeName only.
            channel_names = {
                config.ChannelName
                for config in getattr(c.gt, "ConfigList", None) or []
                if isinstance(config, ChannelNamed)
            }
            if dc_names_by_component & channel_names:
                raise DcError(
                    f"Channel name overlap!: {dc_names_by_component & channel_names}"
                )
            dc_names_by_component.update(channel_names)
        # Component ConfigList references must be a SUBSET of the declared
        # DataChannels. NOT a bijection: a declared channel with no ConfigList
        # entry is fine (e.g. sim components carry no ConfigList; their channels
        # bind via DataChannel.CapturedByNodeName, the sole channel→node binding).
        actual_dc_names = {dc.Name for dc in data_channels.values()}
        referenced_not_declared = sorted(dc_names_by_component - actual_dc_names)
        if referenced_not_declared:
            raise DcError(
                f"Referenced by components but missing from DataChannels: "
                f"{referenced_not_declared}"
            )

        cls.check_node_channel_consistency(nodes, data_channels)

    @classmethod
    def check_actor_component_consistency(cls, nodes: dict[str, ShNode]) -> None:
        pm_nodes = [
            node for node in nodes.values() if node.ActorClass == ActorClass.PowerMeter
        ]
        for node in pm_nodes:
            if (
                node.component is None
                or node.component.gt.TypeName != "electric.meter.component.gt"
            ):
                raise DcError(
                    f"Power Meter node {node} needs ElectricMeterComponent."
                    f"Got component {node.component}"
                )
        em_nodes = [
            node
            for node in nodes.values()
            if node.ActorClass == ActorClass.MultipurposeSensor
        ]
        for node in em_nodes:
            multi_comp_type_names = ["ads111x.based.component.gt"]
            if (
                node.component is None
                or node.component.gt.TypeName not in multi_comp_type_names
            ):
                raise DcError(
                    f"Power Meter node {node} needs Component "
                    f"in {multi_comp_type_names}. Got component"
                    f"{node.component}"
                )

    @classmethod
    def check_handle_hierarchy(cls, nodes: dict[str, ShNode]) -> None:
        for n in nodes.values():
            boss_handle = cls.boss_handle(n.handle)
            # No dots in your name: you are your own boss
            if boss_handle:
                boss = next(
                    (n for n in nodes.values() if n.handle == boss_handle), None
                )
                if boss is None:
                    raise DcError(f"{n.name} is missing boss {boss_handle}")

    @classmethod
    def check_node_unique_ids(cls, nodes: dict[str, ShNode]) -> None:
        id_counter = Counter(node.ShNodeId for node in nodes.values())
        dupes = [node_id for node_id, count in id_counter.items() if count > 1]
        if dupes:
            raise DcError(f"Duplicate ShNodeId(s) found: {dupes}")

    @classmethod
    def check_transactive_metering_consistency(
        cls,
        data_channels: dict[str, DataChannel],
        derived_channels: dict[str, DerivedChannel],
    ) -> None:
        """Transactive-power singularity + boundary binding.

        The layout SHALL carry exactly one DerivedChannel with
        Strategy "transactive-power". Its InputChannelNames are the metered
        channels (the transactive boundary): each SHALL resolve to an existing
        DataChannel whose about_node carries a NameplatePowerW. This replaces
        the old per-node/per-channel InPowerMetering flags — the metered set is
        now declared once, by the transactive-power DerivedChannel's inputs.
        """
        transactive = [
            d for d in derived_channels.values()
            if d.Strategy == "transactive-power"
        ]
        if len(transactive) != 1:
            raise DcError(
                "Layout SHALL have exactly one transactive-power DerivedChannel; "
                f"found {len(transactive)}"
            )
        dc = transactive[0]
        for name in dc.InputChannelNames:
            ch = data_channels.get(name)
            if ch is None:
                raise DcError(
                    f"transactive-power DerivedChannel '{dc.Name}' input '{name}' "
                    "is not a known DataChannel"
                )
            if ch.about_node.NameplatePowerW is None:
                raise DcError(
                    f"transactive-power input '{name}' has about_node "
                    f"'{ch.about_node.Name}' with no NameplatePowerW"
                )

    @classmethod
    def check_ads_terminal_block_consistency(cls, c: Ads111xBasedComponent) -> None:
        possible_indices = set(
            range(1, c.device_type.TotalTerminalBlocks + 1)
        )  # e,g {1, .., 12}
        actual_indices = {tc.TerminalBlockIdx for tc in c.gt.ConfigList}
        if not actual_indices.issubset(possible_indices):
            raise DcError(
                f"Terminal Block indices {actual_indices}"
                f"When Ads only has {c.device_type.TotalTerminalBlocks} terminal blocks!"
            )

    @classmethod
    def load_data_channels(
        cls,
        channel_gts: list[DataChannelGt],
        nodes: dict[str, ShNode],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> dict[str, DataChannel]:
        dcs = {}
        if errors is None:
            errors = []
        for channel_gt in channel_gts:
            try:
                dcs[channel_gt.Name] = cls.make_channel(channel_gt, nodes)
            except Exception as e:  # noqa: PERF203
                if raise_errors:
                    raise
                errors.append(LoadError("DataChannel", {}, e))
        return dcs

    @classmethod
    def load_derived_channels(
        cls,
        derived_gts: list[DerivedChannelGt],
        nodes: dict[str, ShNode],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> dict[str, DerivedChannel]:
        derived: dict[str, DerivedChannel] = {}

        if errors is None:
            errors = []

        for derived_gt in derived_gts:
            try:
                derived[derived_gt.Name] = cls.make_derived_channel(derived_gt, nodes)
            except Exception as e:  # noqa: PERF203
                if raise_errors:
                    raise
                errors.append(LoadError("DerivedChannel", {}, e))

        return derived

    @classmethod
    def resolve_node_links(
        cls,
        node: ShNode,
        all_nodes: dict[str, ShNode],
        components: dict[str, Component[Any, Any]],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> None:
        if errors is None:
            errors = []
        try:
            if node.component_id is not None:
                component = components.get(node.component_id, None)
                if component is None:
                    raise DcError(  # noqa: TRY301
                        f"{node.name} component {node.component_id} not loaded!"
                    )
                if isinstance(component, ComponentResolver):
                    component.resolve(
                        node.name,
                        all_nodes,
                        components,
                    )
        except Exception as e:
            if raise_errors:
                raise
            errors.append(
                LoadError("ShNode", {"node": {"name": node.Name, "node": node}}, e)
            )

    @classmethod
    def resolve_links(
        cls,
        nodes: dict[str, ShNode],
        components: dict[str, Component[Any, Any]],
        *,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> None:
        if errors is None:
            errors = []
        for node in nodes.values():
            cls.resolve_node_links(
                node=node,
                all_nodes=nodes,
                components=components,
                raise_errors=raise_errors,
                errors=errors,
            )

    def __init__(  # noqa: PLR0913
        self,
        sema_layout: "House0Layout | House0NoSiegLayout | NolanLayout",
        *,
        device_types: dict[str, Any],  # by DeviceType
        components: dict[str, Component],  # by id
        nodes: dict[str, ShNode],  # by name
        data_channels: dict[str, DataChannel],  # by name
        derived_channels: dict[str, DerivedChannel],
        capture_tuning: Optional[List[CaptureTuning]] = None,
    ) -> None:

        self.sema_layout = sema_layout
        self.layout_type_name = sema_layout.TypeName
        # GNodes indexed by GNodeClass, so the g-node accessors read the typed
        # word. GNodeClass is scada's specialization of the open GNodeClass
        # string (the gw.g.node.class enum, which g.node.gt invites each org to
        # define); "Scada" lives here even though it is not a base.g.node.class.
        self.g_node_by_class: dict[GNodeClass, GNodeGt] = {
            GNodeClass(gn.GNodeClass): gn for gn in sema_layout.GNodes
        }
        # Capture tuning rides the operational-params artifact, not the layout;
        # the loader threads it in (see sema_to_dc.ops_and_sema_to_dc).
        self.capture_tuning_by_channel: dict[str, CaptureTuning] = {
            ct.ChannelName: ct for ct in (capture_tuning or [])
        }
        self.device_types = dict(device_types)
        self.components = dict(components)
        self.components_by_type = defaultdict(list)
        for component in self.components.values():
            self.components_by_type[type(component)].append(component)
        self.nodes = dict(nodes)
        self.nodes_by_component = {
            node.component_id: node.name
            for node in self.nodes.values()
            if node.component_id is not None
        }
        self.data_channels = dict(data_channels)
        self.derived_channels = dict(derived_channels)
        # The house cannot serve these yet: required by the word, declared in
        # the layout, pending a field visit. A disabled node's actor is built
        # but neither reads, reports nor alerts; a disabled channel is skipped
        # by its capturing actor and by the derived generator.
        self.disabled_node_names: frozenset[str] = frozenset(sema_layout.DisabledNodeNames)
        self.disabled_channel_names: frozenset[str] = frozenset(sema_layout.DisabledChannelNames)
        self.validate_derived_channels()

        # ---- Hydronic block (the gw.hydronic type) — taken from the word ----
        self.hydronic = sema_layout.Hydronic
        # Flat accessors derived from the typed hydronic (actor code reads these).
        self.zone_list = [z.Name for z in self.hydronic.Zones]
        self.critical_zone_list = [z.Name for z in self.hydronic.Zones if z.Critical]
        self.zone_kwh_per_deg_f_list = [z.KwhPerDegF for z in self.hydronic.Zones]
        water_store = self.hydronic.WaterStore
        self.total_store_tanks = water_store.TotalStoreTanks if water_store is not None else 0
        if not 1 <= len(self.zone_list) <= 6:
            raise ValueError("Must have between 1 and 6 store zones")
        self.store_tanks = store_tanks(self.nodes)
        web_servers = {
            ws.web_server_gt.Name
            for ws in self.get_components_by_type(WebServerComponent)
        }

        if ScadaWeb.DEFAULT_SERVER_NAME not in web_servers:
            raise ValueError(
                f"HydronicLayout requires a WebServerComponent named "
                f"'{ScadaWeb.DEFAULT_SERVER_NAME}'"
            )

        self.validate_tank_temp_calibration_consistency()

    def validate_api_tank_module_wiring(self) -> None:
        errors: list[str] = []

        for node in self.nodes.values():
            if node.ActorClass != ActorClass.ApiTankModule:
                continue

            for depth in (1, 2, 3):
                ch = f"{node.Name}-depth{depth}-device"
                dc = self.data_channels.get(ch)
                if dc is None:
                    errors.append(
                        f"ApiTankModule '{node.Name}' missing DataChannel '{ch}'"
                    )
                elif dc.gt.CapturedBy != node.Name:
                    errors.append(
                        f"DataChannel '{ch}' must be captured by '{node.Name}'"
                    )

        if errors:
            raise DcError(
                "ApiTankModule wiring validation failed:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    def validate_derived_channels(self) -> None:
        """
        Validate GridWorks-specific semantic constraints for DerivedChannelGt.

        This enforces the strategy-specific requirements on inputs,
        parameters, and emission method.
        """
        data_channel_names = set(self.data_channels.keys())
        errors: list[str] = []

        for dc in self.derived_channels.values():
            match dc.Strategy:
                case "identity":
                    if len(dc.InputChannelNames) != 1:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'identity' "
                            "but does not declare exactly one InputChannelName"
                        )
                    if dc.EmissionMethod != EmissionMethod.OnTrigger:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'identity' "
                            "but must use EmissionMethod.OnTrigger"
                        )

                case "affine":
                    if len(dc.InputChannelNames) != 1:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'affine' "
                            "but does not declare exactly one InputChannelName"
                        )
                    if not dc.Parameters or "Calibration" not in dc.Parameters:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'affine' "
                            "but is missing Parameters.Calibration"
                        )
                    if dc.EmissionMethod != EmissionMethod.OnTrigger:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'affine' "
                            "but must use EmissionMethod.OnTrigger"
                        )

                case "heat-call":
                    if len(dc.InputChannelNames) != 1:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'heat-call' "
                            "but does not declare exactly one InputChannelName"
                        )
                    if not dc.Parameters or "Interpretation" not in dc.Parameters:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'heat-call' "
                            "but is missing Parameters.Interpretation"
                        )
                    if dc.EmissionMethod != EmissionMethod.AsyncAndPeriodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'heat-call' "
                            "but must use EmissionMethod.AsyncAndPeriodic"
                        )

                case "circulator-running":
                    # 1 while its one input exceeds the threshold parameter
                    # named for the input's unit (CIRCULATOR_RUNNING_THRESHOLD),
                    # 0 otherwise: a circulator's on-or-off as a layout fact.
                    if len(dc.InputChannelNames) != 1:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'circulator-running' but does not declare exactly one "
                            "InputChannelName"
                        )
                    else:
                        in_unit = self.channel_registry.unit(dc.InputChannelNames[0])
                        param = CIRCULATOR_RUNNING_THRESHOLD.get(in_unit)  # type: ignore[arg-type]
                        if param is None:
                            errors.append(
                                f"DerivedChannel '{dc.Name}' uses strategy "
                                f"'circulator-running' but its InputChannelName "
                                f"'{dc.InputChannelNames[0]}' is not a DataChannel with "
                                "TelemetryName PowerW or CurrentRmsMicroAmps"
                            )
                        else:
                            params = dc.Parameters or {}
                            threshold = params.get(param)
                            if (
                                not isinstance(threshold, int)
                                or isinstance(threshold, bool)
                                or threshold <= 0
                            ):
                                errors.append(
                                    f"DerivedChannel '{dc.Name}' uses strategy "
                                    f"'circulator-running' but Parameters.{param} is missing "
                                    "or not a positive integer"
                                )
                            others = set(CIRCULATOR_RUNNING_THRESHOLD.values()) & set(params) - {param}
                            if others:
                                errors.append(
                                    f"DerivedChannel '{dc.Name}' uses strategy "
                                    f"'circulator-running' over a {in_unit.value} input but "
                                    f"declares {sorted(others)}; only Parameters.{param} applies"
                                )
                    if dc.OutputUnit != Unit.Unitless:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'circulator-running' but must use OutputUnit Unitless"
                        )
                    if dc.EmissionMethod != EmissionMethod.AsyncAndPeriodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'circulator-running' but must use "
                            "EmissionMethod.AsyncAndPeriodic"
                        )

                case "simple-falling-edge-setpoint":
                    if len(dc.InputChannelNames) != 2:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'simple-falling-edge-setpoint' but does not declare "
                            "exactly two InputChannelNames: [gw-temp, heat-call]"
                        )
                    elif dc.InputChannelNames[0] not in data_channel_names:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'simple-falling-edge-setpoint' but its first "
                            f"InputChannelName '{dc.InputChannelNames[0]}' is not a "
                            "known DataChannel"
                        )
                    else:
                        heat_call_name = dc.InputChannelNames[1]
                        heat_call_dc = self.derived_channels.get(heat_call_name)
                        if heat_call_dc is None:
                            errors.append(
                                f"DerivedChannel '{dc.Name}' uses strategy "
                                "'simple-falling-edge-setpoint' but its second "
                                f"InputChannelName '{heat_call_name}' is not a "
                                "known DerivedChannel"
                            )
                        elif heat_call_dc.Strategy != "heat-call":
                            errors.append(
                                f"DerivedChannel '{dc.Name}' uses strategy "
                                "'simple-falling-edge-setpoint' but its second "
                                f"InputChannelName '{heat_call_name}' must reference "
                                "a DerivedChannel with strategy 'heat-call'"
                            )
                    if dc.OutputUnit != Unit.FahrenheitX100:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'simple-falling-edge-setpoint' but must use OutputUnit "
                            "FahrenheitX100"
                        )
                    if dc.EmissionMethod != EmissionMethod.AsyncAndPeriodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'simple-falling-edge-setpoint' but must use "
                            "EmissionMethod.AsyncAndPeriodic"
                        )
                    if not dc.Parameters:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'simple-falling-edge-setpoint' but is missing Parameters"
                        )
                    else:
                        threshold = dc.Parameters.get("SetpointThresholdFX100")
                        if (
                            not isinstance(threshold, int)
                            or isinstance(threshold, bool)
                            or threshold <= 0
                        ):
                            errors.append(
                                f"DerivedChannel '{dc.Name}' uses strategy "
                                "'simple-falling-edge-setpoint' but Parameters."
                                "SetpointThresholdFX100 is missing or not a "
                                "positive integer"
                            )

                case "rolling-dist-energy":
                    expected = ("dist-flow", "dist-swt", "dist-rwt")
                    if tuple(dc.InputChannelNames) != expected:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'rolling-dist-energy' but must declare InputChannelNames "
                            f"{expected!r}"
                        )
                    if dc.EmissionMethod != EmissionMethod.Periodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'rolling-dist-energy' but must use EmissionMethod Periodic"
                        )
                    if dc.OutputUnit != Unit.WattHours:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'rolling-dist-energy' but must use OutputUnit WattHours"
                        )

                case "house-deficit":
                    # The heat the house is owed, stepped each hour from the
                    # distribution energy of the hour that ended.
                    if list(dc.InputChannelNames) != ["last-hour-dist-energy"]:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'house-deficit' but must declare InputChannelNames "
                            "['last-hour-dist-energy']"
                        )
                    if dc.EmissionMethod != EmissionMethod.Periodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'house-deficit' but must use EmissionMethod Periodic"
                        )
                    if dc.OutputUnit != Unit.WattHours:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'house-deficit' but must use OutputUnit WattHours"
                        )

                case "near-term-rswt":
                    # The RSWT the actor running the house judges the buffer
                    # against, read from its heating forecast.
                    if dc.InputChannelNames:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'near-term-rswt' but must not declare InputChannelNames"
                        )
                    if dc.EmissionMethod != EmissionMethod.Periodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'near-term-rswt' but must use EmissionMethod Periodic"
                        )
                    if dc.OutputUnit != Unit.FahrenheitX100:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'near-term-rswt' but must use OutputUnit FahrenheitX100"
                        )

                case "system-model":
                    if dc.InputChannelNames:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy '{dc.Strategy}' "
                            "but must not declare InputChannelNames"
                        )
                    if dc.EmissionMethod != EmissionMethod.Periodic:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy '{dc.Strategy}' "
                            "but must use EmissionMethod.Periodic"
                        )

                case "sum":
                    # e.g. maple's derived primary-flow = sieg-send + sieg-flow.
                    if len(dc.InputChannelNames) < 2:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'sum' but must "
                            "declare at least two InputChannelNames"
                        )
                    if dc.EmissionMethod != EmissionMethod.OnTrigger:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'sum' but must "
                            "use EmissionMethod.OnTrigger"
                        )

                case "difference":
                    # e.g. beech's derived sieg-send-flow = primary-flow - sieg-flow
                    # (minuend, subtrahend) — the DerivedGenerator's contract.
                    if len(dc.InputChannelNames) != 2:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'difference' but "
                            "must declare exactly two InputChannelNames"
                        )
                    if dc.EmissionMethod != EmissionMethod.OnTrigger:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy 'difference' but "
                            "must use EmissionMethod.OnTrigger"
                        )

                case "transactive-power":
                    # Produced by the power-meter actor (not derived-generator).
                    # Its inputs are the metered PowerW channels (the transactive
                    # boundary); layout-level singularity + nameplate binding is
                    # enforced by check_transactive_metering_consistency.
                    if not dc.InputChannelNames:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'transactive-power' but declares no InputChannelNames"
                        )
                    if dc.OutputUnit != Unit.Watts:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'transactive-power' but must use OutputUnit Watts"
                        )
                    if dc.EmissionMethod != EmissionMethod.OnTrigger:
                        errors.append(
                            f"DerivedChannel '{dc.Name}' uses strategy "
                            "'transactive-power' but must use EmissionMethod.OnTrigger"
                        )

                case "integrate-relay-motion":
                    # Produced by the SiegLoop actor (not derived-generator); no
                    # derived-generator-side validation here.
                    pass

                case _:
                    errors.append(
                        f"DerivedChannel '{dc.Name}' uses unsupported strategy "
                        f"'{dc.Strategy}'"
                    )

        if errors:
            raise ValueError(
                "DerivedChannel input validation failed:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )


    @cached_property
    def channel_registry(self) -> ChannelRegistry:
        return ChannelRegistry(
            data_channels=self.data_channels,
            derived_channels=self.derived_channels,
        )

    def clear_property_cache(self) -> None:
        for cached_prop_name in [
            prop_name
            for prop_name in type(self).__dict__
            if isinstance(type(self).__dict__[prop_name], cached_property)
        ]:
            self.__dict__.pop(cached_prop_name, None)

    @classmethod
    def validate_layout(  # noqa: C901
        cls,
        load_args: LoadArgs,
        *,
        raise_errors: bool,
        errors: Optional[list[LoadError]] = None,
    ) -> None:
        nodes = load_args["nodes"]
        components = load_args["components"]
        data_channels = load_args["data_channels"]
        derived_channels = load_args["derived_channels"]
        errors_caught = []
        try:
            cls.check_node_unique_ids(nodes)
        except Exception as e:  # noqa: BLE001
            errors_caught.append(LoadError("hardware.layout", nodes, e))
        try:
            cls.check_handle_hierarchy(nodes)
        except Exception as e:
            if raise_errors:
                raise
            errors_caught.append(LoadError("hardware.layout", nodes, e))
        try:
            cls.check_actor_component_consistency(nodes)
        except Exception as e:  # noqa: BLE001
            errors_caught.append(LoadError("hardware.layout", nodes, e))
        try:
            cls.check_data_channel_consistency(
                nodes,
                components,
                data_channels,
            )
            cls.check_transactive_metering_consistency(
                data_channels,
                derived_channels,
            )
        except Exception as e:  # noqa: BLE001
            errors_caught.append(LoadError("data.channel.gt", data_channels, e))
        ads111x_components = [
            comp
            for comp in components.values()
            if isinstance(comp, Ads111xBasedComponent)
        ]
        for c in ads111x_components:
            try:
                cls.check_ads_terminal_block_consistency(c)
            except Exception as e:  # noqa: BLE001, PERF203
                errors_caught.append(
                    LoadError("ads111x.based.component.gt", c.gt.model_dump(), e)
                )
        if errors_caught:
            if raise_errors:
                s = "ERROR in HydronicLayout validation. Caught:\n"
                for error in errors_caught:
                    s += f"  TypeName: {error.type_name}  Exception: <{error.exception}>  src: {error.src_dict}\n"
                raise DcError(s)
            if errors is not None:
                errors.extend(errors_caught)

    def add_node(self, node: dict[str, Any] | SpaceheatNodeGt) -> ShNode:
        node = self.make_node(node, self.components)
        if node.Name in self.nodes:
            raise ValueError(f"ERROR. Node with name {node.Name} already exists")
        if node.ComponentId in self.nodes_by_component:
            raise ValueError(
                f"ERROR. Node with component id {node.ComponentId} "
                "already exists. "
                f"Tried to add node {node.Name}. Existing node is "
                f"{self.nodes_by_component[node.ComponentId]}"
            )
        self.nodes[node.Name] = node
        self.resolve_node_links(node, self.nodes, self.components, raise_errors=True)
        if node.ComponentId is not None:
            self.nodes_by_component[node.ComponentId] = node.Name
        self.clear_property_cache()
        return node

    def channel(self, name: str, default: Any = None) -> DataChannel | None:  # noqa: ANN401
        return self.data_channels.get(name, default)

    def derived_channel(self, name: str, default: Any = None) -> DerivedChannel | None:  # noqa: ANN401
        return self.derived_channels.get(name, default)

    def node_disabled(self, name: str) -> bool:
        return name in self.disabled_node_names

    def channel_disabled(self, name: str) -> bool:
        return name in self.disabled_channel_names

    def enabled_channel_names(self, names: Iterable[str]) -> list[str]:
        """The given channel names with the disabled ones left out, order kept."""
        return [name for name in names if name not in self.disabled_channel_names]

    def feeds_derived(self, channel_names: Iterable[str]) -> bool:
        """Whether a DerivedChannel the derived generator creates takes one of
        these channels as input. A device actor posts its readings to the
        derived generator as well as the scada exactly when this is true.
        A disabled DerivedChannel takes nothing."""
        names = set(channel_names)
        return any(
            name in dc.InputChannelNames
            for dc in self.derived_channels.values()
            if dc.CreatedByNodeName == CoreNodeNames.derived_generator
            and dc.Name not in self.disabled_channel_names
            for name in names
        )

    def node(self, name: str, default: Any = None) -> ShNode | None:  # noqa: ANN401
        return self.nodes.get(name, default)

    def node_by_handle(self, handle: str) -> Optional[ShNode]:
        d = {node.Handle: node for node in self.nodes.values() if node.Handle}
        if handle in d:
            return d[handle]
        return None

    def component(self, node_name: str) -> Optional[Component[Any, Any]]:
        return self.component_from_node(self.node(node_name, None))

    def device_type(self, node_name: str) -> Optional[Any]:
        component = self.component(node_name)
        if component is None:
            return None
        return component.device_type

    def get_component_as_type(self, component_id: str, type_: type[T]) -> Optional[T]:
        component = self.components.get(component_id, None)
        if component is not None and not isinstance(component, type_):
            raise ValueError(
                f"ERROR. Component <{component_id}> has type {type(component)} not {type_}"
            )
        return component

    def get_components_by_type(self, type_: type[T]) -> list[T]:
        entries = self.components_by_type.get(type_, [])
        for i, entry in enumerate(entries):
            if not isinstance(entry, type_):
                raise TypeError(
                    f"ERROR. Entry {i + 1} in "
                    f"HydronicLayout.components_by_typ[{type_}] "
                    f"has the wrong type {type(entry)}"
                )
        return typing.cast(list[T], entries)

    def node_from_component(self, component_id: str) -> Optional[ShNode]:
        return self.nodes.get(self.nodes_by_component.get(component_id, ""), None)

    def component_from_node(
        self, node: Optional[ShNode]
    ) -> Optional[Component[Any, Any]]:
        return (
            self.components.get(
                node.component_id if node.component_id is not None else "", None
            )
            if node is not None
            else None
        )

    @classmethod
    def parent_hierarchy_name(cls, hierarchy_name: str) -> Optional[str]:
        last_delimiter = hierarchy_name.rfind(".")
        if last_delimiter == -1:
            return None
        return hierarchy_name[:last_delimiter]

    def parent_node(self, node: ShNode) -> Optional[ShNode]:
        h_name = self.parent_hierarchy_name(node.actor_hierarchy_name)
        if not h_name:
            return None
        parent = next(
            (n for n in self.nodes.values() if n.actor_hierarchy_name == h_name), None
        )
        if parent is None:
            raise DcError(f"{node} is missing parent {h_name}!")
        return self.node(h_name)

    @classmethod
    def boss_handle(cls, handle: str) -> Optional[str]:
        if "." not in handle:
            return None
        return ".".join(handle.split(".")[:-1])

    def boss_node(self, node: ShNode) -> Optional[ShNode]:
        boss_handle = self.boss_handle(node.handle)
        # No dots in your name: you are your own boss
        if not boss_handle:
            return node
        boss = next((n for n in self.nodes.values() if n.handle == boss_handle), None)
        if boss is None:
            raise DcError(f"{node} is missing boss {boss_handle}")
        return boss


    def node_from_handle(self, handle: str) -> Optional[ShNode]:
        return next((n for n in self.nodes.values() if n.handle == handle), None)

    def g_node(self, g_node_class: GNodeClass) -> GNodeGt:
        gn = self.g_node_by_class.get(g_node_class)
        if gn is None:
            raise DcError(
                f"layout has no {g_node_class.value} GNode "
                f"(has {sorted(c.value for c in self.g_node_by_class)})"
            )
        return gn

    @cached_property
    def ltn_g_node_alias(self) -> LeftRightDotStr:
        return self.g_node(GNodeClass.LeafTransactiveNode).Alias

    @cached_property
    def ltn_g_node_instance_id(self) -> UUID4Str:
        return self.g_node(GNodeClass.LeafTransactiveNode).GNodeId

    @cached_property
    def ltn_g_node_id(self) -> UUID4Str:
        return self.g_node(GNodeClass.LeafTransactiveNode).GNodeId

    @cached_property
    def terminal_asset_g_node_alias(self) -> LeftRightDotStr:
        return self.g_node(GNodeClass.TerminalAsset).Alias

    @cached_property
    def terminal_asset_g_node_id(self) -> UUID4Str:
        return self.g_node(GNodeClass.TerminalAsset).GNodeId

    @cached_property
    def scada_g_node_alias(self) -> LeftRightDotStr:
        return self.g_node(GNodeClass.Scada).Alias

    @cached_property
    def scada_g_node_id(self) -> UUID4Str:
        return self.g_node(GNodeClass.Scada).GNodeId

    @cached_property
    def all_nodes_in_agg_power_metering(self) -> list[ShNode]:
        """All nodes whose power is metered and included in power reporting by the
        Scada — the about-nodes of the transactive-power DerivedChannel's inputs
        (the metered set is declared once, by that channel)."""
        metered_nodes = []
        for dc in self.derived_channels.values():
            if dc.Strategy == "transactive-power":
                metered_nodes += [
                    self.data_channels[name].about_node
                    for name in dc.InputChannelNames
                ]
        return metered_nodes

    @cached_property
    def power_meter_node(self) -> ShNode:
        return next(
            filter(lambda x: x.ActorClass == ActorClass.PowerMeter, self.nodes.values())
        )

    @cached_property
    def power_meter_component(self) -> ElectricMeterComponent:
        if self.power_meter_node.component is None:
            raise ValueError(
                f"ERROR. power_meter_node {self.power_meter_node} has no component."
            )
        return typing.cast(ElectricMeterComponent, self.power_meter_node.component)

    @cached_property
    def power_meter_device_type(self) -> ElectricMeterDeviceTypeGt:
        if isinstance(self.power_meter_component.device_type, ElectricMeterDeviceTypeGt):
            return self.power_meter_component.device_type
        raise TypeError(
            f"ERROR. power_meter_component device_type {self.power_meter_component.device_type}"
            f" / {type(self.power_meter_component.device_type)} is not an ElectricMeterDeviceType"
        )
    def validate_tank_temp_calibration_consistency(self) -> None:
        """Each tank depth SHALL have a well-formed calibrated derived channel.

        The calibration now lives in the derived channel itself (Strategy
        `identity`, or `affine` with a `linear.one.dimensional.calibration` in
        Parameters) — there is no separate layout-level TankTempCalibrationMap to
        cross-check against. Affine well-formedness (the embedded Calibration) is
        validated by the base `validate_derived_channels`; here we require that the
        per-depth channel exists and uses an allowed strategy.
        """
        errors: list[str] = []
        depth_names = [f"buffer-depth{d}" for d in (1, 2, 3)]
        for tank_idx in range(1, self.total_store_tanks + 1):
            depth_names += [f"tank{tank_idx}-depth{d}" for d in (1, 2, 3)]

        for name in depth_names:
            dc = self.derived_channels.get(name)
            if dc is None:
                errors.append(f"Missing calibrated derived channel '{name}'")
            elif dc.Strategy not in ("identity", "affine"):
                errors.append(
                    f"DerivedChannel '{name}' must use identity or affine, "
                    f"got '{dc.Strategy}'"
                )

        if errors:
            raise DcError(
                "Tank temperature calibration:\n"
                + "\n".join(f"  - {e}" for e in errors)
            )

    @property
    def unreported_channels(self) -> set[str]:
        """Channels that exist in the layout but are not reported upstream:
        the disabled ones."""
        return set(self.disabled_channel_names)

    def heat_call_channel(self, circuit: ZoneCallCircuit) -> SpaceheatName:
        """The circuit's heat-call channel: the heat-call derived channel
        whose one input is the circuit's whitewire channel."""
        [name] = [
            d.Name
            for d in self.derived_channels.values()
            if d.Strategy == "heat-call"
            and list(d.InputChannelNames) == [circuit.WhitewireChannelName]
        ]
        return name

    @property
    def has_store_tanks(self) -> bool:
        return bool(self.store_tanks)

    @property
    def tank_device_temp_channels(self) -> set[str]:
        channels = set(HCN.buffer.devices)
        for tank in self.store_tanks.values():
            channels |= tank.devices
        return channels


    @classmethod
    def validate_house0(  # noqa: C901
        cls,
        load_args: LoadArgs,
        *,
        raise_errors: bool,
        errors: Optional[list[LoadError]] = None,
    ) -> None:
        nodes = load_args["nodes"]
        errors_caught = []

        # Check for essential nodes that must always exist
        essential_nodes = [
            CoreNodeNames.ltn,
            CoreNodeNames.primary_scada,
            CoreNodeNames.leaf_ally,
            CoreNodeNames.local_control,
            CoreNodeNames.derived_generator,
            # HSNN.vdc_relay,
            # House0NodeNames.tstat_common_relay,
            # House0NodeNames.store_charge_discharge_relay,
            # House0NodeNames.aquastat_ctrl_relay,
            # H0N.store_pump_failsafe,
            # House0NodeNames.primary_pump_scada_ops,
            # House0NodeNames.primary_pump_failsafe
        ]


        # Add pico_cycler if there are any pico-based actors
        pico_actor_classes = [ActorClass.ApiFlowModule, ActorClass.ApiTankModule, ActorClass.ApiBtuMeter]
        has_pico_actors = any(
            node.actor_class in pico_actor_classes
            for node in nodes.values()
        )
        # if has_pico_actors:
        #     essential_nodes.append(HSNN.pico_cycler)
        #     essential_nodes.append(HSNN.vdc_relay)  # Also needed for pico cycling

        # Check for missing essential nodes
        missing_nodes = []
        for node_name in essential_nodes:
            if node_name not in nodes:
                missing_nodes.append(node_name)


        if missing_nodes:
            error_msg = f"Missing essential nodes in layout: {', '.join(missing_nodes)}"
            if has_pico_actors and HSNN.pico_cycler in missing_nodes:
                error_msg += "\nNote: pico_cycler is required because layout contains pico-based actors"

            if raise_errors:
                raise DcError(error_msg)
            if errors is not None:
                errors_caught.append(LoadError("HydronicLayout", {"missing_nodes": missing_nodes}, DcError(error_msg)))
                

    @property
    def actuators(self) -> List[ShNode]:
        """The tree leaves: relays, 0-10V outputs, and the declared
        commandable heat-pump node (Hydronic.HpCommandNodeName) if any."""
        declared = self.hydronic.HpCommandNodeName
        twin = [self.node(declared)] if declared is not None else []
        return self.relays + self.zero_tens + twin
    
    @property
    def relays(self) -> List[ShNode]:
        return [
            node for node in self.nodes.values()
            if node.ActorClass == ActorClass.Relay
        ]
    
    @property
    def zero_tens(self) -> List[ShNode]:
        return [
            node for node in self.nodes.values()
            if node.ActorClass == ActorClass.ZeroTenOutputer
        ]

    @classmethod
    def from_sema(  # noqa: PLR0913
        cls,
        layout_sema_type: "House0Layout | House0NoSiegLayout | NolanLayout",
        *,
        capture_tuning: Optional[List[CaptureTuning]] = None,
        included_node_names: Optional[set[str]] = None,
        raise_errors: bool = True,
        errors: Optional[list[LoadError]] = None,
    ) -> "HydronicLayout":
        """Build the runtime layout from its authored sema word. The word's
        sub-objects are already typed, so nothing is decoded from a dict —
        the components, nodes and channels flow straight into the indexes.
        Capture tuning rides the operational-params artifact and is threaded
        in by the loader (see sema_to_dc.ops_and_sema_to_dc)."""
        if errors is None:
            errors = []
        device_types = cls.load_device_types(
            layout_sema_type.DeviceTypes,
            raise_errors=raise_errors,
            errors=errors,
        )
        components = cls.load_components(
            layout_sema_type.Components,
            device_types=device_types,
            raise_errors=raise_errors,
            errors=errors,
        )
        nodes = cls.load_nodes(
            layout_sema_type.ShNodes,
            components=components,
            raise_errors=raise_errors,
            errors=errors,
            included_node_names=included_node_names,
        )
        data_channels = cls.load_data_channels(
            layout_sema_type.DataChannels,
            nodes=nodes,
            raise_errors=raise_errors,
            errors=errors,
        )
        derived_channels = cls.load_derived_channels(
            layout_sema_type.DerivedChannels,
            nodes=nodes,
            raise_errors=raise_errors,
            errors=errors,
        )
        load_args: LoadArgs = {
            "device_types": device_types,
            "components": components,
            "nodes": nodes,
            "data_channels": data_channels,
            "derived_channels": derived_channels,
        }
        cls.resolve_links(
            load_args["nodes"],
            load_args["components"],
            raise_errors=raise_errors,
            errors=errors,
        )
        cls.validate_layout(load_args, raise_errors=raise_errors, errors=errors)
        cls.validate_house0(load_args, raise_errors=raise_errors, errors=errors)
        return HydronicLayout(
            layout_sema_type,
            device_types=device_types,
            components=components,
            nodes=nodes,
            data_channels=data_channels,
            derived_channels=derived_channels,
            capture_tuning=capture_tuning,
        )

    # Core nodes - common to ALL layouts
    @property
    def primary_scada(self) -> ShNode:
        name = CoreNodeNames.primary_scada
        n = self.node(name)
        if n is None:
            raise DcError(f"Primary Scada node {name} must exist for all layouts."
                          f"Check {self.layout_type_name}")
        return n

    @property
    def derived_generator(self) -> ShNode: 
        name = CoreNodeNames.derived_generator
        n = self.node(name)
        if n is None:
            raise DcError(f"Derived generator node {name} must exist for all layouts."
                          f"Check {self.layout_type_name}")
        return n
    
    @property
    def local_control(self) -> ShNode:
        name = CoreNodeNames.local_control
        n = self.node(name)
        if n is None:
            if n is None:
                raise DcError(f"Local control node {name} must exist for all layouts."
                                f"Check {self.layout_type_name}")
        return n
    
    @property
    def auto_node(self) -> ShNode:
        """Node used to disambiguate between admin control and automatic (local or ltn) control"""
        name = CoreNodeNames.auto
        n = self.node(name)
        if n is None:
            if n is None:
                raise DcError(f"Auto node {name} must exist for all layouts."
                                f"Check {self.layout_type_name}")
        return n

    @property
    def local_control_normal_node(self) -> ShNode:
        name = CoreNodeNames.local_control_normal
        n = self.node(name)
        if n is None:
            raise DcError(f"Local Control normal node {name} must exist for all layouts."
                            f"Check {self.layout_type_name}")
        return n

    @property
    def local_control_backup_node(self) -> ShNode:
        n = self.node(CoreNodeNames.local_control_backup)
        if n is None:
            raise DcError(f"{CoreNodeNames.local_control_backup} exists only when "
                          "the layout declares a Backup")
        return n

    @property
    def local_control_cold_override_node(self) -> ShNode:
        n = self.node(CoreNodeNames.local_control_cold_override)
        if n is None:
            raise DcError(f"{CoreNodeNames.local_control_cold_override} is known to exist")
        return n

    @property
    def local_control_scada_blind_node(self) -> ShNode:
        n = self.node(CoreNodeNames.local_control_scada_blind)
        if n is None:
            raise DcError(f"{CoreNodeNames.local_control_scada_blind} is known to exist")
        return n

    @property
    def local_control_standby_node(self) -> ShNode:
        n = self.node(CoreNodeNames.local_control_standby)
        if n is None:
            raise DcError(f"{CoreNodeNames.local_control_standby} is known to exist")
        return n
    
    @property
    def hp_boss(self) -> ShNode:
        n = self.node(HSNN.hp_boss)
        if n is None:
            raise DcError(f"{HSNN.hp_boss} is known to exist")
        return n

    @property
    def has_sieg_loop(self) -> bool:
        """The plant has a Siegenthaler loop: a sieg-loop node is in the
        layout. The word decides it (gw.house0.layout requires the node;
        gw.house0.no.sieg and gw.nolan.layout have none)."""
        return self.node(House0NodeNames.sieg_loop, None) is not None

    @property
    def has_secondary_pump(self) -> bool:
        """A plant with a heat exchanger between the heat pump and the
        house has a secondary pump on the house side (gw.nolan.layout,
        gw.house0.no.sieg); gw.house0.layout has none."""
        return self.node(HSNN.secondary_pump_relay, None) is not None

    @property
    def fixed_subtrees(self) -> list[tuple[ShNode, list[ShNode]]]:
        """The interior nodes that own relays whoever holds the tree, each
        with the relays under it: hp-boss owns the call relay in every
        layout and the secondary pump where the plant has one; sieg-loop
        owns the loop pair where the layout has the loop. A tree rewrite
        reparents the owner and keeps its relays under it. five-v-boss is
        not here: it hangs under the tree's root and its subtree takes
        its shape from its state."""
        hp_boss_relays = [self.hp_scada_ops_relay]
        if self.has_secondary_pump:
            hp_boss_relays.append(self.secondary_pump_relay)
        if self.is_house0_no_sieg:
            hp_boss_relays.append(self.secondary_pump_hack_relay)
        subtrees = [(self.hp_boss, hp_boss_relays)]
        sieg_loop = self.node(House0NodeNames.sieg_loop, None)
        if sieg_loop is not None:
            subtrees.append((sieg_loop, [self.hp_loop_on_off, self.hp_loop_keep_send]))
        return subtrees

    @property
    def admin_may_take(self) -> list[ShNode]:
        """The fixed relays admin may take out from under their owner for
        an admin session: the secondary pump where the plant has one and,
        on gw.house0.no.sieg, the hack relay that moves with it. The call
        relay and the loop pair stay with their owners under every root."""
        relays: list[ShNode] = []
        if self.has_secondary_pump:
            relays.append(self.secondary_pump_relay)
        if self.is_house0_no_sieg:
            relays.append(self.secondary_pump_hack_relay)
        return relays
    
    @property
    def leaf_ally(self) -> ShNode:
        n = self.node(CoreNodeNames.leaf_ally)
        if n is None:
            raise DcError(f"{CoreNodeNames.leaf_ally} is known to exist")
        return n
    
    @property
    def ltn(self) -> ShNode:
        n = self.node(CoreNodeNames.ltn)
        if n is None:
            raise DcError(f"{CoreNodeNames.ltn} is known to exist")
        return n
    
    @property
    def five_v_boss(self) -> ShNode:
        n = self.node(HSNN.five_v_boss)
        if n is None:
            raise DcError(f"{HSNN.five_v_boss} is known to exist")
        return n

    @property
    def pico_cycler(self) -> ShNode:
        n = self.node(HSNN.pico_cycler)
        if n is None:
            raise DcError(f"{HSNN.pico_cycler} is known to exist")
        return n

    @property
    def dist_010v(self) -> ShNode:
        n = self.node(HSNN.dist_010v)
        if n is None:
            raise DcError(f"{HSNN.dist_010v} is known to exist")
        return n

    @property
    def store_010v(self) -> ShNode:
        n = self.node(HSNN.store_010v)
        if n is None:
            raise DcError(f"{HSNN.store_010v} is known to exist")
        return n

    @property
    def primary_010v(self) -> ShNode:
        n = self.node(HSNN.primary_010v)
        if n is None:
            raise DcError(f"{HSNN.primary_010v} is known to exist")
        return n

    ################################
    # Relays
    ################################

    @property
    def is_house0(self) -> bool:
        """Layout has sema type gw.house0.layout"""
        return self.layout_type_name == HOUSE0_LAYOUT_TYPE_NAME

    @property
    def is_house0_no_sieg(self) -> bool:
        """Layout has sema type gw.house0.no.sieg: a House0 plant with no
        Siegenthaler loop and a heat exchanger with a secondary pump."""
        return self.layout_type_name == HOUSE0_NO_SIEG_LAYOUT_TYPE_NAME

    @property
    def is_nolan(self) -> bool:
        """Layout has sema type gw.nolan.layout"""
        return self.layout_type_name == NOLAN_LAYOUT_TYPE_NAME

    def scada_board(self) -> ScadaBoardComponent:
        """The layout's one scada board component (the Nolan word's
        BoardResolution axiom forces exactly one). The bus actor takes its
        backend from this board's record."""
        boards = [
            c for c in self.components.values() if isinstance(c, ScadaBoardComponent)
        ]
        if len(boards) != 1:
            raise DcError(
                f"expected exactly one scada board component in the layout; "
                f"found {len(boards)}"
            )
        return boards[0]

    def has_simulated_component(self) -> bool:
        """True if any component or device type in the layout is simulated: a
        `sim.*` component TypeName, or a DeviceType value belonging to the
        simulated-device vocabulary (gw1.sim.device.type, disjoint from
        gw1.device.type). A layout carrying any sim device is simulated by
        construction; this is what the scada's is_simulated answers from."""
        sim_values = set(SimDeviceType.values())
        for component in self.components.values():
            if component.gt.TypeName.startswith("sim."):
                return True
            if getattr(component.gt, "DeviceType", None) in sim_values:
                return True
        for record in self.device_types.values():
            if getattr(record, "DeviceType", None) in sim_values:
                return True
        return False

    def required_node(self, name: LeftRightDotStr) -> ShNode:
        """A node the layout word's axioms force to exist. A miss means the
        contract was bypassed."""
        node = self.node(name)
        if node is None:
            contract = (
                f"a {self.layout_type_name} axiom"
                if self.layout_type_name
                else "the layout contract"
            )
            raise DcError(
                f"required node {name} absent from layout ({contract} was bypassed)"
            )
        return node


    # --- Actuators ---

    @property
    def vdc_relay(self) -> ShNode:
        """Relay that power-cycles the 5VDC bus where all the pico's live"""
        if self.is_nolan or self.is_house0 or self.is_house0_no_sieg:
            return self.required_node(HSNN.vdc_relay)
        raise NotImplementedError(f"Unknown if {self.layout_type_name}"
                                  "has a vdc_relay")


    @property
    def hp_scada_ops_relay(self) -> ShNode:
        """Calls the heat pump on and off."""
        return self.required_node(HSNN.hp_scada_ops_relay)

    # --- shared concept, different node per family ---

    @property
    def iso_valve(self) -> ShNode:
        """The relay throwing the store's isolation valve.

        On Nolan this relay does that and only that. On House0 it is the
        charge/discharge relay: one relay throwing both the ISO valve and the
        charge/discharge valve, so opening the ISO valve there also puts the
        plant in the discharge position. Command it through
        `store_charge_discharge_relay` when the charge/discharge sense is what
        you mean.
        """
        if self.is_nolan:
            return self.required_node(NolanNodeNames.iso_valve_relay)
        return self.required_node(House0NodeNames.store_charge_discharge_relay)

    @property
    def store_charge_discharge_relay(self) -> ShNode:
        """Selects charging vs discharging the store.

        House0 does this with a two-way valve on the same relay as the ISO
        valve (see `iso_valve`); Nolan with a separate open/close discharge
        valve, so the two are distinct nodes there.
        """
        if self.is_nolan:
            return self.required_node(NolanNodeNames.discharge_valve_relay)
        return self.required_node(House0NodeNames.store_charge_discharge_relay)

    @property
    def store_pump_relay(self) -> ShNode:
        """Turns the store pump on and off."""
        if self.is_nolan or self.is_house0 or self.is_house0_no_sieg:
            return self.required_node(HSNN.store_pump_relay)

    # --- House0 words only ---

    @property
    def tstat_common_relay(self) -> ShNode:
        if self.is_house0 or self.is_house0_no_sieg:
            return self.required_node(House0NodeNames.tstat_common_relay)
        raise DcError(f"a {self.layout_type_name} plant has no tstat common relay")

    @property
    def hp_failsafe_relay(self) -> ShNode:
        """Hands heat-pump control to the scada or back to the tank aquastat."""
        if self.is_house0 or self.is_house0_no_sieg:
            return self.required_node(House0NodeNames.hp_failsafe_relay)
        raise DcError(f"a {self.layout_type_name} plant has no hp failsafe relay")

    @property
    def aquastat_control_relay(self) -> ShNode:
        """Hands the aquastat to the scada or back to the oil boiler."""
        if self.is_house0 or self.is_house0_no_sieg:
            return self.required_node(House0NodeNames.aquastat_ctrl_relay)
        raise DcError(f"a {self.layout_type_name} plant has no aquastat ctrl relay")

    @property
    def primary_pump_scada_ops(self) -> ShNode:
        """Nolan does not control its primary pump."""
        if self.is_house0:
            return self.required_node(House0NodeNames.primary_pump_scada_ops)
        raise DcError(f"a {self.layout_type_name} plant has no primary pump scada ops relay")

    @property
    def primary_pump_failsafe(self) -> ShNode:
        """Hands the primary pump to the scada or back to the heat pump."""
        if self.is_house0:
            return self.required_node(House0NodeNames.primary_pump_failsafe)
        raise DcError(f"a {self.layout_type_name} plant has no primary pump failsafe relay")

    @property
    def hp_loop_on_off(self) -> ShNode:
        """Drives the Siegenthaler loop valve (with `hp_loop_keep_send`).
        Nolan has no Siegenthaler loop."""
        if self.is_house0:
            return self.required_node(House0NodeNames.hp_loop_on_off)
        raise DcError(f"a {self.layout_type_name} plant has no hp loop on/off relay")

    @property
    def hp_loop_keep_send(self) -> ShNode:
        """Sets which way `hp_loop_on_off` moves the Siegenthaler valve."""
        if self.is_house0:
            return self.required_node(House0NodeNames.hp_loop_keep_send)
        raise DcError(f"a {self.layout_type_name} plant has no hp loop keep/send relay")

    @property
    def secondary_pump_relay(self) -> ShNode:
        """Turns the secondary (heat-exchanger side) pump on and off, where
        the plant has a heat exchanger (`has_secondary_pump`)."""
        if self.has_secondary_pump:
            return self.required_node(HSNN.secondary_pump_relay)
        raise DcError(f"a {self.layout_type_name} plant has no secondary pump relay")

    @property
    def secondary_pump_hack_relay(self) -> ShNode:
        """The relay whose contacts the secondary pump's feed still passes
        through, energized with the pump; a gw.house0.no.sieg plant has it
        until the relay is wired out."""
        if self.is_house0_no_sieg:
            return self.required_node(House0NodeNames.secondary_pump_hack_relay)
        raise DcError(f"a {self.layout_type_name} plant has no secondary pump hack relay")

    # --- Nolan plant only ---

    @property
    def store_top_elt_relay(self) -> ShNode:
        """Switches the store tank's top electric element."""
        if self.is_nolan:
            return self.required_node(TankNodeNames(1).top_elt_relay)
        raise DcError(f"a {self.layout_type_name} plant has no store top element relay")

    @property
    def store_bottom_elt_relay(self) -> ShNode:
        """Switches the store tank's bottom electric element."""
        if self.is_nolan:
            return self.required_node(TankNodeNames(1).bottom_elt_relay)
        raise DcError(f"a {self.layout_type_name} plant has no store bottom element relay")

    def scada2_g_node_name(self) -> LeftRightDotStr:
        return f"{self.scada_g_node_alias}.{CoreNodeNames.secondary_scada}"
