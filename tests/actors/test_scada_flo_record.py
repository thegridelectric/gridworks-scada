"""The LTN's FLO words addressed to the scada are for the journal: the
scada takes them and does nothing else with them. FloRefusal is one of
those words; a scada that raised on it took the proactor down (the LTN
forwards the refusal so the fleet can see why a slot has no FLO bid).
"""

import time

import pytest

from gwsproto.enums import FloRefusalReason
from gwsproto.named_types import FloRefusal, HouseOperatingStatus, LayoutLite
from tests.actors.test_announce_posture import no_announcer, record_sends, send_layout
from tests.utils.scada_live_test_helper import ScadaLiveTest
from actors.scada import Scada


def flo_refusal(scada: Scada) -> FloRefusal:
    return FloRefusal(
        BidderAlias=scada.layout.ltn_g_node_alias,
        StartUnixS=1_700_000_000,
        Reason=FloRefusalReason.NoMatrix,
        Detail="No cached transition matrix",
        CreatedMs=int(time.time() * 1000),
    )


@pytest.mark.asyncio
async def test_a_flo_refusal_from_the_ltn_is_taken_and_the_scada_keeps_running(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Scada, "announce_at_first_broker_link", no_announcer)
    async with ScadaLiveTest(request=request) as tst:
        tst.start_child1()
        scada = tst.child1_app.scada
        sent = record_sends(monkeypatch, scada)

        scada.process_scada_message(scada.ltn, flo_refusal(scada))

        scada.process_scada_message(scada.ltn, send_layout(scada))
        assert [type(p) for p in sent] == [LayoutLite, HouseOperatingStatus]
