"""Compatibility and data-recovery regressions for the selective fork port."""
import asyncio
from itertools import permutations
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.alarm_control_panel import AlarmControlPanelState
from homeassistant.core import State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, mock_restore_cache

from custom_components.eaton_bms.alarm_control_panel import PartitionAlarm
from custom_components.eaton_bms.binary_sensor import FaultSensor, PartitionStale, ZoneSensor
from custom_components.eaton_bms.const import DOMAIN, PART_MODES
from custom_components.eaton_bms.coordinator import BmsCoordinator


def entry_data(panel):
    return {"host": "127.0.0.1", "port": panel["port"], "bms_pin": "1234",
            "password": "test-password", "certificate_sha256": panel["fingerprint"]}


async def setup(hass, client, panel, options=None):
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(panel), options=options or {})
    entry.add_to_hass(hass)
    coordinator = BmsCoordinator(hass, entry, client)
    await coordinator.async_refresh()
    return entry, coordinator


async def wait_for(predicate):
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(.01)


@pytest.mark.parametrize(("kind", "device_class"), [
    ("fire", "safety"), ("motion", "motion"), ("door", "door"), ("window", "window"),
    ("opening", "opening"), ("perimeter", None), ("technical", "problem"), ("hua", "safety"),
])
async def test_zone_options_keep_entity_identity(hass, client, panel, kind, device_class):
    entry, c = await setup(hass, client, panel)
    entry.runtime_data = c
    original = ZoneSensor(c, "55", False)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"],
        {"home_mode": "partset-b", "night_mode": "partset-c", "custom_mode": "partset-d"})
    assert result["step_id"] == "zones"
    result = await hass.config_entries.options.async_configure(flow["flow_id"], {"55": kind})
    assert result["type"] == "create_entry"
    updated = ZoneSensor(c, "55", False)
    assert updated.unique_id == original.unique_id == f"{entry.entry_id}_zone_55_motion"
    assert updated.device_class == device_class and updated.is_on == original.is_on
    assert ZoneSensor(c, "55", True).device_class == "tamper"
    assert updated.device_info["identifiers"] == {(DOMAIN, entry.entry_id)}


@pytest.mark.parametrize(("home", "night"), list(permutations(PART_MODES, 2)))
async def test_custom_default_preserves_legacy_mappings(hass, client, panel, home, night):
    _, c = await setup(hass, client, panel, {"home_mode": home, "night_mode": night})
    alarm = PartitionAlarm(c, "1")
    assert (alarm.home_mode, alarm.night_mode) == (home, night)
    assert alarm.custom_mode not in (home, night)


async def test_custom_mode_controls_and_feedback(hass, client, panel):
    entry, c = await setup(hass, client, panel, {"home_mode": "partset-d",
        "night_mode": "partset-b", "custom_mode": "partset-c"})
    c._stream_open = c.stream_connected = True
    alarm = PartitionAlarm(c, "1")
    assert alarm.unique_id == f"{entry.entry_id}_partition_1"
    await alarm.async_alarm_arm_custom_bypass("5678")
    assert panel["partition"]["state"] == "partset-c"
    assert alarm.alarm_state == AlarmControlPanelState.ARMED_CUSTOM_BYPASS
    assert ("PUT", "/system/partitions-1/", "5678", "test-password") in panel["requests"]


@pytest.mark.parametrize("interval", [0, 3, 10, 300])
async def test_poll_interval_options_round_trip(hass, client, panel, interval):
    entry, _ = await setup(hass, client, panel)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"],
        {"home_mode": "partset-b", "night_mode": "partset-c", "custom_mode": "partset-d",
         "partition_poll_interval": interval})
    assert result["step_id"] == "zones"
    await hass.config_entries.options.async_configure(flow["flow_id"], {})
    assert entry.options["partition_poll_interval"] == interval
    reloaded = BmsCoordinator(hass, entry, client)
    assert reloaded.partition_poll_interval == interval


@pytest.mark.parametrize("interval", [1, 2])
async def test_poll_interval_rejects_excessive_frequency(hass, client, panel, interval):
    entry, _ = await setup(hass, client, panel)
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(flow["flow_id"],
        {"home_mode": "partset-b", "night_mode": "partset-c", "custom_mode": "partset-d",
         "partition_poll_interval": interval})
    assert result["errors"] == {"base": "invalid_poll_interval"}


async def test_disabled_polling_keeps_existing_background_tasks(hass, client, panel):
    _, c = await setup(hass, client, panel)
    assert c.partition_poll_interval == 0
    with patch.object(c, "_poll_partitions", AsyncMock()) as poll:
        await c._partition_loop()
        c.start()
        c.start()
        assert len(c._tasks) == 2
        tasks = list(c._tasks)
        await c.stop()
        poll.assert_not_awaited()
    assert all(task.done() for task in tasks) and c._stale_timer is None


