"""
Canonical data normalisation helpers for the YOC 3.x native format.

Both connection modes (Direct WebSocket and Cloud AWS IoT MQTT) use the same
firmware payload format — same key names, same topic structure. The normalisers
in this module are shared by both clients.

Canonical state dict key reference:
  temperatureF, setpointF, pump1-5, installed_pumps, blower1-2, lights, easymode, filter_status,
  filter_on, power_w, current_adc, heater1_state, heater2_state, exhaust,
  heater_outlet_temp_f, economy, fogger, sds, yess, ph, orp, ph_status,
  orp_status, filtration_frequency, filtration_duration, spaboy_orp_high,
  spaboy_orp_low, spaboy_ph_high, spaboy_ph_low, errors, connected,
  spaboy_configured, spaboy_connected, spaboy_producing, spaboy_generation_state,
  spaboy_electrode_life, spaboy_electrode_measuring, data_timestamp
"""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

POWER_CALIBRATION: float = 1.87  # watts per ADC unit — confirmed by external watt meter

# The 1.87 factor holds at pump-level loads but the CT under-reads the heater:
# against the utility meter the element draws ~5.4 kW while ADC × 1.87 shows
# ~3.9 kW. Added once (H1/H2 track the same element) while it is energised.
HEATER_POWER_CORRECTION_W: int = 1500
HEATER_ENERGISED_STATES: frozenset[str] = frozenset({"warmup", "heating"})

# ── Native format key maps (shared by WebSocket + AWS IoT MQTT) ──────────────

NATIVE_LIVE_KEY_MAP: dict[str, str] = {
    "STemp": "temperatureF",
    "TSP": "setpointF",
    "P1": "pump1",
    "P2": "pump2",
    "P3": "pump3",
    "P4": "pump4",
    "P5": "pump5",
    "BL1": "blower1",
    "BL2": "blower2",
    "Li": "lights",
    "H1": "heater1_state",
    "H2": "heater2_state",
    "Filter": "filter_status",
    "Fan": "exhaust",
    "HTemp": "heater_outlet_temp_f",
    "Econ": "economy",
    "Current": "current_adc",
    "AllOn": "easymode",
    "Fogger": "fogger",
    "SDS": "sds",
    "Yess": "yess",
    "sbStat": "spaboy_status",
    "sbVout": "spaboy_voltage_mv",
    "sbI1": "spaboy_current_1_ma",
    "sbI2": "spaboy_current_2_ma",
    "sbBoost": "spaboy_boost",
    "sbProducing": "spaboy_producing",
    "sbSM": "spaboy_generation_code",
}

PUMP_STATUS_MAP: dict[int, str] = {0: "off", 1: "low", 2: "high"}
PUMP_IDS = ("1", "2", "3", "4", "5")
FILTER_STATUS_MAP: dict[int, str] = {
    0: "idle", 1: "purge", 2: "filtering", 3: "suspended",
    4: "overtemperature", 5: "resuming", 6: "boost", 7: "sanitize",
}
HEATER_STATUS_MAP: dict[int, str] = {
    0: "idle", 1: "warmup", 2: "heating", 3: "cooldown",
}
SPABOY_COLOR_MAP: dict[int, str] = {
    0: "low", 1: "caution_low", 2: "ok", 3: "caution_high", 4: "high",
}

# YOC sbSM values from the Arctic Spas portal. The separate sbProducing
# flag is the authority for actual chlorine production, including boost.
SPABOY_GENERATION_STATES = {
    0: "idle", 1: "startup", 2: "startup_response",
    3: "auto_wait", 4: "auto_start", 5: "auto_start_response", 6: "auto_generate",
    7: "manual_start", 8: "manual_start_response", 9: "manual_generate",
    10: "manual_wait", 11: "suspend_response", 12: "suspended",
    13: "boost_response", 14: "boosted",
}

# Error labels from the Customer Portal source (arcticLabels.enums.ts).
ERROR_LABELS: dict[int, str] = {
    0: "No Flow",
    1: "Flow Switch",
    2: "Heater Over Temperature",
    3: "Spa Over Temperature",
    4: "Spa Temperature Probe",
    5: "Spa High Limit",
    7: "Freeze Protect",
    8: "PH High",
    9: "Heater Probe Disconnected",
    11: "SpaBoy Comm Error",
    13: "Heater Way Above Water Temp",
    14: "ORP Not Responding To Production",
    15: "PH Too Low (<6.5)",
}


# ── Native format normalisers ────────────────────────────────────────────────


def _flag(value: Any) -> bool | None:
    """Retain unknown status when a diagnostic flag has no valid reading."""
    return bool(value) if value in (0, 1) else None


