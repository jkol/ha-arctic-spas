"""Home Assistant discovery of Spa Boy water chemistry sensors."""
from unittest.mock import patch

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.arctic_spas.const import (
    CONF_LOCAL_HOST,
    CONF_LOCAL_TRANSPORT,
    CONF_MODE,
    DOMAIN,
    ConnectionMode,
    LocalTransport,
)
from custom_components.arctic_spas.websocket_client import ArcticSpaWebSocketClient


async def _setup_spa(hass, settings, live):
    """Feed native messages through the real integration without opening a socket."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Tub",
        version=3,
        data={
            CONF_MODE: ConnectionMode.DIRECT,
            CONF_LOCAL_HOST: "192.168.1.100",
            CONF_LOCAL_TRANSPORT: LocalTransport.WS,
        },
    )
    entry.add_to_hass(hass)

    async def start(client, on_update):
        client._on_update = on_update
        client._handle_topic("sett", settings)
        client._handle_topic("live", live)

    with patch.object(ArcticSpaWebSocketClient, "start", start):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return hass.data[DOMAIN][entry.entry_id].client


async def test_chemistry_without_spaboy_flag(hass, enable_custom_integrations):
    """Issue #5: readings and statuses still arrive when Spa Boy is unconfigured."""
    await _setup_spa(
        hass,
        {"cfgSB": False},
        {"sbpH": 725, "sbORP": 646, "sbpHind": 2, "sbORPind": 2},
    )

    ph = hass.states.get("sensor.tub_spa_ph_level")
    orp = hass.states.get("sensor.tub_spa_chlorine_level")
    assert ph.state == "7.25"
    assert orp.state == "646"
    assert orp.attributes["unit_of_measurement"] == "mV"
    assert ph.attributes["state_class"] == orp.attributes["state_class"] == "measurement"
    assert hass.states.get("sensor.tub_ph_status").state == "ok"
    assert hass.states.get("sensor.tub_orp_status").state == "ok"
    assert hass.states.get("select.tub_cl_range") is None
    assert hass.states.get("button.tub_spaboy_boost") is None


async def test_chemistry_discovered_individually_after_setup(hass, enable_custom_integrations):
    client = await _setup_spa(hass, {}, {"sbpH": None, "sbORP": None})
    assert hass.states.get("sensor.tub_spa_ph_level") is None
    assert hass.states.get("sensor.tub_spa_chlorine_level") is None

    client._handle_topic("live", {"sbORP": 0})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.tub_spa_chlorine_level").state == "0"
    assert hass.states.get("sensor.tub_spa_ph_level") is None
    assert hass.states.get("sensor.tub_orp_status") is None

    client._handle_topic("live", {"sbORP": 647, "sbpH": 726, "sbORPind": 0})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.tub_spa_chlorine_level").state == "647"
    assert hass.states.get("sensor.tub_spa_ph_level").state == "7.26"
    assert hass.states.get("sensor.tub_orp_status").state == "low"
    assert hass.states.get("sensor.tub_ph_status") is None


async def test_configured_spaboy_before_first_reading(hass, enable_custom_integrations):
    await _setup_spa(hass, {"cfgSB": True}, {})
    assert hass.states.get("sensor.tub_spa_ph_level").state == "unknown"
    assert hass.states.get("sensor.tub_spa_chlorine_level").state == "unknown"
    assert hass.states.get("select.tub_cl_range") is not None
    assert hass.states.get("button.tub_spaboy_boost") is not None


SB_CONNECTED = "binary_sensor.tub_spaboy_connected"
SB_PRODUCTION = "binary_sensor.tub_spaboy_chlorine_production"
SB_STATE = "sensor.tub_spaboy_generation_state"
SB_LIFE = "sensor.tub_spaboy_electrode_life"


