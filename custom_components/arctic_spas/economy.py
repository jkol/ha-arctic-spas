"""Temporarily pause the spa's economy schedule over a Direct connection."""
from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
import logging
from typing import TYPE_CHECKING, Any

import aiohttp
import aiomqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .api import ArcticSpaApiError
from .const import DOMAIN
from .native_protocol import (
    ECONOMY_DAYS,
    ECONOMY_PERMISSIONS,
    NativeProtocolMixin,
    economy_settings,
)

if TYPE_CHECKING:
    from .coordinator import ArcticSpaCoordinator

_LOGGER = logging.getLogger(__name__)
_RETRY_DELAY = timedelta(minutes=1)
_COMMAND_ERRORS = (ArcticSpaApiError, OSError, aiohttp.ClientError, aiomqtt.MqttError)


def _override_changes(
    settings: dict[str, bool], start: datetime, until: datetime
) -> dict[str, bool]:
    """Pause the scheduled days touched by this override in HA local time."""
    if all(day in settings for day in ECONOMY_DAYS):
        # The longest choice is six hours, so at most one midnight is crossed.
        # A timer ending exactly at midnight does not include the next day.
        last = until - timedelta(microseconds=1)
        days = (dt_util.as_local(start).weekday(), dt_util.as_local(last).weekday())
        return {ECONOMY_DAYS[i]: False for i in days if settings[ECONOMY_DAYS[i]]}

    # Without weekday flags we can lift the equipment restrictions only.
    return {key: True for key in ECONOMY_PERMISSIONS if settings.get(key) is False}