def _spaboy_connection(payload: dict[str, Any], state: dict[str, Any]) -> None:
    """The controller reports the module link in both live and settings."""
    if "SBConnected" not in payload:
        return
    state["spaboy_connected"] = _flag(payload["SBConnected"])
    if not state["spaboy_connected"]:
        # Wait for fresh readings when the module reconnects.
        for key in (
            "spaboy_producing", "spaboy_generation_state", "spaboy_generation_code",
            "spaboy_boost", "spaboy_current_1_ma", "spaboy_current_2_ma", "spaboy_voltage_mv",
            "spaboy_electrode_life", "spaboy_electrode_measuring",
        ):
            state[key] = None


def mark_disconnected(state: dict[str, Any]) -> None:
    """Invalidate pump speeds so a partial reconnect cannot cause a wrong pulse."""
    state["connected"] = False
    for pump in PUMP_IDS:
        state.pop(f"pump{pump}", None)


def ez_mode_state(state: dict[str, Any]) -> bool | None:
    """Derive EZ Mode from actual pump speeds, including manual changes."""
    pumps = state.get("installed_pumps")
    if not pumps or not state.get("connected"):
        return None
    speeds = [state.get(f"pump{pump}") for pump in pumps]
    if any(speed not in ("off", "low", "high") for speed in speeds):
        return None
    return all(speed == "high" for speed in speeds)


def normalise_native_live(payload: dict[str, Any]) -> dict[str, Any]:
    """Translate a native 'live' topic payload to the canonical state dict.

    Used by both the local WebSocket client and the Cloud AWS IoT MQTT client.
    """
    result: dict[str, Any] = {
        "connected": True,
        "data_timestamp": time.monotonic(),
    }

    for ws_key, canonical_key in NATIVE_LIVE_KEY_MAP.items():
        if ws_key not in payload:
            continue
        value = payload[ws_key]

        if canonical_key in ("pump1", "pump2", "pump3", "pump4", "pump5"):
            if type(value) is int and value >= 0:
                # YOC 3.x native telemetry reports Off=0, Low=15, High=100
                # (jkol/ha-arctic-spas#4); anything above 15 is high. The 0/1/2
                # fallback is the legacy convention, kept so older payloads still map.
                if value > 15:
                    value = "high"
                elif value == 15:
                    value = "low"
                else:
                    value = PUMP_STATUS_MAP.get(value, "off")
            else:
                value = None
        elif canonical_key == "filter_status":
            if isinstance(value, int):
                value = FILTER_STATUS_MAP.get(value, "idle")
        elif canonical_key in ("heater1_state", "heater2_state"):
            if isinstance(value, int):
                value = HEATER_STATUS_MAP.get(value, "idle")
        elif canonical_key in ("lights", "easymode", "economy", "exhaust", "fogger", "sds", "yess"):
            value = bool(value)
        elif canonical_key in ("blower1", "blower2"):
            value = int(bool(value))
        elif canonical_key in ("spaboy_producing", "spaboy_boost"):
            value = _flag(value)
        elif canonical_key == "spaboy_generation_code":
            result["spaboy_generation_state"] = (
                SPABOY_GENERATION_STATES.get(value) if isinstance(value, int) else None
            )

        result[canonical_key] = value

    if "filter_status" in result:
        result["filter_on"] = result["filter_status"] != "idle"

    if "current_adc" in result:
        adc = result["current_adc"]
        if isinstance(adc, (int, float)):
            power_w = round(adc * POWER_CALIBRATION)
            if any(
                result.get(key) in HEATER_ENERGISED_STATES
                for key in ("heater1_state", "heater2_state")
            ):
                power_w += HEATER_POWER_CORRECTION_W
            result["power_w"] = power_w

    if payload.get("sbpH") is not None:
        result["ph"] = round(payload["sbpH"] / 100.0, 2)
    if payload.get("sbORP") is not None:
        result["orp"] = payload["sbORP"]
    if payload.get("sbpHind") is not None:
        result["ph_status"] = SPABOY_COLOR_MAP.get(payload["sbpHind"], "ok")
    if payload.get("sbORPind") is not None:
        result["orp_status"] = SPABOY_COLOR_MAP.get(payload["sbORPind"], "ok")

    if "sbWear" in payload:
        # The portal displays sbWear directly as remaining cell life. 101 means
        # measuring. Ignore the separate per-electrode and test fields.
        life = payload["sbWear"]
        valid = type(life) in (int, float) and 0 <= life <= 100
        result["spaboy_electrode_life"] = life if valid else None
        result["spaboy_electrode_measuring"] = life == 101

    _spaboy_connection(payload, result)

    return result