@pytest.mark.parametrize(("interval", "threshold"), [(0, 120), (3, 30), (60, 120), (300, 600)])
async def test_health_threshold_follows_interval(hass, client, panel, interval, threshold):
    _, c = await setup(hass, client, panel, {"partition_poll_interval": interval})
    with patch.object(hass.loop, "call_later") as timer:
        c._arm_stale_timer()
        timer.assert_called_once_with(threshold, c._mark_stale)
    c._stale_timer = None
    health = PartitionStale(c)
    assert health.is_on is False
    c._mark_stale()
    assert health.is_on is True
    await c._poll_partitions()
    assert health.is_on is False


async def test_missing_history_recovers_last_alarm_timestamp(hass, panel):
    timestamp = "2026-01-02T03:04:05+00:00"
    entity_id = "sensor.test_house_last_alarm"
    mock_restore_cache(hass, [State(entity_id, timestamp)])
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(panel))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == timestamp
        assert entry.runtime_data.last_alarms == {}
    finally:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_fault_entity_retains_id_at_clear_restart(hass, panel):
    panel["faults"] = [{"id": "mains", "type": "123", "ui-string": "Panel A/C Fail"}]
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(panel))
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{entry.entry_id}_fault_mains")
    assert entity_id is not None
    registry.async_update_entity(entity_id, disabled_by=None)
    before = {record.unique_id: record.entity_id
              for record in er.async_entries_for_config_entry(registry, entry.entry_id)}
    panel["faults"] = []
    assert await hass.config_entries.async_reload(entry.entry_id)
    try:
        await wait_for(lambda: hass.states.get(entity_id) and hass.states.get(entity_id).state == "off")
        after = {record.unique_id: record.entity_id
                 for record in er.async_entries_for_config_entry(registry, entry.entry_id)}
        assert before == after
        panel["faults"] = [{"id": "mains", "type": "123", "ui-string": "Panel A/C Fail"}]
        await entry.runtime_data.async_refresh()
        await wait_for(lambda: hass.states.get(entity_id).state == "on")
    finally:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_existing_registry_ids_survive_upgrade(hass, panel):
    entry = MockConfigEntry(domain=DOMAIN, data=entry_data(panel))
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    existing = {}
    for domain, key, object_id in (
        ("alarm_control_panel", "partition_1", "existing_alarm"),
        ("binary_sensor", "zone_55_motion", "existing_upstairs_pir"),
        ("binary_sensor", "fault_mains", "existing_mains_fault"),
        ("sensor", "partition_1_last_alarm", "existing_last_alarm"),
    ):
        unique_id = f"{entry.entry_id}_{key}"
        record = registry.async_get_or_create(domain, DOMAIN, unique_id,
            suggested_object_id=object_id, config_entry_id=entry.entry_id)
        existing[unique_id] = record.entity_id
    assert await hass.config_entries.async_setup(entry.entry_id)
    try:
        await wait_for(lambda: entry.runtime_data.stream_connected)
        await hass.async_block_till_done()
        for unique_id, entity_id in existing.items():
            assert registry.async_get(entity_id).unique_id == unique_id
            assert hass.states.get(entity_id) is not None
            assert hass.states.get(entity_id).state != "unavailable"
    finally:
        await hass.config_entries.async_unload(entry.entry_id)


async def test_fault_sensor_unavailable_when_fault_api_unsupported(hass, client, panel):
    panel["faults"] = [{"id": "mains", "type": "123", "ui-string": "Mains failure"}]
    _, c = await setup(hass, client, panel)
    c._stream_open = c.stream_connected = True
    sensor = FaultSensor(c, "mains")
    assert sensor.available and sensor.is_on
    panel["diagnostic_status"] = 404
    await c.async_refresh()
    assert not sensor.available and sensor.is_on is None


@pytest.mark.parametrize("active_at_startup", [True, False])
async def test_panel_alarm_notice_cause_survives_startup_and_poll(hass, client, panel, active_at_startup):
    panel["alarms"] = [{"id": "a", "type": 4, "affects-partition": 1, "affects-zone": 55}]
    panel["partition"]["in-alarm"] = active_at_startup
    _, c = await setup(hass, client, panel, {"partition_poll_interval": 3})
    if not active_at_startup:
        panel["partition"]["in-alarm"] = True
        await c._poll_partitions()
    await c.async_refresh()
    await c.async_refresh()
    record = c.last_alarms["1"]
    assert record["alarm_name"] == "Burglary"
    assert record["zones"] == [{"id": "55", "name": "Upstairs PIR"}]


async def test_repeated_exit_sample_keeps_countdown_and_new_episode_resets(hass, client, panel):
    _, c = await setup(hass, client, panel)
    sample = {"state": "exit", "time-to-exit": 12}
    c._update_exit_deadline("1", sample)
    deadline = c.exit_deadlines["1"]
    from datetime import timedelta
    with patch.object(dt_util, "utcnow", return_value=dt_util.utcnow() + timedelta(seconds=3)):
        c._update_exit_deadline("1", sample)
        assert c.exit_deadlines["1"] == deadline
        c._update_exit_deadline("1", {"state": "unset"})
        c._update_exit_deadline("1", sample)
        assert c.exit_deadlines["1"] > deadline
