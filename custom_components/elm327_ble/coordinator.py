"""Checks a car's OBD dongle, and reads the engine while it's running.

Every session is short: connect, read the battery voltage at the OBD port
(ATRV - measured by the dongle itself, so it doesn't wake the car's
computers), read the engine if it's running, and always hang up. Nothing
holds the dongle: a held connection stops it advertising (and sleeping), and
some dongles stay wedged until they are unplugged if a proxy keeps a stale
link.

Parked: a session every CHECK_MINUTES. Engine running (voltage at or above
the profile's running_volts, i.e. the alternator is charging): the next
session follows after QUERY_EVERY seconds instead. Hearing the dongle
advertise (it wakes when the car starts) starts a session straight away,
retried every ADVERT_RETRY_SECONDS while it fails (Home Assistant doesn't
pass on repeated identical advertisements).

OBD goes first on the radio: while a session runs or a retry is pending the
dongle is listed in hass.data[PRIORITY_KEY], and other integrations that
share the Bluetooth proxies (leagend_ble) wait for it to clear before they
connect. Values keep their last reading.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
import logging
import math

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    ADVERT_DEBOUNCE,
    ADVERT_RETRIES,
    ADVERT_RETRY_SECONDS,
    CHECK_MINUTES,
    PRIORITY_KEY,
    QUERY_EVERY,
    SESSION_TIMEOUT,
)
from .elm import ElmLink, data_bytes, volts
from .profiles import PROFILES

_LOGGER = logging.getLogger(__name__)


class ObdCoordinator(DataUpdateCoordinator[dict]):
    """One car's dongle."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        address: str,
        profile_key: str,
        name: str,
    ) -> None:
        """Set up checks for the dongle at `address`."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=name,
            update_interval=timedelta(minutes=CHECK_MINUTES),
        )
        self.address = address.upper()
        self.profile_key = profile_key
        self.profile = PROFILES[profile_key]
        self.data: dict = {}
        self.last_seen: datetime | None = None  # dongle answered
        self.last_reading: datetime | None = None  # engine ECU answered
        self.last_error: str | None = None
        self._task: asyncio.Task | None = None
        self._last_start: datetime | None = None
        self._retry_unsub = None
        self._next_unsub = None

    @property
    def busy(self) -> bool:
        """Whether a session is running."""
        return self._task is not None and not self._task.done()

    def _priority(self, wanted: bool) -> None:
        """List / unlist this dongle as needing the radio first."""
        waiting = self.hass.data.setdefault(PRIORITY_KEY, set())
        if wanted:
            waiting.add(self.address)
        else:
            waiting.discard(self.address)

    def _start(self, retries: int = 0) -> None:
        """Start a session in the background unless one is running."""
        if self.busy:
            return
        self._cancel_retry()
        self._cancel_next()
        self._last_start = dt_util.utcnow()
        self._priority(True)
        self._task = self.config_entry.async_create_background_task(
            self.hass, self._session(retries), f"elm327_ble {self.name}"
        )

    def _cancel_retry(self) -> None:
        if self._retry_unsub:
            self._retry_unsub()
            self._retry_unsub = None

    def _cancel_next(self) -> None:
        if self._next_unsub:
            self._next_unsub()
            self._next_unsub = None

    def _next_later(self) -> None:
        """Engine running: the next reading after QUERY_EVERY seconds."""

        @callback
        def _next(_now) -> None:
            self._next_unsub = None
            self._start()

        self._cancel_next()
        self._next_unsub = async_call_later(self.hass, QUERY_EVERY, _next)

    def _retry_later(self, retries: int) -> None:
        """Try again shortly (a failed advertisement-triggered check)."""
        if retries <= 0:
            self._priority(False)
            return

        @callback
        def _again(_now) -> None:
            self._retry_unsub = None
            self._start(retries - 1)

        self._cancel_retry()
        self._retry_unsub = async_call_later(
            self.hass, ADVERT_RETRY_SECONDS, _again
        )

    @callback
    def async_advertisement(self, service_info, change) -> None:
        """Heard the dongle: check now (debounced)."""
        if self.busy:
            return
        if self._last_start and (
            (dt_util.utcnow() - self._last_start).total_seconds() < ADVERT_DEBOUNCE
        ):
            return
        self._start(ADVERT_RETRIES)

    async def _async_update_data(self) -> dict:
        """Scheduled check; results arrive via async_set_updated_data."""
        recent = self._last_start is not None and (
            (dt_util.utcnow() - self._last_start).total_seconds()
            < QUERY_EVERY - 10
        )
        if not recent and not self._retry_unsub:
            self._start()
        return self.data

    async def async_shutdown(self) -> None:
        """Cancel any running session and wait for it to hang up."""
        self._cancel_retry()
        self._cancel_next()
        self._priority(False)
        if self.busy:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        await super().async_shutdown()

    def _push(self, **values) -> None:
        """Merge new values in and update the entities."""
        self.async_set_updated_data({**self.data, **values})

    async def _session(self, retries: int = 0) -> None:
        """Connect, check the voltage, read the engine if it runs, hang up."""
        device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if device is None:
            self.last_error = (
                "not heard by any connectable Bluetooth adapter or proxy"
            )
            self._push()
            self._retry_later(retries)
            return

        link = ElmLink(self.name)
        running = False
        failed = False
        try:
            async with asyncio.timeout(SESSION_TIMEOUT):
                await link.connect(device)
                for command in self.profile.init:
                    await link.cmd(command, timeout=5 if command == "ATZ" else 3)
                v = volts(await link.cmd("ATRV"))
                if math.isnan(v):
                    raise ConnectionError("no voltage reply")
                self.last_seen = dt_util.utcnow()
                self.last_error = None
                running = v >= self.profile.running_volts
                self._push(port_voltage=round(v, 1), engine_running=running)
                if running:
                    await self._query(link)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            # Out of range, asleep, busy proxy...: not an error
            failed = True
            self.last_error = f"{type(err).__name__}: {err}"
            _LOGGER.debug("%s: %s", self.name, self.last_error)
            if self.data.get("engine_running"):
                self._push(engine_running=False)
            else:
                self._push()
        finally:
            await link.disconnect()
        if failed:
            self._retry_later(retries)
            return
        self._priority(False)
        if running:
            self._next_later()

    async def _query(self, link: ElmLink) -> None:
        """Send each of the profile's requests and decode the replies."""
        values: dict = {}
        replies: dict[str, str] = {}
        for pid in self.profile.pids:
            if pid.request not in replies:  # one request can serve two
                replies[pid.request] = await link.cmd(pid.request)
            data = data_bytes(replies[pid.request], pid.prefix, pid.count)
            if data is not None:
                values[pid.key] = pid.decode(data)
        if values:
            self.last_reading = dt_util.utcnow()
            self._push(**values)
        _LOGGER.debug("%s: read %s", self.name, values)