@pytest.mark.parametrize("settings", [
    {}, {"cfgSB": False}, {"cfgSB": False, "SBConnected": False},
    {"cfgSB": True, "SBConnected": False},
])
async def test_no_electrode_entity_without_module(hass, enable_custom_integrations, settings):
    """A wear field alone, including a placeholder, cannot establish presence."""
    client = await _setup_spa(hass, settings, {"sbWear": 0})
    assert hass.states.get(SB_LIFE) is None
    for value in (101, 100, 84, None):
        client._handle_topic("live", {"sbWear": value})
        await hass.async_block_till_done()
        assert hass.states.get(SB_LIFE) is None


async def test_electrode_life_late_configuration(hass, enable_custom_integrations):
    client = await _setup_spa(hass, {}, {"sbWear": 79})
    assert hass.states.get(SB_LIFE) is None
    client._handle_topic("sett", {"cfgSB": True})
    await hass.async_block_till_done()
    assert hass.states.get(SB_LIFE).state == "79"
    client._handle_topic("sett", {"cfgSB": False})
    assert hass.states.get(SB_LIFE).state == "unavailable"


async def test_electrode_life_reports_remaining_percentage(hass, enable_custom_integrations):
    client = await _setup_spa(
        hass, {"cfgSB": True, "SBConnected": True},
        {"sbWear": 84, "sbWearE1": 100, "sbWearE2": 101, "sbWear_TEST": 12},
    )
    assert er.async_get(hass).async_get(SB_LIFE).entity_category is None
    life = hass.states.get(SB_LIFE)
    assert life.state == "84"
    assert life.attributes["unit_of_measurement"] == "%"
    assert life.attributes["state_class"] == "measurement"
    assert life.attributes["measuring"] is False

    client._handle_topic("live", {"sbProducing": True})
    assert hass.states.get(SB_LIFE).state == "84"
    client._handle_topic("live", {"sbWear": 101})
    assert hass.states.get(SB_LIFE).state == "unknown"
    assert hass.states.get(SB_LIFE).attributes["measuring"] is True
    client._handle_topic("live", {"sbWear": 0})
    assert hass.states.get(SB_LIFE).state == "0"
    assert hass.states.get(SB_LIFE).attributes["measuring"] is False
    client._handle_topic("live", {"sbWear": None})
    assert hass.states.get(SB_LIFE).state == "unknown"


async def test_electrode_life_waits_for_support(hass, enable_custom_integrations):
    client = await _setup_spa(hass, {"cfgSB": True}, {"sbWearE1": 90, "sbWear_TEST": 85})
    assert hass.states.get(SB_LIFE) is None
    client._handle_topic("live", {"sbWear": 101})
    await hass.async_block_till_done()
    assert hass.states.get(SB_LIFE).state == "unknown"
    assert hass.states.get(SB_LIFE).attributes["measuring"] is True
    client._handle_topic("live", {"sbWear": 100})
    assert hass.states.get(SB_LIFE).state == "100"


async def test_electrode_life_without_config_flag_and_reconnect(hass, enable_custom_integrations):
    client = await _setup_spa(hass, {"cfgSB": False}, {"SBConnected": True, "sbWear": 0})
    assert hass.states.get(SB_LIFE).state == "0"
    client._handle_topic("sett", {"SBConnected": False})
    assert hass.states.get(SB_LIFE).state == "unavailable"
    client._handle_topic("live", {"SBConnected": True})
    assert hass.states.get(SB_LIFE).state == "unknown"
    client._handle_topic("live", {"sbWear": 90})
    assert hass.states.get(SB_LIFE).state == "90"
    client._on_update({**client._state, "connected": False})
    assert hass.states.get(SB_LIFE).state == "unavailable"