class EconomyControl:
    """Own the timer per Direct entry, even if the HA entity is disabled."""

    def __init__(
        self, coordinator: ArcticSpaCoordinator, client: NativeProtocolMixin, entry: ConfigEntry
    ) -> None:
        self._coordinator = coordinator
        self._client = client
        self._store = Store[dict[str, Any]](
            coordinator.hass, 1, f"{DOMAIN}.{entry.entry_id}.heat_now", atomic_writes=True
        )
        self._lock = asyncio.Lock()
        self._cancel_timer: Callable[[], None] | None = None
        self._stopped = False
        self._restore: dict[str, bool] = {}
        self._released: set[str] = set()
        self.until: datetime | None = None
        self.hours = 0
        entry.async_on_unload(coordinator.async_add_listener(self._observe_settings))

    @property
    def settings(self) -> dict[str, bool] | None:
        return economy_settings(self._client.get_settings())

    @callback
    def async_when_supported(
        self, entry: ConfigEntry, add: Callable[[], None], *, permission: str | None = None
    ) -> None:
        """Discover controls once, even if settings arrive after platform setup."""
        def supported() -> bool:
            settings = self.settings
            return settings is not None and (permission is None or permission in settings)

        if supported():
            add()
            return

        @callback
        def discover() -> None:
            nonlocal unsubscribe
            if unsubscribe and supported():
                unsubscribe()
                unsubscribe = None
                add()

        unsubscribe: Callable[[], None] | None = self._coordinator.async_add_listener(discover)
        entry.async_on_unload(lambda: unsubscribe() if unsubscribe else None)

    async def async_start(self) -> None:
        """Resume a saved timer, including one that expired while HA was down."""
        if saved := await self._store.async_load():
            self._restore = saved["restore"]
            self._released = set(saved.get("released", []))
            self.until = datetime.fromisoformat(saved["until"])
            self.hours = saved["hours"]
            if self.until <= dt_util.utcnow():
                await self._async_expire(self.until)
            else:
                self._schedule(self.until)
                self._observe_settings()

    @callback
    def _observe_settings(self) -> None:
        """Give an app edit priority even if the flag later changes back."""
        if self._restore and not self._lock.locked() and not self._stopped:
            self._release_changed(self.settings or {})

    @callback
    def _release_changed(self, current: dict[str, bool]) -> None:
        # All overridden flags are boolean. Seeing the original value again
        # means the app or controller has undone our change.
        changed = {key for key, old in self._restore.items() if current.get(key) == old}
        if not changed:
            return
        self._released.update(changed)
        self._restore = {key: old for key, old in self._restore.items() if key not in changed}
        if not self._restore:
            self._clear_timer()
        self._store.async_delay_save(self._saved_state, 0)

    @callback
    def _saved_state(self) -> dict[str, Any]:
        if self.until is None:
            return {}
        return {
            "restore": self._restore, "released": sorted(self._released),
            "hours": self.hours, "until": self.until.isoformat(),
        }

    @callback
    def _clear_timer(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None
        self._restore = {}
        self._released.clear()
        self.until = None
        self.hours = 0

    @callback
    def async_stop(self) -> None:
        self._stopped = True
        if self._cancel_timer:
            self._cancel_timer()

    @callback
    def _schedule(self, when: datetime) -> None:
        if self._cancel_timer:
            self._cancel_timer()
        if not self._stopped:
            self._cancel_timer = async_track_point_in_utc_time(
                self._coordinator.hass, self._async_expire, when
            )

    async def _save(self, restore: dict[str, bool], hours: int, until: datetime) -> None:
        record = {
            "restore": restore, "released": sorted(self._released),
            "hours": hours, "until": until.isoformat(),
        }
        await self._store.async_save(record)
        # HA's Store can log a write error without raising it. Do not start an
        # override if the prior settings would be lost in a restart.
        if await self._store.async_load() != record:
            raise HomeAssistantError("Could not save the original economy settings")
        self._restore, self.hours, self.until = restore, hours, until
        if hours:
            self._schedule(until)

    async def async_set_permission(self, key: str, allowed: bool) -> None:
        """Change one supported equipment permission outside an override."""
        async with self._lock:
            if self.until is not None:
                raise HomeAssistantError(
                    "Choose Follow schedule before changing economy settings"
                )
            try:
                current = await self._client.read_economy_settings()
                if key not in ECONOMY_PERMISSIONS or key not in current:
                    raise HomeAssistantError(f"Spa did not report a valid {key} permission")
                if current[key] != allowed:
                    await self._client.set_economy_settings({key: allowed})
            except _COMMAND_ERRORS as err:
                raise HomeAssistantError(f"Could not change economy settings: {err}") from err

    async def async_set_hours(self, hours: int) -> None:
        """Start or extend from now. Zero requests immediate restoration."""
        async with self._lock:
            try:
                if not hours:
                    if self._restore:
                        await self._save(self._restore, 0, dt_util.utcnow())
                        await self._async_restore()
                    return

                current = await self._client.read_economy_settings()
                start = dt_util.utcnow()
                until = start + timedelta(hours=hours)
                changes = _override_changes(current, start, until)
                if self._restore:
                    self._release_changed(current)
                    if not self._restore:
                        return
                    changes = {k: v for k, v in changes.items() if k not in self._released}
                if not changes and not self._restore:
                    raise HomeAssistantError("Normal operation is already allowed for this period")

                # Save before sending. A lost reply does not mean a lost write.
                # Preserve earlier snapshots, including v0.5.0 heater overrides.
                restore = {key: current[key] for key in changes} | self._restore
                await self._save(restore, hours, until)
                if changes:
                    try:
                        await self._client.set_economy_settings(changes)
                    except _COMMAND_ERRORS:
                        # A partial change must be rolled back, not left for hours.
                        await self._save(self._restore, 0, dt_util.utcnow())
                        self._schedule(dt_util.utcnow())
                        raise
            except _COMMAND_ERRORS as err:
                raise HomeAssistantError(f"Could not change economy settings: {err}") from err
            finally:
                self._coordinator.async_update_listeners()

    async def _async_expire(self, when: datetime) -> None:
        async with self._lock:
            if self._stopped or self.until is None or self.until > when:
                return
            try:
                await self._async_restore()
            except _COMMAND_ERRORS as err:
                _LOGGER.warning("Could not restore economy settings, retrying in 1 minute: %s", err)
            finally:
                self._coordinator.async_update_listeners()

    async def _async_restore(self) -> None:
        """Only revert fields we changed, never replay a whole old schedule."""
        self.hours = 0
        try:
            current = await self._client.read_economy_settings()
            changes = {k: v for k, v in self._restore.items() if k in current and current[k] != v}
            if changes:
                await self._client.set_economy_settings(changes)
            # A partial settings reply must not discard pending restoration.
            if missing := self._restore.keys() - current.keys():
                self._release_changed({**current, **changes})
                raise ArcticSpaApiError(f"Missing economy settings: {sorted(missing)}")
            await self._store.async_remove()
        except _COMMAND_ERRORS:
            self._schedule(dt_util.utcnow() + _RETRY_DELAY)
            raise
        self._clear_timer()
