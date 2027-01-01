"""
Scada prime-actor implementation.

This module does not hand-wire the full SCADA actor graph by itself. SCADA runs
as the prime actor inside a gwproactor app, and the proactor/bootstrap path
loads child actors from the hardware layout and actor registry.

In practice, that means layout ActorClass values must match the actor exports in
gw_spaceheat/actors/__init__.py. If an ActorClass is present in the layout but
does not resolve through that registry, the proactor app will not be able to
instantiate the expected actor at runtime.
"""
import subprocess
from pathlib import Path
from aiohttp.web_request import Request
from aiohttp.web_response import Response
import asyncio
import typing
import uuid
import time
import pytz
from typing import Any, Optional
from gwproactor import CommunicatorInterface
from gwproactor import ProactorLogger

from gwproactor.actors.actor import PrimeActor
from transitions import Machine
from gwproto.message import Header, Message
from gwproto.messages import EventBase
from gwproto.messages import PingMessage

from clock import TimestepClock

from gwsproto.enums import ActorClass, DispatchRefusalReason

from actors.scada_interface import ScadaInterface
from gwsproto.data_classes.hydronic_layout import HydronicLayout
from gwsproto.named_types import FsmFullReport, HouseOperatingStatus, PowerWatts, ScadaCommit, SendSnap, ReportEvent

from actors import command_reply
from gwsproto.enums import ScadaCmdRefusalReason


from gwsproto.named_types import (
    ChannelReadings, MachineStates,
    SingleReading, SyncedReadings,
)

from actors.command_node import build_command_tree
from actors.five_v_boss import shape_five_v_subtree
from actors.scada_data import ScadaData, load_operational_params, save_operational_params
from actors.state_machines import declared_state_machines
from actors.config import ScadaSettings
from gwsproto.data_classes.sh_node import ShNode
from gwsproto.property_format import SpaceheatName
from gwproactor import QOS

from gwproactor.links import Transition
from gwproactor.message import MQTTReceiptPayload

from actors.in_process_messages import BreakServiceContract, ChannelSubscribe, HeatPumpDown, MachineStateSubscribe
from actors.local_control_loader import LocalControl
from actors.leaf_ally_loader import LeafAlly
from actors.codec_factories import ScadaCodecFactory
from actors.contract_handler import ContractHandler
from gwsproto.data_classes.components.web_server_component import WebServerComponent
from gwsproto.enums import (FiveVBossState, HpBossState, LeafAllyBufferOnlyState,  LeafAllyAllTanksState,
                            LogLevel,
                            MoveSiegValve, RebootPicos, SiegValveState, Turn5VOnOff,
                            SlowDispatchContractStatus, LocalControlTopState,
                   MainAutoEvent, MainAutoState, SeasonalStorageMode,  TopState, TurnHpOnOff)

from gwsproto.named_types import ( ActuatorsReady,
    AdminDispatch, AdminAnalogDispatch, AdminKeepAlive, AdminReleaseControl, AllyGivesUp, ChannelFlatlined,
    FloOptimalPath, FloParams, FloPreviousRun, FloRecommendation, FloRefusal,
    FsmEvent, Glitch, GoDormant, CommandInterface, CommandTransition, LayoutLite, NoNewContractWarning,
    ResetHpKeepValue, ScadaControlCapabilities,
    SendControlCapabilities, SendLayout, SetLwtControlParams, SetTargetLwt, SiegLoopEndpointValveAdjustment,
    SiegTargetTooLow, SingleMachineState, SlowContractHeartbeat, SlowContractRejection, SlowDispatchContract, SuitUp, WakeUp,
)
from gwsproto.names.core.node_names import CoreNodeNames, ScadaWeb
from gwsproto.names.hydronic_spaceheat.node_names import HydronicSpaceheatNodeNames as HSNN
from gwsproto.names.house0.node_names import House0NodeNames
from gwsproto.type_helpers.command_tree_axioms import LOCAL_CONTROL_STATE_NODES


from sema_to_dc import OperationalParams, deed_grants_dispatch
from actors.hydronic.shared import buffer_fresh, dispatch_channels
from scada_app_interface import ScadaAppInterface

UNKNOWN_CHANNEL_LOG_PERIOD_S = 15
DISABLED_ROSTER_PERIOD_S = 24 * 3600


# gw_spaceheat/actors/scada.py -> actors -> gw_spaceheat -> gridworks-scada
SCADA_REPO_ROOT = Path(__file__).resolve().parents[2]


def git_commit_of(repo_root: Path) -> Optional[str]:
    """The full HEAD hash of the checkout at repo_root, suffixed -dirty when
    its tracked files differ from HEAD; None when repo_root is not a git
    checkout or git is unavailable."""
    if not (repo_root / ".git").exists():
        return None
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root, capture_output=True, text=True, check=True,
        ).stdout.strip()
        clean = subprocess.run(
            ["git", "diff-index", "--quiet", "HEAD", "--"],
            cwd=repo_root, capture_output=True,
        ).returncode == 0
    except (subprocess.CalledProcessError, FileNotFoundError):
        return None
    return head if clean else f"{head}-dirty"


