"""Arctic Spa local MQTT client (port 1883).

Connects to the plaintext MQTT broker the spa's Yocto Linux board runs on
firmware YOC 3.2.14+. That firmware restricts the old port 8765 WebSocket to
the on-board touchscreen, so the broker is the supported local path (the one
the official app uses).

Protocol:
  - Broker: ``<host>:1883``, plaintext TCP, anonymous (no auth, no TLS).
  - Subscribe ``/local/lpc``: the spa publishes the same native envelopes the
    WebSocket used to deliver —
    ``{"action": "publish", "topic": "live"|"sett"|"const"|"error"|"status",
       "data": {...}}`` (plus occasional ``{"RTC": <int>}``).
  - Publish ``/local/websocket``: used for BOTH state queries and commands.
    Publish ``{"query": 0}`` to trigger a full state dump; publish command
    JSON (e.g. ``{"Linext": 1}``) to actuate.
  - The spa publishes mainly on change / in response to a query, so the client
    re-sends ``{"query": 0}`` every _MQTT_QUERY_INTERVAL to refresh state and
    prove liveness.

Native-envelope parsing and the command payloads are shared with the
WebSocket transport via :class:`NativeProtocolMixin`.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any, Callable

import aiomqtt

from .api import ArcticSpaApiError, ArcticSpaClientBase
from .native_protocol import NativeProtocolMixin
from .spa_data import mark_disconnected

_LOGGER = logging.getLogger(__name__)

_MQTT_PORT = 1883
_LPC_TOPIC = "/local/lpc"          # spa -> client: native envelopes
_COMMAND_TOPIC = "/local/websocket"  # client -> spa: queries and commands
_QUERY_PAYLOAD = {"query": 0}

_RECONNECT_DELAYS = (5, 10, 30, 60, 120)
_MQTT_QUERY_INTERVAL = 60.0  # Re-request a full state dump this often
# No message for this long → force a reconnect. MQTT keepalive catches dead TCP;
# this catches a broker that stays up but stops answering our periodic queries.
_LIVENESS_TIMEOUT = 90.0


class ArcticSpaLocalMqttClient(NativeProtocolMixin, ArcticSpaClientBase):
    """Local MQTT client for Arctic Spa (port 1883, firmware YOC 3.2.14+)."""

    def __init__(
        self,
        host: str,
        on_host_changed: Callable[[str], None] | None = None,
    ) -> None:
        self._init_native_state()
        self._host = host
        self._on_host_changed = on_host_changed
        self._mqtt_client: aiomqtt.Client | None = None
        self._reader_task: asyncio.Task | None = None
        self._supervisor_task: asyncio.Task | None = None
        self._query_task: asyncio.Task | None = None
        self._running = False
        self._reconnect_attempt: int = 0

    # ── Public properties ────────────────────────────────────────────────────

    @property
    def commands_available(self) -> bool:
        return self._mqtt_client is not None

    # ── ArcticSpaClientBase interface ────────────────────────────────────────

    async def _send_command(self, payload: dict[str, Any]) -> None:
        client = self._mqtt_client
        if client is None:
            raise ArcticSpaApiError("Local MQTT not connected — cannot send command")
        await client.publish(_COMMAND_TOPIC, json.dumps(payload), qos=0)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start(self, on_update: Callable[[dict[str, Any]], None]) -> None:
        self._on_update = on_update
        self._running = True
        await self._connect()
        self._supervisor_task = asyncio.create_task(self._supervisor_loop())

    async def stop(self) -> None:
        self._running = False
        if self._supervisor_task:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        await self._close()

    async def _connect(self) -> None:
        client = aiomqtt.Client(
            hostname=self._host,
            port=_MQTT_PORT,
            identifier=f"ha-arctic-spa-{uuid.uuid4()}",
            keepalive=60,
            timeout=30,
        )
        try:
            await client.__aenter__()
        except (aiomqtt.MqttError, OSError, asyncio.TimeoutError) as err:
            try:
                await client.__aexit__(type(err), err, err.__traceback__)
            except Exception:  # noqa: BLE001
                pass
            raise ArcticSpaApiError(
                f"Cannot connect to spa MQTT broker at {self._host}:{_MQTT_PORT}: {err}"
            ) from err

        self._mqtt_client = client
        try:
            await client.subscribe(_LPC_TOPIC, qos=0)
            await client.publish(_COMMAND_TOPIC, json.dumps(_QUERY_PAYLOAD), qos=0)
        except aiomqtt.MqttError as err:
            await self._close()
            raise ArcticSpaApiError(
                f"Failed to subscribe/query on spa MQTT broker at {self._host}: {err}"
            ) from err

        self._reader_task = asyncio.create_task(self._reader_loop())
        self._query_task = asyncio.create_task(self._query_loop())
        _LOGGER.debug("Local MQTT: connected to %s:%d", self._host, _MQTT_PORT)

    async def _close(self) -> None:
        if self._query_task and not self._query_task.done():
            self._query_task.cancel()
            # asyncio.wait() (not `await task`) never raises the query task's
            # CancelledError, yet still lets a cancellation aimed at the caller
            # (e.g. stop() cancelling the supervisor mid-close) propagate.
            await asyncio.wait({self._query_task})
        self._query_task = None

        client = self._mqtt_client
        self._mqtt_client = None
        if client is not None:
            try:
                await client.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    async def _supervisor_loop(self) -> None:
        while self._running:
            if self._reader_task:
                try:
                    await asyncio.shield(self._reader_task)
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            if not self._running:
                break

            # Mark disconnected
            mark_disconnected(self._state)
            if self._on_update:
                self._on_update(self._state.copy())

            delay_idx = min(self._reconnect_attempt, len(_RECONNECT_DELAYS) - 1)
            delay = _RECONNECT_DELAYS[delay_idx]
            self._reconnect_attempt += 1
            _LOGGER.warning(
                "Local MQTT: connection lost — reconnecting in %ds (attempt %d)",
                delay, self._reconnect_attempt,
            )
            await self._close()
            await asyncio.sleep(delay)

            if not self._running:
                break

            try:
                await self._connect()
                self._reconnect_attempt = 0
                _LOGGER.info("Local MQTT: reconnected to %s:%d", self._host, _MQTT_PORT)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Local MQTT: reconnect failed: %s", err)

    async def _query_loop(self) -> None:
        """Periodically request a fresh state dump from the spa.

        The spa publishes "live" mainly when values change, so an idle but
        healthy connection would otherwise trip the liveness watchdog.
        """
        while self._running:
            await asyncio.sleep(_MQTT_QUERY_INTERVAL)
            client = self._mqtt_client
            if client is None:
                return
            try:
                await client.publish(_COMMAND_TOPIC, json.dumps(_QUERY_PAYLOAD), qos=0)
            except aiomqtt.MqttError as err:
                # The reader loop / supervisor handle the reconnect.
                _LOGGER.debug("Local MQTT: periodic state query failed: %s", err)
                return
            _LOGGER.debug("Local MQTT: periodic state query sent")

    async def _reader_loop(self) -> None:
        client = self._mqtt_client
        if client is None:
            return
        messages = client.messages
        while True:
            try:
                message = await asyncio.wait_for(
                    anext(messages), timeout=_LIVENESS_TIMEOUT
                )
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "Local MQTT: no message received for %.0fs — forcing reconnect",
                    _LIVENESS_TIMEOUT,
                )
                return
            except StopAsyncIteration:
                return
            except asyncio.CancelledError:
                raise
            except aiomqtt.MqttError as err:
                _LOGGER.debug("Local MQTT: reader stopped: %s", err)
                return
            self._handle_message(message)

    def _handle_message(self, message: Any) -> None:
        payload = message.payload
        if isinstance(payload, (bytes, bytearray)):
            payload = payload.decode(errors="replace")
        try:
            data = json.loads(payload)
        except (ValueError, TypeError):
            return
        if isinstance(data, dict):
            self._dispatch(data)
