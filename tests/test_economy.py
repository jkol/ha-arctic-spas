"""Direct economy controls, with HA services and simulated native replies."""
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import aiomqtt
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from custom_components.arctic_spas import native_protocol
from custom_components.arctic_spas.const import (
    CONF_LOCAL_HOST, CONF_LOCAL_TRANSPORT, CONF_MODE, DOMAIN, ConnectionMode, LocalTransport,
)
from custom_components.arctic_spas.local_mqtt_client import ArcticSpaLocalMqttClient
from custom_components.arctic_spas.websocket_client import ArcticSpaWebSocketClient

OVERRIDE = "select.tub_disable_economy"
PEAK = "switch.tub_peak_heating"
MID = "switch.tub_mid_peak_heating"
PERMISSIONS = {
    "PeakHeater": PEAK,
    "MidPeakHeater": MID,
    "PeakFilter": "switch.tub_peak_filtration",
    "MidPeakFilter": "switch.tub_mid_peak_filtration",
    "PeakOzone": "switch.tub_peak_ozone",
    "MidPeakOzone": "switch.tub_mid_peak_ozone",
}


class Spa:
    """Record every write, including any unintended schedule changes."""

    def __init__(self, hass):
        self.hass = hass
        self.settings = {
            "PeakHeater": 0, "MidPeakHeater": 0, "TSP": 102, "PeakOzone": 1,
            "MidPeakFilter": 1, "Mode2": 3, "EndMode2": 44, "Mon": True,
        }
        self.writes = []
        self.offline = False
        self.ignore = False

    async def select(self, option):
        await self.hass.services.async_call(
            "select", "select_option", {"entity_id": OVERRIDE, "option": option}, blocking=True
        )
        await self.hass.async_block_till_done()

    async def permission(self, key, allowed):
        await self.hass.services.async_call(
            "switch", "turn_on" if allowed else "turn_off",
            {"entity_id": PERMISSIONS[key]}, blocking=True,
        )
        await self.hass.async_block_till_done()

    def publish(self):
        self.client._handle_topic("sett", self.settings)

    async def send(self, payload):
        if self.offline:
            raise aiomqtt.MqttError("offline")
        if payload != {"query": 0}:
            self.writes.append(payload)
            if not self.ignore:
                self.settings.update(payload)
        self.publish()

    async def advance(self, when):
        with patch.object(dt_util, "utcnow", return_value=when):
            async_fire_time_changed(self.hass, when)
            await self.hass.async_block_till_done()


@pytest.fixture
async def spa(hass, enable_custom_integrations, request):
    transport = getattr(request, "param", LocalTransport.MQTT)
    tub = Spa(hass)
    tub.entry = MockConfigEntry(
        domain=DOMAIN, title="Tub", version=3,
        data={CONF_MODE: ConnectionMode.DIRECT, CONF_LOCAL_HOST: "192.168.1.100",
              CONF_LOCAL_TRANSPORT: transport},
    )
    tub.entry.add_to_hass(hass)

    async def start(client, on_update):
        tub.client = client
        client._on_update = on_update
        client._send_command = tub.send
        tub.publish()
        client._handle_topic("live", {"Econ": 1, "STemp": 99})

    cls = ArcticSpaWebSocketClient if transport == LocalTransport.WS else ArcticSpaLocalMqttClient
    with patch.object(cls, "start", start):
        assert await hass.config_entries.async_setup(tub.entry.entry_id)
        await hass.async_block_till_done()
        yield tub
        await hass.config_entries.async_unload(tub.entry.entry_id)


@pytest.mark.parametrize("spa", [LocalTransport.MQTT, LocalTransport.WS], indirect=True)
async def test_disable_economy_and_expire(hass, spa):
    before = spa.settings.copy()
    assert hass.states.get(OVERRIDE).attributes["friendly_name"] == "Tub Disable economy"
    assert hass.states.get(OVERRIDE).state == "Follow schedule"
    await spa.select("2 hours")
    active = hass.states.get(OVERRIDE)
    assert active.state == "2 hours"
    assert hass.states.get(PEAK).state == hass.states.get(MID).state == "unavailable"
    assert hass.states.get("binary_sensor.tub_economy_mode").state == "on"
    assert spa.writes == [{"PeakHeater": 1, "MidPeakHeater": 1}]
    until = datetime.fromisoformat(active.attributes["ends_at"])
    await spa.advance(until - timedelta(minutes=1))
    assert len(spa.writes) == 1
    await spa.advance(until)
    assert spa.writes[-1] == {"PeakHeater": 0, "MidPeakHeater": 0}
    assert spa.settings == before
    assert hass.states.get(OVERRIDE).state == "Follow schedule"
    assert hass.states.get(PEAK).state == hass.states.get(MID).state == "off"


