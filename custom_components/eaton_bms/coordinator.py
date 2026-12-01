"""Live event handling with independent periodic reconciliation."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
import json

from homeassistant.util import dt as dt_util
from homeassistant.helpers.storage import Store

from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import BmsAuthError, BmsClient, BmsError, apply_event
from .const import DOMAIN
from .alarm_details import ZONE_FIELDS, alarm_details

_LOGGER = logging.getLogger(__name__)
_PARTITION_POLL_INTERVAL = 3
_PARTITION_POLL_MAX_BACKOFF = 60


class BmsCoordinator(DataUpdateCoordinator):
    def __init__(self, hass, entry, client: BmsClient):
        super().__init__(hass, _LOGGER, name=DOMAIN, config_entry=entry)
        self.client = client
        self.stream_connected = False
        self._revision = 0
        self._changes: dict[tuple[str, str], int] = {}
        self._tasks: list[asyncio.Task] = []
        # Do not interleave a partition-only poll with a full reconciliation.
        self._snapshot_lock = asyncio.Lock()
        self._stream_open = False
        self._auth_failed = False
        self._history_writable = True
        self._history_changed = False
        self._exit_samples = {}
        self.last_heartbeat = None
        self.last_event = None
        self.last_sync = None
        self.last_command_errors = {}
        self.last_alarms = {}
        self.exit_deadlines = {}
        self._active_alarms = set()
        self._store = Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.last_alarms")

    async def _async_setup(self):
        try:
            saved = await self._store.async_load()
        except (HomeAssistantError, OSError):
            # Never overwrite history we could not read.
            self._history_writable = False
            _LOGGER.warning("Cannot read last-alarm history; monitoring continues in memory until reload")
            return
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

    def _record_alarms(self, data):
        changed = False
        now = dt_util.utcnow().isoformat()
        for identifier, status in data["partitions"].items():
            if status.get("in-alarm") is True:
                try:
                    details = alarm_details(data, identifier)
                except (ValueError, TypeError, OverflowError):
                    # A malformed optional cause must not suppress a real alarm.
                    details = alarm_details({"partitions": {}, "zones": {}}, identifier)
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
                        zones = {zone["id"]: zone for zone in previous.get("zones", [])}
                        zones.update((zone["id"], zone) for zone in details["zones"])
                        enrich.update(zones=list(zones.values()), zone_reported=True)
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
        if changed and self._history_writable:
            self._history_changed = True
            self._store.async_delay_save(self._history_payload, 0)

    def _history_payload(self):
        return {"last_alarms": dict(self.last_alarms)}

    @staticmethod
    def _merge_status(previous, status):
        status = dict(status)
        if previous.get("in-alarm") is True and status["in-alarm"]:
            for field in ("alarm-type", *ZONE_FIELDS):
                if field in previous:
                    status.setdefault(field, previous[field])
        if status["state"] == previous.get("state") == "exit" and "time-to-exit" in previous:
            status.setdefault("time-to-exit", previous["time-to-exit"])
        return status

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
        if self._auth_failed:  # The event stream can independently reject credentials.
            raise ConfigEntryAuthFailed("BMS PIN/password rejected")
        # A PIR event may arrive while HTTP snapshot requests are in flight.
        # Preserve all objects changed since this refresh started.
        if self.data:
            for (group, identifier), changed_at in self._changes.items():
                if changed_at > revision and identifier in self.data[group]:
                    fresh[group][identifier] = self.data[group][identifier]
        # On first discovery or rediscovery we cannot prove continuity with
        # an active record from before a restart or a topology change.
        old_partitions = (self.data or {}).get("partitions", {})
        for identifier in fresh["partitions"].keys() - old_partitions.keys():
            if fresh["partitions"][identifier]["in-alarm"]:
                self._active_alarms.discard(identifier)
        self.last_sync = dt_util.utcnow()
        previous = self.data or {}
        # An unchanged old notice can survive clearance. Only newly observed
        # notices from this full read may add details to history.
        new_notices = {key: notice for key, notice in fresh["alarms"].items()
                       if self.data and previous["alarms"].get(key) != notice}
        for identifier in self.exit_deadlines.keys() - fresh["partitions"].keys():
            self._update_exit_deadline(identifier, {})
        for identifier, status in fresh["partitions"].items():
            if self._changes.get(("partitions", identifier), 0) > revision:
                continue
            old = previous.get("partitions", {}).get(identifier, {})
            fresh["partitions"][identifier] = self._merge_status(old, status)
            self._update_exit_deadline(identifier, fresh["partitions"][identifier])
        stable = {key: value for key, value in fresh["partitions"].items()
                  if self._changes.get(("partitions", key), 0) <= revision}
        self._record_alarms({**fresh, "partitions": stable, "alarms": new_notices})
        self.stream_connected = self._stream_open
        return fresh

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
                            self.data = data
                            if changed[0] == "partitions":
                                self._record_alarms({**data, "alarms": {}})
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
        """Reconcile partition feedback without replacing zone or fault data."""
        if (self._auth_failed or self._snapshot_lock.locked()
                or not self.data or not self.last_update_success):
            return False
        # Skip ticks during full reconciliation. SSE never takes this lock.
        async with self._snapshot_lock:
            revision = self._revision
            fresh = await self.client.partitions()
            if self._auth_failed:
                return False
            current = self.data
            partitions = dict(current["partitions"])
            # Only a complete snapshot discovers or removes entities.
            for identifier in fresh.keys() & partitions.keys():
                if self._changes.get(("partitions", identifier), 0) > revision:
                    continue
                status = self._merge_status(partitions[identifier], fresh[identifier])
                partitions[identifier] = status
                self._update_exit_deadline(identifier, status)
            if partitions == current["partitions"]:
                return True
            self.data = {**current, "partitions": partitions}
            self._record_alarms({**self.data, "alarms": {}})
            self.async_update_listeners()
            return True

    def _request_reauth(self):
        if not self._auth_failed:
            self._auth_failed = True
            self.async_set_update_error(ConfigEntryAuthFailed("BMS PIN/password rejected"))
            self.config_entry.async_start_reauth_if_available(self.hass)

    async def _partition_loop(self):
        delay = _PARTITION_POLL_INTERVAL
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
            except Exception as error:
                # Includes unexpected decoder errors. Never log payloads or credentials.
                if not failed:
                    _LOGGER.warning("Partition status polling failed (%s); retrying", type(error).__name__)
                delay = min(delay * 2 if failed else _PARTITION_POLL_INTERVAL,
                            _PARTITION_POLL_MAX_BACKOFF)
                failed = True
            else:
                if failed:
                    _LOGGER.debug("Partition polling resumed")
                failed = False
                delay = _PARTITION_POLL_INTERVAL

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
                self._refresh_loop(), "Eaton BMS status reconciliation"),
            self.hass.async_create_background_task(
                self._partition_loop(), "Eaton BMS partition polling")]

    async def stop(self):
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._connected(False)
        if self._history_changed:
            try:
                await self._store.async_save(self._history_payload())
            except (HomeAssistantError, OSError):
                _LOGGER.warning("Unable to flush last-alarm history during unload")
