"""Home Assistant discovery of Spa Boy water chemistry sensors."""
from unittest.mock import patch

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
