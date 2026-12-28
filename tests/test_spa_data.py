"""Tests for spa_data native format normalisation helpers."""
import pytest

from custom_components.arctic_spas.spa_data import (
    HEATER_POWER_CORRECTION_W,
    POWER_CALIBRATION,
    SpaCapabilities,
    normalise_native_error,
    normalise_native_live,
    normalise_native_sett,
    resolve_native_capabilities,
)


# ── POWER_CALIBRATION ─────────────────────────────────────────────────────────


def test_power_calibration_value():
    assert POWER_CALIBRATION == 1.87


# ── normalise_native_live ────────────────────────────────────────────────────


@pytest.fixture
def native_live_payload():
    return {
        "STemp": 99, "TSP": 97,
        "P1": 1, "P2": 0, "P3": 2, "P4": 0, "P5": 0,
        "BL1": 0, "BL2": 0,
        "Li": 1, "H1": 2, "H2": 0, "Filter": 2, "Fan": 0,
        "HTemp": 100, "Econ": 0, "Current": 30, "AllOn": 0,
        "Fogger": 0, "SDS": 0, "Yess": 0,
    }


def test_normalise_native_live_temperatures(native_live_payload):
    result = normalise_native_live(native_live_payload)
    assert result["temperatureF"] == 99
    assert result["setpointF"] == 97


def test_normalise_native_live_pump_states(native_live_payload):
    result = normalise_native_live(native_live_payload)
    assert result["pump1"] == "low"
    assert result["pump2"] == "off"
    assert result["pump3"] == "high"


def test_normalise_native_live_pump_high_firmware_quirk():
    result = normalise_native_live({"P1": 20})
    assert result["pump1"] == "high"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (0, "off"),
        (15, "low"),  # YOC 3.x Low (jkol/ha-arctic-spas#4)
        (100, "high"),  # YOC 3.x High
        (16, "high"),
        (14, "off"),
        (1, "low"),  # legacy 0/1/2 convention
        (2, "high"),
    ],
)
def test_normalise_native_live_pump1_raw_values(raw, expected):
    result = normalise_native_live({"P1": raw})
    assert result["pump1"] == expected


@pytest.mark.parametrize("n", [2, 3, 4, 5])
@pytest.mark.parametrize(("raw", "expected"), [(0, "off"), (15, "low"), (100, "high")])
def test_normalise_native_live_other_pumps_raw_values(n, raw, expected):
    result = normalise_native_live({f"P{n}": raw})
    assert result[f"pump{n}"] == expected


def test_normalise_native_live_lights_bool(native_live_payload):
    result = normalise_native_live(native_live_payload)
    assert result["lights"] is True


def test_normalise_native_live_heater_state(native_live_payload):
    result = normalise_native_live(native_live_payload)
    assert result["heater1_state"] == "heating"
    assert result["heater2_state"] == "idle"


def test_normalise_native_live_filter_status(native_live_payload):
    result = normalise_native_live(native_live_payload)
    assert result["filter_status"] == "filtering"
    assert result["filter_on"] is True


def test_normalise_native_live_filter_idle():
    result = normalise_native_live({"Filter": 0})
    assert result["filter_status"] == "idle"
    assert result["filter_on"] is False


def test_normalise_native_live_power_derived(native_live_payload):
    # fixture has H1=2 (heating), so the heater correction applies
    result = normalise_native_live(native_live_payload)
    assert result["current_adc"] == 30
    assert result["power_w"] == round(30 * 1.87) + HEATER_POWER_CORRECTION_W


def test_normalise_native_live_power_no_correction_when_heater_idle():
    result = normalise_native_live({"Current": 326, "H1": 0, "H2": 0})
    assert result["power_w"] == round(326 * 1.87)


def test_normalise_native_live_power_no_correction_in_cooldown():
    result = normalise_native_live({"Current": 326, "H1": 3, "H2": 3})
    assert result["power_w"] == round(326 * 1.87)


@pytest.mark.parametrize("state", [1, 2])
def test_normalise_native_live_power_corrected_when_energised(state):
    result = normalise_native_live({"Current": 2410, "H1": state, "H2": state})
    # correction is applied once even though both heater fields report active
    assert result["power_w"] == round(2410 * 1.87) + HEATER_POWER_CORRECTION_W


def test_normalise_native_live_power_corrected_single_heater():
    result = normalise_native_live({"Current": 2410, "H1": 0, "H2": 2})
    assert result["power_w"] == round(2410 * 1.87) + HEATER_POWER_CORRECTION_W


def test_normalise_native_live_connected_always_true(native_live_payload):
    result = normalise_native_live(native_live_payload)
    assert result["connected"] is True


def test_normalise_native_live_does_not_set_errors(native_live_payload):
    # errors must only be set by normalise_native_error, not the live normaliser —
    # otherwise every 500ms live update wipes active error codes
    result = normalise_native_live(native_live_payload)
    assert "errors" not in result


