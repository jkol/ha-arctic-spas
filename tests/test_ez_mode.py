"""EZ Mode through real HA services and simulated controller replies."""
from __future__ import annotations

import asyncio
import json
from itertools import combinations
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.arctic_spas import native_protocol
from custom_components.arctic_spas.api import ArcticSpaApiError
from custom_components.arctic_spas.cloud_client import ArcticSpaCloudClient
from custom_components.arctic_spas.const import (
    CONF_CLOUD_DEALERSHIP_ID, CONF_CLOUD_EMAIL, CONF_CLOUD_PASSWORD, CONF_CLOUD_SPA_ID,
    CONF_LOCAL_HOST, CONF_LOCAL_TRANSPORT, CONF_MODE, DOMAIN, ConnectionMode, LocalTransport,
)
from custom_components.arctic_spas.local_mqtt_client import ArcticSpaLocalMqttClient
from custom_components.arctic_spas.websocket_client import ArcticSpaWebSocketClient

EZ = "switch.tub_ez_mode"
CLOUD_BUTTON = "button.tub_easy_mode"


class Spa:
    """A controller which advances one speed per pulse and pushes partial frames."""

    def __init__(self, hass):
        self.hass = hass
        self.pulses = []
        self.stuck = set()

    def report(self, topic, payload):
        if isinstance(self.client, ArcticSpaCloudClient):
            self.client._dispatch(f"{self.client._topic_base}/{topic}", json.dumps(payload))
        else:
            self.client._handle_topic(topic, payload)

    def configure(self, installed):
        self.report("sett", {f"cfgP{n}": n in installed for n in range(1, 6)})

    async def send(self, payload):
        name, = payload
        pump = int(name[1])
        assert payload == {f"P{pump}next": 1}
        self.pulses.append(pump)
        if pump not in self.stuck:
            before = self.client._state[f"pump{pump}"]
            next_speed = {"off": 15 if pump == 1 else 100, "low": 100, "high": 0}
            self.report("live", {f"P{pump}": next_speed[before]})

    async def command(self, on):
        await self.hass.services.async_call(
            "switch", "turn_on" if on else "turn_off", {"entity_id": EZ}, blocking=True
        )

    @property
    def state(self):
        return self.hass.states.get(EZ).state


@pytest.fixture
async def spa(hass, enable_custom_integrations, monkeypatch, request):
    monkeypatch.setattr(native_protocol, "_PUMP_STEP_TIMEOUT", 0.05)
    monkeypatch.setattr(native_protocol, "_PUMP_POLL_INTERVAL", 0.005)
    transport = getattr(request, "param", LocalTransport.MQTT)
    if transport == ConnectionMode.CLOUD:
        cls = ArcticSpaCloudClient
        data = {CONF_MODE: ConnectionMode.CLOUD, CONF_CLOUD_EMAIL: "test@example.com",
                CONF_CLOUD_PASSWORD: "test", CONF_CLOUD_SPA_ID: "test", CONF_CLOUD_DEALERSHIP_ID: "1"}
    else:
        cls = ArcticSpaLocalMqttClient if transport == LocalTransport.MQTT else ArcticSpaWebSocketClient
        data = {CONF_MODE: ConnectionMode.DIRECT, CONF_LOCAL_HOST: "192.168.1.100",
                CONF_LOCAL_TRANSPORT: transport}
    entry = MockConfigEntry(domain=DOMAIN, title="Tub", version=3, data=data)
    entry.add_to_hass(hass)
    tub = Spa(hass)

    async def start(client, on_update):
        tub.client = client
        client._on_update = on_update
        if isinstance(client, ArcticSpaCloudClient):
            client._publish_command = tub.send
        else:
            client._send_command = tub.send
        tub.configure((1, 2, 3))
        tub.report("live", {"P1": 0, "P2": 0, "P3": 0, "P4": 0, "P5": 0, "AllOn": 0})

    with patch.object(cls, "start", start):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield tub
        await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("spa", [LocalTransport.MQTT, LocalTransport.WS, ConnectionMode.CLOUD], indirect=True)
async def test_ez_mode_on_and_off(hass, spa):
    assert (hass.states.get(CLOUD_BUTTON) is not None) == isinstance(spa.client, ArcticSpaCloudClient)
    assert spa.state == "off"
    await spa.command(True)
    assert spa.pulses == [1, 1, 2, 3]
    assert spa.state == "on"
    assert hass.states.get("select.tub_pump_1").state == "high"
    await spa.command(True)
    assert spa.pulses == [1, 1, 2, 3]
    spa.pulses.clear()
    await spa.command(False)
    assert spa.state == "off"
    assert sorted(spa.pulses) == [1, 2, 3]
    assert all(spa.client._state[f"pump{n}"] == "off" for n in (1, 2, 3))
    await spa.command(False)
    assert len(spa.pulses) == 3