async def test_extend_reload_and_follow_schedule(hass, spa):
    # A change since the last push must be read before taking the snapshot.
    spa.settings["PeakHeater"] = 1
    await spa.select("1 hour")
    await spa.select("4 hours")
    assert spa.writes == [{"MidPeakHeater": 1}]
    ends = hass.states.get(OVERRIDE).attributes["ends_at"]
    await hass.config_entries.async_reload(spa.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(OVERRIDE).state == "4 hours"
    assert hass.states.get(OVERRIDE).attributes["ends_at"] == ends
    await spa.advance(dt_util.utcnow() + timedelta(hours=2))
    assert len(spa.writes) == 1
    spa.settings.update({"Mon": False, "TSP": 99, "PeakHeater": 0})
    await spa.select("Follow schedule")
    assert spa.writes == [{"MidPeakHeater": 1}, {"MidPeakHeater": 0}]
    assert not spa.settings["Mon"] and spa.settings["TSP"] == 99
    await spa.advance(dt_util.utcnow() + timedelta(hours=5))
    assert len(spa.writes) == 2


async def test_expiry_retries_after_failed_restore(hass, spa):
    await spa.select("1 hour")
    until = datetime.fromisoformat(hass.states.get(OVERRIDE).attributes["ends_at"])
    spa.offline = True
    await spa.advance(until)
    assert hass.states.get(OVERRIDE).attributes["restore_pending"] is True
    spa.offline = False
    await spa.advance(until + timedelta(minutes=1))
    assert spa.writes[-1] == {"PeakHeater": 0, "MidPeakHeater": 0}
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_overdue_on_reload(hass, spa, hass_storage):
    await spa.select("1 hour")
    assert await hass.config_entries.async_unload(spa.entry.entry_id)
    key = f"{DOMAIN}.{spa.entry.entry_id}.heat_now"
    hass_storage[key]["data"]["until"] = (dt_util.utcnow() - timedelta(hours=1)).isoformat()
    assert await hass.config_entries.async_setup(spa.entry.entry_id)
    await hass.async_block_till_done()
    assert spa.writes[-1] == {"PeakHeater": 0, "MidPeakHeater": 0}
    assert key not in hass_storage


async def test_switches_are_independent(hass, spa):
    for service, entity in [("turn_on", PEAK), ("turn_on", MID), ("turn_off", PEAK)]:
        await hass.services.async_call("switch", service, {"entity_id": entity}, blocking=True)
    assert spa.writes == [{"PeakHeater": 1}, {"MidPeakHeater": 1}, {"PeakHeater": 0}]
    assert hass.states.get(PEAK).state == "off"
    assert hass.states.get(MID).state == "on"


@pytest.mark.parametrize("spa", [LocalTransport.MQTT, LocalTransport.WS], indirect=True)
async def test_all_economy_permissions_are_independent(hass, spa):
    spa.settings.update({"PeakFilter": 0, "PeakOzone": 0, "MidPeakOzone": 1})
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    spa.publish()
    await hass.async_block_till_done()
    original = spa.settings.copy()
    for key, entity in PERMISSIONS.items():
        initial = original[key]
        assert hass.states.get(entity).state == ("on" if initial else "off")
        spa.writes.clear()
        await spa.permission(key, not initial)
        assert hass.states.get(entity).state == ("off" if initial else "on")
        assert spa.settings == {**original, key: 1 - initial}
        await spa.permission(key, not initial)  # Already set, no second write.
        await spa.permission(key, bool(initial))
        assert spa.writes == [{key: 1 - initial}, {key: initial}]
        assert all(type(write[key]) is int for write in spa.writes)
        assert spa.settings == original


async def test_optional_permissions_appear_individually(hass, spa):
    assert hass.states.get(PERMISSIONS["PeakFilter"]) is None
    assert hass.states.get(PERMISSIONS["MidPeakOzone"]) is None
    assert hass.states.get(PERMISSIONS["PeakOzone"]).state == "on"
    assert hass.states.get(PERMISSIONS["MidPeakFilter"]).state == "on"
    spa.settings.update({"PeakFilter": 0, "MidPeakOzone": "0", "PeakOzone": 0})
    spa.publish()
    await hass.async_block_till_done()
    assert hass.states.get(PERMISSIONS["PeakFilter"]).state == "off"
    assert hass.states.get(PERMISSIONS["MidPeakOzone"]) is None
    assert hass.states.get(PERMISSIONS["PeakOzone"]).state == "off"
    assert spa.writes == []


async def test_disappearing_permission_stops_write(hass, spa):
    # An app edit or partial settings reply can race a switch command.
    spa.settings.pop("PeakOzone")
    with pytest.raises(HomeAssistantError, match="PeakOzone"):
        await spa.permission("PeakOzone", False)
    assert spa.writes == []
    assert hass.states.get(PERMISSIONS["PeakOzone"]).state == "unavailable"
    assert hass.states.get(PERMISSIONS["MidPeakFilter"]).state == "on"
    spa.settings["PeakOzone"] = 0
    spa.publish()
    assert hass.states.get(PERMISSIONS["PeakOzone"]).state == "off"


async def test_permission_switches_respect_override_and_app_edits(hass, spa):
    spa.settings.update({"PeakFilter": 0, "MidPeakOzone": 0})
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    spa.publish()
    await hass.async_block_till_done()
    await spa.select("1 hour")
    assert all(hass.states.get(entity).state == "unavailable" for entity in PERMISSIONS.values())
    control = hass.data[DOMAIN][spa.entry.entry_id].economy
    with pytest.raises(HomeAssistantError, match="Follow schedule"):
        await control.async_set_permission("PeakFilter", True)
    spa.settings.update({"PeakFilter": 1, "MidPeakOzone": 1})  # App changes
    spa.publish()
    await spa.select("Follow schedule")
    assert hass.states.get(PERMISSIONS["PeakFilter"]).state == "on"
    assert hass.states.get(PERMISSIONS["MidPeakOzone"]).state == "on"
    assert all(write.keys() <= set(native_protocol.ECONOMY_DAYS) for write in spa.writes)


async def test_unconfirmed_ozone_write(hass, spa, monkeypatch):
    monkeypatch.setattr(native_protocol, "_SETTINGS_TIMEOUT", 0.05)
    spa.ignore = True
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await spa.permission("PeakOzone", False)
    assert spa.writes == [{"PeakOzone": 0}]
    assert hass.states.get(PERMISSIONS["PeakOzone"]).state == "on"


async def test_missing_or_invalid_permission(hass, spa):
    spa.settings.pop("MidPeakHeater")
    with pytest.raises(HomeAssistantError, match="did not report"):
        await spa.select("1 hour")
    assert spa.writes == []
    spa.settings["MidPeakHeater"] = "0"
    spa.publish()
    assert hass.states.get(OVERRIDE).state == "unavailable"
    spa.settings["MidPeakHeater"] = 0
    spa.publish()
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_unconfirmed_write(hass, spa, monkeypatch):
    monkeypatch.setattr(native_protocol, "_SETTINGS_TIMEOUT", 0.05)
    spa.ignore = True
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await spa.select("1 hour")
    await spa.advance(dt_util.utcnow() + timedelta(seconds=2))
    assert hass.states.get(OVERRIDE).state == "Follow schedule"
    assert spa.writes == [{"PeakHeater": 1, "MidPeakHeater": 1}]


async def test_discover_late_settings(hass, spa):
    spa.settings = {}
    await hass.config_entries.async_reload(spa.entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(OVERRIDE) is None or hass.states.get(OVERRIDE).state == "unavailable"
    spa.settings.update({"PeakHeater": 1, "MidPeakHeater": 0})
    spa.publish()
    await hass.async_block_till_done()
    assert hass.states.get(OVERRIDE).state == "Follow schedule"
    assert hass.states.get(MID).state == "off"


async def test_no_fresh_snapshot_no_write(spa, monkeypatch):
    """A stale cached schedule must never be used for an override."""
    monkeypatch.setattr(native_protocol, "_SETTINGS_TIMEOUT", 0.05)
    monkeypatch.setattr(spa, "publish", lambda: None)
    with pytest.raises(HomeAssistantError, match="Timed out reading"):
        await spa.select("1 hour")
    assert not spa.writes


async def test_lost_reply_after_write_rolls_back(hass, spa):
    async def lose_reply(payload):
        if payload.get("PeakHeater") == 1:
            spa.settings.update(payload)
            raise aiomqtt.MqttError("lost reply")
        await spa.send(payload)

    spa.client._send_command = lose_reply
    with pytest.raises(HomeAssistantError, match="lost reply"):
        await spa.select("1 hour")
    await spa.advance(dt_util.utcnow() + timedelta(seconds=1))
    assert spa.writes == [{"PeakHeater": 0, "MidPeakHeater": 0}]
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_storage_failure_prevents_override(hass, spa):
    control = hass.data[DOMAIN][spa.entry.entry_id].economy
    with patch.object(control._store, "async_save", return_value=None):
        with pytest.raises(HomeAssistantError, match="Could not save"):
            await spa.select("1 hour")
    assert not spa.writes
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_heating_already_allowed(hass, spa):
    spa.settings.update({"PeakHeater": 1, "MidPeakHeater": 1})
    with pytest.raises(HomeAssistantError, match="already allowed"):
        await spa.select("1 hour")
    assert not spa.writes
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_weekday_override_leaves_equipment_settings_intact(hass, spa):
    """A weekday pause bypasses all three restrictions and leaves other days alone."""
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    spa.settings.update({"PeakFilter": 0, "PeakOzone": 0, "MidPeakOzone": 0})
    before = spa.settings.copy()
    now = dt_util.utcnow() + timedelta(days=1)
    day = native_protocol.ECONOMY_DAYS[dt_util.as_local(now).weekday()]
    # Use local noon so this test never accidentally straddles midnight.
    noon = dt_util.as_utc(dt_util.as_local(now).replace(hour=12))
    with patch.object(dt_util, "utcnow", return_value=noon):
        await spa.select("2 hours")
    assert spa.writes == [{day: False}]
    assert spa.writes[0][day] is False
    assert spa.settings == {**before, day: False}
    spa.client._handle_topic("live", {"Econ": 0})
    assert hass.states.get("binary_sensor.tub_economy_mode").state == "off"
    spa.settings["PeakOzone"] = 1  # Preserve app edits.
    await spa.select("Follow schedule")
    assert spa.writes[-1][day] is True
    assert spa.settings == {**before, "PeakOzone": 1}


async def test_weekday_timer_extends_past_midnight_and_reloads(hass, spa):
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    before = spa.settings.copy()
    # Pick the next Sunday at 22:00 local time, even when UTC is already Monday.
    local = dt_util.as_local(dt_util.utcnow())
    sunday = local + timedelta(days=7 + 6 - local.weekday())
    start = dt_util.as_utc(sunday.replace(hour=22, minute=0, second=0, microsecond=0))
    with patch.object(dt_util, "utcnow", return_value=start):
        await spa.select("2 hours")
        assert spa.writes == [{"Sun": False}]  # End exactly at midnight
        await spa.select("4 hours")
        assert spa.writes[-1] == {"Mon": False}
    await hass.config_entries.async_reload(spa.entry.entry_id)
    await hass.async_block_till_done()
    await spa.advance(start + timedelta(hours=4))
    assert spa.writes[-1] == {"Sun": True, "Mon": True}
    assert spa.settings == before


async def test_weekday_pause_does_not_reenable_unscheduled_days(hass, spa):
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, False))
    # Toronto local Thursday night to Friday morning, only Friday scheduled.
    await hass.config.async_set_time_zone("America/Toronto")
    start = datetime(2030, 1, 4, 4, tzinfo=UTC)
    spa.settings["Fri"] = True
    with patch.object(dt_util, "utcnow", return_value=start):
        await spa.select("2 hours")
    assert spa.writes == [{"Fri": False}]
    await spa.select("Follow schedule")
    assert spa.settings["Thu"] is False
    assert spa.settings["Fri"] is True


