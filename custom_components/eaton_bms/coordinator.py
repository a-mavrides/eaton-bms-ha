"""Live event handling with independent periodic reconciliation."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
import json
from homeassistant.util import dt as dt_util
from homeassistant.helpers.storage import Store

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import BmsAuthError, BmsClient, BmsError, apply_event
from .const import CONF_PARTITION_POLL_INTERVAL, DEFAULT_PARTITION_POLL_INTERVAL, DOMAIN
from .alarm_details import alarm_details

_LOGGER = logging.getLogger(__name__)
_PARTITION_POLL_TIMEOUT = 5


class BmsCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, client: BmsClient):
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.client = client
        self.stream_connected = False
        self._revision = 0
        self._changes: dict[tuple[str, str], int] = {}
        self._tasks: list[asyncio.Task] = []
        self._snapshot_lock = asyncio.Lock()
        self._stream_open = False
        self._auth_failed = False
        self._exit_samples = {}
        self.partition_poll_interval = entry.options.get(
            CONF_PARTITION_POLL_INTERVAL, DEFAULT_PARTITION_POLL_INTERVAL)
        self.last_partition_read = None
        self.partition_stale = None
        self._stale_timer = None
        self.last_heartbeat = None
        self.last_event = None
        self.last_sync = None
        self.last_command_errors = {}
        self.last_alarms = {}
        self.exit_deadlines = {}
        self._active_alarms = set()
        self._store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.last_alarms")

    async def _async_setup(self):
        saved = await self._store.async_load()
        if isinstance(saved, dict) and isinstance(saved.get("last_alarms"), dict):
            self.last_alarms = saved["last_alarms"]
            self._active_alarms = {key for key, value in self.last_alarms.items()
                                   if isinstance(value, dict) and value.get("active") is True}

    def _update_exit_deadline(self, identifier, status):
        if status.get("state") != "exit":
            self._exit_samples.pop(identifier, None)
            self.exit_deadlines.pop(identifier, None)
            return
        value = status.get("time-to-exit")
        if (isinstance(value, (int, str)) and str(value).isascii()
                and str(value).isdigit() and len(str(value)) <= 8):
            seconds = min(int(value), 86400)
            if self._exit_samples.get(identifier) == seconds:
                return
            self._exit_samples[identifier] = seconds
            self.exit_deadlines[identifier] = dt_util.utcnow() + timedelta(seconds=seconds)

    async def _track_alarms(self, data):
        changed = False
        now = dt_util.utcnow().isoformat()
        for identifier, status in data["partitions"].items():
            if status.get("in-alarm") is True:
                details = alarm_details(data, identifier)
                if identifier not in self._active_alarms:
                    self.last_alarms[identifier] = {**details, "observed_at": now, "active": True}
                    self._active_alarms.add(identifier)
                    changed = True
                else:
                    previous = self.last_alarms[identifier]
                    # Polling may add details after the initial partition event.
                    enrich = {key: value for key, value in details.items()
                              if key not in ("zones", "zone_reported", "alarm_type", "alarm_name")}
                    if details["zone_reported"]:
                        enrich.update(zones=details["zones"], zone_reported=True)
                    if details["alarm_type"] is not None:
                        enrich.update(alarm_type=details["alarm_type"], alarm_name=details["alarm_name"])
                    updated = {**previous, **enrich}
                    if updated != previous:
                        self.last_alarms[identifier] = updated
                        changed = True
            elif status.get("in-alarm") is False and identifier in self._active_alarms:
                self._active_alarms.discard(identifier)
                self.last_alarms[identifier] = {**self.last_alarms[identifier], "active": False, "cleared_at": now}
                changed = True
        if changed:
            try:
                await self._store.async_save({"last_alarms": self.last_alarms})
            except OSError:
                _LOGGER.warning("Unable to persist last-alarm details; live monitoring continues")

    async def _async_update_data(self):
        async with self._snapshot_lock:
            return await self._full_snapshot()

    async def _full_snapshot(self):
        if self._auth_failed:
            raise ConfigEntryAuthFailed("BMS PIN/password rejected")
        revision = self._revision
        try:
            fresh = await self.client.snapshot()
        except BmsAuthError as error:
            self._auth_failed = True
            raise ConfigEntryAuthFailed("BMS PIN/password rejected") from error
        except BmsError as error:
            raise UpdateFailed(str(error)) from error
        if self._auth_failed:
            raise ConfigEntryAuthFailed("BMS PIN/password rejected")
        # A PIR event may arrive while HTTP snapshot requests are in flight.
        # Preserve all objects changed since this refresh started.
        if self.data:
            for (group, identifier), changed_at in self._changes.items():
                if changed_at > revision and identifier in self.data[group]:
                    fresh[group][identifier] = self.data[group][identifier]
        self.last_sync = dt_util.utcnow()
        for identifier, status in fresh["partitions"].items():
            if self._changes.get(("partitions", identifier), 0) <= revision:
                self._update_exit_deadline(identifier, status)
        await self._track_alarms(fresh)
        # Persistence is asynchronous too. An event arriving during that disk
        # write must not be replaced when this older snapshot is returned.
        if self.data:
            for (group, identifier), changed_at in self._changes.items():
                if changed_at > revision and identifier in self.data[group]:
                    fresh[group][identifier] = self.data[group][identifier]
        self.stream_connected = self._stream_open
        self._partition_read_succeeded()
        return fresh

    def _partition_read_succeeded(self):
        recovered = self.partition_stale is True
        self.last_partition_read = dt_util.utcnow()
        self.partition_stale = False
        if self._tasks:
            self._arm_stale_timer()
        return recovered

    def _arm_stale_timer(self):
        if self._stale_timer:
            self._stale_timer.cancel()
        # Full snapshots still read every minute, including with slower/disabled polls.
        read_interval = min(self.partition_poll_interval or 60, 60)
        threshold = max(30, 2 * read_interval)
        self._stale_timer = self.hass.loop.call_later(threshold, self._mark_stale)

    def _mark_stale(self):
        self._stale_timer = None
        self.partition_stale = True
        self.async_update_listeners()

    def _connected(self, value: bool) -> None:
        self.stream_connected = value
        self.async_update_listeners()

    async def _stream_loop(self):
        delay = 2
        while not self._auth_failed:
            try:
                async for event in self.client.events():
                    if self._auth_failed:
                        return
                    self.last_event = dt_util.utcnow()
                    if event.kind == "connected":
                        # Reconcile every time the stream reconnects. Buffered
                        # events are processed after this snapshot finishes.
                        self._stream_open = True
                        await self.async_refresh()
                        if self.last_update_success:
                            self._connected(True)
                        delay = 2
                        continue
                    if event.kind == "heartbeat":
                        self.last_heartbeat = dt_util.utcnow()
                        self.async_update_listeners()
                        continue
                    if self.data:
                        data, changed = apply_event(self.data, event)
                        if changed is None and event.kind in ("zone", "partition", "output", "fault", "alarm", "configuration"):
                            # New entities and fault/alarm changes are reconciled
                            # through the same debouncer as other refresh requests.
                            await self.async_request_refresh()
                            data, changed = apply_event(self.data, event)
                        if changed:
                            self._revision += 1
                            self._changes[changed] = self._revision
                            if changed[0] == "partitions":
                                # Keep an existing countdown when a partial event
                                # omits time-to-exit; do not reset it from cached data.
                                payload = json.loads(event.data)
                                payload["state"] = data["partitions"][changed[1]].get("state")
                                self._update_exit_deadline(changed[1], payload)
                            # Publish live alarm feedback before any disk I/O.
                            # A live zone event cannot repair a failed status read.
                            self.data = data
                            self.async_update_listeners()
                            if changed[0] == "partitions":
                                await self._track_alarms(data)
                                self.async_update_listeners()
            except asyncio.CancelledError:
                raise
            except BmsAuthError:
                self._request_reauth()
                return
            except BmsError:
                _LOGGER.debug("Local BMS stream disconnected; will reconnect")
            finally:
                self._stream_open = False
                self._connected(False)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 60)

    async def _poll_partitions(self):
        """Refresh known partitions without replacing zones or alarm notices."""
        if (self._auth_failed or self._snapshot_lock.locked()
                or not self.data or not self.last_update_success):
            return False
        async with self._snapshot_lock:
            revision = self._revision
            fresh = await self.client.partitions(timeout=_PARTITION_POLL_TIMEOUT)
            if self._auth_failed:
                return False
            current = self.data
            partitions = dict(current["partitions"])
            for identifier in fresh.keys() & partitions.keys():
                if self._changes.get(("partitions", identifier), 0) > revision:
                    continue
                partitions[identifier] = fresh[identifier]
                self._update_exit_deadline(identifier, fresh[identifier])
            recovered = False
            if fresh.keys() == partitions.keys():
                recovered = self._partition_read_succeeded()
            if partitions == current["partitions"]:
                if recovered:
                    self.async_update_listeners()
                return True
            data = {**current, "partitions": partitions}
            previous_history = dict(self.last_alarms)
            self.data = data
            self.async_update_listeners()
            # Use the original history logic and retain all panel-reported notices.
            await self._track_alarms(data)
            if self.last_alarms != previous_history:
                self.async_update_listeners()
            return True

    def _request_reauth(self):
        if not self._auth_failed:
            self._auth_failed = True
            self.async_set_update_error(ConfigEntryAuthFailed("BMS PIN/password rejected"))
            self.config_entry.async_start_reauth_if_available(self.hass)

    async def _partition_loop(self):
        if not self.partition_poll_interval:
            return
        delay = self.partition_poll_interval
        failed = False
        while not self._auth_failed:
            await asyncio.sleep(delay)
            if self._auth_failed:
                return
            try:
                if not await self._poll_partitions():
                    continue
            except BmsAuthError:
                self._request_reauth()
                return
            except BmsError as error:
                if not failed:
                    _LOGGER.warning("Partition polling failed (%s); retrying", type(error).__name__)
                delay = min(delay * 2 if failed else self.partition_poll_interval,
                            max(60, self.partition_poll_interval))
                failed = True
            else:
                failed = False
                delay = self.partition_poll_interval

    async def _refresh_loop(self):
        # Independent timer: frequent PIR events cannot postpone status checks.
        while not self._auth_failed:
            await asyncio.sleep(60)
            if not self._auth_failed:
                await self.async_refresh()

    def start(self):
        if self._tasks:
            return
        self._tasks = [self.hass.async_create_background_task(
            self._stream_loop(), "Eaton BMS event stream"),
            self.hass.async_create_background_task(
                self._refresh_loop(), "Eaton BMS status reconciliation")]
        if self.partition_poll_interval:
            self._tasks.append(self.hass.async_create_background_task(
                self._partition_loop(), "Eaton BMS partition polling"))
        self._arm_stale_timer()

    async def stop(self):
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        if self._stale_timer:
            self._stale_timer.cancel()
            self._stale_timer = None
        self._connected(False)
