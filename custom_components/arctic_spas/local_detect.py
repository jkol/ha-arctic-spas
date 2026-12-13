"""Auto-detect which local transport an Arctic Spa's firmware exposes.

Firmware YOC 3.x through 3.2.13 serves the Customer Portal WebSocket on port
8765. YOC 3.2.14+ restricts that WebSocket to the on-board touchscreen — it
accepts the HTTP upgrade (101) then immediately closes with code 1008, reason
"local screen only" — and serves a plaintext MQTT broker on port 1883 instead.

``async_detect_local_transport`` probes port 8765 and classifies the result:
  - a data frame in response to ``{"query": 0}``  -> WebSocket ("ws")
  - a 1008 / "local screen only" close, or a close with no data while the MQTT
    broker answers on 1883                          -> local MQTT ("mqtt")
  - the WebSocket upgrades but yields nothing, and 1883 is closed -> "ws"
    (genuinely ambiguous; let the runtime try the WebSocket)
  - neither port reachable                          -> None
"""
from __future__ import annotations

import asyncio
import logging

import aiohttp

from .const import LocalTransport

_LOGGER = logging.getLogger(__name__)

_WS_PORT = 8765
_MQTT_PORT = 1883
_WS_CLOSE_LOCAL_SCREEN_ONLY = 1008  # Close code YOC 3.2.14+ uses to reject non-touchscreen clients
_DETECT_TIMEOUT = 8.0
_TCP_PROBE_TIMEOUT = 3.0
_QUERY = {"query": 0}


async def _tcp_port_open(host: str, port: int, timeout: float) -> bool:
    """Return True if a TCP connection to host:port can be opened."""
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
    except Exception as err:  # noqa: BLE001 — any failure means "not reachable"
        _LOGGER.debug("Transport detect: TCP probe %s:%d failed: %s", host, port, err)
        return False
    writer.close()
    try:
        await asyncio.wait_for(writer.wait_closed(), timeout=timeout)
    except Exception:  # noqa: BLE001
        pass
    return True


def _is_screen_only(close_code: int | None, reason: str | None) -> bool:
    return close_code == _WS_CLOSE_LOCAL_SCREEN_ONLY or (
        isinstance(reason, str) and "local screen only" in reason.lower()
    )


async def async_detect_local_transport(
    host: str,
    *,
    session: aiohttp.ClientSession | None = None,
    timeout: float = _DETECT_TIMEOUT,
) -> str | None:
    """Detect the local transport for ``host``.

    Returns ``LocalTransport.WS`` ("ws") or ``LocalTransport.MQTT`` ("mqtt"),
    or ``None`` when no local transport is reachable.
    """
    own_session = session is None
    if session is None:
        session = aiohttp.ClientSession()
    try:
        try:
            ws = await asyncio.wait_for(
                session.ws_connect(
                    f"ws://{host}:{_WS_PORT}",
                    origin=f"http://{host}",
                ),
                timeout=timeout,
            )
        except (OSError, asyncio.TimeoutError, aiohttp.ClientError) as err:
            # The WebSocket won't even upgrade — probe the MQTT broker instead.
            _LOGGER.debug(
                "Transport detect: WS connect to %s:%d failed: %s", host, _WS_PORT, err
            )
            if await _tcp_port_open(host, _MQTT_PORT, _TCP_PROBE_TIMEOUT):
                _LOGGER.debug("Transport detect: %s:%d answered — MQTT", host, _MQTT_PORT)
                return LocalTransport.MQTT
            return None

        close_code: int | None = None
        reason: str | None = None
        try:
            await ws.send_json(_QUERY)
            msg = await asyncio.wait_for(ws.receive(), timeout=timeout)
            if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                _LOGGER.debug("Transport detect: WS returned data — WebSocket")
                return LocalTransport.WS
            close_code = ws.close_code
            reason = msg.extra if msg.type == aiohttp.WSMsgType.CLOSE else None
        except (OSError, asyncio.TimeoutError, aiohttp.ClientError) as err:
            _LOGGER.debug("Transport detect: WS query failed: %s", err)
            close_code = ws.close_code
        finally:
            await ws.close()

        if _is_screen_only(close_code, reason):
            _LOGGER.debug(
                "Transport detect: screen-only close (code %s) — MQTT", close_code
            )
            return LocalTransport.MQTT

        # Upgraded but gave us no usable data. If the MQTT broker answers, this
        # is almost certainly the 3.2.14+ case; otherwise it's ambiguous.
        if await _tcp_port_open(host, _MQTT_PORT, _TCP_PROBE_TIMEOUT):
            _LOGGER.debug("Transport detect: no WS data but %s:%d answered — MQTT",
                          host, _MQTT_PORT)
            return LocalTransport.MQTT
        _LOGGER.debug("Transport detect: ambiguous — defaulting to WebSocket")
        return LocalTransport.WS
    finally:
        if own_session:
            await session.close()