async def test_spaboy_generation_and_connection(hass, enable_custom_integrations):
    """A live YOC 3.2.14 example, followed by changes in production and boost."""
    client = await _setup_spa(
        hass,
        {"cfgSB": True, "SBConnected": True, "SBFWVer": "1.0.36"},
        {"SBConnected": True, "sbProducing": False, "sbSM": 3, "sbBoost": False,
         "sbStat": "1100", "sbI1": 0, "sbI2": 6, "sbVout": 4},
    )
    client._handle_topic("error", {"ERR11": False})
    connection = hass.states.get(SB_CONNECTED)
    assert connection.state == "on"
    assert connection.attributes["firmware"] == "1.0.36"
    assert connection.attributes["status_code"] == "1100"
    assert connection.attributes["communication_error"] is False
    assert connection.attributes["disconnects_since_setup"] == 0
    assert hass.states.get(SB_STATE).state == "auto_wait"
    assert hass.states.get(SB_STATE).attributes["state_code"] == 3
    production = hass.states.get(SB_PRODUCTION)
    assert production.state == "off"
    assert production.attributes["electrode_voltage_mv"] == 4
    assert production.attributes["electrode_1_current_ma"] == 0
    assert production.attributes["electrode_2_current_ma"] == 6
    client._handle_topic("live", {"sbBoost": True, "sbSM": 13})
    assert hass.states.get(SB_PRODUCTION).attributes["boost_active"] is True
    assert hass.states.get(SB_PRODUCTION).state == "off"
    assert hass.states.get(SB_STATE).state == "boost_response"
    client._handle_topic("live", {"sbProducing": 1, "sbSM": 14})
    assert hass.states.get(SB_PRODUCTION).state == "on"
    assert hass.states.get(SB_STATE).state == "boosted"
    client._handle_topic("live", {"sbSM": 99})
    assert hass.states.get(SB_STATE).state == "unknown"
    assert hass.states.get(SB_STATE).attributes["state_code"] == 99
    assert hass.states.get(SB_PRODUCTION).state == "on"


async def test_spaboy_link_changes_and_offline_spa(hass, enable_custom_integrations):
    client = await _setup_spa(
        hass, {"cfgSB": True}, {"SBConnected": True, "sbSM": 6, "sbProducing": True}
    )
    client._handle_topic("sett", {"SBConnected": False})
    client._handle_topic("live", {"SBConnected": False})
    client._handle_topic("error", {"ERR11": True})
    link = hass.states.get(SB_CONNECTED)
    assert link.state == "off"
    assert link.attributes["disconnects_since_setup"] == 1
    assert link.attributes["communication_error"] is True
    assert link.attributes["last_disconnect"]
    assert link.attributes["last_reconnect"] is None
    assert hass.states.get(SB_PRODUCTION).state == hass.states.get(SB_STATE).state == "unavailable"
    client._handle_topic("live", {"SBConnected": True})
    assert hass.states.get(SB_CONNECTED).attributes["last_reconnect"]
    assert hass.states.get(SB_PRODUCTION).state == hass.states.get(SB_STATE).state == "unknown"
    client._handle_topic("live", {"sbSM": 6, "sbProducing": True})
    assert hass.states.get(SB_PRODUCTION).state == "on"
    assert hass.states.get(SB_STATE).state == "auto_generate"

    # A failure between HA and the tub isn't a Spa Boy disconnect.
    client._on_update({**client._state, "connected": False})
    for entity_id in (SB_CONNECTED, SB_PRODUCTION, SB_STATE):
        assert hass.states.get(entity_id).state == "unavailable"
    client._handle_topic("live", {"SBConnected": True})
    assert hass.states.get(SB_CONNECTED).attributes["disconnects_since_setup"] == 1


async def test_spaboy_missing_data_and_late_discovery(hass, enable_custom_integrations):
    client = await _setup_spa(hass, {"cfgSB": False}, {})
    for entity_id in (SB_CONNECTED, SB_PRODUCTION, SB_STATE):
        assert hass.states.get(entity_id) is None
    client._handle_topic("sett", {"SBConnected": True})
    client._handle_topic("live", {"sbProducing": False, "sbSM": 0})
    await hass.async_block_till_done()
    assert hass.states.get(SB_CONNECTED).state == "on"
    assert hass.states.get(SB_PRODUCTION).state == "off"
    assert hass.states.get(SB_STATE).state == "idle"
    client._handle_topic("live", {"sbProducing": None, "sbSM": None})
    assert hass.states.get(SB_PRODUCTION).state == "unknown"
    assert hass.states.get(SB_STATE).state == "unknown"