async def test_equipment_fallback_covers_filter_and_ozone(hass, spa):
    spa.settings.update({
        "PeakHeater": 1, "MidPeakHeater": 1, "PeakFilter": 0, "MidPeakFilter": 0,
        "PeakOzone": 0, "MidPeakOzone": 0,
    })
    before = spa.settings.copy()
    await spa.select("1 hour")
    assert spa.writes == [{"PeakFilter": 1, "MidPeakFilter": 1, "PeakOzone": 1, "MidPeakOzone": 1}]
    assert hass.states.get("binary_sensor.tub_economy_mode").state == "on"
    await spa.select("Follow schedule")
    assert spa.settings == before


async def test_restore_waits_for_missing_flag(hass, spa):
    spa.settings.update({"PeakFilter": 0, "PeakOzone": 0})
    await spa.select("2 hours")
    assert spa.writes[-1] == {"PeakHeater": 1, "MidPeakHeater": 1, "PeakFilter": 1, "PeakOzone": 1}
    spa.settings.pop("PeakFilter")
    until = datetime.fromisoformat(hass.states.get(OVERRIDE).attributes["ends_at"])
    await spa.advance(until)
    assert hass.states.get(OVERRIDE).attributes["restore_pending"]
    assert spa.writes[-1] == {"PeakHeater": 0, "MidPeakHeater": 0, "PeakOzone": 0}
    spa.settings["PeakFilter"] = 1
    await spa.advance(until + timedelta(minutes=1))
    assert spa.writes[-1] == {"PeakFilter": 0}
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_two_hours_from_11_pm_restore_at_1_am(hass, spa):
    """Both nights scheduled, with an app edit to unrelated settings at midnight."""
    await hass.config.async_set_time_zone("America/Toronto")
    start = datetime(2030, 1, 4, 4, tzinfo=UTC)  # Thursday 23:00 local
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    with patch.object(dt_util, "utcnow", return_value=start):
        await spa.select("2 hours")
    assert spa.writes == [{"Thu": False, "Fri": False}]
    await spa.advance(start + timedelta(hours=1))
    assert hass.states.get(OVERRIDE).state == "2 hours"
    spa.settings.update({"Sat": False, "PeakFilter": 1, "EndMode2": 40, "TSP": 98})
    spa.publish()
    await spa.advance(start + timedelta(hours=2))
    assert spa.writes == [{"Thu": False, "Fri": False}, {"Thu": True, "Fri": True}]
    assert spa.settings["Sat"] is False
    assert spa.settings["PeakFilter"] == 1
    assert spa.settings["EndMode2"] == 40
    assert spa.settings["TSP"] == 98
    assert hass.states.get(OVERRIDE).state == "Follow schedule"


