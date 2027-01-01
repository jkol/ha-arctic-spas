"""Tests for the ArcticSpaLocalMqttClient transport."""
from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import aiomqtt
import pytest

from custom_components.arctic_spas import local_mqtt_client as module
from custom_components.arctic_spas.api import ArcticSpaApiError
from custom_components.arctic_spas.local_mqtt_client import (
    ArcticSpaLocalMqttClient,
)


@pytest.fixture
def client() -> ArcticSpaLocalMqttClient:
    return ArcticSpaLocalMqttClient("192.168.1.100")


def _message(payload: object) -> MagicMock:
    return MagicMock(payload=json.dumps(payload).encode())


def _broker(*payloads: object) -> MagicMock:
    """A fake aiomqtt client that yields the payloads, then drops."""

    async def _messages():
        for payload in payloads:
            yield _message(payload)
        raise aiomqtt.MqttError("gone")

    broker = MagicMock()
    broker.publish = AsyncMock()
    broker.messages = _messages()
    return broker


async def test_command_published_to_serial_topic(client):
    client._mqtt = _broker()
    await client.set_lights(True)
    client._mqtt.publish.assert_awaited_once_with(
        "/local/serial", json.dumps({"Linext": 1}), qos=1
    )
    await client._close()


async def test_command_without_connection_raises(client):
    assert client.commands_available is False
    with pytest.raises(ArcticSpaApiError):
        await client.set_lights(True)


async def test_publish_failure_raises_api_error(client):
    client._mqtt = _broker()
    client._mqtt.publish.side_effect = aiomqtt.MqttError("nope")
    with pytest.raises(ArcticSpaApiError):
        await client.set_temperature(100)
    assert client._mqtt.publish.await_count == 1  # never re-sent
    await client._close()


async def test_reader_handles_envelopes_and_ignores_others(client):
    updates = []
    client._on_update = updates.append
    client._mqtt = _broker(
        {"RTC": 123},
        [1, 2],
        {"action": "publish", "topic": "live", "data": {"STemp": 99, "Li": 1}},
    )

    await client._reader_loop()  # returns when the broker drops

    assert len(updates) == 1
    assert updates[0]["temperatureF"] == 99
    assert updates[0]["connected"] is True


async def test_one_follow_up_query_after_commands(client, monkeypatch):
    monkeypatch.setattr(module, "_FOLLOW_UP_DELAY", 0.01)
    broker = client._mqtt = _broker()
    await client.set_lights(True)
    await client.set_lights(False)
    await asyncio.sleep(0.05)

    sent = [call.args[1] for call in broker.publish.await_args_list]
    assert sent.count(json.dumps({"query": 0})) == 1


async def test_wait_for_config_repeats_query_until_data_arrives(client, monkeypatch):
    monkeypatch.setattr(module, "_QUERY_RETRY_INTERVAL", 0.01)
    broker = client._mqtt = _broker()

    async def _reply_on_second_query(*_args, **_kwargs):
        if broker.publish.await_count == 2:
            client._handle_topic("sett", {"TSP": 99})
            client._handle_topic("live", {"STemp": 98})

    broker.publish.side_effect = _reply_on_second_query

    assert await client.wait_for_config() is True
    assert broker.publish.await_count == 2


@pytest.mark.parametrize(("attempts", "reported_offline"), [(0, False), (1, True)])
async def test_offline_only_after_a_failed_reconnect(
    client, monkeypatch, attempts, reported_offline
):
    updates = []
    client._on_update = updates.append
    client._running = True
    client._reconnect_attempt = attempts

    async def _stop(_delay):
        client._running = False

    monkeypatch.setattr(asyncio, "sleep", _stop)
    await client._supervisor_loop()

    assert bool(updates) is reported_offline
