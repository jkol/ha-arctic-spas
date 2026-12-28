"""Tests for the ArcticSpaLocalMqttClient (port 1883 local broker)."""
from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import aiomqtt
import pytest

from custom_components.arctic_spas import local_mqtt_client as lmc_module
from custom_components.arctic_spas.api import ArcticSpaApiError
from custom_components.arctic_spas.local_mqtt_client import (
    ArcticSpaLocalMqttClient,
    _COMMAND_TOPIC,
    _LPC_TOPIC,
)

_DROP = object()


class _FakeMessage:
    """Stands in for an aiomqtt Message delivered on /local/lpc."""

    def __init__(self, payload: bytes | str, topic: str = _LPC_TOPIC) -> None:
        self.topic = topic
        self.payload = payload


class _FakeMessages:
    """Async iterator over the fake client's inbox queue (like aiomqtt's)."""

    def __init__(self, client: "FakeMqttClient") -> None:
        self._client = client

    def __aiter__(self) -> "_FakeMessages":
        return self

    async def __anext__(self) -> _FakeMessage:
        item = await self._client._inbox.get()
        if item is _DROP:
            raise aiomqtt.MqttError("fake disconnect")
        return item


class FakeMqttClient:
    """Minimal aiomqtt.Client stand-in: records subscribe/publish, feeds messages."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.subscribed: list[str] = []
        self.published: list[tuple[str, Any, int]] = []
        self.entered = False
        self.exited = False
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def __aenter__(self) -> "FakeMqttClient":
        self.entered = True
        return self

    async def __aexit__(self, *_exc: Any) -> bool:
        self.exited = True
        return False

    async def subscribe(self, topic: str, qos: int = 0, **_kw: Any) -> None:
        self.subscribed.append(topic)

    async def publish(self, topic: str, payload: Any = None, qos: int = 0, **_kw: Any) -> None:
        self.published.append((topic, payload, qos))

    @property
    def messages(self) -> _FakeMessages:
        return _FakeMessages(self)

    # ── test helpers ────────────────────────────────────────────────────────

    def feed(self, envelope: dict[str, Any]) -> None:
        self._inbox.put_nowait(_FakeMessage(json.dumps(envelope).encode()))

    def drop(self) -> None:
        self._inbox.put_nowait(_DROP)


class _FakeBroker:
    """Factory for FakeMqttClient; one per aiomqtt.Client() call."""

    def __init__(self) -> None:
        self.clients: list[FakeMqttClient] = []

    def factory(self, **kwargs: Any) -> FakeMqttClient:
        client = FakeMqttClient(**kwargs)
        self.clients.append(client)
        return client


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            pytest.fail(f"condition not met within {timeout}s")
        await asyncio.sleep(0.005)


@pytest.fixture
def broker(monkeypatch) -> _FakeBroker:
    b = _FakeBroker()
    monkeypatch.setattr(lmc_module.aiomqtt, "Client", b.factory)
    return b


@pytest.fixture
async def mqtt_client(broker):
    """Client wired to the fake broker; always stopped (without hanging) at teardown."""
    client = ArcticSpaLocalMqttClient("192.168.1.100")
    yield client
    await asyncio.wait_for(client.stop(), timeout=5.0)
    lingering = asyncio.all_tasks() - {asyncio.current_task()}
    assert not lingering, f"lingering tasks after stop(): {lingering!r}"


_LIVE = {"action": "publish", "topic": "live",
         "data": {"STemp": 100, "TSP": 98, "P1": 15, "Li": 1, "sbWear": 84}}
_SETT = {"action": "publish", "topic": "sett",
         "data": {"TSP": 97, "FF": 4, "FD": 2, "cfgSB": True}}
_CONST = {"action": "publish", "topic": "const", "data": {"maxTemp": 104}}
_ERROR = {"action": "publish", "topic": "error", "data": {"ERR0": True}}
_QUERY_JSON = json.dumps({"query": 0})


# ── commands_available / _send_command (no event loop needed) ────────────────


def test_commands_available_false_when_not_connected():
    client = ArcticSpaLocalMqttClient("192.168.1.100")
    assert client.commands_available is False


def test_commands_available_true_when_connected():
    client = ArcticSpaLocalMqttClient("192.168.1.100")
    client._mqtt_client = object()
    assert client.commands_available is True


@pytest.mark.asyncio
async def test_send_command_raises_when_not_connected():
    client = ArcticSpaLocalMqttClient("192.168.1.100")
    with pytest.raises(ArcticSpaApiError, match="not connected"):
        await client._send_command({"test": 1})


# ── connect / subscribe / initial query ──────────────────────────────────────


@pytest.mark.asyncio
async def test_connect_subscribes_lpc_and_publishes_initial_query(mqtt_client, broker):
    await mqtt_client.start(lambda _d: None)

    assert len(broker.clients) == 1
    client0 = broker.clients[0]
    assert client0.entered is True
    assert client0.subscribed == [_LPC_TOPIC]
    assert client0.published == [(_COMMAND_TOPIC, _QUERY_JSON, 0)]
    # Broker was created with the plaintext defaults — no TLS/auth/websockets.
    assert client0.kwargs["hostname"] == "192.168.1.100"
    assert client0.kwargs["port"] == lmc_module._MQTT_PORT
    assert "tls_context" not in client0.kwargs
    assert "transport" not in client0.kwargs


# ── incoming envelopes update state ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_incoming_live_updates_state_and_invokes_on_update(mqtt_client, broker):
    updates: list[dict] = []
    await mqtt_client.start(updates.append)
    broker.clients[0].feed(_LIVE)

    await _wait_until(lambda: mqtt_client._state.get("temperatureF") == 100)
    assert mqtt_client._state["setpointF"] == 98
    assert mqtt_client._state["pump1"] == "low"  # YOC 3.x reports Low as 15
    assert mqtt_client._state["lights"] is True
    assert mqtt_client._state["spaboy_electrode_life"] == 84
    assert mqtt_client._state["connected"] is True
    assert updates and updates[-1]["temperatureF"] == 100


@pytest.mark.asyncio
async def test_incoming_sett_resolves_wait_for_config(mqtt_client, broker):
    await mqtt_client.start(lambda _d: None)
    broker.clients[0].feed(_SETT)

    assert await mqtt_client.wait_for_config(timeout=2.0) is True
    assert mqtt_client._settings["cfgSB"] is True
    assert mqtt_client._state["filtration_frequency"] == 4


@pytest.mark.asyncio
async def test_incoming_const_and_error(mqtt_client, broker):
    await mqtt_client.start(lambda _d: None)
    broker.clients[0].feed(_CONST)
    broker.clients[0].feed(_ERROR)

    await _wait_until(lambda: mqtt_client._state.get("errors"))
    assert mqtt_client._config.get("maxTemp") == 104
    assert "ER 00: No Flow" in mqtt_client._state["errors"]


# ── command publishing ───────────────────────────────────────────────────────


@pytest.fixture
async def connected(mqtt_client, broker):
    await mqtt_client.start(lambda _d: None)
    broker.clients[0].published.clear()  # drop the initial {"query": 0}
    return mqtt_client, broker.clients[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "call, expected",
    [
        (lambda c: c.set_temperature(98), {"setTSP": 98}),
        (lambda c: c.set_lights(True), {"Linext": 1}),
        (lambda c: c.set_pump("2", "high"), {"P2next": 1}),
        (lambda c: c.set_blower("1", True), {"Bl1next": 1}),
        (lambda c: c.set_blower("2", True), {"BL2next": 1}),
        (lambda c: c.activate_boost(), {"FLTRboost": 1}),
        (lambda c: c.set_filter(state="on"), {"FLTRboost": 1}),
        (lambda c: c.set_sds(True), {"SDSnext": 1}),
        (lambda c: c.set_yess(True), {"YESSnext": 1}),
        (lambda c: c.set_fogger(True), {"Fgnext": 1}),
        (lambda c: c.activate_spaboy_boost(), {"SBboost": 1}),
        (lambda c: c.set_spaboy_orp(645, 655), {"SBORPhi": 655, "SBORPlo": 645}),
    ],
)
async def test_command_publishes_correct_json(connected, call, expected):
    client, client0 = connected
    await call(client)
    assert len(client0.published) == 1
    topic, payload, qos = client0.published[0]
    assert topic == _COMMAND_TOPIC
    assert qos == 0
    assert json.loads(payload) == expected


@pytest.mark.asyncio
async def test_set_filter_schedule_publishes_once(connected):
    client, client0 = connected
    await client.set_filter(frequency=4, duration=2)
    assert len(client0.published) == 1
    assert json.loads(client0.published[0][1]) == {"setFF": 4, "setFD": 2}


@pytest.mark.asyncio
async def test_ez_mode_needs_configuration(connected):
    client, client0 = connected
    with pytest.raises(ArcticSpaApiError, match="pump configuration"):
        await client.set_easymode(True)
    assert client0.published == []


# ── periodic query ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_periodic_query_fires(mqtt_client, broker, monkeypatch):
    monkeypatch.setattr(lmc_module, "_MQTT_QUERY_INTERVAL", 0.01)
    await mqtt_client.start(lambda _d: None)
    client0 = broker.clients[0]

    await _wait_until(lambda: len(client0.published) >= 3)
    assert all(
        topic == _COMMAND_TOPIC and json.loads(payload) == {"query": 0}
        for topic, payload, _ in client0.published
    )


# ── reconnect / backoff ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_reconnect_on_drop(mqtt_client, broker, monkeypatch):
    monkeypatch.setattr(lmc_module, "_RECONNECT_DELAYS", (0.01,))
    updates: list[dict] = []
    await mqtt_client.start(updates.append)

    broker.clients[0].drop()

    await _wait_until(lambda: len(broker.clients) >= 2, timeout=3.0)
    # On the drop the coordinator is told we disconnected...
    assert any(u.get("connected") is False for u in updates)
    # ...and the fresh connection re-subscribes + re-queries.
    client1 = broker.clients[1]
    assert client1.subscribed == [_LPC_TOPIC]
    assert client1.published == [(_COMMAND_TOPIC, _QUERY_JSON, 0)]


@pytest.mark.asyncio
async def test_liveness_watchdog_forces_reconnect(mqtt_client, broker, monkeypatch):
    """A silent broker (keepalive alive but no data) is dropped and reconnected."""
    monkeypatch.setattr(lmc_module, "_MQTT_QUERY_INTERVAL", 3600.0)
    monkeypatch.setattr(lmc_module, "_LIVENESS_TIMEOUT", 0.05)
    monkeypatch.setattr(lmc_module, "_RECONNECT_DELAYS", (0.01,))
    await mqtt_client.start(lambda _d: None)

    # No message is ever fed, so the reader's watchdog must trip and reconnect.
    await _wait_until(lambda: len(broker.clients) >= 2, timeout=3.0)


# ── stop() cleanliness ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_stop_after_start_leaves_nothing_running(broker, monkeypatch):
    monkeypatch.setattr(lmc_module, "_MQTT_QUERY_INTERVAL", 0.01)
    client = ArcticSpaLocalMqttClient("192.168.1.100")
    await client.start(lambda _d: None)
    await _wait_until(lambda: len(broker.clients[0].published) >= 2)

    reader = client._reader_task
    supervisor = client._supervisor_task

    await asyncio.wait_for(client.stop(), timeout=5.0)

    assert reader.done()
    assert supervisor.done()
    assert client._query_task is None
    assert client._mqtt_client is None
    assert broker.clients[0].exited is True


@pytest.mark.asyncio
async def test_stop_before_any_data_does_not_hang(broker):
    client = ArcticSpaLocalMqttClient("192.168.1.100")
    await client.start(lambda _d: None)
    # Reader is parked waiting for a message that never comes; stop must not hang.
    await asyncio.wait_for(client.stop(), timeout=5.0)
    assert client._mqtt_client is None