def normalise_native_sett(payload: dict[str, Any], existing: dict[str, Any]) -> None:
    """Merge a native 'sett' topic payload into the canonical state dict."""
    # Live frames include zeroes for empty slots. Use the equipment flags,
    # keeping earlier flags on partial updates. Older spas assume Pump 1.
    if any(f"cfgP{pump}" in payload for pump in PUMP_IDS):
        previous = existing.get("installed_pumps", ("1",))
        existing["installed_pumps"] = tuple(
            pump for pump in PUMP_IDS if payload.get(f"cfgP{pump}", pump in previous)
        )
    if "cfgSB" in payload:
        existing["spaboy_configured"] = _flag(payload["cfgSB"])
    _spaboy_connection(payload, existing)
    if payload.get("SBFWVer"):
        existing["spaboy_firmware"] = str(payload["SBFWVer"])
    if payload.get("TSP") is not None:
        existing["setpointF"] = payload["TSP"]
    if payload.get("FF") is not None:
        existing["filtration_frequency"] = payload["FF"]
    if payload.get("FD") is not None:
        existing["filtration_duration"] = payload["FD"]

    if payload.get("SBORPhi") is not None:
        existing["spaboy_orp_high"] = payload["SBORPhi"]
    if payload.get("SBORPlo") is not None:
        existing["spaboy_orp_low"] = payload["SBORPlo"]
    if payload.get("SBpHhi") is not None:
        existing["spaboy_ph_high"] = payload["SBpHhi"]
    if payload.get("SBpHlo") is not None:
        existing["spaboy_ph_low"] = payload["SBpHlo"]


def normalise_native_error(payload: dict[str, Any], existing: dict[str, Any]) -> None:
    """Merge a native 'error' topic payload into the canonical state dict."""
    if "ERR11" in payload:
        existing["spaboy_communication_error"] = _flag(payload["ERR11"])
    errors: list[str] = []
    for i in range(64):
        key = f"ERR{i}"
        if payload.get(key):
            label = ERROR_LABELS.get(i, "")
            if label:
                errors.append(f"ER {i:02d}: {label}")
    existing["errors"] = errors


# ── Capability detection ─────────────────────────────────────────────────────


@dataclass
class SpaCapabilities:
    """Feature flags for a spa, resolved once at setup from the native 'sett' topic.

    Both Direct and Cloud modes use the same resolver since both receive the
    same 'sett' topic format from YOC 3.x firmware.
    """

    pump2: bool = False
    pump3: bool = False
    pump4: bool = False
    pump5: bool = False
    blower1: bool = False
    blower2: bool = False
    sds: bool = False
    yess: bool = False
    fogger: bool = False
    spaboy: bool = False
    has_power_sensor: bool = True
    has_exhaust: bool = False
    has_economy: bool = True
    has_heater_outlet_temp: bool = True
    has_heater_states: bool = True
    has_filter_data: bool = True
    has_filter_schedule: bool = True
    has_filter_details: bool = False
    has_filter_suspension: bool = False
    has_spaboy_diagnostics: bool = False
    has_spaboy_boost: bool = False
    has_easymode: bool = True
    has_errors: bool = True
    has_network_info: bool = False
    has_rfid: bool = False
    has_peak_settings: bool = False
    model: str | None = None
    firmware_lpc: str | None = None
    firmware_yocto: str | None = None


def resolve_native_capabilities(
    settings: dict[str, Any],
    *,
    is_cloud: bool = False,
) -> SpaCapabilities:
    """Resolve capabilities from the native 'sett' payload.

    The 'sett' topic includes cfgP1..cfgP5, cfgB1, cfgB2, cfgSB, etc. —
    boolean flags indicating which hardware is installed. Both Direct and
    Cloud modes receive this same topic.

    Both modes can control EZ Mode through individual pump commands.
    Filter suspension is only exposed in Cloud mode.
    """
    return SpaCapabilities(
        pump2=bool(settings.get("cfgP2", False)),
        pump3=bool(settings.get("cfgP3", False)),
        pump4=bool(settings.get("cfgP4", False)),
        pump5=bool(settings.get("cfgP5", False)),
        blower1=bool(settings.get("cfgB1", False)),
        blower2=bool(settings.get("cfgB2", False)),
        sds=bool(settings.get("cfgSDS", False)),
        yess=bool(settings.get("cfgYESS", False)),
        fogger=bool(settings.get("cfgFG", False)),
        spaboy=bool(settings.get("cfgSB", False)),
        has_power_sensor=True,
        has_exhaust=bool(settings.get("cfgEx", False)),
        has_economy=True,
        has_heater_outlet_temp=True,
        has_heater_states=True,
        has_filter_data=True,
        has_filter_schedule=True,
        has_filter_details=False,
        has_filter_suspension=is_cloud,
        has_spaboy_diagnostics=False,
        has_spaboy_boost=bool(settings.get("cfgSB", False)),
        has_errors=True,
        has_network_info=False,
        has_rfid=bool(settings.get("cfgRFID", False)),
        has_peak_settings=False,
        firmware_lpc=str(settings.get("LPCFWVer")) if settings.get("LPCFWVer") else None,
        firmware_yocto=str(settings.get("YOCFWVer")) if settings.get("YOCFWVer") else None,
    )
