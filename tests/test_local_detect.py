"""Tests for async_detect_local_transport (WebSocket vs. local MQTT)."""
from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import aiohttp
import pytest

from custom_components.arctic_spas import local_detect
from custom_components.arctic_spas.const import LocalTransport
from custom_components.arctic_spas.local_detect import async_detect_local_transport


class FakeWS:
    def __init__(
        self,
        msg_type=None,
        *,
        extra=None,
        close_code=None,
        receive_exc: Exception | None = None,
    ) -> None:
        self._msg_type = msg_type
        self._extra = extra
        self.close_code = close_code
        self._receive_exc = receive_exc
        self.closed = False

    async def send_json(self, _data) -> None:
        pass

    async def receive(self):
        if self._receive_exc is not None:
            raise self._receive_exc
        msg = MagicMock()
        msg.type = self._msg_type
        msg.extra = self._extra
        return msg

    async def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, ws: FakeWS | None = None, connect_exc: Exception | None = None) -> None:
        self._ws = ws
        self._connect_exc = connect_exc
        self.closed = False

    async def ws_connect(self, _url, origin=None):
        if self._connect_exc is not None:
            raise self._connect_exc
        return self._ws

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def tcp_open(monkeypatch):
    """Control the result of the 1883 reachability probe."""

    def _set(is_open: bool) -> None:
        async def _fake(_host, _port, _timeout) -> bool:
            return is_open

        monkeypatch.setattr(local_detect, "_tcp_port_open", _fake)

    return _set


# ── WebSocket path ────────────────────────────────────────────────────────────


async def test_ws_text_frame_detects_ws():
    ws = FakeWS(aiohttp.WSMsgType.TEXT)
    result = await async_detect_local_transport("h", session=FakeSession(ws))
    assert result == LocalTransport.WS
    assert ws.closed is True  # detector always closes the probe socket


# ── MQTT path (the YOC 3.2.14 "local screen only" rejection) ──────────────────


async def test_ws_close_1008_detects_mqtt():
    ws = FakeWS(aiohttp.WSMsgType.CLOSE, extra="local screen only", close_code=1008)
    result = await async_detect_local_transport("h", session=FakeSession(ws))
    assert result == LocalTransport.MQTT


async def test_ws_close_reason_screen_only_detects_mqtt():
    # Reason says screen-only even though the code isn't 1008.
    ws = FakeWS(aiohttp.WSMsgType.CLOSE, extra="Local Screen Only", close_code=1000)
    result = await async_detect_local_transport("h", session=FakeSession(ws))
    assert result == LocalTransport.MQTT


async def test_ws_closes_without_data_but_broker_up_detects_mqtt(tcp_open):
    tcp_open(True)
    ws = FakeWS(aiohttp.WSMsgType.CLOSED, close_code=1006)
    result = await async_detect_local_transport("h", session=FakeSession(ws))
    assert result == LocalTransport.MQTT


async def test_ws_receive_times_out_but_broker_up_detects_mqtt(tcp_open):
    tcp_open(True)
    ws = FakeWS(receive_exc=asyncio.TimeoutError())
    result = await async_detect_local_transport("h", session=FakeSession(ws))
    assert result == LocalTransport.MQTT


async def test_ws_unreachable_but_broker_up_detects_mqtt(tcp_open):
    tcp_open(True)
    session = FakeSession(connect_exc=OSError("connection refused"))
    result = await async_detect_local_transport("h", session=session)
    assert result == LocalTransport.MQTT


# ── Ambiguous / nothing reachable ─────────────────────────────────────────────


async def test_ws_closes_without_data_and_no_broker_defaults_ws(tcp_open):
    tcp_open(False)
    ws = FakeWS(aiohttp.WSMsgType.CLOSED, close_code=1006)
    result = await async_detect_local_transport("h", session=FakeSession(ws))
    assert result == LocalTransport.WS


async def test_nothing_reachable_returns_none(tcp_open):
    tcp_open(False)
    session = FakeSession(connect_exc=OSError("connection refused"))
    result = await async_detect_local_transport("h", session=session)
    assert result is None