async def test_app_takes_over_one_day_across_reload_and_extension(hass, spa):
    await hass.config.async_set_time_zone("America/Toronto")
    start = datetime(2030, 1, 4, 4, tzinfo=UTC)
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    with patch.object(dt_util, "utcnow", return_value=start):
        await spa.select("2 hours")
    # The app re-enables Friday. Extending the override must leave Friday alone.
    spa.settings["Fri"] = True
    spa.publish()
    await hass.async_block_till_done()
    await hass.config_entries.async_reload(spa.entry.entry_id)
    await hass.async_block_till_done()
    with patch.object(dt_util, "utcnow", return_value=start):
        await spa.select("3 hours")
    assert spa.writes == [{"Thu": False, "Fri": False}]
    # The user disables Friday themselves. We must not undo their decision.
    spa.settings["Fri"] = False
    spa.publish()
    await spa.select("Follow schedule")
    assert spa.writes[-1] == {"Thu": True}
    assert spa.settings["Fri"] is False


async def test_app_undo_ends_override(hass, spa):
    await hass.config.async_set_time_zone("America/Toronto")
    start = datetime(2030, 1, 4, 18, tzinfo=UTC)  # Friday afternoon
    spa.settings.update(dict.fromkeys(native_protocol.ECONOMY_DAYS, True))
    with patch.object(dt_util, "utcnow", return_value=start):
        await spa.select("2 hours")
    spa.settings["Fri"] = True
    spa.publish()
    assert hass.states.get(OVERRIDE).state == "Follow schedule"
    spa.settings["Fri"] = False
    spa.publish()
    await spa.advance(start + timedelta(hours=3))
    assert spa.writes == [{"Fri": False}]


async def test_app_owns_changed_equipment_permission(hass, spa):
    spa.settings["PeakOzone"] = 0
    await spa.select("2 hours")
    spa.settings["PeakOzone"] = 0
    spa.publish()
    spa.settings["PeakOzone"] = 1
    spa.publish()
    await spa.select("Follow schedule")
    assert spa.writes[-1] == {"PeakHeater": 0, "MidPeakHeater": 0}
    assert spa.settings["PeakOzone"] == 1
