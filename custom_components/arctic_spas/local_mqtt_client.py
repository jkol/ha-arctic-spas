"""Arctic Spa local MQTT client (port 1883).

Newer firmware (seen on YOC 3.2.15) rejects WebSocket clients on port 8765 with
"local screen only". The spa's own MQTT broker accepts anonymous LAN clients and
is what the vendor app's "Direct Connect" uses.

Protocol:
  - Broker: <host>:1883, no credentials, no TLS
  - Subscribe to /local/lpc
  - Publish {"query": 0} to /local/serial to trigger a full state dump
  - Spa publishes {"action": ..., "topic": "<t>", "data": {...}} on /local/lpc,
    with the same topics and keys as the WebSocket protocol
  - Commands are the same JSON as WebSocket, published to /local/serial

The client is built for a weak Wi-Fi link without being aggressive:
  - one small status query a minute recovers missed updates and exposes a dead
    connection; reconnect only after about three go unanswered
  - at setup the query is repeated until settings and live data have arrived
  - commands are acknowledged by the broker (QoS 1) but never re-sent by us,
    because most are toggles and a duplicate would undo the first
  - one extra query follows a command, to confirm what actually happened
  - the spa is only reported offline once a reconnect has also failed
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from typing import Any

import aiomqtt

from .api import ArcticSpaApiError
from .websocket_client import ArcticSpaWebSocketClient

_LOGGER = logging.getLogger(__name__)

_MQTT_PORT = 1883
_RX_TOPIC = "/local/lpc"
_TX_TOPIC = "/local/serial"
_QUERY = {"query": 0}
_QUERY_INTERVAL = 60.0
_QUERY_RETRY_INTERVAL = 5.0  # Only while waiting for the first data
_FOLLOW_UP_DELAY = 5.0  # After a command
_RECEIVE_TIMEOUT = 200.0  # Over three unanswered queries → force reconnect
_CONNECT_TIMEOUT = 20.0
_CLOSE_TIMEOUT = 5.0
_PROBE_TIMEOUT = 20.0
_CONFIG_TIMEOUT = 30.0


def _new_client(host: str) -> aiomqtt.Client:
    return aiomqtt.Client(
        hostname=host,
        port=_MQTT_PORT,
        identifier=f"ha-arctic-spa-{uuid.uuid4().hex[:8]}",
        timeout=_CONNECT_TIMEOUT,
        keepalive=60,
    )


def _decode(payload: Any) -> dict[str, Any] | None:
    try:
        data = json.loads(payload)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


async def _async_repeat_query(client: aiomqtt.Client) -> None:
    while True:
        await client.publish(_TX_TOPIC, json.dumps(_QUERY))
        await asyncio.sleep(_QUERY_RETRY_INTERVAL)


async def async_probe_mqtt(host: str, timeout: float = _PROBE_TIMEOUT) -> bool:
    """Return True if the spa answers a status query over local MQTT."""
    try:
        async with asyncio.timeout(timeout):
            async with _new_client(host) as client:
                await client.subscribe(_RX_TOPIC, qos=1)
                querier = asyncio.create_task(_async_repeat_query(client))
                try:
                    async for message in client.messages:
                        data = _decode(message.payload)
                        if data and "topic" in data and "data" in data:
                            return True
                finally:
                    querier.cancel()
                    await asyncio.gather(querier, return_exceptions=True)
    except (aiomqtt.MqttError, TimeoutError, OSError) as err:
        _LOGGER.debug("Local MQTT: probe of %s failed: %s", host, err)
    return False


class ArcticSpaLocalMqttClient(ArcticSpaWebSocketClient):
    """Direct-mode client using the spa's local MQTT broker.

    Only the transport differs from the WebSocket client; commands, message
    handling, reconnect backoff and MAC-based IP recovery are inherited.
    """

    _LABEL = "Local MQTT"
    _PORT = _MQTT_PORT
    _OFFLINE_AFTER_ATTEMPTS = 1

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._mqtt: aiomqtt.Client | None = None
        self._query_task: asyncio.Task | None = None
        self._follow_up_task: asyncio.Task | None = None

    @property
    def commands_available(self) -> bool:
        return self._mqtt is not None

    async def _publish(self, payload: dict[str, Any], qos: int = 0) -> None:
        if self._mqtt is None:
            raise ArcticSpaApiError("Local MQTT not connected — cannot send command")
        try:
            await self._mqtt.publish(_TX_TOPIC, json.dumps(payload), qos=qos)
        except aiomqtt.MqttError as err:
            raise ArcticSpaApiError(f"Local MQTT publish failed: {err}") from err

    async def _send_command(self, payload: dict[str, Any]) -> None:
        try:
            await self._publish(payload, qos=1)
        finally:
            # Also after a failure: the command may have arrived anyway
            if self._mqtt is not None:
                self._schedule_follow_up()

    def _schedule_follow_up(self) -> None:
        """Query once shortly after the latest command."""
        if self._follow_up_task:
            self._follow_up_task.cancel()
        self._follow_up_task = asyncio.create_task(self._follow_up())

    async def _follow_up(self) -> None:
        await asyncio.sleep(_FOLLOW_UP_DELAY)
        await self._try_query()

    async def _try_query(self) -> None:
        try:
            await self._publish(_QUERY)
        except ArcticSpaApiError as err:
            # The reader loop notices a dead connection and reconnects
            _LOGGER.debug("Local MQTT: status query failed: %s", err)

    async def wait_for_config(self, timeout: float = _CONFIG_TIMEOUT) -> bool:
        """Wait for settings and live data, repeating the query if either is lost."""
        try:
            async with asyncio.timeout(max(timeout, _CONFIG_TIMEOUT)):
                while not (
                    self._config_ready.is_set() and self._first_live_received.is_set()
                ):
                    try:
                        async with asyncio.timeout(_QUERY_RETRY_INTERVAL):
                            await self._config_ready.wait()
                            await self._first_live_received.wait()
                    except TimeoutError:
                        await self._try_query()
        except TimeoutError:
            _LOGGER.warning("Local MQTT: incomplete data from spa")
        return self._config_ready.is_set()

    async def _connect(self) -> None:
        client = _new_client(self._host)
        try:
            await client.__aenter__()
            self._mqtt = client
            await client.subscribe(_RX_TOPIC, qos=1)
            await self._publish(_QUERY)
        except (aiomqtt.MqttError, ArcticSpaApiError, OSError) as err:
            await self._close()
            raise ArcticSpaApiError(
                f"Cannot connect to spa MQTT broker at {self._host}:{_MQTT_PORT}: {err}"
            ) from err

        self._reader_task = asyncio.create_task(self._reader_loop())
        self._query_task = asyncio.create_task(self._query_loop())
        _LOGGER.debug("Local MQTT: connected to %s:%d", self._host, _MQTT_PORT)

    async def _close(self) -> None:
        for task in (self._query_task, self._follow_up_task):
            if task:
                task.cancel()
        self._query_task = self._follow_up_task = None
        client, self._mqtt = self._mqtt, None
        if client is not None:
            try:
                async with asyncio.timeout(_CLOSE_TIMEOUT):
                    await client.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass

    async def _query_loop(self) -> None:
        while True:
            await asyncio.sleep(_QUERY_INTERVAL)
            await self._try_query()

    async def _reader_loop(self) -> None:
        assert self._mqtt is not None
        messages = self._mqtt.messages
        try:
            while True:
                message = await asyncio.wait_for(
                    messages.__anext__(), timeout=_RECEIVE_TIMEOUT
                )
                data = _decode(message.payload)
                if data and "topic" in data and "data" in data:
                    self._handle_topic(data["topic"], data["data"])
        except asyncio.TimeoutError:
            _LOGGER.warning(
                "Local MQTT: no message received for %.0fs — forcing reconnect",
                _RECEIVE_TIMEOUT,
            )
        except aiomqtt.MqttError as err:
            _LOGGER.warning("Local MQTT: reader error: %s", err)
        except Exception:  # noqa: BLE001
            # The supervisor discards reader exceptions, so log them here
            _LOGGER.exception("Local MQTT: unexpected error handling a message")
