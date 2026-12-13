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
from typing import Any, Awaitable, Callable

from .const import PUMP1_STATES, PUMP_STATES
from .spa_data import (
    normalise_native_error,
    normalise_native_live,
    normalise_native_sett,
)

_LOGGER = logging.getLogger(__name__)

# How long to wait for a pulse to be reflected in the live state before giving
# up on the next step. The spa pushes a "live" frame on change within ~1s in
# practice; this is a generous ceiling. Read at call time so tests can patch it.
_PUMP_STEP_TIMEOUT = 6.0
# How often to re-read the live state while waiting for a pulse to land.
_PUMP_POLL_INTERVAL = 0.2


async def _await_change(
    get_current: Callable[[], str | None],
    *,
    prev: str | None,
    timeout: float,
) -> bool:
    """Poll ``get_current()`` until it differs from ``prev`` or ``timeout`` elapses.

    Returns ``True`` as soon as the value changes, ``False`` on timeout.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        if get_current() != prev:
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_PUMP_POLL_INTERVAL)


async def step_pump_to(
    pump: str,
    target: str,
    *,
    get_current: Callable[[], str | None],
    send_pulse: Callable[[], Awaitable[Any]],
    step_timeout: float | None = None,
) -> None:
    """Pulse a pump's ``next`` command until it reaches ``target``.

    Pump 1 is 3-speed and its controller cycles ``off -> low -> high -> off``;
    pumps 2-5 are 2-speed and cycle ``off -> high -> off``. A single
    ``{"P{n}next": 1}`` pulse advances the pump exactly one position in that
    ring, so reaching an arbitrary target can take more than one pulse (e.g.
    off -> high on pump 1). This confirm-then-step loop re-reads the live state
    after each pulse so it never overshoots and is idempotent.

    ``get_current`` returns the live normalised speed ("off"/"low"/"high"), or
    ``None`` if it is not yet known. ``send_pulse`` sends one ``next`` pulse.
    """
    if step_timeout is None:
        step_timeout = _PUMP_STEP_TIMEOUT

    ring = PUMP1_STATES if pump == "1" else PUMP_STATES
    target = target.lower()
    if target not in ring:
        _LOGGER.warning("Pump %s: ignoring unknown target state %r", pump, target)
        return

    # At most len(ring) iterations: reaching any target needs len(ring) - 1
    # steps, and the loop exits early once the target is reached. The extra
    # iteration is a safety margin that still cannot overshoot (each pass
    # re-reads the current speed and stops before pulsing when already there).
    for _ in range(len(ring)):
        current = get_current()
        if current is None or current not in ring:
            # Unknown current speed — fall back to the legacy best-effort single
            # pulse and stop, rather than risk looping on a value we can't track.
            await send_pulse()
            return
        if current == target:
            return
        await send_pulse()
        advanced = await _await_change(get_current, prev=current, timeout=step_timeout)
        if not advanced:
            _LOGGER.warning(
                "Pump %s did not advance from %s within %.0fs; stopping",
                pump, current, step_timeout,
            )
            return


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
        await step_pump_to(
            pump,
            state,
            get_current=lambda: self._state.get(f"pump{pump}"),
            send_pulse=lambda: self._send_command({f"P{pump}next": 1}),
        )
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
