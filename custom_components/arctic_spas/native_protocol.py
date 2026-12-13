"""Shared handling for the YOC 3.x native envelope protocol.

Both local transports speak the same firmware protocol:
  - State arrives as native envelopes
    ``{"action": "publish", "topic": "live"|"sett"|"const"|"error"|"status",
       "data": {...}}``
  - Commands are plain JSON objects, e.g. ``{"Linext": 1}`` or
    ``{"setTSP": 97}``.

The port 8765 WebSocket (``ArcticSpaWebSocketClient``) delivers these envelopes
directly over the socket; the port 1883 local MQTT broker
(``ArcticSpaLocalMqttClient``) delivers the identical envelopes on the
``/local/lpc`` topic. This mixin holds everything that is common to both:
native state, the envelope dispatcher, the public getters, and the command
methods. Each transport supplies its own ``_send_command`` and lifecycle.

The Cloud client uses a different (MQTT-topic-based) wire format and keeps its
own dispatch logic — it does not use this mixin.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

from .spa_data import (
    normalise_native_error,
    normalise_native_live,
    normalise_native_sett,
)

_LOGGER = logging.getLogger(__name__)


class NativeProtocolMixin:
    """Native-envelope parsing and command payloads shared by local transports.

    Subclasses must call :meth:`_init_native_state` from their ``__init__`` and
    implement :meth:`_send_command`.
    """

    # Populated by _init_native_state(); declared here for type checkers.
    _state: dict[str, Any]
    _settings: dict[str, Any]
    _config: dict[str, Any]
    _on_update: Callable[[dict[str, Any]], None] | None
    _config_ready: asyncio.Event
    _first_live_received: asyncio.Event

    def _init_native_state(self) -> None:
        """Initialise the native state attributes. Call from ``__init__``."""
        self._state = {}
        self._settings = {}
        self._config = {}
        self._on_update = None
        self._config_ready = asyncio.Event()
        self._first_live_received = asyncio.Event()

    # ── Public getters ───────────────────────────────────────────────────────

    async def get_status(self) -> dict[str, Any]:
        return self._state.copy()

    def get_settings(self) -> dict[str, Any]:
        return self._settings.copy()

    def get_config(self) -> dict[str, Any]:
        return self._config.copy()

    async def wait_for_config(self, timeout: float = 5.0) -> bool:
        """Wait until the first ``sett`` payload has been received."""
        try:
            await asyncio.wait_for(self._config_ready.wait(), timeout=timeout)
            return True
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Native: settings not received within %.0fs — capabilities may use defaults",
                timeout,
            )
            return False

    # ── Commands ─────────────────────────────────────────────────────────────

    async def _send_command(self, payload: dict[str, Any]) -> None:
        """Send a command payload over the transport. Implemented by subclasses."""
        raise NotImplementedError

    async def set_temperature(self, setpoint_f: int) -> dict[str, Any]:
        await self._send_command({"setTSP": setpoint_f})
        return {}

    async def set_lights(self, on: bool) -> dict[str, Any]:
        await self._send_command({"Linext": 1})
        return {}

    async def set_pump(self, pump: str, state: str) -> dict[str, Any]:
        await self._send_command({f"P{pump}next": 1})
        return {}

    async def set_blower(self, blower: str, on: bool) -> dict[str, Any]:
        key = f"Bl{blower}next" if blower == "1" else f"BL{blower}next"
        await self._send_command({key: 1})
        return {}

    async def set_filter(
        self,
        state: str | None = None,
        frequency: int | None = None,
        duration: int | None = None,
        suspension: bool | None = None,
    ) -> dict[str, Any]:
        if state is not None:
            await self._send_command({"FLTRboost": 1})
        settings: dict[str, Any] = {}
        if frequency is not None:
            settings["setFF"] = frequency
        if duration is not None:
            settings["setFD"] = duration
        if suspension is not None:
            settings["setFS"] = suspension
        if settings:
            await self._send_command(settings)
        return {}

    async def set_easymode(self, on: bool) -> dict[str, Any]:
        _LOGGER.warning("WebSocket: easymode toggle not available in this firmware")
        return {}

    async def activate_boost(self) -> dict[str, Any]:
        await self._send_command({"FLTRboost": 1})
        return {}

    async def activate_spaboy_boost(self) -> dict[str, Any]:
        await self._send_command({"SBboost": 1})
        return {}

    async def set_spaboy_orp(self, orp_low: int, orp_high: int) -> dict[str, Any]:
        await self._send_command({"SBORPhi": orp_high, "SBORPlo": orp_low})
        return {}

    async def set_sds(self, on: bool) -> dict[str, Any]:
        await self._send_command({"SDSnext": 1})
        return {}

    async def set_yess(self, on: bool) -> dict[str, Any]:
        await self._send_command({"YESSnext": 1})
        return {}

    async def set_fogger(self, on: bool) -> dict[str, Any]:
        await self._send_command({"Fgnext": 1})
        return {}

    # ── Native envelope dispatch ─────────────────────────────────────────────

    def _dispatch(self, data: dict[str, Any]) -> None:
        # Direct topic+data format: {"action": "publish", "topic": ..., "data": ...}
        if data.get("action") == "publish" and "topic" in data and "data" in data:
            topic = data["topic"]
            payload = data["data"]
            self._handle_topic(topic, payload)
            return

        # Wrapped diagnostic message
        if data.get("type") == "text" and "message" in data:
            try:
                inner = json.loads(data["message"])
                if inner.get("action") == "publish":
                    self._handle_topic(inner.get("topic", ""), inner.get("data", {}))
            except (ValueError, TypeError):
                pass
            return

        # RTC clock message — ignore
        if "RTC" in data:
            return

    def _handle_topic(self, topic: str, payload: dict[str, Any]) -> None:
        if topic == "live":
            new_data = normalise_native_live(payload)
            self._state.update(new_data)
            if not self._first_live_received.is_set():
                self._first_live_received.set()
            if self._on_update:
                self._on_update(self._state.copy())

        elif topic == "sett":
            self._settings = payload.copy()
            normalise_native_sett(payload, self._state)
            if not self._config_ready.is_set():
                self._config_ready.set()
            if self._on_update:
                self._on_update(self._state.copy())

        elif topic == "const":
            self._config = payload.copy()

        elif topic == "error":
            normalise_native_error(payload, self._state)
            if self._on_update:
                self._on_update(self._state.copy())

        elif topic == "status":
            # Status flags — log but don't push unless we add status sensors
            _LOGGER.debug("Native: status topic received")

        elif topic == "diagnostic":
            _LOGGER.debug("Native: diagnostic: %s", payload)
