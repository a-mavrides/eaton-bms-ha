"""Regression tests using the upstream HTTPS panel fixture and Home Assistant."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import aiohttp
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.eaton_bms import coordinator as module
from custom_components.eaton_bms.api import BmsAuthError, BmsError
from custom_components.eaton_bms.alarm_control_panel import PartitionAlarm
from custom_components.eaton_bms.coordinator import BmsCoordinator
from custom_components.eaton_bms.const import DOMAIN


async def setup(hass, client):
    entry = MockConfigEntry(domain=DOMAIN, options={"partition_poll_interval": 3})
    entry.add_to_hass(hass)
    coord = BmsCoordinator(hass, entry, client)
    await coord.async_refresh()
    return coord


async def wait(predicate, timeout=5):
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(.02)


async def test_real_three_second_poll_and_shutdown(hass, client, panel):
    c = await setup(hass, client)
    c.start()
    try:
        await wait(lambda: c.stream_connected and c.last_heartbeat)
        panel["partition"]["state"] = "partset-d"
        await wait(lambda: c.data["partitions"]["1"]["state"] == "partset-d")
        assert PartitionAlarm(c, "1").alarm_state == "armed_custom_bypass"
        await PartitionAlarm(c, "1").async_alarm_arm_custom_bypass("5678")
        assert ("PUT", "/system/partitions-1/", "5678", "test-password") in panel["requests"]
        assert panel["partition"]["state"] == "partset-d"
    finally:
        tasks = list(c._tasks)
        await c.stop()
        assert len(tasks) == 3 and all(t.done() for t in tasks)


async def test_pooling_alongside_sse(client, panel):
    trace = aiohttp.TraceConfig()
    counts = []
    async def created(*args):
        counts.append("connect")
    async def reused(*args):
        counts.append("reuse")
    trace.on_connection_create_end.append(created)
    trace.on_connection_reuseconn.append(reused)
    async with aiohttp.ClientSession(trace_configs=[trace]) as session:
        client.session = session
        events = client.events()
        try:
            assert (await anext(events)).kind == "connected"
            for _ in range(4):
                await client.partitions()
            assert counts == ["connect", "connect", "reuse", "reuse", "reuse"]
            assert (await anext(events)).kind == "heartbeat"
        finally:
            await events.aclose()


@pytest.mark.parametrize("payload", [
    [], {}, [{"id":1}], [{"id":101,"state":"unset","in-alarm":False}],
    [{"id":"²","state":"unset","in-alarm":False}],
    [{"id":"1","state":"unset","in-alarm":"false"}],
    [{"id":1,"state":"unset","in-alarm":False},{"id":"01","state":"unset","in-alarm":False}],
])
async def test_invalid_read_is_atomic(hass, client, payload):
    c = await setup(hass, client)
    before = c.data
    with patch.object(client, "_request", AsyncMock(return_value=payload)):
        with pytest.raises(BmsError):
            await c._poll_partitions()
    assert c.data is before


async def test_poll_event_race_and_availability(hass, client, panel):
    c = await setup(hass, client)
    c.start()
    try:
        await wait(lambda: c.stream_connected)
        entered, finish = asyncio.Event(), asyncio.Event()
        original = client.partitions
        async def delayed(**kwargs):
            result = await original(**kwargs)
            entered.set()
            await finish.wait()
            return result
        with patch.object(client, "partitions", delayed):
            task = asyncio.create_task(c._poll_partitions())
            await entered.wait()
            await panel["send"]('event: partition\ndata: {"id":"1","state":"entry"}\n\n')
            await panel["send"]("event: zone\ndata: 55\ndata: open\n\n")
            await wait(lambda: c.data["zones"]["55"]["open"])
            finish.set()
            await task
        assert PartitionAlarm(c, "1").alarm_state == "pending"
        with patch.object(client, "snapshot", AsyncMock(side_effect=BmsError("offline"))):
            await c.async_refresh()
        assert not c.last_update_success
        await panel["send"]("event: zone\ndata: 55\ndata: open_restore\n\n")
        await wait(lambda: not c.data["zones"]["55"]["open"])
        assert not c.last_update_success and not PartitionAlarm(c, "1").available
        await c.async_refresh()
        assert c.last_update_success and PartitionAlarm(c, "1").available
    finally:
        await c.stop()


async def test_countdown_and_history(hass, client, panel):
    c = await setup(hass, client)
    panel["partition"].update(state="exit", **{"time-to-exit":12})
    await c._poll_partitions()
    deadline = c.exit_deadlines["1"]
    await c.async_refresh()
    assert deadline == c.exit_deadlines["1"]
    panel["partition"].pop("time-to-exit")
    await c._poll_partitions()
    assert deadline == c.exit_deadlines["1"]
    panel["alarms"] = [{"id":"a", "type":4, "affects-partition":1, "affects-zone":55}]
    await c.async_refresh()
    panel["partition"].update(state="fullset", **{"in-alarm":True})
    await c._poll_partitions()
    await c.async_refresh()
    assert c.last_alarms["1"]["zones"][0]["id"] == "55" and not c.exit_deadlines
    panel["alarms"][0]["affects-zone"] = 56
    await c.async_refresh()
    assert c.last_alarms["1"]["zones"][0]["id"] == "56"
    panel["partition"].update(state="unset", **{"in-alarm":False})
    await c._poll_partitions()
    assert not c.last_alarms["1"]["active"]
    await c.stop()


async def test_backoff_auth_and_resume(hass, client):
    c = await setup(hass, client)
    delays = []
    async def sleep(value):
        delays.append(value)
    results = [BmsError("timeout")] * 7 + [True, True, BmsAuthError()]
    with patch.object(module, "asyncio", SimpleNamespace(sleep=sleep)), \
         patch.object(c, "_poll_partitions", AsyncMock(side_effect=results)), \
         patch.object(type(c.config_entry), "async_start_reauth_if_available") as reauth:
        await c._partition_loop()
        assert delays == [3,3,6,12,24,48,60,60,3,3]
        reauth.assert_called_once()
        assert not c.last_update_success


async def test_no_redundant_notify_and_topology(hass, client, panel):
    c = await setup(hass, client)
    notify = Mock()
    c.async_add_listener(notify)
    await c._poll_partitions()
    notify.assert_not_called()
    panel["partition"]["state"] = "fullset"
    with patch.object(client, "partitions", AsyncMock(return_value={
            "1":panel["partition"], "2":{**panel["partition"], "id":"2"}})):
        await c._poll_partitions()
    assert set(c.data["partitions"]) == {"1"}
    assert c.data["partitions"]["1"]["state"] == "fullset"
    notify.assert_called_once()
    assert not c.stream_connected


async def test_full_timer_under_continuous_events(hass, client, panel):
    c = await setup(hass, client)
    c.start()
    try:
        await wait(lambda: c.stream_connected and c.last_heartbeat)
        before = c.last_sync
        async with asyncio.timeout(67):
            while c.last_sync == before:
                await panel["send"]("event: zone\ndata: 55\ndata: open\n\n")
                await asyncio.sleep(1)
        assert sum(row[1] == "/system/partitions/" for row in panel["requests"]) >= 18
    finally:
        await c.stop()


async def test_pending_command_follows_one_slow_read(hass, client, panel):
    from aiohttp import web
    c = await setup(hass, client)
    c._stream_open = c.stream_connected = True
    entered, resume = asyncio.Event(), asyncio.Event()

    async def slow(request):
        entered.set()
        await resume.wait()
        panel.pop("partition_hook")
        return web.json_response([dict(panel["partition"])])

    panel["partition_hook"] = slow
    poll = asyncio.create_task(c._poll_partitions())
    await asyncio.wait_for(entered.wait(), 2)
    command = asyncio.create_task(PartitionAlarm(c, "1").async_alarm_arm_away("5678"))
    await asyncio.sleep(.02)
    assert all(row[0] != "PUT" for row in panel["requests"])
    resume.set()
    await asyncio.wait_for(asyncio.gather(command, poll), 3)
    assert c.data["partitions"]["1"]["state"] == "fullset"


async def test_real_http_errors_and_reconnect(hass, client, panel):
    from aiohttp import web
    from homeassistant.helpers.aiohttp_client import async_get_clientsession
    client.session = async_get_clientsession(hass)
    c = await setup(hass, client)
    events = client.events()
    transports = []
    async def respond(request):
        transports.append(request.transport)
        reply = responses.pop(0)
        return reply

    good = lambda: web.json_response([panel["partition"]])
    closing = good()
    closing.force_close()
    responses = [web.Response(text="{"), web.Response(status=503),
                 web.Response(body=b"x" * 2_000_001), closing, good(), good()]
    panel["partition_hook"] = respond
    try:
        assert (await anext(events)).kind == "connected"
        for expected in ("JSON", "503", "Oversized"):
            with pytest.raises(BmsError, match=expected):
                await c._poll_partitions()
        for _ in range(3):
            assert await c._poll_partitions()
        assert transports[-3] is not transports[-2]
        assert transports[-2] is transports[-1]
        assert (await anext(events)).kind == "heartbeat"
    finally:
        await events.aclose()


async def test_poll_timeout_is_shorter_than_command_timeout(hass, client, panel):
    from aiohttp import web
    c = await setup(hass, client)
    c._stream_open = c.stream_connected = True
    resume = asyncio.Event()

    async def stalled(request):
        await resume.wait()
        return web.json_response([panel["partition"]])

    panel["partition_hook"] = stalled
    try:
        with patch.object(module, "_PARTITION_POLL_TIMEOUT", .05):
            with pytest.raises(BmsError, match="Unable to communicate"):
                await asyncio.wait_for(c._poll_partitions(), 1)
        panel.pop("partition_hook")
        # A timed-out read releases the shared request lock for user commands.
        await asyncio.wait_for(PartitionAlarm(c, "1").async_alarm_arm_away("5678"), 1)
        assert c.data["partitions"]["1"]["state"] == "fullset"
    finally:
        resume.set()
