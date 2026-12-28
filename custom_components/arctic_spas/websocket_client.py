"""Arctic Spa local WebSocket client (port 8765).

Connects to the Customer Portal WebSocket server running on the spa's Yocto
Linux board. Available on firmware YOC 3.x+ (replaces the port 12121 protobuf
protocol from YOC 1.x).

Protocol:
  - Endpoint: ws://<host>:8765
  - On connect, send {"query": 0} to trigger a full state dump
  - Server pushes JSON messages: {"action": "publish", "topic": "<t>", "data": {...}}
  - Topics: live, sett, const, error, status, update-status, diagnostic
  - Commands are sent as plain JSON: {"P1next": 1}, {"setTSP": 97}, etc.
  - The "live" topic is published mainly when values change; the client
    re-sends {"query": 0} every _WS_QUERY_INTERVAL to refresh state and keep
    the receive watchdog fed
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable

import aiohttp

from .api import (
    ArcticSpaApiError,
    ArcticSpaClientBase,
    ArcticSpaLocalScreenOnlyError,
)
from .native_protocol import NativeProtocolMixin
from .spa_data import mark_disconnected

_LOGGER = logging.getLogger(__name__)

_WS_PORT = 8765
_RECONNECT_DELAYS = (5, 10, 30, 60, 120)
_MAC_RECOVERY_THRESHOLD = 3
_WS_HEARTBEAT = 30.0   # WebSocket ping interval (catches dead TCP connections)
_RECEIVE_TIMEOUT = 90.0  # No message for this long → force reconnect (pings don't count)
_WS_QUERY_INTERVAL = 60.0  # Re-request a full state dump this often; keeps the receive watchdog fed
_WS_CLOSE_LOCAL_SCREEN_ONLY = 1008  # Close code the YOC 3.2.14+ firmware uses to reject non-touchscreen clients


_MAC_RE = re.compile(r"([0-9a-fA-F]{2}[:\-]){5}[0-9a-fA-F]{2}")


def _normalise_mac(mac: str) -> str:
    """Normalise a MAC address to lowercase colon-separated form."""
    return mac.replace("-", ":").lower()


async def async_resolve_mac(host: str) -> str | None:
    """Look up the MAC address for a given IP from the OS ARP/neighbor table."""
    # Linux (HAOS): read /proc/net/arp directly — no subprocess needed
    proc_arp = Path("/proc/net/arp")
    if proc_arp.exists():
        try:
            text = await asyncio.get_running_loop().run_in_executor(
                None, proc_arp.read_text
            )
            for line in text.splitlines()[1:]:  # skip header
                parts = line.split()
                if len(parts) >= 4 and parts[0] == host and parts[3] != "00:00:00:00:00:00":
                    return _normalise_mac(parts[3])
        except OSError:
            pass

    # Fallback: parse `arp -a` output (Windows, macOS, other Linux)
    try:
        proc = await asyncio.create_subprocess_exec(
            "arp", "-a", host,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        text = stdout.decode(errors="replace")
        match = _MAC_RE.search(text)
        if match:
            return _normalise_mac(match.group())
    except (OSError, asyncio.TimeoutError):
        pass

    return None


async def async_resolve_ip_for_mac(mac: str) -> str | None:
    """Scan the OS ARP/neighbor table for an IP matching the given MAC."""
    target = _normalise_mac(mac)

    proc_arp = Path("/proc/net/arp")
    if proc_arp.exists():
        try:
            text = await asyncio.get_running_loop().run_in_executor(
                None, proc_arp.read_text
            )
            for line in text.splitlines()[1:]:
                parts = line.split()
                if len(parts) >= 4 and _normalise_mac(parts[3]) == target:
                    return parts[0]
        except OSError:
            pass

    try:
        proc = await asyncio.create_subprocess_exec(
            "arp", "-a",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        for line in stdout.decode(errors="replace").splitlines():
            mac_match = _MAC_RE.search(line)
            if mac_match and _normalise_mac(mac_match.group()) == target:
                # Extract IP — formats: "? (1.2.3.4) at aa:bb:..." or "1.2.3.4  aa-bb-..."
                ip_match = re.search(r"(\d{1,3}(?:\.\d{1,3}){3})", line)
                if ip_match:
                    return ip_match.group(1)
    except (OSError, asyncio.TimeoutError):
        pass

    return None




class ArcticSpaWebSocketClient(NativeProtocolMixin, ArcticSpaClientBase):
    """Local WebSocket client for Arctic Spa (port 8765, firmware YOC 3.x+).

    Maintains a persistent aiohttp WebSocket connection and calls on_update
    whenever new spa data arrives. Commands are sent as JSON on the same
    WebSocket connection. Native-envelope parsing and the command payloads are
    shared with the local MQTT transport via :class:`NativeProtocolMixin`.
    """

    def __init__(
        self,
        host: str,
        mac: str | None = None,
        on_host_changed: Callable[[str], None] | None = None,
    ) -> None:
        self._init_native_state()
        self._host = host
        self._mac = _normalise_mac(mac) if mac else None
        self._on_host_changed = on_host_changed
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._session: aiohttp.ClientSession | None = None
        self._reader_task: asyncio.Task | None = None
        self._supervisor_task: asyncio.Task | None = None
        self._query_task: asyncio.Task | None = None
        self._running = False
        self._reconnect_attempt: int = 0

        # Set by the reader loop if the spa rejects us with a 1008
        # "local screen only" close (YOC 3.2.14+ restricts port 8765 to the
        # on-board touchscreen). wait_for_config() surfaces it so setup can
        # fall back to the local MQTT transport.
        self._screen_only = asyncio.Event()

    # ── Public properties ────────────────────────────────────────────────────

    @property
    def commands_available(self) -> bool:
        return self._ws is not None and not self._ws.closed

    # ── ArcticSpaClientBase interface ────────────────────────────────────────

    async def _send_command(self, payload: dict[str, Any]) -> None:
        if self._ws is None or self._ws.closed:
            raise ArcticSpaApiError("WebSocket not connected — cannot send command")
        await self._ws.send_json(payload)

    # ── Lifecycle ────────────────────────────────────────────────────────────

    async def start(self, on_update: Callable[[dict[str, Any]], None]) -> None:
        self._on_update = on_update
        self._running = True
        await self._connect()
        self._supervisor_task = asyncio.create_task(self._supervisor_loop())

    async def wait_for_config(self, timeout: float = 5.0) -> bool:
        """Wait for the first ``sett`` payload, or raise on a screen-only close.

        On YOC 3.2.14+ the spa accepts the WebSocket upgrade then immediately
        closes it with code 1008 "local screen only", so ``sett`` never
        arrives. Detecting that here lets setup fall back to the MQTT transport
        instead of waiting out the whole timeout.
        """
        config_wait = asyncio.ensure_future(self._config_ready.wait())
        screen_wait = asyncio.ensure_future(self._screen_only.wait())
        try:
            await asyncio.wait(
                {config_wait, screen_wait},
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for task in (config_wait, screen_wait):
                if not task.done():
                    task.cancel()
            # Drain the cancellations so neither helper is left pending.
            await asyncio.gather(config_wait, screen_wait, return_exceptions=True)

        if self._screen_only.is_set():
            raise ArcticSpaLocalScreenOnlyError(
                "Spa closed the WebSocket with code "
                f"{_WS_CLOSE_LOCAL_SCREEN_ONLY} (local screen only)"
            )
        if self._config_ready.is_set():
            return True
        _LOGGER.warning(
            "WebSocket: settings not received within %.0fs — capabilities may use defaults",
            timeout,
        )
        return False

    async def stop(self) -> None:
        self._running = False
        if self._supervisor_task:
            self._supervisor_task.cancel()
            try:
                await self._supervisor_task
            except asyncio.CancelledError:
                pass
        if self._reader_task and not self._reader_task.done():
            self._reader_task.cancel()
            try:
                await self._reader_task
            except asyncio.CancelledError:
                pass
        await self._close()

    async def _connect(self) -> None:
        self._session = aiohttp.ClientSession()
        try:
            self._ws = await asyncio.wait_for(
                self._session.ws_connect(
                    f"ws://{self._host}:{_WS_PORT}",
                    origin=f"http://{self._host}",
                    heartbeat=_WS_HEARTBEAT,
                ),
                timeout=10.0,
            )
        except Exception as err:
            await self._close()
            raise ArcticSpaApiError(
                f"Cannot connect to spa WebSocket at {self._host}:{_WS_PORT}: {err}"
            ) from err

        # Send initial query to trigger full state dump
        await self._ws.send_json({"query": 0})
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._query_task = asyncio.create_task(self._query_loop())
        _LOGGER.debug("WebSocket: connected to %s:%d", self._host, _WS_PORT)

    async def _close(self) -> None:
        if self._query_task and not self._query_task.done():
            self._query_task.cancel()
            # asyncio.wait() rather than `try: await task / except CancelledError`:
            # it never raises the query task's CancelledError, yet still lets a
            # cancellation aimed at the caller (e.g. stop() cancelling the
            # supervisor mid-close) propagate instead of being swallowed.
            await asyncio.wait({self._query_task})
        self._query_task = None
        if self._ws and not self._ws.closed:
            await self._ws.close()
        self._ws = None
        if self._session and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _supervisor_loop(self) -> None:
        while self._running:
            if self._reader_task:
                try:
                    await asyncio.shield(self._reader_task)
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
            if not self._running:
                break

            # Mark disconnected
            mark_disconnected(self._state)
            if self._on_update:
                self._on_update(self._state.copy())

            delay_idx = min(self._reconnect_attempt, len(_RECONNECT_DELAYS) - 1)
            delay = _RECONNECT_DELAYS[delay_idx]
            self._reconnect_attempt += 1
            _LOGGER.warning(
                "WebSocket: connection lost — reconnecting in %ds (attempt %d)",
                delay, self._reconnect_attempt,
            )
            await self._close()
            await asyncio.sleep(delay)

            if not self._running:
                break

            try:
                await self._connect()
                self._reconnect_attempt = 0
                _LOGGER.info("WebSocket: reconnected to %s:%d", self._host, _WS_PORT)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("WebSocket: reconnect failed: %s", err)

                if (
                    self._mac
                    and self._reconnect_attempt >= _MAC_RECOVERY_THRESHOLD
                    and self._reconnect_attempt % _MAC_RECOVERY_THRESHOLD == 0
                ):
                    await self._try_mac_recovery()

    async def _try_mac_recovery(self) -> None:
        """Attempt to find the spa's new IP via its MAC address in the ARP table."""
        _LOGGER.info(
            "WebSocket: attempting MAC-based IP recovery for %s", self._mac,
        )
        new_ip = await async_resolve_ip_for_mac(self._mac)
        if not new_ip or new_ip == self._host:
            _LOGGER.debug(
                "WebSocket: MAC recovery found no new IP (got %s, current %s)",
                new_ip, self._host,
            )
            return

        _LOGGER.info(
            "WebSocket: MAC %s resolved to new IP %s (was %s) — switching",
            self._mac, new_ip, self._host,
        )
        old_host = self._host
        self._host = new_ip
        try:
            await self._connect()
            self._reconnect_attempt = 0
            _LOGGER.info("WebSocket: reconnected to %s:%d after IP change", self._host, _WS_PORT)
            if self._on_host_changed:
                self._on_host_changed(new_ip)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning(
                "WebSocket: new IP %s also failed (%s) — reverting to %s",
                new_ip, err, old_host,
            )
            self._host = old_host

    async def _query_loop(self) -> None:
        """Periodically request a fresh state dump from the spa.

        The spa publishes "live" mainly when values change, and WebSocket
        ping/pong frames never surface from receive(), so an idle but healthy
        connection would otherwise trip _RECEIVE_TIMEOUT (jkol/ha-arctic-spas#3).
        """
        while self._running:
            await asyncio.sleep(_WS_QUERY_INTERVAL)
            ws = self._ws
            if ws is None or ws.closed:
                return
            try:
                await ws.send_json({"query": 0})
            except (aiohttp.ClientError, ConnectionError, RuntimeError) as err:
                # Transport is closing; the reader loop / supervisor handle the
                # reconnect and already log it at WARNING. ConnectionError covers
                # the builtin ConnectionResetError older aiohttp raises here.
                _LOGGER.debug("WebSocket: periodic state query failed: %s", err)
                return
            _LOGGER.debug("WebSocket: periodic state query sent")

    async def _reader_loop(self) -> None:
        assert self._ws is not None
        while not self._ws.closed:
            try:
                msg = await asyncio.wait_for(self._ws.receive(), timeout=_RECEIVE_TIMEOUT)
            except asyncio.TimeoutError:
                _LOGGER.warning(
                    "WebSocket: no message received for %.0fs — forcing reconnect",
                    _RECEIVE_TIMEOUT,
                )
                return
            except asyncio.CancelledError:
                raise

            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except (ValueError, TypeError):
                    continue
                self._dispatch(data)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.ERROR,
            ):
                self._note_close(msg)
                break

    def _note_close(self, msg: aiohttp.WSMessage) -> None:
        """Detect the YOC 3.2.14+ "local screen only" rejection on close.

        The spa accepts the upgrade then closes with code 1008 and reason
        "local screen only" for every client that is not its own touchscreen.
        We only treat it as a rejection when no telemetry has arrived yet (an
        immediate close), and log the reason once rather than on every retry.
        """
        close_code = self._ws.close_code if self._ws is not None else None
        reason = msg.extra if msg.type == aiohttp.WSMsgType.CLOSE else None

        is_screen_only = close_code == _WS_CLOSE_LOCAL_SCREEN_ONLY or (
            isinstance(reason, str) and "local screen only" in reason.lower()
        )
        if is_screen_only and not self._first_live_received.is_set():
            if not self._screen_only.is_set():
                _LOGGER.warning(
                    "WebSocket: spa rejected the connection (close code %s, reason %r) — "
                    "firmware restricts port %d to the on-board touchscreen; falling back "
                    "to the local MQTT broker",
                    close_code, reason, _WS_PORT,
                )
            self._screen_only.set()