@pytest.mark.parametrize(
    "installed",
    [pumps for count in range(1, 6) for pumps in combinations(range(1, 6), count)],
)
async def test_only_installed_pumps(spa, installed):
    spa.configure(installed)
    spa.report("live", {"P1": 15})
    await spa.command(True)
    assert sorted(spa.pulses) == list(installed)
    assert spa.state == "on"
    spa.pulses.clear()
    await spa.command(False)
    assert sorted(spa.pulses) == list(installed)
    assert spa.state == "off"


async def test_empty_and_partial_pump_configuration(spa):
    spa.configure(())
    assert spa.state == "unavailable"
    await spa.command(True)
    assert spa.pulses == []
    spa.report("sett", {"cfgP2": True})
    spa.report("sett", {"cfgP4": True})
    await spa.command(True)
    assert spa.pulses == [2, 4]
    assert spa.state == "on"


async def test_external_changes_only_update_switch(spa):
    spa.report("live", {"P1": 100, "P2": 100, "P3": 100, "AllOn": 0})
    assert spa.state == "on"
    spa.report("live", {"P1": 15, "AllOn": 1})
    assert spa.state == "off"
    spa.report("live", {"P1": 100})
    assert spa.state == "on"
    spa.report("live", {"P3": 0})
    spa.report("sett", {"cfgSB": True})
    assert spa.state == "off"
    assert spa.pulses == []
    await spa.command(False)  # Explicit Off must still stop the other running pumps.
    assert sorted(spa.pulses) == [1, 2]


async def test_manual_speed_change_during_group_command(spa):
    async def send(payload):
        await spa.send(payload)
        if "P3next" in payload:
            spa.report("live", {"P1": 15})

    spa.client._send_command = send
    with pytest.raises(HomeAssistantError, match="confirm high"):
        await spa.command(True)
    assert spa.pulses == [1, 1, 2, 3]
    assert spa.state == "off"
    assert spa.client._state["pump1"] == "low"


async def test_unavailable_without_all_speeds_or_connection(spa):
    spa.report("live", {"P3": None})
    assert spa.state == "unavailable"
    await spa.command(True)  # HA skips unavailable entities.
    with pytest.raises(ArcticSpaApiError, match="current speeds"):
        await spa.client.set_easymode(True)
    spa.report("live", {"P3": 0})
    assert spa.state == "off"
    spa.client._on_update({**spa.client._state, "connected": False})
    assert spa.state == "unavailable"
    assert not spa.pulses


async def test_stuck_pump_does_not_prevent_stopping_others(spa):
    spa.report("live", {"P1": 15, "P2": 100, "P3": 100})
    spa.stuck.add(3)
    with pytest.raises(HomeAssistantError, match="confirm off.*3"):
        await spa.command(False)
    assert spa.pulses == [3, 2, 1, 1]
    assert spa.client._state["pump3"] == "high"
    assert spa.client._state["pump1"] == spa.client._state["pump2"] == "off"


async def test_filter_boost_keeps_pump_one_locked(spa):
    spa.report("live", {"P1": 100, "P2": 100, "P3": 100, "Filter": 6})
    with pytest.raises(HomeAssistantError, match="confirm off.*1"):
        await spa.command(False)
    assert sorted(spa.pulses) == [2, 3]
    assert spa.state == "off"


async def test_pump_commands_are_serialized(spa):
    async def delayed_send(payload):
        await asyncio.sleep(0)
        await spa.send(payload)

    spa.client._send_command = delayed_send
    await asyncio.gather(spa.client.set_easymode(True), spa.client.set_pump("1", "off"))
    assert spa.pulses == [1, 1, 2, 3, 1]
    assert spa.state == "off"


@pytest.mark.parametrize("spa", [ConnectionMode.CLOUD], indirect=True)
async def test_reconnect_needs_fresh_speeds(spa):
    spa.report("live", {"P1": 100, "P2": 100, "P3": 100})
    assert spa.state == "on"
    spa.report("connection-status", {"connection_status": "disconnected"})
    assert spa.state == "unavailable"
    spa.report("connection-status", {"connection_status": "connected"})
    spa.report("live", {"P1": 100, "P2": 100})
    assert spa.state == "unavailable"
    spa.report("live", {"P3": 0})
    assert spa.state == "off"


async def test_missing_reading_mid_command_stops_further_pulses(spa):
    async def send(payload):
        await spa.send(payload)
        spa.report("live", {"P2": None})

    spa.client._send_command = send
    with pytest.raises(HomeAssistantError, match="current speeds"):
        await spa.command(True)
    assert spa.pulses == [1]
    assert spa.state == "unavailable"


async def test_low_secondary_pump_drops_ez_mode(spa):
    spa.report("live", {"P1": 100, "P2": 100, "P3": 100})
    assert spa.state == "on"
    spa.report("live", {"P2": 15})
    assert spa.state == "off"
    assert spa.pulses == []
    await spa.command(True)
    assert spa.pulses == [2]
    assert spa.state == "on"
