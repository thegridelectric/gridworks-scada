"""The store temperature pass: drop readings that cannot be water, then
fill the layers that are missing from the layer below. Returns a new dict.
The scada runs it on the shared snapshot after each store-layer reading."""

from gwsproto.data_classes.hydronic_layout import HydronicLayout
from gwsproto.names.hydronic_spaceheat.channel_names import (
    HydronicSpaceheatChannelNames as HCN,
)

MIN_VALID_TANK_TEMP_F = 35
"""Water in a tank is never below freezing plus a margin; a reading under
this is a sensor fault, not a cold store (a summer store at basement
ambient reads about 60 F)."""
MAX_VALID_TANK_TEMP_F = 200


def valid_tank_temp(value: float | None) -> bool:
    return value is not None and MIN_VALID_TANK_TEMP_F <= value <= MAX_VALID_TANK_TEMP_F


def store_layer_names(store_tanks: dict) -> list[str]:
    """Store layers top to bottom: tank 1 depth 1 first, the last tank's
    depth 3 last."""
    layers: list[str] = []
    for tank_idx in sorted(store_tanks):
        tank = store_tanks[tank_idx]
        layers.extend([tank.depth1, tank.depth2, tank.depth3])
    return layers


def temperature_channel_names(layout: HydronicLayout) -> list[str]:
    """Buffer layers, then every store layer, then the pipe temperatures.
    The channels `latest_temperatures_f` is built from."""
    return [
        *HCN.buffer.effective,
        *store_layer_names(layout.store_tanks),
        HCN.hp_ewt,
        HCN.hp_lwt,
        HCN.dist_swt,
        HCN.dist_rwt,
        HCN.buffer_cold_pipe,
        HCN.buffer_hot_pipe,
        HCN.store_cold_pipe,
        HCN.store_hot_pipe,
    ]


def scrub_and_fill_store_temps(
    temps: dict[str, float], store_layers: list[str], cold_pipe: str
) -> dict[str, float]:
    """A copy of `temps` with the store pass applied. `temps` is unchanged.

    `store_layers` runs top to bottom (tank1 depth1 first, last tank depth3
    last). Every store layer outside the valid range is dropped; each
    missing layer then takes the value of the layer below it. The
    bottom-most missing layer takes the store cold pipe when it reports a
    valid value, else the coldest reporting layer. With no layer reporting,
    nothing is filled, cold pipe or not: a store with no data stays a store
    with no data."""
    temps = dict(temps)
    for layer in store_layers:
        if layer in temps and not valid_tank_temp(temps[layer]):
            del temps[layer]
    reporting = [temps[layer] for layer in store_layers if layer in temps]
    if not reporting:
        return temps
    if valid_tank_temp(temps.get(cold_pipe)):
        value_below = temps[cold_pipe]
    else:
        value_below = min(reporting)
    for layer in reversed(store_layers):
        if layer not in temps:
            temps[layer] = value_below
        value_below = temps[layer]
    return temps
