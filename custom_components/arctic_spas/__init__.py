"""Arctic Spa Home Assistant integration."""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ArcticSpaApiError, ArcticSpaLocalScreenOnlyError
from .cloud_client import ArcticSpaCloudClient
from .const import (
    CONF_CLOUD_DEALERSHIP_ID,
    CONF_CLOUD_EMAIL,
    CONF_CLOUD_PASSWORD,
    CONF_CLOUD_SPA_ID,
    CONF_LOCAL_HOST,
    CONF_LOCAL_MAC,
    CONF_LOCAL_TRANSPORT,
    CONF_MODE,
    ConnectionMode,
    LocalTransport,
    DOMAIN,
)
from .coordinator import ArcticSpaCoordinator
from .economy import EconomyControl
from .spa_data import resolve_native_capabilities

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.BUTTON,
    Platform.NUMBER,
]


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Reject old config entries — v3 requires re-adding the integration."""
    _LOGGER.error(
        "Arctic Spa config entry %s uses an outdated format (version %s). "
        "Please delete and re-add the integration.",
        entry.entry_id,
        entry.version,
    )
    return False


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Arctic Spa from a config entry."""
    mode = entry.data.get(CONF_MODE)

    if mode == ConnectionMode.DIRECT:
        host = entry.data[CONF_LOCAL_HOST]
        mac = entry.data.get(CONF_LOCAL_MAC)
        transport = entry.data.get(CONF_LOCAL_TRANSPORT)

        def _on_host_changed(new_host: str) -> None:
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_LOCAL_HOST: new_host},
            )
            _LOGGER.info("Persisted new spa IP %s to config entry", new_host)

        def _persist_transport(value: str) -> None:
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_LOCAL_TRANSPORT: value},
            )

        # Auto-detect the transport the first time (e.g. an entry added before
        # the firmware moved the local path from the WebSocket to MQTT).
        if transport is None:
            from .local_detect import async_detect_local_transport  # noqa: PLC0415

            detected = await async_detect_local_transport(
                host, session=async_get_clientsession(hass)
            )
            if detected is None:
                raise ConfigEntryNotReady(
                    f"No local transport reachable at {host}"
                )
            transport = detected
            _persist_transport(transport)
            _LOGGER.info("Detected local transport '%s' for %s", transport, host)

        def _build_direct_client(transport_value: str) -> Any:
            if transport_value == LocalTransport.MQTT:
                from .local_mqtt_client import ArcticSpaLocalMqttClient  # noqa: PLC0415

                return ArcticSpaLocalMqttClient(host, on_host_changed=_on_host_changed)
            from .websocket_client import ArcticSpaWebSocketClient  # noqa: PLC0415

            return ArcticSpaWebSocketClient(
                host, mac=mac, on_host_changed=_on_host_changed,
            )

        async def _bring_up(client: Any) -> ArcticSpaCoordinator:
            coord = ArcticSpaCoordinator(hass, client, push_mode=True)
            await client.start(
                lambda data: coord.async_set_updated_data(data)
            )
            await coord.async_config_entry_first_refresh()
            await client.wait_for_config(timeout=5.0)
            return coord

        client = _build_direct_client(transport)
        try:
            coordinator = await _bring_up(client)
        except ArcticSpaLocalScreenOnlyError as err:
            # The WebSocket path is blocked on this firmware (YOC 3.2.14+).
            # Heal a persisted "ws" entry by switching it to local MQTT.
            await client.stop()
            if transport != LocalTransport.WS:
                raise ConfigEntryNotReady(str(err)) from err
            _LOGGER.warning(
                "Spa %s rejected the WebSocket (local screen only) — "
                "switching to the local MQTT transport",
                host,
            )
            transport = LocalTransport.MQTT
            _persist_transport(transport)
            client = _build_direct_client(transport)
            try:
                coordinator = await _bring_up(client)
            except (ArcticSpaApiError, OSError, asyncio.TimeoutError) as err2:
                await client.stop()
                raise ConfigEntryNotReady(str(err2)) from err2
        except (ArcticSpaApiError, OSError, asyncio.TimeoutError) as err:
            await client.stop()
            raise ConfigEntryNotReady(str(err)) from err

        coordinator.capabilities = resolve_native_capabilities(
            client.get_settings(),
        )
        coordinator.economy = EconomyControl(coordinator, client, entry)
        entry.async_on_unload(coordinator.economy.async_stop)
        await coordinator.economy.async_start()
        _LOGGER.debug(
            "Direct capabilities resolved (transport %s, LPC %s, YOC %s)",
            transport,
            coordinator.capabilities.firmware_lpc,
            coordinator.capabilities.firmware_yocto,
        )

    elif mode == ConnectionMode.CLOUD:
        client = ArcticSpaCloudClient(
            email=entry.data[CONF_CLOUD_EMAIL],
            password=entry.data[CONF_CLOUD_PASSWORD],
            spa_id=entry.data[CONF_CLOUD_SPA_ID],
            dealership_id=entry.data[CONF_CLOUD_DEALERSHIP_ID],
        )
        coordinator = ArcticSpaCoordinator(hass, client, push_mode=True)

        def _on_cloud_update(data: dict[str, Any]) -> None:
            coordinator.async_set_updated_data(data)

        try:
            await client.start(_on_cloud_update)
            await coordinator.async_config_entry_first_refresh()
            await client.wait_for_config(timeout=10.0)
        except (ArcticSpaApiError, OSError, asyncio.TimeoutError) as err:
            await client.stop()
            raise ConfigEntryNotReady(str(err)) from err

        coordinator.capabilities = resolve_native_capabilities(
            client.get_settings(), is_cloud=True,
        )
        _LOGGER.debug(
            "Cloud capabilities resolved (LPC %s, YOC %s)",
            coordinator.capabilities.firmware_lpc,
            coordinator.capabilities.firmware_yocto,
        )

    else:
        _LOGGER.error(
            "Unsupported connection mode '%s' — please delete and re-add the integration",
            mode,
        )
        return False

    domain_data = hass.data.setdefault(DOMAIN, {})
    domain_data[entry.entry_id] = coordinator
    domain_data[f"{entry.entry_id}_client"] = client

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        domain_data = hass.data.get(DOMAIN, {})
        domain_data.pop(entry.entry_id, None)
        client = domain_data.pop(f"{entry.entry_id}_client", None)
        if client is not None and hasattr(client, "stop"):
            try:
                await client.stop()
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Error stopping client: %s", err)
        if not domain_data:
            hass.data.pop(DOMAIN, None)
    return unload_ok
