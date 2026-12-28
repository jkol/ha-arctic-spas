"""Tests for the ArcticSpaWebSocketClient dispatch and command logic."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Callable
from unittest.mock import AsyncMock, MagicMock, call

import aiohttp
import pytest

from custom_components.arctic_spas import native_protocol as np_module
from custom_components.arctic_spas import websocket_client as ws_module
from custom_components.arctic_spas.api import (
    ArcticSpaApiError,
    ArcticSpaLocalScreenOnlyError,
)
from custom_components.arctic_spas.const import PUMP1_STATES, PUMP_STATES
from custom_components.arctic_spas.websocket_client import (
    ArcticSpaWebSocketClient,
    _normalise_mac,
)


@pytest.fixture
def client() -> ArcticSpaWebSocketClient:
    return ArcticSpaWebSocketClient("192.168.1.100")


@pytest.fixture
def client_with_mac() -> ArcticSpaWebSocketClient:
    return ArcticSpaWebSocketClient("192.168.1.100", mac="AA-BB-CC-DD-EE-FF")


# ── MAC normalisation ────────────────────────────────────────────────────────


def test_normalise_mac_dashes():
    assert _normalise_mac("AA-BB-CC-DD-EE-FF") == "aa:bb:cc:dd:ee:ff"


def test_normalise_mac_colons():
    assert _normalise_mac("aa:bb:cc:dd:ee:ff") == "aa:bb:cc:dd:ee:ff"


def test_normalise_mac_uppercase_colons():
    assert _normalise_mac("AA:BB:CC:DD:EE:FF") == "aa:bb:cc:dd:ee:ff"


def test_client_stores_normalised_mac(client_with_mac):
    assert client_with_mac._mac == "aa:bb:cc:dd:ee:ff"


def test_client_no_mac(client):
    assert client._mac is None


# ── commands_available ───────────────────────────────────────────────────────


def test_commands_available_false_when_no_ws(client):
    assert client.commands_available is False


def test_commands_available_false_when_ws_closed(client):
    mock_ws = MagicMock()
    mock_ws.closed = True
    client._ws = mock_ws
    assert client.commands_available is False


def test_commands_available_true_when_ws_open(client):
    mock_ws = MagicMock()
    mock_ws.closed = False
    client._ws = mock_ws
    assert client.commands_available is True


# ── _send_command ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_send_command_raises_when_no_ws(client):
    with pytest.raises(ArcticSpaApiError, match="not connected"):
        await client._send_command({"test": 1})


@pytest.mark.asyncio
async def test_send_command_raises_when_ws_closed(client):
    mock_ws = MagicMock()
    mock_ws.closed = True
    client._ws = mock_ws
    with pytest.raises(ArcticSpaApiError, match="not connected"):
        await client._send_command({"test": 1})


@pytest.mark.asyncio
async def test_send_command_calls_send_json(client):
    mock_ws = MagicMock()
    mock_ws.closed = False
    mock_ws.send_json = AsyncMock()
    client._ws = mock_ws

    await client._send_command({"setTSP": 100})
    mock_ws.send_json.assert_awaited_once_with({"setTSP": 100})


# ── Command methods ──────────────────────────────────────────────────────────


@pytest.fixture
def connected_client(client) -> ArcticSpaWebSocketClient:
    mock_ws = MagicMock()
    mock_ws.closed = False
    mock_ws.send_json = AsyncMock()
    client._ws = mock_ws
    return client


@pytest.mark.asyncio
async def test_set_temperature(connected_client):
    await connected_client.set_temperature(98)
    connected_client._ws.send_json.assert_awaited_with({"setTSP": 98})


@pytest.mark.asyncio
async def test_set_lights(connected_client):
    await connected_client.set_lights(True)
    connected_client._ws.send_json.assert_awaited_with({"Linext": 1})


@pytest.mark.asyncio
async def test_set_pump(connected_client):
    await connected_client.set_pump("2", "high")
    connected_client._ws.send_json.assert_awaited_with({"P2next": 1})


@pytest.mark.asyncio
async def test_set_blower1(connected_client):
    await connected_client.set_blower("1", True)
    connected_client._ws.send_json.assert_awaited_with({"Bl1next": 1})


@pytest.mark.asyncio
async def test_set_blower2(connected_client):
    await connected_client.set_blower("2", True)
    connected_client._ws.send_json.assert_awaited_with({"BL2next": 1})


@pytest.mark.asyncio
async def test_activate_boost(connected_client):
    await connected_client.activate_boost()
    connected_client._ws.send_json.assert_awaited_with({"FLTRboost": 1})


@pytest.mark.asyncio
async def test_set_filter_state(connected_client):
    await connected_client.set_filter(state="on")
    connected_client._ws.send_json.assert_any_await({"FLTRboost": 1})


@pytest.mark.asyncio
async def test_set_filter_schedule(connected_client):
    await connected_client.set_filter(frequency=4, duration=2)
    connected_client._ws.send_json.assert_awaited_with({"setFF": 4, "setFD": 2})


@pytest.mark.asyncio
async def test_set_sds(connected_client):
    await connected_client.set_sds(True)
    connected_client._ws.send_json.assert_awaited_with({"SDSnext": 1})


@pytest.mark.asyncio
async def test_set_fogger(connected_client):
    await connected_client.set_fogger(True)
    connected_client._ws.send_json.assert_awaited_with({"Fgnext": 1})


@pytest.mark.asyncio
async def test_activate_spaboy_boost(connected_client):
    await connected_client.activate_spaboy_boost()
    connected_client._ws.send_json.assert_awaited_with({"SBboost": 1})


@pytest.mark.asyncio
async def test_set_spaboy_orp(connected_client):
    await connected_client.set_spaboy_orp(645, 655)
    connected_client._ws.send_json.assert_awaited_with({"SBORPhi": 655, "SBORPlo": 645})


@pytest.mark.asyncio
async def test_ez_mode_needs_configuration(connected_client):
    with pytest.raises(ArcticSpaApiError, match="pump configuration"):
        await connected_client.set_easymode(True)
    connected_client._ws.send_json.assert_not_awaited()


# ── _dispatch / _handle_topic ────────────────────────────────────────────────


def test_dispatch_live_topic(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    client._dispatch({
        "action": "publish",
        "topic": "live",
        "data": {"STemp": 100, "TSP": 98, "P1": 1, "Li": 1, "Current": 20},
    })

    assert client._state["temperatureF"] == 100
    assert client._state["setpointF"] == 98
    assert client._state["pump1"] == "low"
    assert client._state["lights"] is True
    assert client._state["connected"] is True
    assert len(updates) == 1


def test_dispatch_live_topic_pump_low_native_value(client):
    """YOC 3.x reports pump Low as 15 on the live topic (jkol/ha-arctic-spas#4)."""
    client._dispatch({
        "action": "publish",
        "topic": "live",
        "data": {"P1": 15},
    })

    assert client._state["pump1"] == "low"


def test_dispatch_sett_topic(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    client._dispatch({
        "action": "publish",
        "topic": "sett",
        "data": {"TSP": 97, "FF": 4, "FD": 2, "cfgSB": True},
    })

    assert client._state["setpointF"] == 97
    assert client._state["filtration_frequency"] == 4
    assert client._settings["cfgSB"] is True
    assert client._config_ready.is_set()
    assert len(updates) == 1


def test_dispatch_const_topic_stores_config(client):
    client._dispatch({
        "action": "publish",
        "topic": "const",
        "data": {"maxTemp": 104, "minTemp": 80},
    })

    assert client._config["maxTemp"] == 104


def test_dispatch_const_does_not_trigger_update(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    client._dispatch({
        "action": "publish",
        "topic": "const",
        "data": {"maxTemp": 104},
    })

    assert len(updates) == 0


def test_dispatch_error_topic(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    client._dispatch({
        "action": "publish",
        "topic": "error",
        "data": {"ERR0": True, "ERR7": True},
    })

    assert "ER 00: No Flow" in client._state["errors"]
    assert "ER 07: Freeze Protect" in client._state["errors"]
    assert len(updates) == 1


def test_dispatch_wrapped_diagnostic(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    inner = json.dumps({"action": "publish", "topic": "live", "data": {"STemp": 99}})
    client._dispatch({"type": "text", "message": inner})

    assert client._state["temperatureF"] == 99
    assert len(updates) == 1


def test_dispatch_rtc_message_ignored(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    client._dispatch({"RTC": "2026-05-27T12:00:00"})
    assert len(updates) == 0


def test_dispatch_unknown_message_ignored(client):
    updates = []
    client._on_update = lambda d: updates.append(d)

    client._dispatch({"unknown": "data"})
    assert len(updates) == 0


def test_dispatch_live_sets_first_live_event(client):
    assert not client._first_live_received.is_set()
    client._dispatch({
        "action": "publish",
        "topic": "live",
        "data": {"STemp": 100},
    })
    assert client._first_live_received.is_set()


def test_dispatch_sett_sets_config_ready_event(client):
    assert not client._config_ready.is_set()
    client._dispatch({
        "action": "publish",
        "topic": "sett",
        "data": {"TSP": 97},
    })
    assert client._config_ready.is_set()


def test_dispatch_accumulates_state(client):
    client._dispatch({
        "action": "publish",
        "topic": "live",
        "data": {"STemp": 100, "P1": 0},
    })
    client._dispatch({
        "action": "publish",
        "topic": "sett",
        "data": {"FF": 4},
    })

    assert client._state["temperatureF"] == 100
    assert client._state["filtration_frequency"] == 4


# ── get_status / get_settings / get_config return copies ─────────────────────


@pytest.mark.asyncio
async def test_get_status_returns_copy(client):
    client._state = {"temperatureF": 100}
    status = await client.get_status()
    status["temperatureF"] = 999
    assert client._state["temperatureF"] == 100


def test_get_settings_returns_copy(client):
    client._settings = {"cfgSB": True}
    settings = client.get_settings()
    settings["cfgSB"] = False
    assert client._settings["cfgSB"] is True


def test_get_config_returns_copy(client):
    client._config = {"maxTemp": 104}
    config = client.get_config()
    config["maxTemp"] = 0
    assert client._config["maxTemp"] == 104


# ── Periodic state query fakes (jkol/ha-arctic-spas#3) ───────────────────────

_QUERY = {"query": 0}
_LIVE_REPLY = json.dumps({
    "action": "publish",
    "topic": "live",
    "data": {"STemp": 100, "TSP": 98, "P1": 0},
})


def _make_fake_ws(reply_with_live: bool = False) -> MagicMock:
    """Fake aiohttp WebSocket that records sends.

    receive() blocks until a message is queued: by close() (a CLOSED frame,
    so the reader loop ends like it would on a real socket) or, when
    reply_with_live is set, by each send_json() (a "live" publish, the spa's
    answer to {"query": 0}). Otherwise the spa is silent.
    """
    ws = MagicMock()
    ws.closed = False
    inbox: asyncio.Queue = asyncio.Queue()

    async def _send_json(*_args, **_kwargs) -> None:
        if reply_with_live:
            inbox.put_nowait(MagicMock(type=aiohttp.WSMsgType.TEXT, data=_LIVE_REPLY))

    async def _receive(*_args, **_kwargs) -> MagicMock:
        return await inbox.get()

    async def _close(*_args, **_kwargs) -> bool:
        ws.closed = True
        inbox.put_nowait(MagicMock(type=aiohttp.WSMsgType.CLOSED))
        return True

    ws.send_json = AsyncMock(side_effect=_send_json)
    ws.receive = AsyncMock(side_effect=_receive)
    ws.close = AsyncMock(side_effect=_close)
    return ws


class _FakeTransport:
    """Stands in for aiohttp.ClientSession; one fake socket per ws_connect()."""

    def __init__(self) -> None:
        self.sockets: list[MagicMock] = []
        self.make_ws: Callable[[], MagicMock] = _make_fake_ws

    def session_factory(self, *_args, **_kwargs) -> MagicMock:
        session = MagicMock()
        session.closed = False

        async def _ws_connect(*_a, **_kw) -> MagicMock:
            ws = self.make_ws()
            self.sockets.append(ws)
            return ws

        async def _close() -> None:
            session.closed = True

        session.ws_connect = AsyncMock(side_effect=_ws_connect)
        session.close = AsyncMock(side_effect=_close)
        return session


@pytest.fixture
def fake_transport(monkeypatch) -> _FakeTransport:
    transport = _FakeTransport()
    monkeypatch.setattr(ws_module.aiohttp, "ClientSession", transport.session_factory)
    return transport


@pytest.fixture
async def ws_client(fake_transport):
    """Client wired to the fake transport; always fully stopped at teardown."""
    client = ArcticSpaWebSocketClient("192.168.1.100")
    yield client
    await client.stop()
    # verify_cleanup's lingering-task check does not inspect this test loop in
    # this setup, so check it here: nothing the test started may outlive it.
    lingering = asyncio.all_tasks() - {asyncio.current_task()}
    assert not lingering, f"lingering tasks after stop(): {lingering!r}"


async def _wait_until(predicate: Callable[[], bool], timeout: float = 2.0) -> None:
    """Poll until predicate() is true; generous deadline so slow CI can't lose a race."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not predicate():
        if loop.time() > deadline:
            pytest.fail(f"condition not met within {timeout}s")
        await asyncio.sleep(0.005)


def _live_tasks(method: str) -> list[asyncio.Task]:
    """Pending tasks running ArcticSpaWebSocketClient.<method>."""
    qualname = f"ArcticSpaWebSocketClient.{method}"
    return [
        task for task in asyncio.all_tasks()
        if not task.done() and getattr(task.get_coro(), "__qualname__", "") == qualname
    ]


# ── _query_loop lifecycle ────────────────────────────────────────────────────


def test_query_task_none_on_fresh_client(client):
    assert client._query_task is None


@pytest.mark.asyncio
async def test_connect_starts_query_task(ws_client, fake_transport):
    ws_client._running = True
    await ws_client._connect()

    assert ws_client._query_task is not None
    assert not ws_client._query_task.done()
    assert len(fake_transport.sockets) == 1
    assert fake_transport.sockets[0].send_json.await_args_list == [call(_QUERY)]


@pytest.mark.asyncio
async def test_query_task_resends_query_each_interval(ws_client, fake_transport, monkeypatch):
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.01)
    ws_client._running = True
    await ws_client._connect()
    ws = fake_transport.sockets[0]

    # initial query + at least two periodic ones
    await _wait_until(lambda: ws.send_json.await_count >= 3)

    assert all(c == call(_QUERY) for c in ws.send_json.await_args_list)
    assert not ws_client._query_task.done()


@pytest.mark.asyncio
async def test_close_cancels_query_task(ws_client, fake_transport, monkeypatch):
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.01)
    ws_client._running = True
    await ws_client._connect()
    ws = fake_transport.sockets[0]
    await _wait_until(lambda: ws.send_json.await_count >= 2)
    task = ws_client._query_task

    await ws_client._close()

    assert task.cancelled()
    assert ws_client._query_task is None
    assert ws.closed is True
    sent = ws.send_json.await_count
    await asyncio.sleep(0.05)  # several intervals; a cancelled task cannot send
    assert ws.send_json.await_count == sent


@pytest.mark.asyncio
async def test_stop_after_start_leaves_nothing_running(ws_client, fake_transport, monkeypatch):
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.01)
    await ws_client.start(lambda _data: None)
    ws = fake_transport.sockets[0]
    await _wait_until(lambda: ws.send_json.await_count >= 2)
    task = ws_client._query_task

    await ws_client.stop()

    assert task.done()
    assert ws_client._query_task is None
    assert ws_client._reader_task.done()
    assert ws_client._supervisor_task.done()
    for method in ("_query_loop", "_reader_loop", "_supervisor_loop"):
        assert _live_tasks(method) == []


@pytest.mark.asyncio
async def test_reconnect_replaces_query_task(ws_client, fake_transport, monkeypatch):
    """_close() then _connect(), as the supervisor does, leaves exactly one query loop."""
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.01)
    ws_client._running = True
    await ws_client._connect()
    old_ws = fake_transport.sockets[0]
    old_task = ws_client._query_task
    old_reader = ws_client._reader_task
    await _wait_until(lambda: old_ws.send_json.await_count >= 2)

    await ws_client._close()
    await asyncio.wait({old_reader}, timeout=2)  # the supervisor waits for this too
    assert old_reader.done()
    old_sent = old_ws.send_json.await_count
    await ws_client._connect()

    new_ws = fake_transport.sockets[1]
    new_task = ws_client._query_task
    assert new_task is not old_task
    assert old_task.cancelled()
    assert not new_task.done()
    await _wait_until(lambda: new_ws.send_json.await_count >= 2)
    assert old_ws.send_json.await_count == old_sent
    assert _live_tasks("_query_loop") == [new_task]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        aiohttp.ClientConnectionError("closing"),
        # builtin, not an aiohttp.ClientError: raised by aiohttp < 3.10.6
        ConnectionResetError("Cannot write to closing transport"),
        RuntimeError("boom"),
    ],
    ids=["client-error", "connection-reset", "runtime-error"],
)
async def test_query_task_returns_quietly_on_send_failure(
    ws_client, fake_transport, monkeypatch, caplog, error
):
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.01)
    caplog.set_level(logging.DEBUG, logger=ws_module.__name__)

    def _make_failing_ws() -> MagicMock:
        ws = _make_fake_ws()
        ws.send_json.side_effect = [None, error]  # initial query ok, periodic one fails
        return ws

    fake_transport.make_ws = _make_failing_ws
    ws_client._running = True
    await ws_client._connect()
    ws = fake_transport.sockets[0]
    task = ws_client._query_task

    await asyncio.wait({task}, timeout=2)

    assert task.done()
    assert not task.cancelled()
    assert task.exception() is None
    await asyncio.sleep(0.05)  # several intervals: no retry
    assert ws.send_json.await_count == 2
    assert any(
        r.levelno == logging.DEBUG and "periodic state query failed" in r.getMessage()
        for r in caplog.records
    )
    assert not [
        r for r in caplog.records
        if r.name == ws_module.__name__ and r.levelno >= logging.WARNING
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("gone", ["closed", "none"])
async def test_query_task_returns_when_socket_gone(ws_client, fake_transport, monkeypatch, gone):
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.01)
    ws_client._running = True
    await ws_client._connect()
    ws = fake_transport.sockets[0]
    task = ws_client._query_task
    await _wait_until(lambda: ws.receive.await_count >= 1)  # reader parked in receive()
    if gone == "closed":
        ws.closed = True
    else:
        ws_client._ws = None

    await asyncio.wait({task}, timeout=2)

    assert task.done()
    assert not task.cancelled()
    assert task.exception() is None
    assert ws.send_json.await_args_list == [call(_QUERY)]


@pytest.mark.asyncio
async def test_close_without_connect_is_safe(client):
    await client._close()
    assert client._query_task is None


@pytest.mark.asyncio
async def test_close_propagates_cancellation_of_caller(ws_client):
    """Cancelling whoever is inside _close() must not be swallowed.

    If stop() cancels the supervisor while it waits in _close() for the query
    task, the supervisor has to end, not carry on into its reconnect sleep.
    """
    cancel_seen = asyncio.Event()
    release = asyncio.Event()

    async def _slow_to_cancel() -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancel_seen.set()
            await release.wait()  # takes extra loop iterations to finish
            raise

    query_task = asyncio.create_task(_slow_to_cancel())
    await asyncio.sleep(0)
    ws_client._query_task = query_task

    # release.set() sits in `finally` so a failed check cannot leave the helper
    # parked on release.wait(): event-loop teardown would then hang, not fail.
    try:
        closer = asyncio.create_task(ws_client._close())
        await asyncio.wait_for(cancel_seen.wait(), timeout=2)
        assert not closer.done()  # parked in _close(), waiting for the query task

        closer.cancel()
        await asyncio.wait({closer}, timeout=2)
        assert closer.cancelled()
    finally:
        release.set()
    await asyncio.wait({query_task}, timeout=2)
    assert query_task.cancelled()


# ── Receive watchdog vs. idle spa (jkol/ha-arctic-spas#3) ────────────────────


def _watchdog_fired(caplog) -> bool:
    return any("no message received" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_idle_spa_is_not_disconnected_by_receive_timeout(
    ws_client, fake_transport, monkeypatch, caplog
):
    """Regression for #3: a spa that only answers queries keeps the link up."""
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 0.02)
    monkeypatch.setattr(ws_module, "_RECEIVE_TIMEOUT", 0.5)
    fake_transport.make_ws = lambda: _make_fake_ws(reply_with_live=True)
    updates: list[dict] = []

    await ws_client.start(updates.append)
    ws = fake_transport.sockets[0]

    # Each interval sleeps at least 0.02 s, so 40 periodic queries take >= 0.8 s:
    # well past the 0.5 s watchdog. Stop early if the watchdog fires instead.
    periodic = 40
    await _wait_until(
        lambda: ws.send_json.await_count > periodic or _watchdog_fired(caplog),
        timeout=10,
    )

    assert not _watchdog_fired(caplog)
    assert not ws_client._reader_task.done()
    assert len(fake_transport.sockets) == 1  # never reconnected
    assert ws_client._state["connected"] is True
    assert len(updates) > 1  # periodic replies were dispatched, not just the first
    assert all(u["connected"] is True for u in updates)


@pytest.mark.asyncio
async def test_silent_spa_still_trips_receive_timeout(
    ws_client, fake_transport, monkeypatch, caplog
):
    """The receive watchdog remains the fallback for a link that really is dead."""
    monkeypatch.setattr(ws_module, "_WS_QUERY_INTERVAL", 3600.0)
    monkeypatch.setattr(ws_module, "_RECEIVE_TIMEOUT", 0.05)
    ws_client._running = True
    await ws_client._connect()
    reader = ws_client._reader_task

    await asyncio.wait({reader}, timeout=2)

    assert reader.done()
    assert not reader.cancelled()
    assert reader.exception() is None
    assert any(
        r.levelno == logging.WARNING and "no message received" in r.getMessage()
        for r in caplog.records
    )
    assert fake_transport.sockets[0].send_json.await_args_list == [call(_QUERY)]


# ── "local screen only" rejection (YOC 3.2.14+) ──────────────────────────────


def _close_msg(reason: str | None = None) -> MagicMock:
    msg = MagicMock()
    msg.type = aiohttp.WSMsgType.CLOSE
    msg.extra = reason
    return msg


def test_note_close_detects_screen_only_by_code(client, caplog):
    caplog.set_level(logging.WARNING, logger=ws_module.__name__)
    client._ws = MagicMock()
    client._ws.close_code = 1008

    client._note_close(_close_msg())

    assert client._screen_only.is_set()
    warnings = [r for r in caplog.records if "rejected the connection" in r.getMessage()]
    assert len(warnings) == 1


def test_note_close_detects_screen_only_by_reason(client):
    client._ws = MagicMock()
    client._ws.close_code = 1000  # not the 1008 code, but the reason is explicit
    client._note_close(_close_msg("Local Screen Only"))
    assert client._screen_only.is_set()


def test_note_close_logs_only_once(client, caplog):
    caplog.set_level(logging.WARNING, logger=ws_module.__name__)
    client._ws = MagicMock()
    client._ws.close_code = 1008

    client._note_close(_close_msg())
    client._note_close(_close_msg())  # a later retry must not re-log

    warnings = [r for r in caplog.records if "rejected the connection" in r.getMessage()]
    assert len(warnings) == 1
    assert client._screen_only.is_set()


def test_note_close_ignored_after_data_received(client):
    """A 1008 close after telemetry flowed is an ordinary disconnect, not a rejection."""
    client._first_live_received.set()
    client._ws = MagicMock()
    client._ws.close_code = 1008
    client._note_close(_close_msg("local screen only"))
    assert not client._screen_only.is_set()


def test_note_close_normal_close_is_not_screen_only(client):
    client._ws = MagicMock()
    client._ws.close_code = 1000
    client._note_close(MagicMock(type=aiohttp.WSMsgType.CLOSED, extra=None))
    assert not client._screen_only.is_set()


@pytest.mark.asyncio
async def test_wait_for_config_raises_on_screen_only(client):
    client._screen_only.set()
    with pytest.raises(ArcticSpaLocalScreenOnlyError):
        await client.wait_for_config(timeout=0.1)


@pytest.mark.asyncio
async def test_wait_for_config_returns_true_when_config_ready(client):
    client._config_ready.set()
    assert await client.wait_for_config(timeout=0.1) is True


@pytest.mark.asyncio
async def test_wait_for_config_returns_false_on_timeout(client):
    assert await client.wait_for_config(timeout=0.02) is False
    assert not client._screen_only.is_set()


# ── Pump speed stepping (set_pump reaches the requested speed) ───────────────
#
# Pump 1 is 3-speed and its controller cycles off -> low -> high -> off; a
# single {"P1next": 1} pulse advances it one position. set_pump must keep
# pulsing until the live state reaches the requested speed (jkol#?), without
# overshooting. These drive the shared stepper via the native mixin's
# _send_command, using a fake that advances the live speed as each pulse lands.


@pytest.fixture
def fast_pump_steps(monkeypatch):
    """Shrink the step timeout/poll so a non-confirming pulse fails fast."""
    monkeypatch.setattr(np_module, "_PUMP_STEP_TIMEOUT", 0.05)
    monkeypatch.setattr(np_module, "_PUMP_POLL_INTERVAL", 0.005)


def _wire_pump_stepper(client, pump, ring, *, advance=True):
    """Replace _send_command with a fake recording pulses.

    When ``advance`` is set (the spa is healthy), each pulse steps the live
    speed one position along ``ring`` so the stepper's _await_change sees it.
    """
    key = f"pump{pump}"
    pulses: list[dict] = []

    async def _send(payload):
        pulses.append(payload)
        if advance:
            cur = client._state.get(key)
            if cur in ring:
                client._state[key] = ring[(ring.index(cur) + 1) % len(ring)]

    client._send_command = _send
    return pulses


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start, target, expected_pulses",
    [
        ("off", "high", 2),   # off -> low -> high
        ("low", "off", 2),    # low -> high -> off
        ("high", "off", 1),
        ("off", "low", 1),
        ("low", "high", 1),
    ],
)
async def test_set_pump1_steps_to_target(
    client, fast_pump_steps, start, target, expected_pulses
):
    client._state["pump1"] = start
    pulses = _wire_pump_stepper(client, "1", PUMP1_STATES)

    await client.set_pump("1", target)

    assert pulses == [{"P1next": 1}] * expected_pulses
    assert client._state["pump1"] == target


@pytest.mark.asyncio
async def test_set_pump1_already_at_target_sends_nothing(client, fast_pump_steps):
    client._state["pump1"] = "high"
    pulses = _wire_pump_stepper(client, "1", PUMP1_STATES)

    await client.set_pump("1", "high")

    assert pulses == []
    assert client._state["pump1"] == "high"


@pytest.mark.asyncio
async def test_set_pump1_unknown_current_sends_single_pulse(client, fast_pump_steps):
    # No pump1 in state yet — legacy best-effort single pulse.
    pulses = _wire_pump_stepper(client, "1", PUMP1_STATES)

    await client.set_pump("1", "high")

    assert pulses == [{"P1next": 1}]


@pytest.mark.asyncio
async def test_set_pump1_stops_when_pulse_never_confirms(
    client, fast_pump_steps, caplog
):
    # Spa never reflects the pulse: one pulse, a warning, and no runaway.
    client._state["pump1"] = "off"
    pulses = _wire_pump_stepper(client, "1", PUMP1_STATES, advance=False)

    with caplog.at_level(logging.WARNING, logger=np_module.__name__):
        await client.set_pump("1", "high")

    assert pulses == [{"P1next": 1}]
    assert client._state["pump1"] == "off"
    assert any("did not advance" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "start, expected_pulses",
    [("off", 1), ("high", 0)],
)
async def test_set_pump2_two_speed_toggle(
    client, fast_pump_steps, start, expected_pulses
):
    client._state["pump2"] = start
    pulses = _wire_pump_stepper(client, "2", PUMP_STATES)

    await client.set_pump("2", "high")

    assert pulses == [{"P2next": 1}] * expected_pulses
    assert client._state["pump2"] == "high"