class Scada(PrimeActor, ScadaInterface):
    ASYNC_POWER_REPORT_THRESHOLD = 0.05
    STARTUP_ANNOUNCE_POLL_S = 1
    # How long the stored-contract resume waits for the first fresh buffer
    # before it reads the blindness as a refusal. The buffer channels of a
    # booting scada arrive with the first pico posts, tens of seconds in
    # (22 s on oak); a buffer still unread at the bound is a blind scada.
    RESUME_BLIND_BOUND_S = 120
    DEFAULT_ACTORS_MODULE = "actors"
    LTN_MQTT = "gridworks_mqtt"
    LOCAL_MQTT = "local_mqtt"
    ADMIN_MQTT = "admin"

    _data: ScadaData
    _last_report_second: int
    _last_snap_s: int
    _channels_reported: bool
    _admin_timeout_task: Optional[asyncio.Task] = None
    resume_task: Optional[asyncio.Task] = None
    _stop_requested: bool = False
    _contract_handler: ContractHandler

    top_states = ["Auto", "Admin"]
    top_transitions = [
        {"trigger": "AdminWakesUp", "source": "Auto", "dest": "Admin"},
        {"trigger": "AdminTimesOut", "source": "Admin", "dest": "Auto"},
        {"trigger": "AdminReleasesControl", "source": "Admin", "dest": "Auto"},
    ]

    main_auto_states = MainAutoState.values()
    main_auto_transitions = [
        {"trigger": "DispatchContractLive", "source": "LocalControl", "dest": "LeafTransactiveNode"},
        {"trigger": "ContractGracePeriodEnds", "source": "LeafTransactiveNode", "dest": "LocalControl"},
        {"trigger": "LtnReleasesControl", "source": "LeafTransactiveNode", "dest": "LocalControl"},
        {"trigger": "AllyGivesUp", "source": "LeafTransactiveNode", "dest": "LocalControl"},
        {"trigger": "AutoGoesDormant", "source": "LeafTransactiveNode", "dest": "Dormant"},
        {"trigger": "AutoGoesDormant", "source": "LocalControl", "dest": "Dormant"},
        {"trigger": "AutoWakesUp", "source": "Dormant", "dest": "LocalControl"},
    ]

    @property
    def services(self) -> ScadaAppInterface:
        return typing.cast(ScadaAppInterface, self._services)

    def __init__(self, name: str, services: ScadaAppInterface) -> None:
        super().__init__(name, services)
        if not isinstance(services.hardware_layout, HydronicLayout):
            raise Exception("Make sure to pass HydronicLayout object as hardware_layout!")
        self.got_first_buffer_reading = False
        self.is_simulated = self.services.is_simulated
        if self.services.is_simulated:
            self.log("SIMULATED")
        self.log(f"clock: {type(self.services.clock).__name__}")
        if isinstance(self.services.clock, TimestepClock):
            # Each coordinator step pings upstream so harness pacing keeps
            # the link active.
            self.services.clock.on_step = self._on_sim_timestep
        self._layout: HydronicLayout = typing.cast(HydronicLayout, services.hardware_layout)
        self._data = ScadaData(
            self.settings, self._layout, load_operational_params(self.settings)
        )
        # super().__init__(name=name, settings=settings, hardware_layout=hardware_layout)
        now = int(time.time())
        self._channels_reported = False
        self._last_report_second = int(now - (now % self.settings.seconds_per_report))
        self._last_snap_s = int(now - (now % self.settings.seconds_per_snapshot))

        boot_boss = (
            self.layout.local_control_standby_node
            if self.ops.Standby
            else self.layout.local_control_normal_node
        )
        self.set_command_tree(boot_boss)
        self.top_state: TopState = TopState.Auto
        # The slow facts of the LTN-scada agreement, sent once after the startup
        # announcements and then only when one changes.
        self.ltn_dispatching: bool = False
        self.last_operating_status: Optional[HouseOperatingStatus] = None
        self.top_machine = Machine(
            model=self,
            states=Scada.top_states,
            transitions=Scada.top_transitions,
            initial=TopState.Auto,
            send_event=False,
            model_attribute="top_state",
        )
        self.auto_state: MainAutoState = MainAutoState.LocalControl
        self.auto_machine = Machine(
            model=self,
            states=Scada.main_auto_states,
            transitions=Scada.main_auto_transitions,
            initial=MainAutoState.LocalControl,
            send_event=False,
            model_attribute="auto_state",
        )
        self.timezone = pytz.timezone(self.ops.Tariff.TimezoneStr)
        self._contract_handler: ContractHandler = ContractHandler(
            settings=self.settings,
            layout=self.layout,
            node=self.node,
            timezone=self.timezone,
            logger=self.logger.add_category_logger(
                ContractHandler.LOGGER_NAME,
                level=self.settings.contract_rep_logging_level,
            )
        )
        self.initialize_hierarchical_state_data()

        self.channel_subscribers: dict[SpaceheatName, list[SpaceheatName]] = {}
        self.machine_state_subscribers: dict[SpaceheatName, list[SpaceheatName]] = {}

        # Initialize actuator tracking
        self.ready_actuators = set()
        self.all_actuators_ready = False

        # Define which actuators must report ready: every 0-10V output
        # (each reports once its heartbeat task is up)
        self.required_actuators = {
            node
            for node in self.layout.nodes.values()
            if node.ActorClass == ActorClass.ZeroTenOutputer
        }

        # Define which actors depend on actuator readiness
        self.actuator_dependents = {self.local_control}
        sieg_loop = self.layout.node(House0NodeNames.sieg_loop)
        if sieg_loop is not None:
            self.actuator_dependents.add(sieg_loop)

        # configure web APIs
        for ws in self.layout.get_components_by_type(WebServerComponent):
            cfg = ws.web_server_gt
            self.services.add_web_server_config(
                name=cfg.Name,
                host=cfg.Host,
                port=cfg.Port,
                enabled=cfg.Serve,
                server_kwargs=cfg.Kwargs,
            )

        self.services.add_web_route(
            server_name=ScadaWeb.DEFAULT_SERVER_NAME,
            method="GET",
            path="/ping",
            handler=self._handle_ping,
        )

    # And add the handler method:
    async def _handle_ping(self, request: Request) -> Response:
        """Simple ping endpoint for connectivity checks"""
        return Response(text="pong", status=200)

    def stop(self):
        self._stop_requested = True
        if isinstance(self.services.clock, TimestepClock):
            self.services.clock.stop()
        if self.services.plant_link is not None:
            self.services.plant_link.stop()

    def _on_sim_timestep(self, time_unix_s: int) -> None:
        """Bridge keepalive: ping upstream on each received timestep so the
        link stays active under harness pacing. Runs on the paho thread;
        paho's publish is thread-safe. The LTN's own keepalive covers the
        other direction."""
        try:
            self.services.publish_message(
                self.services.upstream_client,
                PingMessage(Src=self.services.publication_name),
            )
        except Exception as e:  # noqa: BLE001
            self.logger.warning(f"sim-time ping failed: {e}")

    @property
    def logger(self) -> ProactorLogger:
        return self.services.logger

    @property
    def contract_handler(self) -> ContractHandler:
        return self._contract_handler

    @property
    def data(self) -> ScadaData:
        return self._data

    @property
    def ops(self) -> OperationalParams:
        """The home's authored operational params, of this home's family
        (House0 or Nolan — see sema_to_dc.APPROVED_PAIRS)."""
        return self._data.ops

    def start_tasks(self) -> typing.Sequence[asyncio.Task]:
        # The paho threads of the timestep clock and the plant link start
        # with the scada's tasks, not at construction: an
        # instantiated-but-never-run scada (the in-process tests) has no use
        # for them and would leak the threads.
        if isinstance(self.services.clock, TimestepClock):
            self.services.clock.start()
        plant_tasks = (
            self.services.plant_link.start() if self.services.plant_link is not None else []
        )
        # The stored contract is loaded before any message is processed, so
        # an offer never meets a contract still waiting in the store.
        loaded_contract_hb = self.contract_handler.initialize()
        self.resume_task = asyncio.create_task(
            self.resume_at_first_forecast(loaded_contract_hb), name="contract_resumer"
        )
        return [
            *plant_tasks,
            asyncio.create_task(self.report_sending_task(), name="report_sender"),
            asyncio.create_task(self.snap_sending_task(), name="snap_sender"),
            asyncio.create_task(
                self.unknown_channel_logging_task(), name="unknown_channel_logger"
            ),
            asyncio.create_task(
                self.disabled_roster_task(), name="disabled_roster"
            ),
            asyncio.create_task(
                self.state_tracker(), name="scada top_state_tracker"
            ),
            asyncio.create_task(
                self.announce_at_first_broker_link(), name="startup_announcer"
            ),
            self.resume_task,
        ]

    @classmethod
    def get_codec_factory(cls) -> ScadaCodecFactory:
        return ScadaCodecFactory()


    #######################################
    # Messages
    #######################################

    def process_scada_message(self, from_node: ShNode, payload: Any) -> None:
        """Process NamedTypes sent to primary scada"""
        # Todo: turn msg into GwBase
        match payload:
            case ActuatorsReady():
                try:
                    self.process_actuators_ready(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_actuators_ready: \n {e}")
            case AdminDispatch():
                try:
                    self.process_admin_dispatch(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_admin_dispatch: \n {e}")
            case AdminAnalogDispatch():
                try:
                    self.process_admin_analog_dispatch(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_admin_dispatch: \n {e}")
            case AdminKeepAlive():
                try:
                    self.process_admin_keep_alive(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_admin_keep_alive: \n {e}")
            case AdminReleaseControl():
                try:
                    self.process_admin_release_control(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with admin_release_control: \n {e}")
            case AllyGivesUp():
                try:
                    self.process_ally_gives_up(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_ally_gives_up: \n {e}")
            case ChannelFlatlined():
                try:
                    self.data.flush_channel_from_latest(payload.Channel.Name)
                    self.forward_to_channel_subscribers(from_node, payload.Channel.Name, payload)
                except Exception as e:
                    self.log(f"Trouble with ChannelFlatlined: \n {e}")
            case BreakServiceContract():
                self.process_break_service_contract(from_node, payload)
            case HeatPumpDown():
                self.process_heat_pump_down(from_node, payload)
            case ChannelSubscribe():
                self.process_channel_subscribe(from_node, payload)
            case ChannelReadings():
                try:
                    self.process_channel_readings(from_node, payload)
                except Exception as e:
                    self.logger.error(f"problem with process_channel_readings: \n {e}")
            case MachineStateSubscribe():
                self.process_machine_state_subscribe(from_node, payload)
            case FsmFullReport():
                try:
                    self.process_fsm_full_report(from_node, payload)
                except Exception as e:
                    self.logger.error(f"problem with process_fsm_full_report: \n {e}")
            case FloOptimalPath() | FloParams() | FloPreviousRun() | FloRecommendation() | FloRefusal():
                # The LTN's record of its FLO run, and a refusal of one, addressed
                # to the scada so the broker journals it; nothing for the scada to do.
                pass
            case Glitch():
                new_glitch = Glitch(
                    FromGNodeAlias=payload.FromGNodeAlias,
                    Node=payload.Node,
                    Type=payload.Type,
                    Summary=payload.Summary,
                    Details=payload.Details,
                    CreatedMs=payload.CreatedMs
                )
                self._send_to(self.ltn, new_glitch)
            case MachineStates():
                try:
                    self.process_machine_states(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_machine_states: \n {e}")
            case PowerWatts():
                try:
                    self.process_power_watts(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_power_watts: \n {e}")
            case ResetHpKeepValue():
                try:
                    self.process_reset_hp_keep_value(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_reset_hp_keep_value: \n {e}")
            case SendControlCapabilities():
                try:
                    self._send_to(from_node, self.control_capabilities)
                except Exception as e:
                    self.log(f"Trouble with SendControlCapabilities: {e}")
            case SendLayout():
                try:
                    if from_node == self.ltn:
                        self.announce_posture()
                    else:
                        self._send_to(from_node, self.layout_lite)
                except Exception as e:
                    self.log(f"Trouble with SendLayout: {e}")
            case SendSnap():
                try:
                    self._send_to(from_node, self._data.make_snapshot())
                except Exception as e:
                    self.log(f"Trouble with SendSnap: {e}")
            case SetLwtControlParams():
                try:
                    self.process_set_lwt_control_params(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_set_lwt_control_params: {e}")
            case SetTargetLwt():
                try:
                    self.process_set_target_lwt(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_set_target_lwt: {e}")
            case SiegLoopEndpointValveAdjustment():
                try:
                    self.process_sieg_loop_endpoint_valve_adjustment(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_sieg_loop_endpoint_valve_adjustment: \n {e}")
            case SiegTargetTooLow():
                # send up to ltn so we have a record
                self._send_to(self.ltn, payload)
            case SingleMachineState():
                try:
                    self.process_single_machine_state(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_single_machine_state_: \n {e}")
            case SingleReading():
                try:
                    self.process_single_reading(from_node, payload)
                except Exception as e:
                    self.payload = payload
                    self.from_node = from_node
                    self.log(f"Trouble with process_single_reading: \n {e}")
            case SlowContractHeartbeat():
                try:
                    self.process_slow_contract_heartbeat(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_slow_contract_heartbeat: \n {e}")
            case SuitUp():
                try:
                    self.process_suit_up(from_node, payload)
                except Exception as e:
                    self.logger.error(f"Trouble with process_suit_up: \n {e}")
            case SyncedReadings():
                try:
                    self.process_synced_readings(from_node, payload)
                except Exception as e:
                    self.log(f"Trouble with process_synced_reading: \n {e}")
            case _:
                raise ValueError(f"Scada does not expect to receive[{type(payload)}!]")

    def get_communicator(self, name: str) -> Optional[CommunicatorInterface]:
        return self.services.get_communicator(name)

    #####################################################################
    # Process Messages
    #####################################################################

    def process_actuators_ready(
            self, from_node: ShNode, payload: ActuatorsReady
    ) -> None:
        """Tracks which actuators are ready and notifies dependent actors when all are ready"""
        self.ready_actuators.add(from_node)
        self.log(f"Actuator {from_node.name} is ready. {len(self.ready_actuators)}/{len(self.required_actuators)}")

        # Check if all required actuators are ready
        if self.required_actuators.issubset(self.ready_actuators):
            self.all_actuators_ready = True
            self.log("All actuators are ready!")
            # Notify dependent actors that need to know when actuators are ready
            for dependent in self.actuator_dependents:
                self._send_to(dependent, ActuatorsReady())

    def process_admin_dispatch(
        self, from_node: ShNode, payload: AdminDispatch
    ) -> None:
        if from_node != self.admin:
            self.log(f"Ignoring AdminDispatch from {from_node.name}. Expected admin!")
            return

        if not self.top_state == TopState.Admin:
            self.admin_wakes_up()
            self.log("Admin Wakes Up")
        self._renew_admin_timeout(timeout_seconds=payload.TimeoutSeconds)
        event = payload.DispatchTrigger
        self.log(f"AdminDispatch {event.EventName} to {event.ToHandle}")

        to_name = event.ToHandle.split(".")[-1]
        if not self.admin_takes(to_name, event):
            return
        self.admin_returns(to_name, event)
        # TODO: change this to work if relays etc are NOT on primary scada
        if communicator := self.get_communicator(to_name):
            communicator.process_message(
                Message(
                    header=Header(
                        Src=CoreNodeNames.admin,
                        Dst=communicator.name,
                        MessageType=event.TypeName,
                    ),
                    Payload=event,
                )
            )

    def admin_takes(self, to_name: str, event: FsmEvent) -> bool:
        """A dispatch to a relay admin may take (the layout's
        `admin_may_take`) while it still hangs under its owner asks for
        the move: with hp-boss last reported HpOff the relay's handle goes
        to admin.<name>, the tree is published and the dispatch goes on
        to the relay. Otherwise the dispatch is nacked Busy to admin and
        not forwarded. A dispatch to any other node, or to a relay already
        taken, is forwarded as it is. The relay returns to its owner on
        the next tree rebuild, at admin's release or timeout."""
        to_node = next((n for n in self.layout.admin_may_take if n.Name == to_name), None)
        if to_node is None:
            return True
        taken_handle = f"{self.admin.handle}.{to_node.Name}"
        if to_node.handle == taken_handle:
            return True
        latest = self._data.latest_machine_state.get(HSNN.hp_boss)
        if latest is None or latest.State != HpBossState.HpOff:
            self.log(
                f"Admin may not take {to_node.Name}: hp-boss is "
                f"{latest.State if latest is not None else 'unreported'}"
            )
            self._send_to(
                self.admin,
                command_reply.nack(
                    to_node.handle, event.FromHandle, event.TriggerId, ScadaCmdRefusalReason.Busy
                ),
            )
            return False
        to_node.Handle = taken_handle
        self._send_to(self.ltn, build_command_tree(self.layout))
        self.log(f"Admin takes {to_node.Name}: {to_node.handle}")
        return True

    def admin_returns(self, to_name: str, event: FsmEvent) -> None:
        """Admin's TurnOn to hp-boss hands back every relay admin has
        taken: the handles go under hp-boss again, the tree is published
        and hp-boss gets WakeUp, so it commands the pump from hp-watch
        before the TurnOn reaches it. The heat pump runs only with hp-boss
        driving the pump, and the operator's TurnOn says that is what they
        want. Any other dispatch leaves the taken relays where they are."""
        if to_name != HSNN.hp_boss or event.EventName != TurnHpOnOff.TurnOn:
            return
        taken = [n for n in self.layout.admin_may_take if n.handle == f"{self.admin.handle}.{n.Name}"]
        if not taken:
            return
        for node in taken:
            node.Handle = f"{self.hp_boss.handle}.{node.Name}"
        self._send_to(self.ltn, build_command_tree(self.layout))
        self._send_to(self.hp_boss, WakeUp(ToName=self.hp_boss.Name))
        self.log(f"Admin returns {', '.join(n.Name for n in taken)} to {self.hp_boss.handle}")

    def process_admin_analog_dispatch(
        self, from_node: ShNode, payload: AdminAnalogDispatch
    ) -> None:
        if from_node != self.admin:
            self.log(f"Ignoring AdminAnalogDispatch from {from_node.name}. Expected admin!")
            return
        if not self.top_state == TopState.Admin:
            self.admin_wakes_up()
            self.log("Admin Wakes Up")
        self._renew_admin_timeout(timeout_seconds=payload.TimeoutSeconds)
        dispatch = payload.Dispatch
        self.log(f"AdminAnalogDispatch {dispatch.Value} to {dispatch.ToHandle}")
        to_name = dispatch.ToHandle.split(".")[-1]
        if communicator := self.get_communicator(to_name):
            communicator.process_message(
                Message(
                    header=Header(
                        Src=CoreNodeNames.admin,
                        Dst=communicator.name,
                        MessageType=dispatch.TypeName,
                    ),
                    Payload=dispatch,
                )
            )

    def process_admin_release_control(
        self, from_node: ShNode, payload: AdminReleaseControl
    ) -> None:
        if from_node != self.admin:
            self.log(
                f"Ignoring AdminReleaseControl from {from_node.Name} - expected admin"
            )
            return
        if self.top_state != TopState.Admin:
            self.log("Ignoring AdminReleaseControl, TopState not Admin")
            return
        # AdminReleasesControl:  Admin => Auto
        self.AdminReleasesControl()
        self.log(f"Admin releases control: {self.top_state}")
        self.report_operating_status()
        # cancel the timeout
        if self._admin_timeout_task is not None:
            if not self._admin_timeout_task.cancelled():
                self._admin_timeout_task.cancel()
            self._admin_timeout_task = None
            # wake up auto state, which has been dormant. This will set
        # the actuator forest to LocalControl
        self.auto_wakes_up()

    def process_admin_keep_alive(
        self, from_node: ShNode, payload: AdminKeepAlive
    ) -> None:
        if from_node != self.admin:
            self.log(f"Ignoring AdminKeepAlive from {from_node.name}. Expected admin!")
            return

        self._renew_admin_timeout(timeout_seconds=payload.AdminTimeoutSeconds)
        self.log(f"Admin timeout renewed: {payload.AdminTimeoutSeconds} seconds")
        if not self.top_state == TopState.Admin:
            self.admin_wakes_up()
            self.log("Admin Wakes Up")

    def process_ally_gives_up(self, from_node: ShNode, payload: AllyGivesUp) -> None:
        """The scada ends its part in dispatch, whoever decided it: the
        leaf ally relinquishing the tree, the cold watch breaking the
        contract, or the scada itself refusing dispatch at a restart. The
        Reason is the decider's, carried to the LTN as given.

        Effects:
        - Transitions auto_state from LeafTransactiveNode -> LocalControl
          when the ally held the tree
        - If an active contract exists, sends a terminating heartbeat to the Ltn
        - Cancels any outstanding contract timing task

        Note:
        A give-up may arrive with no active contract heartbeat (for example
        during grace period or after contract completion). In that case the
        auto state still moves but no terminating heartbeat is sent.
        """
        self.auto_trigger(MainAutoEvent.AllyGivesUp)
        self.log(f"Ending dispatch: {payload.Reason}: {payload.Cause}")
        self.end_contract(payload.Reason, payload.Cause)

    def end_contract(self, reason: DispatchRefusalReason, cause: str) -> None:
        """End the held contract, whoever decided it: the terminating
        heartbeat with the reason goes to the LTN, is stored so a restart
        finds a finished contract, and is flushed so the scada holds none;
        the contract timing task is cancelled. Does nothing to the auto
        state. A call with no held contract (a give-up in the grace period,
        or after completion) only logs."""
        if self.contract_handler.latest_scada_hb:
            self.log("Sending termination hb to the LTN")
            hb = self.contract_handler.scada_terminates_contract_hb(reason=reason, cause=cause)
            self.contract_handler.latest_scada_hb = hb
            self.contract_handler.store_heartbeat()
            self.contract_handler.flush_latest_scada_hb()
            self._send_to(self.ltn, hb)
        else:
            self.log("No held contract to end")
        if hasattr(self, 'contract_task'):
            self.contract_task.cancel()

    def process_channel_readings(
        self, from_node: ShNode, payload: ChannelReadings
    ) -> None:
        if payload.ChannelName not in self._layout.data_channels:
            raise ValueError(
                f"Name {payload.ChannelName} in ChannelReadings not a recognized Data Channel!"
            )
        ch = self._layout.data_channels[payload.ChannelName]
        if from_node != ch.captured_by_node:
            raise ValueError(
                f"{payload.ChannelName} shoudl be read by {ch.captured_by_node}, not {from_node}!"
            )
        self._data.recent_channel_values[ch.Name] += payload.ValueList

        self._data.recent_channel_unix_ms[ch.Name] += payload.ScadaReadTimeUnixMsList
        if len(payload.ValueList) > 0:
            self._record_latest(
                ch.Name, payload.ValueList[-1], payload.ScadaReadTimeUnixMsList[-1]
            )

    def process_break_service_contract(
        self, from_node: ShNode, payload: BreakServiceContract
    ) -> None:
        """The cold watch reports the house cold through the latch with the
        stores empty. A scada holding a dispatch contract has broken it: it
        refuses dispatch from here on with ServiceContractBroken, in the
        params it runs and in its operational-params file, reports the
        refusal on its operating status, and ends the contract. A scada
        holding no contract has broken none and changes nothing. A scada
        that already refuses dispatch keeps its params and its reason. Only
        a params file that accepts dispatch again, read at a restart,
        clears the refusal."""
        if not (
            self.contract_handler.latest_scada_hb
            or self.auto_state == MainAutoState.LeafTransactiveNode
        ):
            self.log(f"Cold house ({payload.Cause}); no dispatch contract to break")
            return
        if self.ops.DispatchHold.OperatorHold or self.ops.DispatchHold.ServiceContractBroken:
            self.log(f"Cold house ({payload.Cause}); the ops word already holds dispatch")
            return
        self.log(f"Cold house ({payload.Cause}): refusing dispatch, ServiceContractBroken")
        self._data.ops = OperationalParams.model_validate(
            {
                **self.ops.model_dump(by_alias=True, exclude_none=True),
                "DispatchHold": {
                    **self.ops.DispatchHold.model_dump(by_alias=True),
                    "ServiceContractBroken": True,
                },
            }
        )
        save_operational_params(self.settings, self.ops)
        self.report_operating_status()
        self.process_ally_gives_up(
            from_node,
            AllyGivesUp(Reason=DispatchRefusalReason.ServiceContractBroken, Cause=payload.Cause),
        )

    def process_heat_pump_down(self, from_node: ShNode, payload: HeatPumpDown) -> None:
        """Local control saw the heat pump called without running. The scada
        refuses dispatch with ServiceContractBroken until the heat pump is
        seen running (dispatch_refusal reads the flag local control keeps),
        reports the refusal on its operating status, and ends the contract it
        holds. Unlike a cold house it leaves the ops word alone: the refusal
        clears by itself. The Cause names the heat pump; refusal reason 000
        has no word of its own for it."""
        self.report_operating_status()
        if not (
            self.contract_handler.latest_scada_hb
            or self.auto_state == MainAutoState.LeafTransactiveNode
        ):
            self.log(f"Heat pump down ({payload.Cause}); no dispatch contract to end")
            return
        self.log(f"Heat pump down ({payload.Cause}): ending the dispatch contract")
        self.process_ally_gives_up(
            from_node,
            AllyGivesUp(Reason=DispatchRefusalReason.ServiceContractBroken, Cause=payload.Cause),
        )

    def process_channel_subscribe(
        self, from_node: ShNode, payload: ChannelSubscribe
    ) -> None:
        """The sender becomes a subscriber of the channel. Raises on a
        channel the layout does not have."""
        if payload.ChannelName not in self._layout.data_channels:
            raise ValueError(
                f"{from_node.name} subscribed to {payload.ChannelName}, "
                "which is not a data channel of this layout"
            )
        subscribers = self.channel_subscribers.setdefault(payload.ChannelName, [])
        if from_node.name not in subscribers:
            subscribers.append(from_node.name)

    def forward_to_channel_subscribers(
        self,
        from_node: ShNode,
        channel_name: SpaceheatName,
        payload: SingleReading | ChannelFlatlined,
    ) -> None:
        for subscriber in self.channel_subscribers.get(channel_name, []):
            self._send_to(self._layout.node(subscriber), payload, from_node)

    def process_machine_state_subscribe(
        self, from_node: ShNode, payload: MachineStateSubscribe
    ) -> None:
        """The sender becomes a subscriber of the node's machine states and
        is sent the latest one held. Raises on a node the layout does not
        have."""
        publisher = self._layout.node(payload.NodeName, None)
        if publisher is None:
            raise ValueError(
                f"{from_node.name} subscribed to the machine states of "
                f"{payload.NodeName}, which is not a node of this layout"
            )
        subscribers = self.machine_state_subscribers.setdefault(payload.NodeName, [])
        if from_node.name in subscribers:
            return
        subscribers.append(from_node.name)
        latest = self._data.latest_machine_state.get(payload.NodeName)
        if latest is not None:
            self._send_to(from_node, latest, publisher)

    def process_fsm_full_report(
        self, from_node: ShNode, payload: FsmFullReport
    ) -> None:
        self._data.recent_fsm_reports[payload.TriggerId] = payload

    def process_reset_hp_keep_value(
            self, from_node: ShNode, payload: ResetHpKeepValue
    ) -> None:
        to_node = self.sieg_loop
        if to_node is None:
            self.log(f"Ignoring reset.hp.keep.value to {payload.ToHandle} -> not a known node")
            return
        boss = self.layout.boss_node(to_node)
        if boss is None:
            self.log(f"That's funny! no boss for {payload.ToHandle}")
            return
        if to_node.Handle is None:
            return
        if boss.Handle is None:
            return
        new_payload = ResetHpKeepValue(FromHandle=boss.Handle, ToHandle=to_node.Handle,HpKeepSecondsTimes10=payload.HpKeepSecondsTimes10)
        self.log(f"Got ResetHpKeepValue. Sending {new_payload} to {to_node.Name} from {boss.name}")
        self._send_to(to_node, new_payload, boss)

    def process_machine_states(
        self, from_node: ShNode, payload: MachineStates
    ) -> None:
        node_name = payload.MachineHandle.split('.')[-1]
        if node_name in self._data.recent_machine_states:
            prev: MachineStates = self._data.recent_machine_states[
                node_name
            ]
            if payload.StateEnum != prev.StateEnum:
                raise Exception(
                    f"{payload.MachineHandle} has conflicting state machines!"
                    f"{payload.StateEnum} and {prev.StateEnum}"
                )

            self._data.recent_machine_states[node_name] = MachineStates(
                MachineHandle=payload.MachineHandle,
                StateEnum=payload.StateEnum,
                UnixMsList=prev.UnixMsList + payload.UnixMsList,
                StateList=prev.StateList + payload.StateList,
            )
        else:
            self._data.recent_machine_states[node_name] = payload
       
        latest = SingleMachineState(
            MachineHandle=payload.MachineHandle,
            StateEnum=payload.StateEnum,
            State=payload.StateList[-1],
            UnixMs=payload.UnixMsList[-1]
        )
        self._data.latest_machine_state[node_name] = latest
        self._forward_single_machine_state(from_node, latest)


    def process_power_watts(self, from_node: ShNode, payload: PowerWatts):
        """Highest priority of scada is to pass this on to Ltn

        also updates its data.latest_power_w
        calls contract_handler.update_energy_usage
        """
        self._send_to(self.ltn, payload)
        self._data.latest_power_w = payload.Watts
        # Update internal data store
        # Update contract energy tracking if contract is active
        if self.contract_handler.latest_scada_hb:
            self.contract_handler.update_energy_usage(payload.Watts)

    def process_set_lwt_control_params(
            self, from_node: ShNode, payload: SetLwtControlParams
    ) -> None:
        to_node = self.sieg_loop
        if to_node is None:
            self.log(f"Ignoring set.lwt.control.params to {payload.ToHandle} -> not a known node")
            return
        boss = self.layout.boss_node(to_node)
        if boss is None:
            self.log(f"That's funny! no boss for {payload.ToHandle}")
            return
        if to_node.Handle is None:
            return
        if boss.Handle is None:
            return
        payload.ToHandle = to_node.Handle
        payload.FromHandle = boss.Handle
        self._send_to(to_node, payload, boss)

    def process_set_target_lwt(
            self, from_node: ShNode, payload: SetTargetLwt
    ) -> None:
        to_node = self.sieg_loop
        if to_node is None:
            self.log(f"Ignoring set.target.lwt to {payload.ToHandle} -> not a known node")
            return
        boss = self.layout.boss_node(to_node)
        if boss is None:
            self.log(f"That's funny! no boss for {payload.ToHandle}")
            return
        if to_node.Handle is None:
            return
        if boss.Handle is None:
            return
        payload.ToHandle = to_node.Handle
        payload.FromHandle = boss.Handle
        self._send_to(to_node, payload, boss)

    def process_sieg_loop_endpoint_valve_adjustment(
        self, from_node: ShNode, payload: SiegLoopEndpointValveAdjustment
    ) -> None:
        to_node = self.sieg_loop
        if to_node is None:
            self.log(f"Ignoring reset.hp.keep.value to {payload.ToHandle} -> not a known node")
            return
        boss = self.layout.boss_node(to_node)
        if boss is None:
            self.log(f"That's funny! no boss for {payload.ToHandle}")
            return
        if to_node.Handle is None:
            return
        if boss.Handle is None:
            return
        new_payload = SiegLoopEndpointValveAdjustment(FromHandle=boss.Handle, ToHandle=to_node.Handle,
                                        HpKeepPercent=payload.HpKeepPercent, Seconds=payload.Seconds)
        self.log(f"GotSiegLoopEndpointValveAdjustment. Sending to {to_node.Name}")
        self._send_to(to_node, new_payload, boss)

    def process_single_machine_state(
        self, from_node: ShNode, payload: SingleMachineState
    ) -> None:
        # Keyed by the hosting node, the handle's last segment: a command-tree
        # change rewrites the handle, and the states before and after it are
        # one machine, one row per report.
        node_name = payload.MachineHandle.split('.')[-1]
        if node_name in self._data.recent_machine_states:
            prev: MachineStates = self._data.recent_machine_states[node_name]
            if payload.StateEnum != prev.StateEnum:
                raise Exception(
                    f"{payload.MachineHandle} has conflicting state machines!"
                    f"{payload.StateEnum} and {prev.StateEnum}"
                )
            self._data.recent_machine_states[node_name] = MachineStates(
                MachineHandle=payload.MachineHandle,
                StateEnum=payload.StateEnum,
                UnixMsList=prev.UnixMsList + [payload.UnixMs],
                StateList=prev.StateList + [payload.State],
            )
        else:
            self._data.recent_machine_states[node_name] = MachineStates(
                MachineHandle=payload.MachineHandle,
                StateEnum=payload.StateEnum,
                StateList=[payload.State],
                UnixMsList=[payload.UnixMs],
            )
        self._data.latest_machine_state[node_name] = payload
        for subscriber in self.machine_state_subscribers.get(node_name, []):
            self._send_to(self._layout.node(subscriber), payload, from_node)
        self._forward_single_machine_state(from_node, payload)


    def process_single_reading(
        self, from_node: ShNode, payload: SingleReading
    ) -> None:
        if payload.ChannelName in self._layout.data_channels:
            ch = self._layout.data_channels[payload.ChannelName]
        elif payload.ChannelName in self._layout.derived_channels:
            ch = self._layout.derived_channels[payload.ChannelName]
        else:
            raise Exception(f"Missing channel name {payload.ChannelName}!")
        self._data.recent_channel_values[ch.Name].append(payload.Value)
        self._data.recent_channel_unix_ms[ch.Name].append(payload.ScadaReadTimeUnixMs)
        self._record_latest(ch.Name, payload.Value, payload.ScadaReadTimeUnixMs)
        self.note_reading_for_buffer_fresh()
        self._forward_single_reading(payload)
        self.forward_to_channel_subscribers(from_node, ch.Name, payload)

    def process_suit_up(self, from_node: ShNode, payload: SuitUp) -> None:
        if from_node.Name != CoreNodeNames.leaf_ally:
            self.log(
                f"Ignoring AllySuitsUp from {from_node.Name} - expect LeafAlly (aa)"
            )
            return
        # TODO: think through state machine
        # tell the leaf transactive node that game is on
        self.process_new_contract()
        self._send_to(self.ltn, self.contract_handler.latest_scada_hb)

    def process_synced_readings(self, from_node: ShNode, payload: SyncedReadings):
        self.logger.path(
            "++process_synced_readingsfrom: %s  channels: %d",
            from_node.Name,
            len(payload.ChannelNameList),
        )
        for idx, channel_name in enumerate(payload.ChannelNameList):
            if channel_name in self._layout.data_channels:
                ch = self._layout.data_channels[channel_name ]
            elif channel_name in self._layout.derived_channels:
                ch = self._layout.derived_channels[channel_name ]
            else:
                raise Exception(f"Missing channel name {channel_name}!")
            self._data.recent_channel_values[ch.Name].append(payload.ValueList[idx])
            self._data.recent_channel_unix_ms[ch.Name].append(
                payload.ScadaReadTimeUnixMs
            )
            self._record_latest(ch.Name, payload.ValueList[idx], payload.ScadaReadTimeUnixMs)
            # Posts to the derived generator
            capturer = self._layout.parent_node(ch.captured_by_node) if channel_name in self._layout.data_channels else self.node
            if (
                channel_name in self._layout.data_channels
                and self._layout.feeds_derived([channel_name])
                and (capturer is None or capturer.Name != self.node.Name)
            ):
                self._send_to(
                    self.derived_generator,
                    SingleReading(
                        ChannelName=ch.Name,
                        Value=payload.ValueList[idx],
                        ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
                    ),
                    from_node,
                )
            if ch.Name in self.channel_subscribers:
                self.forward_to_channel_subscribers(
                    from_node,
                    ch.Name,
                    SingleReading(
                        ChannelName=ch.Name,
                        Value=payload.ValueList[idx],
                        ScadaReadTimeUnixMs=payload.ScadaReadTimeUnixMs,
                    ),
                )
        self.note_reading_for_buffer_fresh()

        # Hack for moving out of Initializing rapidly when restarting Scada
        if from_node.Name ==HSNN.buffer.reader and not self.got_first_buffer_reading:
            self.got_first_buffer_reading = True
            if self.auto_state != MainAutoState.LeafTransactiveNode:
                self.log("First Buffer temps arrived! Sending to LocalControl")
                self._send_to(self.local_control, payload)

    
    #####################################################################
    # State Machine related
    #####################################################################

    # Top States: Admin, Auto
    # Top Events: AdminWakesUp, AdminTimesOut, AdminReleasesControl

    def initialize_hierarchical_state_data(self) -> None:
        """Seed the scada's own TopState. Every other machine (LeafAlly,
        LocalControl, relays) announces its own state when it starts."""
        now_ms = int(time.time() * 1000)
        self.data.latest_machine_state[self.name] = SingleMachineState(
                MachineHandle=self.node.handle,
                StateEnum=TopState.enum_name(),
                State=TopState.Auto,
                UnixMs=now_ms,
            )
        
        # TODO: Add auto state and pico cylcer


    def admin_wakes_up(self) -> None:
        if self.top_state == TopState.Admin:
            self.log("Ignoring AdminWakesUp, TopState already Admin")
            return
        # Trigger the AdminWakesUp event for top state:  Auto => Admin
        self.AdminWakesUp()
        self.log(f"Message from Admin! top_state {self.top_state}")
        self.report_operating_status()
        if self.auto_state == MainAutoState.Dormant:
            self.log("AdminWakesUp called when auto state was dormant!!")
            return
        # A held contract ends here: the LTN never believes it holds
        # dispatch while admin runs the house.
        self.end_contract(DispatchRefusalReason.InAdmin, "admin took the house")
        # This will set auto_state and update the actuator forest to Admin
        self.auto_trigger(MainAutoEvent.AutoGoesDormant)

    def admin_times_out(self) -> None:
        if self.top_state == TopState.Auto:
            self.log("Ignoring AdminTimesOut, TopState already Auto")
            return

        # AdminTimesOut: Admin => Auto
        self.AdminTimesOut()
        self.log(f"Admin timed out! {self.top_state}")
        self.report_operating_status()
        # cancel the timeout
        if self._admin_timeout_task is not None:
            if not self._admin_timeout_task.cancelled():
                self._admin_timeout_task.cancel()
            self._admin_timeout_task = None

        # wake up auto state, which has been dormant. This will set
        # the actuator forest to LeafTransactiveNode
        self.auto_wakes_up()

    # AUTO STATE MACHINE

    def auto_trigger(self, trigger: MainAutoEvent) -> None:
        """ Pulls trigger, updates command tree and sends appropriate messages
        """
        if trigger == MainAutoEvent.DispatchContractLive:
            if self.auto_state != MainAutoState.LocalControl:
                self.log(f"Ignoring DispatchContractLive tigger in auto_state {self.auto_state}")
                return
            if not self.contract_handler.latest_scada_hb:
                self.log("Ignoring DispatchContractLive trigger! No latest_scada_hb")
                return
            contract = self.contract_handler.latest_scada_hb.Contract
            self.DispatchContractLive()
            self.log("DispatchContractLive: LocalControl -> Ltn")
            self.set_command_tree(self.leaf_ally)
            # Wake up ltn, tell home alone to go dormant
            self.send_contract_to_ally(contract, "refusing dispatch as the contract goes live")
            self._send_to(self.local_control, GoDormant(ToName=self.local_control.name)
            )
        elif trigger == MainAutoEvent.ContractGracePeriodEnds:
            if self.auto_state != MainAutoState.LeafTransactiveNode:
                self.log(f"Ignoring ContractGracePeriodEnds trigger in auto_state {self.auto_state}")
                return
            self.ContractGracePeriodEnds()
            self.log("ContractGracePeriodEnds: Ltn -> LocalControl")
            self.set_command_tree(self.local_control)
            self._send_to(self.layout.local_control, WakeUp(ToName=CoreNodeNames.local_control))
            self._send_to(self.leaf_ally, GoDormant(ToName=CoreNodeNames.leaf_ally))
        elif trigger == MainAutoEvent.LtnReleasesControl:
            if self.auto_state != MainAutoState.LeafTransactiveNode:
                self.log(f"Ignoring LtnReleasesControl trigger in auto_state {self.auto_state}")
                return
            self.LtnReleasesControl()
            self.log("LtnReleasesControls: LeafTransactiveNode -> LocalControl"
            "")
            self.set_command_tree(self.local_control)
            self._send_to(self.layout.local_control, WakeUp(ToName=CoreNodeNames.local_control))
            self._send_to(self.leaf_ally, GoDormant(ToName=CoreNodeNames.leaf_ally))
        elif trigger == MainAutoEvent.AllyGivesUp:
            if self.auto_state != MainAutoState.LeafTransactiveNode:
                self.log(f"Ignoring AllyGivesUp trigger in auto_state {self.auto_state}")
                return
            self.AllyGivesUp()
            self.log("AllyGivesUp: LeafTransactiveNode -> LocalControl")
            self.set_command_tree(self.local_control)
            self._send_to(self.layout.local_control, WakeUp(ToName=CoreNodeNames.local_control))
            self._send_to(self.leaf_ally, GoDormant(ToName=CoreNodeNames.leaf_ally))
        elif trigger == MainAutoEvent.AutoGoesDormant:
            if self.auto_state == MainAutoState.Dormant:
                self.log(f"Ignoring AutoWakesUp trigger in auto_state {self.auto_state}")
                return
            prev_state = self.auto_state
            self.AutoGoesDormant()
            self.log(f"AutoGoesDormant: {prev_state} -> {self.auto_state}")
            # ADMIN CONTROL FOREST: a single tree, controlling all actuators
            self.set_command_tree(self.admin)

            # Let the active nodes know they've lost control of their actuators.
            # Not the pico-cycler: it runs in every top state (admin's tree
            # carries it as an interior node with its relay).
            for direct_report in [self.leaf_ally, self.local_control]:
                self._send_to(
                    direct_report, GoDormant(ToName=direct_report.Name)
                )
        elif trigger == MainAutoEvent.AutoWakesUp:
            if self.auto_state != MainAutoState.Dormant:
                self.log(f"Ignoring AutoWakesUp trigger in auto_state {self.auto_state}")
                return
            self.AutoWakesUp()
            self.log("AutoWakesUp: Dormant -> LocalControl")
            self.set_command_tree(self.local_control)
            self._send_to(self.local_control, WakeUp(ToName=CoreNodeNames.local_control))
            # LocalControl never inherits a dark fleet: five-v-boss restores
            # the 5 V if admin left it held off.
            five_v_boss = self.layout.node(HSNN.five_v_boss)
            if five_v_boss is not None:
                self._send_to(five_v_boss, WakeUp(ToName=five_v_boss.Name))
            # The tree rebuild returned the secondary pump to hp-boss, which
            # re-enforces it from hp-watch if admin had taken it.
            self._send_to(self.hp_boss, WakeUp(ToName=self.hp_boss.Name))

    def auto_wakes_up(self) -> None:
        """Dormant -> LocalControl. The scada holds no contract here: admin
        ended it on the way in."""
        if self.auto_state != MainAutoState.Dormant:
            self.log(f"STRANGE!! auto state is already{self.auto_state}")
            return
        # Trigger AutoWakesUp for auto state: Dormant -> LocalControl
        self.auto_trigger(MainAutoEvent.AutoWakesUp)

    def process_slow_contract_heartbeat(self, from_node: ShNode, ltn_hb: SlowContractHeartbeat) -> None:

        self.log(f"{self.contract_handler.formatted_contract(ltn_hb)}")
        return_hb = None
        if ltn_hb.Status == SlowDispatchContractStatus.Created:
            refusal = self.dispatch_refusal
            if refusal is not None:
                # Answered at the offer: nothing else moves.
                self.log(f"Refusing contract {ltn_hb.Contract.ContractId}: {refusal}")
                self._send_to(
                    self.ltn,
                    SlowContractRejection(
                        FromGNodeAlias=self.g_node_alias,
                        ContractId=ltn_hb.Contract.ContractId,
                        Reason=refusal,
                        MessageCreatedMs=int(time.time() * 1000),
                    ),
                )
                return
            if self.contract_handler.latest_scada_hb is None: # contract already wrapped up
                return_hb = self.contract_handler.start_new_contract_hb(ltn_hb) #sets up matching latest_scada_hb
                self.process_new_contract()
                if self.auto_state == MainAutoState.LocalControl:
                    self.dispatch_contract_live() # sets up the trees, changes state, let's aa and h know
                elif self.auto_state == MainAutoState.LeafTransactiveNode:
                    self.send_contract_to_ally(
                        self.contract_handler.latest_scada_hb.Contract, "refusing dispatch at the offer"
                    )
            elif self.contract_handler.active_contract_has_expired(): # wrap up existing
                completion_hb = self.contract_handler.scada_contract_completion_hb(
                    "Wrapping up existing contract"
                )

                self.contract_handler.latest_scada_hb = completion_hb
                self.contract_handler.store_heartbeat()
                self.contract_handler.flush_latest_scada_hb()
                self._send_to(self.ltn, completion_hb)

                self.contract_handler.start_new_contract_hb(ltn_hb)
                self.process_new_contract()

                self.send_contract_to_ally(
                    self.contract_handler.latest_scada_hb.Contract, "refusing dispatch at the offer"
                )
                # will send hb in process_suit_up, after leaf ally acknowledges
        elif ltn_hb.Status == SlowDispatchContractStatus.TerminatedByLtn:
            raise Exception("Ack! Haven't thought through termination by Ltn ...")
        else:
            if self.contract_handler.latest_scada_hb is None:
                self.log(f"got continuation hb when Scada has no contract! ignoring:  {ltn_hb.Contract}")
                return
            if self.contract_handler.latest_scada_hb.Contract.ContractId != ltn_hb.Contract.ContractId:
                self.log(f"Got inbound hb with contract mismatch! \n inbound: {ltn_hb}"
                f"existing: {self.contract_handler.latest_scada_hb}")
                return
            if self.resume_task is not None and not self.resume_task.done():
                self.log("Dropping continuation hb: the loaded contract is not resumed yet")
                return
            refusal = self.dispatch_refusal
            if refusal is not None:
                # The deed and the sensing are re-read at each heartbeat.
                self.process_ally_gives_up(
                    self.node,
                    AllyGivesUp(Reason=refusal, Cause="refusing dispatch under a held contract"),
                )
                return
            return_hb = self.contract_handler.update_existing_contract_hb(ltn_hb)

        if return_hb:
            self._send_to(self.ltn, return_hb) # on completion, will send back a completion
            # hb with final energy_used_wh
        latest = self.contract_handler.latest_scada_hb
        if latest is not None and latest.Status == SlowDispatchContractStatus.Active:
            self.note_ltn_dispatching(True)

    def process_new_contract(self) -> None:
        """Start the end-of-contract timing for the latest contract: when
        the scada starts one, and again when the ally suits up (the ally
        suits up once per wake, so a contract that follows another back to
        back never brings a SuitUp of its own)."""
        # Cancel any existing timers
        if hasattr(self, 'contract_task'):
            self.contract_task.cancel()

        if self.contract_handler.latest_scada_hb is None:
            return
        contract = self.contract_handler.latest_scada_hb.Contract
        
        # Schedule new warning
        self.contract_task = asyncio.create_task(
            self.handle_contract_timing(),
            name=f"contract_task_{contract.ContractId}"
        )

    def in_grace_period(self) -> bool:
        """Scada is not dormant, and a contract is active or was active within grace period."""
        if self.contract_handler.active_contract_has_expired():
            completion_hb = self.contract_handler.scada_contract_completion_hb(
                "Active contract has expired"
            )

            self.contract_handler.latest_scada_hb = completion_hb
            self.contract_handler.store_heartbeat()
            self.contract_handler.flush_latest_scada_hb()

            self._send_to(self.ltn, completion_hb)

        elif self.contract_handler.latest_scada_hb:
            return True
        
        if not self.contract_handler.prev:
            return False

        elif time.time() > self.contract_handler.prev.grace_period_end_s():
            return False
        else:
            return True

    async def handle_contract_timing(self):
        """Handles warning messages and state transition out of Ltn if needed.

        Ltn is meant to be the actor that terminates each contract but Scada also
        provided backup for that here.
        """
        hb = self.contract_handler.latest_scada_hb
        if hb is None:
            return

        actual_end_s = hb.Contract.contract_end_s()
        if hb.Status == SlowDispatchContractStatus.TerminatedByScada:
            actual_end_s = hb.MessageCreatedMs / 1000
        delay_s = (actual_end_s +
                        self.contract_handler.WARNING_MINUTES_AFTER_END * 60 - time.time())
        await asyncio.sleep(delay_s)

        grace_end_s = int(actual_end_s+ self.contract_handler.GRACE_PERIOD_MINUTES* 60)
        # Case 1: latest_scada_hb is None - old contract was properly expired
        # Still send warning since we haven't received a new contract
        if not self.contract_handler.latest_scada_hb:
            self._send_to(self.ltn, NoNewContractWarning(
                FromGNodeAlias=self.g_node_alias,
                ContractId=hb.Contract.ContractId,
                GraceEndTimeS=grace_end_s
            ))
            self.note_ltn_dispatching(False)
            return
         # Case 2: We have a different contract after the wait - this is the normal
         # case where the old contract expired and Ltn sent a new one
        if self.contract_handler.latest_scada_hb.Contract.ContractId != hb.Contract.ContractId:
            return
        # Case 3: Same contract still active - needs to be completed
        self.log(f"Contract {hb.Contract.ContractId} end time reached - sending completion")

        # Send completion heartbeat and set contract_handler.latest_scada_hb to None
        completion_hb = self.contract_handler.scada_contract_completion_hb("Noticed active contract complete")

        self.contract_handler.latest_scada_hb = completion_hb
        self.contract_handler.store_heartbeat()
        self.contract_handler.flush_latest_scada_hb()
        
        self._send_to(self.ltn, completion_hb)

        # Set backup timer for grace period
        grace_remaining = (self.contract_handler.GRACE_PERIOD_MINUTES -
                        self.contract_handler.WARNING_MINUTES_AFTER_END) * 60
        await asyncio.sleep(grace_remaining)

        # If still same contract after grace period, force transition to home alone
        if not self.in_grace_period():
            self.log(f"Grace period expired for contract {hb.Contract.ContractId} - transitioning to home alone")
            self.auto_trigger(MainAutoEvent.ContractGracePeriodEnds)
            self.note_ltn_dispatching(False)

    def send_contract_to_ally(self, contract: SlowDispatchContract, cause: str) -> bool:
        """Every contract the ally gets goes through here, the refusal
        checked first: a scada that refuses dispatch gives the contract up
        for the reason instead of sending it. Returns whether it was
        sent."""
        refusal = self.dispatch_refusal
        if refusal is not None:
            self.process_ally_gives_up(self.node, AllyGivesUp(Reason=refusal, Cause=cause))
            return False
        self._send_to(self.leaf_ally, contract)
        return True

    def dispatch_contract_live(self) -> None:
        """ DispatchContractLive: LeafAlly -> LeafTransactiveNode
        Includes a new (or existing) latest_scada_hb
          - Triggers state change for AutoState
          - Sets Ltn Command Tree
          - Tells LeafTransactiveNode and LeafAlly
        """
        if self.top_state == TopState.Admin:
            self.log("That's strange - expect TopState auto here.")
            return

        if self.contract_handler.latest_scada_hb is None:
            raise Exception("Should be called AFTER setting latest_scada_hb!")
        self.log("New Dispatch Contract!")

        if self.auto_state == MainAutoState.LocalControl:
            # The transition sends the leaf ally the contract.
            self.auto_trigger(MainAutoEvent.DispatchContractLive)
            return
        self.send_contract_to_ally(
            self.contract_handler.latest_scada_hb.Contract, "refusing dispatch as the contract goes live"
        )

    def recv_activated(
        self, transition: Transition
    ) -> None:
        """Overwrites base method. Triggered when link state is activated"""
        if transition.link_name == self.services.upstream_client:
            self.announce_posture()

    ###########################################################
    # Command Trees - the handles of the Spaceheat Nodes form a tree
    # where the line of direct report is required for following a command
    ##########################################################

    def set_command_tree(self, boss: ShNode) -> None:
        """ Command Tree
        ```
        root (admin | auto)
        ├── five-v-boss
        │     └── pico-cycler          (PicoCycler: the cycler owns the relay)
        │           └── vdc-relay
        └── boss (admin, or an auto node: local-control, leaf-ally)
              ├── hp-boss
              │     ├── hp-scada-ops-relay
              │     ├── secondary-pump-relay   (where the plant has one)
              │     └── secondary-pump-hack-relay   (gw.house0.no.sieg, until wired out)
              ├── sieg-loop        (only when the scada runs the loop)
              │     ├── hp-loop-on-off
              │     └── hp-loop-keep-send
              └── every other relay and 0-10V output
        ```
        An interior node keeps its subtree: a rewrite reparents each owner
        the layout's `fixed_subtrees` names (hp-boss with the call relay
        and, where the plant has one, the secondary pump; sieg-loop with
        the loop pair) and never reaches through it to its relays.
        five-v-boss hangs under the tree's root, not the boss: no auto
        node commands it, and it runs in every top state, so admin taking
        the tree moves it to `admin.five-v-boss` with its subtree. Its
        subtree's shape is its own (while it holds the 5 V off it owns
        vdc-relay directly and the cycler is a leaf), read off its last
        reported state.
        """
        under_fsm: set[str] = set()
        for owner, relays in self.layout.fixed_subtrees:
            owner.Handle = f"{boss.handle}.{owner.Name}"
            for relay in relays:
                relay.Handle = f"{owner.Handle}.{relay.Name}"
                under_fsm.add(relay.Name)
        five_v_boss = self.layout.node(HSNN.five_v_boss)
        if five_v_boss is not None:
            root = boss.handle.split(".")[0]
            five_v_boss.Handle = f"{root}.{five_v_boss.Name}"
            shape_five_v_subtree(self.layout, self.five_v_boss_state)
            under_fsm.add(self.layout.vdc_relay.Name)
        for node in self.layout.actuators:
            if node.Name not in under_fsm:
                node.Handle = f"{boss.handle}.{node.Name}"

        self._send_to(self.ltn, build_command_tree(self.layout))

    #######################################
    # Contract management
    #######################################

    def resume_loaded_contract(self, loaded: Optional[SlowContractHeartbeat]) -> None:
        """Speak of the heartbeat the contract handler loaded at start: a
        live contract puts the leaf ally back in charge, and the LTN and
        the leaf ally get the heartbeat. Nothing is sent when a contract
        offered since the load has taken the loaded one's place, or when
        the loaded contract is no longer the live one. A scada that does
        not accept dispatch ends the live contract instead: the LTN gets
        the terminating heartbeat and the leaf ally hears nothing."""
        if loaded is None:
            return
        latest = self.contract_handler.latest_scada_hb
        if loaded.Status in ContractHandler.DONE_STATES:
            if latest is not None:
                return
        elif latest is None or latest.Contract.ContractId != loaded.Contract.ContractId:
            return
        elif (refusal := self.dispatch_refusal) is not None:
            self.process_ally_gives_up(
                self.node,
                AllyGivesUp(Reason=refusal, Cause="not resuming the stored contract"),
            )
            return
        else:
            self.dispatch_contract_live()
        self._send_to(self.ltn, loaded)
        self._send_to(self.leaf_ally, loaded)
    
    def enforce_auto_state_consistency(self) -> None:
        """ Enforces that auto_state [LocalControl, LeafTransactiveNode, Dormant] is consistent
        with the top_state reported by `h` [Dormant v anything else] and `aa` [Dormant v anything else].
        """

        lc: LocalControl = self.services.get_communicator_as_type(CoreNodeNames.local_control, LocalControl)
        la: LeafAlly = self.services.get_communicator_as_type(CoreNodeNames.leaf_ally, LeafAlly)

        ally_state = la.state
        local_control_state = lc.top_state
        dormant_state = (
            LeafAllyAllTanksState.Dormant 
            if self.ops.FamilyParams.SeasonalStorageMode == SeasonalStorageMode.AllTanks 
            else LeafAllyBufferOnlyState.Dormant
        )

        if self.auto_state == MainAutoState.Dormant:
            if ally_state != dormant_state:
                self.log(f"Noticed auto_state Dormant but LeafAlly in {ally_state}! Sending GoDormant")
                self._send_to(self.leaf_ally, GoDormant(ToName=self.leaf_ally.name))
            if local_control_state != LocalControlTopState.Dormant:
                self.log(f"Noticed auto_state Dormant but LocalControl in {local_control_state}! Sending GoDormant")
                self._send_to(self.local_control, GoDormant(ToName=self.local_control.name))
        elif self.auto_state == MainAutoState.LeafTransactiveNode:
            if not self.in_grace_period():
                self.log("Noticed auto_state Ltn but no longer in grace period!")
                self.auto_trigger(MainAutoEvent.ContractGracePeriodEnds)
                return 
            if ally_state == dormant_state:
                self.log("Noticed auto_state Ltn but LeafAlly Dormant!")
                if self.contract_handler.latest_scada_hb:
                    contract = self.contract_handler.latest_scada_hb.Contract
                    self.send_contract_to_ally(contract, "refusing dispatch with the ally found Dormant")
                else: # we might be in the grace period of an expired contract ... this check will 
                    self.log("No contract but in grace period. This will correct in 5 minutes")
            if local_control_state != LocalControlTopState.Dormant:
                self.log(f"Noticed auto_state Ltn but LocalControl in {local_control_state}! Sending GoDormant")
                self._send_to(self.local_control, GoDormant(ToName=self.local_control.name))
        elif self.auto_state == MainAutoState.LocalControl:
            if ally_state != dormant_state:
                self.log(f"Noticed auto_state LocalControl but LeafAlly in {ally_state}! Sending GoDormant")
                self._send_to(self.leaf_ally, GoDormant(ToName=self.leaf_ally.name))
            if local_control_state == LocalControlTopState.Dormant:
                self.log("Noticed auto_state LocalControl but LocalControl is Dormant! Sending WakeUp")
                self._send_to(self.local_control, WakeUp(ToName=self.local_control.name))

    async def announce_at_first_broker_link(self) -> None:
        """Once per scada run: wait until the upstream link can carry a
        publish and the first heating forecast is held, then send the
        startup announcements. The LTN cannot offer before it has the
        layout.lite, so the order keeps an offer from reaching a scada
        whose ally has no forecast to judge with."""
        while not self.services.upstream_is_send_capable():
            await asyncio.sleep(self.STARTUP_ANNOUNCE_POLL_S)
        await self._data.first_forecast.wait()
        self.send_startup_announcements()

    async def resume_at_first_forecast(self, loaded: Optional[SlowContractHeartbeat]) -> None:
        """The stored-contract resume, its own task: a few seconds in (an
        offer in the first seconds takes the loaded contract's place), once
        the first heating forecast is held, and once the buffer has been
        read, or RESUME_BLIND_BOUND_S has passed without it. The blindness
        of a scada whose picos have not posted yet is not a refusal; the
        resume waits for the readings so the contract it finds is judged on
        them. Until it has run, LTN continuation heartbeats for the loaded
        contract are dropped."""
        if loaded is None:
            return
        await asyncio.sleep(4)
        await self._data.first_forecast.wait()
        try:
            await asyncio.wait_for(
                self._data.buffer_fresh_once.wait(), timeout=self.RESUME_BLIND_BOUND_S
            )
        except asyncio.TimeoutError:
            pass
        self.resume_loaded_contract(loaded)

    def send_startup_announcements(self) -> None:
        """What the scada says about itself once per run: its layout.lite,
        its ta.deed or a Warning glitch when it holds none (no file, or a
        file whose deed names another terminal asset), and its operating
        status. None of them asks for an ack."""
        self._send_to(self.ltn, self.layout_lite)
        deed = self.services.ta_deed
        if deed is None:
            on_file = self.services.deed_on_file
            if on_file is None:
                summary = "no-ta-deed"
                details = f"No ta.deed at {self.settings.paths.tadeed}"
                note = str(self.settings.paths.tadeed)
            else:
                summary = "ta-deed-wrong-asset"
                details = (
                    f"The ta.deed at {self.settings.paths.tadeed} has TaId "
                    f"{on_file.TaId} ({on_file.TaAlias}); the layout's "
                    f"TerminalAsset is {self.layout.terminal_asset_g_node_id} "
                    f"({self.layout.terminal_asset_g_node_alias})"
                )
                note = details
            self._send_to(
                self.ltn,
                Glitch(
                    FromGNodeAlias=self.g_node_alias,
                    Node=self.node.name,
                    Type=LogLevel.Warning,
                    Summary=summary,
                    Details=details,
                ),
            )
            self.log(f"Warning Glitch: {summary} ({note})")
        else:
            self._send_to(self.ltn, deed)
        self.report_operating_status()
        commit = git_commit_of(SCADA_REPO_ROOT)
        if commit is None:
            self.log(f"No gw.scada.commit: {SCADA_REPO_ROOT} is not a git checkout")
        else:
            self._send_to(
                self.ltn,
                ScadaCommit(
                    ScadaAlias=self.g_node_alias,
                    GitCommit=commit,
                    MessageCreatedMs=int(time.time() * 1000),
                ),
            )

    def _record_latest(
        self, channel_name: str, value: int | None, read_unix_ms: int | None
    ) -> None:
        """Record the channel's latest value and read time in the shared data
        (which updates its Fahrenheit key too). A failed temperature
        conversion goes to the LTN as a warning glitch."""
        for note in self._data.record_latest(channel_name, value, read_unix_ms):
            self._send_to(
                self.ltn,
                Glitch(
                    FromGNodeAlias=self.g_node_alias,
                    Node=self.node.name,
                    Type=LogLevel.Warning,
                    Summary="temperature-conversion-failed",
                    Details=note,
                ),
            )
            self.log(f"Warning Glitch: {note}")

    def buffer_fresh(self) -> bool:
        """The channels the family's control needs to judge the buffer are
        enabled and fresh; false blinds the scada to dispatch."""
        return buffer_fresh(self._data, self.layout)

    def note_reading_for_buffer_fresh(self) -> None:
        """On each reading: set the one-shot the first time the buffer is
        fresh, and re-report the operating status when the buffer's freshness
        differs from the last status sent, so the LTN learns of blindness
        ending or starting with the reading rather than at the report tick."""
        fresh = self.buffer_fresh()
        if fresh and not self._data.buffer_fresh_once.is_set():
            self._data.buffer_fresh_once.set()
        if self.last_operating_status is not None and self.last_operating_status.ScadaBlind == fresh:
            self.report_operating_status()

    @property
    def dispatch_refusal(self) -> Optional[DispatchRefusalReason]:
        """Why this scada will not take or keep a dispatch contract, asked
        now, or None when it takes one. Ordered by permanence: the deed on
        file, the ops word's hold (the operator's, then the broken service
        contract), a heat pump that does not run, the sensing, then an admin
        session."""
        if not deed_grants_dispatch(self.services.deed_on_file, self.layout):
            return DispatchRefusalReason.NoTaDeed
        if self.ops.DispatchHold.OperatorHold:
            return DispatchRefusalReason.OperatorHold
        if self.ops.DispatchHold.ServiceContractBroken:
            return DispatchRefusalReason.ServiceContractBroken
        if self.data.heat_pump_down:
            return DispatchRefusalReason.ServiceContractBroken
        if not self.buffer_fresh():
            return DispatchRefusalReason.ScadaBlind
        if self.top_state == TopState.Admin:
            return DispatchRefusalReason.InAdmin
        return None

    @property
    def house_operating_status(self) -> HouseOperatingStatus:
        """The slow facts of the LTN-scada agreement: the authored facts
        copied from the ops word, the rest derived now."""
        refusal = self.dispatch_refusal
        return HouseOperatingStatus(
            ScadaAlias=self.g_node_alias,
            ValidationState=self.services.validation_state,
            Standby=self.ops.Standby,
            StandbyPosture=self.ops.StandbyPosture,
            SeasonalStorageMode=self.ops.FamilyParams.SeasonalStorageMode,
            ServiceMode=self.ops.ServiceMode,
            AcceptsDispatch=refusal is None,
            DispatchRefusalReason=refusal,
            TopState=self.top_state,
            ScadaBlind=not self.buffer_fresh(),
            LtnDispatching=self.ltn_dispatching,
            CreatedMs=int(time.time() * 1000),
        )

    def report_operating_status(self) -> None:
        """Send the operating status to the LTN when a field has changed
        since the last one sent (the first send always goes)."""
        status = self.house_operating_status
        if self.last_operating_status is not None and (
            status.model_dump(exclude={"CreatedMs"})
            == self.last_operating_status.model_dump(exclude={"CreatedMs"})
        ):
            return
        self.send_operating_status(status)

    def send_operating_status(self, status: HouseOperatingStatus) -> None:
        self.last_operating_status = status
        self._send_to(self.ltn, status)

    def announce_posture(self) -> None:
        """What the LTN needs before it can act with this scada: the
        layout.lite and the operating status, the status sent whether or
        not it has changed. The LTN's link to the scada can come up with
        no state on its side (an LTN restart the scada never saw), so the
        posture goes out when the upstream link activates and in answer to
        the LTN's send.layout."""
        self._send_to(self.ltn, self.layout_lite)
        self.send_operating_status(self.house_operating_status)

    def note_ltn_dispatching(self, dispatching: bool) -> None:
        if dispatching != self.ltn_dispatching:
            self.ltn_dispatching = dispatching
            self.report_operating_status()

    async def state_tracker(self) -> None:
        loop_s = self.settings.seconds_per_report
        await asyncio.sleep(4)
        while True:
            hiccup = 1.5
            sleep_s = max(hiccup, loop_s - (time.time() % loop_s) - 1.2)
            await asyncio.sleep(sleep_s)
            self.enforce_auto_state_consistency() # e.g. if self.auto_state is Ltn, then LeafAlly is NOT Dormant
            self.report_operating_status()  # derived facts (ScadaBlind) move with the sensing
            # report the state
            if sleep_s != hiccup:
                self._send_to(
                    self.node,
                    MachineStates(
                        MachineHandle=self.node.handle,
                        StateEnum=TopState.enum_name(),
                        StateList=[self.top_state],
                        UnixMsList=[int(time.time() * 1000)],
                    ),
                )

                self._send_to(
                    self.node,
                    MachineStates(
                        MachineHandle=self.layout.auto_node.handle,
                        StateEnum=MainAutoState.enum_name(),
                        StateList=[self.auto_state],
                        UnixMsList=[int(time.time() * 1000)],
                    ),
                )
                self.logger.warning(f"Top state: {self.top_state}")
                self.logger.warning(f"Auto state: {self.auto_state}")


    #############################################
    # Core synchronous reporting tasks: reports (all timestamped sensing data)
    # and snapshots (latest snapshots)
    ##############################################

    def next_report_second(self) -> int:
        last_report_second_nominal = int(
            self._last_report_second
            - (self._last_report_second % self.settings.seconds_per_report)
        )
        return last_report_second_nominal + self.settings.seconds_per_report

    def next_snap_second(self) -> int:
        last_snap_nominal = int(
            self._last_snap_s - (self._last_snap_s % self.settings.seconds_per_snapshot)
        )
        return last_snap_nominal + self.settings.seconds_per_snapshot

    def seconds_til_next_report(self) -> float:
        return self.next_report_second() - time.time()

    def seconds_til_next_snap(self) -> float:
        return self.next_snap_second() - time.time()

    def time_to_send_report(self) -> bool:
        return time.time() > self.next_report_second()

    def time_to_send_snap(self) -> bool:
        return time.time() > self.next_snap_second()

    def send_report(self):
        report = self._data.make_report(self._last_report_second)
        self._data.reports_to_store[report.Id] = report
        self.services.generate_event(
            ReportEvent(
                MessageId=report.Id,
                TimeCreatedMs=report.MessageCreatedMs,
                Src=self.g_node_alias,
                Report=report,
            )
        )
        self._data.flush_recent_readings()

    def send_snap(self):
        snapshot = self._data.make_snapshot()
        self._send_to(self.ltn, snapshot)
        if self.settings.admin.enabled:
            self._send_to(self.admin, snapshot)

    async def report_sending_task(self):
        while not self._stop_requested:
            try:
                if self.time_to_send_report():
                    self.send_report()
                    self._last_report_second = int(time.time())
                await asyncio.sleep(self.seconds_til_next_report())
            except Exception as e:
                self.log(e)

    async def snap_sending_task(self):
        while not self._stop_requested:
            try:
                if self.time_to_send_snap():
                    self.send_snap()
                    self._last_snap_s = int(time.time())
                await asyncio.sleep(self.seconds_til_next_snap())
            except Exception as e:
                self.log(e)

    def disabled_roster_glitch(self) -> Glitch | None:
        """One Warning naming the layout's disabled nodes and channels, so a
        reader of the journal can tell an expected silence from an unreported
        one. None when the layout disables nothing."""
        nodes = sorted(self.layout.disabled_node_names)
        channels = sorted(self.layout.disabled_channel_names)
        if not nodes and not channels:
            return None
        needed = sorted(set(channels) & set(dispatch_channels(self.layout)))
        dispatch_clause = (
            f" | {', '.join(needed)} are required for dispatch: the scada refuses every offer"
            if needed else ""
        )
        return Glitch(
            FromGNodeAlias=self.g_node_alias,
            Node=self.node.name,
            Type=LogLevel.Warning,
            Summary="disabled-roster",
            Details=(
                f"nodes: {', '.join(nodes) or '-'} | channels: {', '.join(channels) or '-'}"
                + dispatch_clause
            ),
        )

    async def disabled_roster_task(self):
        """The disabled roster, once a day: the set is static for a run and a
        field window is short, so once at start and then daily."""
        while not self._stop_requested:
            glitch = self.disabled_roster_glitch()
            if glitch is not None:
                self._send_to(self.ltn, glitch)
            await asyncio.sleep(DISABLED_ROSTER_PERIOD_S)

    async def unknown_channel_logging_task(self):
        while self.settings.unknown_channel_logging and not self._stop_requested:
            unknown = self._data.unknown_channels()
            self.services.logger.error(
                f"[UnknownChannels] no value: {','.join(unknown.no_value) or '-'}"
                f" | stale: {','.join(unknown.stale) or '-'}"
            )
            await asyncio.sleep(UNKNOWN_CHANNEL_LOG_PERIOD_S)

    #####################################################################
    # Basic plumbing - mostly about messages
    #####################################################################

    def _send_to(self, to_node: ShNode, payload: Any, from_node: ShNode = None) -> None:
        """Use this for primary_scada to send messages"""
        if to_node is None:
            return
        if from_node is None:
            from_node = self.node

        # HACK FOR nodes whose 'actors' are handled by their parent's communicator
        communicator_by_name = {to_node.Name: to_node.Name}
        for state_node in LOCAL_CONTROL_STATE_NODES:
            communicator_by_name[state_node] = CoreNodeNames.local_control
    
        # if the message is meant for primary_scada, process here
        if to_node.name == self.name:
            self.process_scada_message(from_node, payload)
        
        # if its meant for an actor spawned by primary_scada (aka communicator)
        # call its process_message
        elif communicator_by_name[to_node.Name] in self.services.get_communicator_names():
            # An actor that raises on a message must not take the scada's
            # own handler down with it: log it, report it, and continue.
            try:
                self.get_communicator(communicator_by_name[to_node.Name]).process_message(
                    Message(Src=from_node.Name, Dst=to_node.Name, Payload=payload)
                )
            except Exception as e:  # noqa: BLE001
                summary = f"{to_node.Name} raised on {type(payload).__name__}"
                self.log(f"{summary}: {e!r}")
                self._send_to(
                    self.ltn,
                    Glitch(
                        FromGNodeAlias=self.g_node_alias,
                        Node=to_node.Name,
                        Type=LogLevel.Error,
                        Summary="actor-raised",
                        Details=f"{summary}: {e!r}",
                    ),
                )
        elif to_node.Name == CoreNodeNames.admin:
            self.services.publish_message(
                link_name=self.ADMIN_MQTT,
                message=Message(
                    Src=self.publication_name, Dst=to_node.Name, Payload=payload
                ),
                qos=QOS.AtMostOnce,
            )
        elif to_node.Name == CoreNodeNames.ltn:
            #self._links.publish_upstream(payload)
            self.services.publish_message(
                link_name=self.LTN_MQTT,
                message=Message(
                    Src=self.publication_name, Dst=to_node.Name, Payload=payload
                ),
                qos=QOS.AtMostOnce,
            )
        else:  # publish to local for actors on LAN not run by primary_scada
            self.services.publish_message(
                link_name=Scada.LOCAL_MQTT,
                message=Message(Src=from_node.Name, Dst=to_node.Name, Payload=payload),
                qos=QOS.AtMostOnce,
                use_link_topic=True,
            )

    def process_internal_message(self, message: Message) -> None:
        """Plumbing: messages received on the internal proactor queue

        Replaces proactor _derived_process_message. Either routes to the appropriate
        node or - if message is intended for primary scada - sends on to _process_my_message
        """
        from_node = self._layout.node(message.Header.Src, None)
        to_node = self._layout.node(message.Header.Dst, None)

        if to_node is not None and to_node != self.node:
            try:
                self._send_to(to_node, message.Payload, from_node)
            except Exception as e:
                print(f"Problem with message to {to_node.name}")
                print(f"message {message}")
                print(f"payload {message.Payload}")
                raise e
        else:
            self.process_scada_message(from_node=from_node, payload=message.Payload)

    def process_mqtt_message(
        self, message: Message[MQTTReceiptPayload], decoded: Message[Any]
    ) -> None:

        to_node = self._layout.node(message.Header.Dst, None)
        if to_node is None:
            to_node = self.node
        payload = decoded.Payload
        src = decoded.Header.Src
        if message.Payload.client_name == self.LOCAL_MQTT:
            # store and pass on all the events from scada2
            if isinstance(decoded.Payload, EventBase):
                self.services.generate_event(decoded.Payload)
                return
        elif message.Payload.client_name == self.LTN_MQTT:
            if src != self.layout.ltn_g_node_alias:
                self.log(
                    f"IGNORING message from upstream. Expected {self.layout.ltn_g_node_alias} but got {src}"
                )
                return
            src = CoreNodeNames.ltn
        elif message.Payload.client_name == self.ADMIN_MQTT:
            if not self.settings.admin.enabled:
                return
            src = CoreNodeNames.admin
            # TODO: make admin conversation less hacky?
        else:
            raise ValueError(
                "ERROR. No mqtt handler for mqtt client %s", message.Payload.client_name
            )
        from_node = self._layout.node(src, None)

        if from_node is None:
            self.log(f"Got a message from unrecognized {decoded.Header.Src} - ignoring")
            self.decoded = decoded
            return

        self._send_to(to_node, payload, from_node)

    def init(self) -> None:
        """Called after constructor so derived functions can be used in setup."""

    #####################################################################
    # Admin related
    #####################################################################

    async def _timeout_admin(self, timeout_seconds: Optional[int] = None) -> None:
        if (
            timeout_seconds is None
            or timeout_seconds > self.settings.admin.max_timeout_seconds
        ):
            await asyncio.sleep(self.settings.admin.max_timeout_seconds)
        else:
            await asyncio.sleep(timeout_seconds)
        if self.top_state == TopState.Admin:
            self.admin_times_out()

    def _renew_admin_timeout(self, timeout_seconds: Optional[int] = None):
        if self._admin_timeout_task is not None:
            self._admin_timeout_task.cancel()
        self._admin_timeout_task = asyncio.create_task(
            self._timeout_admin(timeout_seconds)
        )

    def _forward_single_reading(self, reading: SingleReading) -> None:
        if (
            self.settings.admin.enabled
            and reading.ChannelName in self._layout.data_channels
        ):
            src_actor_class = self._layout.node(
                self._layout.data_channels[reading.ChannelName].AboutNodeName
            ).ActorClass
            if src_actor_class in (ActorClass.Relay, ActorClass.ZeroTenOutputer):
                self._send_to(self.admin, reading)

    def _forward_single_machine_state(
        self, from_node: ShNode, sms: SingleMachineState
    ) -> None:
        """A commandable node's own state reaches the admin panel live: the
        panel's rows, relays and interior command nodes alike, follow the
        node's own state machine rather than a reading's 0/1. A state a node
        reports about another node (the cycler's per-pico roster) is not
        forwarded; the panel reads those from the snapshot."""
        if (
            self.settings.admin.enabled
            and sms.MachineHandle.split(".")[-1] == from_node.Name
            and (
                from_node.ActorClass == ActorClass.Relay
                or from_node.ActorClass in self.COMMAND_NODE_CLASSES
            )
        ):
            self._send_to(self.admin, sms)

    #################################################
    # Various properties
    #################################################

    @property
    def node(self) -> ShNode:
        return self.layout.node(self.name)

    @property
    def publication_name(self) -> str:
        return self.services.publication_name

    @property
    def subscription_name(self) -> str:
        return self.services.subscription_name

    @property
    def settings(self) -> ScadaSettings:
        return typing.cast(ScadaSettings, self.services.settings)


    @property
    def hardware_layout(self) -> HydronicLayout:
        return self._layout

    @property
    def layout(self) -> HydronicLayout:
        return self._layout

    @property
    def g_node_alias(self) -> str:
        """This scada's GNode alias."""
        return self.layout.scada_g_node_alias

    @property
    def admin(self) -> ShNode:
        return self.layout.node(CoreNodeNames.admin)

    @property
    def ltn(self) -> ShNode:
        return self.layout.node(CoreNodeNames.ltn)

    @property
    def leaf_ally(self) -> ShNode:
        return self.layout.node(CoreNodeNames.leaf_ally)

    @property
    def local_control(self) -> ShNode:
        return self.layout.node(CoreNodeNames.local_control)

    @property
    def derived_generator(self) -> ShNode:
        return self.layout.node(CoreNodeNames.derived_generator)

    @property
    def hp_boss(self) -> ShNode:
        return self.layout.hp_boss

    @property
    def sieg_loop(self) -> ShNode:
        return self.required_node(House0NodeNames.sieg_loop)

    @property
    def pico_cycler(self) -> ShNode:
        return self.layout.node(HSNN.pico_cycler)

    # The interior command nodes an operator sees as rows: their own state
    # reaches the panel live and they are listed in the capabilities.
    COMMAND_NODE_CLASSES = command_reply.COMMAND_NODE_CLASSES

    # The interior command nodes' vocabularies, by ActorClass: one entry per
    # vocabulary (event type, state type, the commands and the state each
    # leads to). The layout word does not yet carry a per-node command
    # interface, so the nodes that take event commands without a relay
    # config declare theirs here; the relays' come from their own config.
    # The pico-cycler has none: it is commanded through five-v-boss.
    COMMAND_NODE_INTERFACES: dict[ActorClass, list[tuple[str, str, list[tuple[str, str]]]]] = {
        ActorClass.HpBoss: [(
            TurnHpOnOff.enum_name(),
            HpBossState.enum_name(),
            [(TurnHpOnOff.TurnOn, HpBossState.HpOn), (TurnHpOnOff.TurnOff, HpBossState.HpOff)],
        )],
        ActorClass.FiveVBoss: [
            (
                Turn5VOnOff.enum_name(),
                FiveVBossState.enum_name(),
                [(Turn5VOnOff.TurnOff, FiveVBossState.FiveVOff), (Turn5VOnOff.TurnOn, FiveVBossState.PicoCycler)],
            ),
            (
                RebootPicos.enum_name(),
                FiveVBossState.enum_name(),
                [(RebootPicos.RebootPicos, FiveVBossState.PicoCycler)],
            ),
        ],
        ActorClass.SiegLoop: [(
            MoveSiegValve.enum_name(),
            SiegValveState.enum_name(),
            [
                (MoveSiegValve.MoveToFullSend, SiegValveState.FullySend),
                (MoveSiegValve.MoveToFullKeep, SiegValveState.FullyKeep),
                (MoveSiegValve.StopValve, SiegValveState.SteadyBlend),
            ],
        )],
    }

    @property
    def five_v_boss_state(self) -> FiveVBossState:
        """five-v-boss's last reported state, PicoCycler until it reports."""
        latest = self._data.latest_machine_state.get(HSNN.five_v_boss)
        if latest is None or latest.StateEnum != FiveVBossState.enum_name():
            return FiveVBossState.PicoCycler
        return FiveVBossState(latest.State)

    def command_interfaces(self, node: ShNode) -> list[CommandInterface]:
        """What a boss may ask of this node and the state each command
        leads to: a relay's two events from its own config, an interior
        command node's vocabularies from COMMAND_NODE_INTERFACES."""
        if node.ActorClass in self.COMMAND_NODE_CLASSES:
            vocabularies = self.COMMAND_NODE_INTERFACES.get(node.ActorClass, [])
        else:
            config = next(
                x for x in node.component.gt.ConfigList if x.ActorName == node.name
            )
            vocabularies = [(
                config.EventType,
                config.StateType,
                [
                    (config.EnergizingEvent, config.EnergizedState),
                    (config.DeEnergizingEvent, config.DeEnergizedState),
                ],
            )]
        admin_may_take = node.Name in {n.Name for n in self.layout.admin_may_take}
        return [
            CommandInterface(
                ActorName=node.name,
                EventType=event_type,
                StateType=state_type,
                Commands=[
                    CommandTransition(Event=event, ToState=to_state)
                    for event, to_state in commands
                ],
                AdminMayTake=admin_may_take,
            )
            for event_type, state_type, commands in vocabularies
        ]

    @property
    def control_capabilities(self) -> ScadaControlCapabilities:
        """The cover of the live command tree: the nodes an operator may
        address, their state channels, and an interface for every relay or
        command node not under an interior command node (a relay under
        hp-boss, or the cycler and its relay under five-v-boss, is
        commanded through its owner), plus one for each relay admin may
        take from its owner, flagged AdminMayTake."""
        relay_nodes = [
            node for node in self.layout.nodes.values()
            if node.ActorClass == ActorClass.Relay
        ]
        dac_nodes = [
            node for node in self.layout.nodes.values()
            if node.ActorClass == ActorClass.ZeroTenOutputer
        ]
        command_nodes = [
            node for node in self.layout.nodes.values()
            if node.ActorClass in self.COMMAND_NODE_CLASSES
        ]
        control_node_names = {n.name for n in relay_nodes + dac_nodes}
        ctrl_channels = [
            channel.to_gt()
            for channel in self.layout.data_channels.values()
            if channel.AboutNodeName in control_node_names
        ]
        owner_prefixes = [f"{node.handle}." for node in command_nodes]
        admin_may_take = {n.Name for n in self.layout.admin_may_take}
        interfaces = [
            interface
            for node in relay_nodes + command_nodes
            if node.Name in admin_may_take
            or not any(node.handle.startswith(p) for p in owner_prefixes)
            for interface in self.command_interfaces(node)
        ]
        return ScadaControlCapabilities(
            FromGNodeAlias=self.g_node_alias,
            MessageCreatedMs=int(time.time() * 1000),
            RelayNodes=[node.to_gt() for node in relay_nodes],
            DacNodes=[node.to_gt() for node in dac_nodes],
            CommandNodes=[node.to_gt() for node in command_nodes],
            ControlChannels=ctrl_channels,
            CommandInterfaces=interfaces,
        )

    @property
    def layout_lite(self) -> LayoutLite:
        return LayoutLite(
            FromGNodeAlias=self.g_node_alias,
            HardwareLayoutTypeName=self.layout.layout_type_name,
            ZoneList=self.layout.zone_list,
            CriticalZoneList=self.layout.critical_zone_list,
            ShNodes=[node.to_gt() for node in self.layout.nodes.values()],
            DataChannels=[ch.to_gt() for ch in self.layout.data_channels.values()],
            DerivedChannels=[ch.to_gt() for ch in self.layout.derived_channels.values()],
            StateMachines=declared_state_machines(self.layout, self.ops),
            Tariff=self.ops.Tariff,
            CreatedMs=int(time.time() * 1000),
            MessageId=str(uuid.uuid4()),
        )

    def log(self, note: str) -> None:
        log_str = f"[scada] {note}"
        self.services.logger.error(log_str)
