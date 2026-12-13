"""Setup-layer tests for Direct-mode transport auto-detection and fallback.

These call async_setup_entry directly (with the network clients and the
detector faked) so the detect / persist / runtime-fallback logic in
custom_components.arctic_spas.__init__ is exercised without real I/O.
"""
from __future__ import annotations

from typing import Any, Callable
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.arctic_spas.api import ArcticSpaLocalScreenOnlyError
from custom_components.arctic_spas.const import (
    CONF_LOCAL_HOST,
    CONF_LOCAL_TRANSPORT,
    CONF_MODE,
    DOMAIN,
    ConnectionMode,
    LocalTransport,
)

MOCK_HOST = "192.168.1.100"

PATCH_DETECT = "custom_components.arctic_spas.local_detect.async_detect_local_transport"
PATCH_WS = "custom_components.arctic_spas.websocket_client.ArcticSpaWebSocketClient"
PATCH_MQTT = "custom_components.arctic_spas.local_mqtt_client.ArcticSpaLocalMqttClient"


class FakeClient:
    """Fake transport client: records lifecycle, optionally fails bring-up."""

    def __init__(
        self,
        *args: Any,
        wait_exc: Exception | None = None,
        **kwargs: Any,
    ) -> None:
        self.args = args
        self.kwargs = kwargs
        self._wait_exc = wait_exc
        self.started = False
        self.stopped = False
        self.on_update: Callable[[dict], None] | None = None

    async def start(self, on_update: Callable[[dict], None]) -> None:
        self.on_update = on_update
        self.started = True

    async def get_status(self) -> dict:
        return {}

    async def wait_for_config(self, timeout: float = 5.0) -> bool:
        if self._wait_exc is not None:
            raise self._wait_exc
        return True

    def get_settings(self) -> dict:
        return {}

    async def stop(self) -> None:
        self.stopped = True


def _factory(created: list[FakeClient], **fixed: Any) -> Callable[..., FakeClient]:
    def _make(*args: Any, **kwargs: Any) -> FakeClient:
        client = FakeClient(*args, **{**kwargs, **fixed})
        created.append(client)
        return client

    return _make


async def _run_setup(hass, entry) -> bool:
    """Set up the entry through the config-entries manager, stubbing platforms."""
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock()
    ):
        result = await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return result


@pytest.fixture
def direct_entry(hass, enable_custom_integrations) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={CONF_MODE: ConnectionMode.DIRECT, CONF_LOCAL_HOST: MOCK_HOST},
    )
    entry.add_to_hass(hass)
    return entry


# ── Auto-detect on first setup ────────────────────────────────────────────────


async def test_setup_detects_and_persists_mqtt(hass, direct_entry):
    """The user's broken WS entry (no transport stored) heals to MQTT on restart."""
    mqtt_created: list[FakeClient] = []
    with (
        patch(PATCH_DETECT, new_callable=AsyncMock, return_value=LocalTransport.MQTT) as detect,
        patch(PATCH_MQTT, side_effect=_factory(mqtt_created)),
        patch(PATCH_WS, side_effect=AssertionError("WS client must not be built")),
    ):
        assert await _run_setup(hass, direct_entry) is True

    detect.assert_awaited_once()
    assert direct_entry.data[CONF_LOCAL_TRANSPORT] == LocalTransport.MQTT
    assert len(mqtt_created) == 1 and mqtt_created[0].started is True


async def test_setup_detects_and_persists_ws(hass, direct_entry):
    ws_created: list[FakeClient] = []
    with (
        patch(PATCH_DETECT, new_callable=AsyncMock, return_value=LocalTransport.WS) as detect,
        patch(PATCH_WS, side_effect=_factory(ws_created)),
        patch(PATCH_MQTT, side_effect=AssertionError("MQTT client must not be built")),
    ):
        assert await _run_setup(hass, direct_entry) is True

    detect.assert_awaited_once()
    assert direct_entry.data[CONF_LOCAL_TRANSPORT] == LocalTransport.WS
    assert len(ws_created) == 1 and ws_created[0].started is True


async def test_setup_detector_none_raises_not_ready(hass, direct_entry):
    with (
        patch(PATCH_DETECT, new_callable=AsyncMock, return_value=None),
        patch(PATCH_WS, side_effect=AssertionError("no client should be built")),
        patch(PATCH_MQTT, side_effect=AssertionError("no client should be built")),
    ):
        assert await _run_setup(hass, direct_entry) is False

    assert direct_entry.state is ConfigEntryState.SETUP_RETRY
    assert CONF_LOCAL_TRANSPORT not in direct_entry.data


# ── Runtime fallback: persisted "ws" that is now rejected ─────────────────────


async def test_setup_ws_screen_only_falls_back_to_mqtt(hass, enable_custom_integrations):
    """A persisted ws entry whose WS now returns 1008 switches itself to MQTT."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_MODE: ConnectionMode.DIRECT,
            CONF_LOCAL_HOST: MOCK_HOST,
            CONF_LOCAL_TRANSPORT: LocalTransport.WS,
        },
    )
    entry.add_to_hass(hass)

    ws_created: list[FakeClient] = []
    mqtt_created: list[FakeClient] = []
    with (
        patch(PATCH_DETECT, new_callable=AsyncMock) as detect,
        patch(
            PATCH_WS,
            side_effect=_factory(
                ws_created,
                wait_exc=ArcticSpaLocalScreenOnlyError("local screen only"),
            ),
        ),
        patch(PATCH_MQTT, side_effect=_factory(mqtt_created)),
    ):
        assert await _run_setup(hass, entry) is True

    # Transport was already stored, so the detector is never consulted.
    detect.assert_not_awaited()
    # The WS client was built, started, then stopped when it was rejected.
    assert len(ws_created) == 1
    assert ws_created[0].started is True
    assert ws_created[0].stopped is True
    # It fell back to the MQTT client, which stayed up, and persisted the switch.
    assert len(mqtt_created) == 1
    assert mqtt_created[0].started is True
    assert entry.data[CONF_LOCAL_TRANSPORT] == LocalTransport.MQTT
    stored = hass.data[DOMAIN][f"{entry.entry_id}_client"]
    assert stored is mqtt_created[0]


async def test_setup_persisted_mqtt_screen_only_not_retried(hass, enable_custom_integrations):
    """If a persisted mqtt entry somehow raises screen-only, we don't loop back to WS."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=3,
        data={
            CONF_MODE: ConnectionMode.DIRECT,
            CONF_LOCAL_HOST: MOCK_HOST,
            CONF_LOCAL_TRANSPORT: LocalTransport.MQTT,
        },
    )
    entry.add_to_hass(hass)

    mqtt_created: list[FakeClient] = []
    with (
        patch(PATCH_DETECT, new_callable=AsyncMock),
        patch(PATCH_WS, side_effect=AssertionError("WS client must not be built")),
        patch(
            PATCH_MQTT,
            side_effect=_factory(
                mqtt_created,
                wait_exc=ArcticSpaLocalScreenOnlyError("unexpected"),
            ),
        ),
    ):
        assert await _run_setup(hass, entry) is False

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert len(mqtt_created) == 1 and mqtt_created[0].stopped is True