def test_normalise_native_live_spaboy_inline():
    payload = {"sbpH": 767, "sbORP": 650, "sbpHind": 2, "sbORPind": 0}
    result = normalise_native_live(payload)
    assert result["ph"] == 7.67
    assert result["orp"] == 650
    assert result["ph_status"] == "ok"
    assert result["orp_status"] == "low"


@pytest.mark.parametrize("raw", [-1, 102, 255, None, False, True, "bad", float("nan")])
def test_invalid_electrode_life_clears_reading(raw):
    result = normalise_native_live({"sbWear": raw})
    assert result["spaboy_electrode_life"] is None
    assert result["spaboy_electrode_measuring"] is False


def test_electrode_life_ignored_when_module_offline():
    result = normalise_native_live({"SBConnected": False, "sbWear": 100})
    assert result["spaboy_electrode_life"] is None
    assert result["spaboy_electrode_measuring"] is None


def test_normalise_native_live_missing_keys_not_in_output():
    result = normalise_native_live({"STemp": 99})
    assert result["temperatureF"] == 99
    assert "pump1" not in result
    assert "filter_on" not in result
    assert "power_w" not in result


def test_normalise_native_live_blower_normalised():
    result = normalise_native_live({"BL1": 5, "BL2": 0})
    assert result["blower1"] == 1
    assert result["blower2"] == 0


def test_normalise_native_live_boolean_fields():
    result = normalise_native_live({"Econ": 1, "AllOn": 1, "Fogger": 1, "SDS": 1, "Yess": 1})
    assert result["economy"] is True
    assert result["easymode"] is True
    assert result["fogger"] is True
    assert result["sds"] is True
    assert result["yess"] is True


# ── normalise_native_sett ────────────────────────────────────────────────────


def test_normalise_native_sett_setpoint():
    existing: dict = {}
    normalise_native_sett({"TSP": 100}, existing)
    assert existing["setpointF"] == 100


def test_normalise_native_sett_filter_schedule():
    existing: dict = {}
    normalise_native_sett({"FF": 4, "FD": 2}, existing)
    assert existing["filtration_frequency"] == 4
    assert existing["filtration_duration"] == 2


def test_normalise_native_sett_spaboy_targets():
    existing: dict = {}
    normalise_native_sett({"SBORPhi": 655, "SBORPlo": 645, "SBpHhi": 760, "SBpHlo": 720}, existing)
    assert existing["spaboy_orp_high"] == 655
    assert existing["spaboy_orp_low"] == 645
    assert existing["spaboy_ph_high"] == 760
    assert existing["spaboy_ph_low"] == 720


def test_normalise_native_sett_absent_fields_unchanged():
    existing = {"setpointF": 97}
    normalise_native_sett({}, existing)
    assert existing["setpointF"] == 97


# ── normalise_native_error ───────────────────────────────────────────────────


def test_normalise_native_error_no_errors():
    existing: dict = {}
    normalise_native_error({}, existing)
    assert existing["errors"] == []


def test_normalise_native_error_single_error():
    existing: dict = {}
    normalise_native_error({"ERR0": True}, existing)
    assert existing["errors"] == ["ER 00: No Flow"]


def test_normalise_native_error_multiple_errors():
    existing: dict = {}
    normalise_native_error({"ERR1": True, "ERR7": True}, existing)
    assert "ER 01: Flow Switch" in existing["errors"]
    assert "ER 07: Freeze Protect" in existing["errors"]


def test_normalise_native_error_false_not_included():
    existing: dict = {}
    normalise_native_error({"ERR0": False, "ERR1": True}, existing)
    assert len(existing["errors"]) == 1
    assert "ER 01: Flow Switch" in existing["errors"]


def test_normalise_native_error_unlabeled_index_skipped():
    existing: dict = {}
    normalise_native_error({"ERR6": True}, existing)
    assert existing["errors"] == []


# ── resolve_native_capabilities ──────────────────────────────────────────────


def test_resolve_native_capabilities_basic():
    settings = {"cfgP2": True, "cfgP3": True, "cfgSB": True, "cfgEx": True}
    caps = resolve_native_capabilities(settings)
    assert caps.pump2 is True
    assert caps.pump3 is True
    assert caps.spaboy is True
    assert caps.has_exhaust is True
    assert caps.has_easymode is True
    assert caps.has_filter_suspension is False


def test_resolve_native_capabilities_cloud_mode():
    settings = {"cfgP2": True, "cfgSB": True}
    caps = resolve_native_capabilities(settings, is_cloud=True)
    assert caps.has_easymode is True
    assert caps.has_filter_suspension is True


def test_resolve_native_capabilities_firmware_versions():
    settings = {"LPCFWVer": "1.2.61", "YOCFWVer": "3.1.66"}
    caps = resolve_native_capabilities(settings)
    assert caps.firmware_lpc == "1.2.61"
    assert caps.firmware_yocto == "3.1.66"


def test_resolve_native_capabilities_empty_settings():
    caps = resolve_native_capabilities({})
    assert caps.pump2 is False
    assert caps.spaboy is False
    assert caps.has_power_sensor is True
    assert caps.has_errors is True
